import json
import random
import sys

import pytest
import requests
from PIL import Image

from scripts import upload_youtube as up

DONE = {"processingDetails": {"processingStatus": "succeeded"}}
BUSY = {"processingDetails": {"processingStatus": "processing"}, "status": {"uploadStatus": "uploaded"}}
NO_SCOPE = up.YouTubeAPIError(403, "insufficientPermissions", "Insufficient Permission")


class FakeYouTube:
    """Answers each call with the next item; the last one repeats."""

    def __init__(self, status, thumbnail=(200,)):
        self.answers = {"status": list(status), "thumbnail": list(thumbnail)}
        self.calls = []

    def _next(self, kind):
        self.calls.append(kind)
        answers = self.answers[kind]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def video_status(self, video_id):
        return self._next("status")

    def set_thumbnail(self, video_id, image):
        assert video_id == "vid" and image[:2] == b"\xff\xd8"
        return self._next("thumbnail")


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "thumbnail.jpg"
    Image.new("RGB", (1080, 1920), "red").save(path)
    return path


@pytest.fixture
def sleeps(monkeypatch):
    waits = []
    monkeypatch.setattr(up.time, "sleep", waits.append)
    return waits


def error(status, reason, message="text"):
    return up.YouTubeAPIError(status, reason, message)


def test_polling_success_sets_it_once(image, sleeps, capsys):
    youtube = FakeYouTube([{}, BUSY, DONE])
    assert up.set_thumbnail(youtube, "vid", image) is True
    assert youtube.calls == ["status"] * 3 + ["thumbnail"]
    assert sleeps == [20, 20]
    log = capsys.readouterr().err
    assert "attempt 1/3" in log and "HTTP 200" in log and log.endswith("thumbnail: set OK\n")


def test_upload_status_processed_also_counts(image, sleeps):
    youtube = FakeYouTube([{"status": {"uploadStatus": "processed"}}])
    assert up.set_thumbnail(youtube, "vid", image)
    assert sleeps == []


def test_missing_scope_uses_fixed_delays_and_confirms(image, sleeps, capsys):
    youtube = FakeYouTube([NO_SCOPE])
    assert up.set_thumbnail(youtube, "vid", image) is True
    assert youtube.calls == ["status", "thumbnail", "thumbnail"]
    assert [round(s) for s in sleeps] == [90, 240]
    assert "cannot read processing status (token scope), using fixed delays" in capsys.readouterr().err


def test_failed_confirmation_keeps_the_success(image, sleeps, capsys):
    youtube = FakeYouTube([NO_SCOPE], [200, error(500, "backendError")])
    assert up.set_thumbnail(youtube, "vid", image) is True
    log = capsys.readouterr().err
    assert "second call failed" in log and log.endswith("thumbnail: set OK\n")


@pytest.mark.parametrize("problem", [
    error(503, "backendError"), error(429, "uploadRateLimitExceeded"), error(404, "videoNotFound"),
    error(403, "forbidden", "The video is still processing."),
])
def test_retries_temporary_errors(image, sleeps, capsys, problem):
    youtube = FakeYouTube([DONE], [problem, problem, 200])
    assert up.set_thumbnail(youtube, "vid", image) is True
    assert youtube.calls.count("thumbnail") == 3 and sleeps == [60, 180]
    assert f"HTTP {problem.status} reason={problem.reason} message={problem.message}" in capsys.readouterr().err


def test_gives_up_after_three_attempts(image, sleeps, capsys):
    youtube = FakeYouTube([DONE], [error(500, "backendError")])
    assert up.set_thumbnail(youtube, "vid", image) is False
    assert youtube.calls.count("thumbnail") == 3
    assert capsys.readouterr().err.endswith("thumbnail: FAILED (HTTP 500 backendError)\n")


@pytest.mark.parametrize("problem", [
    error(400, "invalidImage", "Processing the image failed"), error(403, "forbidden"),
    error(403, "insufficientPermissions"), error(404, "other"), error(401, "authError"),
])
def test_permanent_errors_are_not_retried(image, sleeps, capsys, problem):
    youtube = FakeYouTube([DONE], [problem])
    assert up.set_thumbnail(youtube, "vid", image) is False
    assert youtube.calls.count("thumbnail") == 1 and sleeps == []
    assert f"FAILED (HTTP {problem.status} {problem.reason}" in capsys.readouterr().err


@pytest.mark.parametrize("problem", [
    requests.ConnectionError("secret-token"), requests.Timeout("secret-token"),
    RuntimeError("secret-token"), KeyError("secret-token"),
])
def test_never_raises(image, sleeps, capsys, problem):
    assert up.set_thumbnail(FakeYouTube([DONE], [problem]), "vid", image) is False
    assert up.set_thumbnail(FakeYouTube([problem], [problem]), "vid", image) is False
    log = capsys.readouterr().err
    assert log.count("thumbnail: FAILED (") == 2 and "secret-token" not in log


@pytest.mark.parametrize("status, thumbnail", [
    ([BUSY], [200]), ([BUSY], [error(500, "x")]), ([NO_SCOPE], [error(500, "x"), error(500, "x"), 200]),
])
def test_total_wait_stays_under_12_minutes(image, sleeps, status, thumbnail):
    up.set_thumbnail(FakeYouTube(status, thumbnail), "vid", image)
    assert 400 < sum(sleeps) < 720


def test_image_is_checked_and_shrunk(tmp_path, sleeps, capsys):
    noise = Image.frombytes("RGB", (1080, 1920), random.Random(1).randbytes(1080 * 1920 * 3))
    noise.save(tmp_path / "big.png")
    assert len(up._thumbnail_bytes(tmp_path / "big.png")) < 2_000_000
    assert "1080x1920" in capsys.readouterr().err

    (tmp_path / "bad.jpg").write_bytes(b"not an image")
    youtube = FakeYouTube([DONE])
    assert up.set_thumbnail(youtube, "vid", tmp_path / "bad.jpg") is False
    assert up.set_thumbnail(youtube, "vid", tmp_path / "missing.jpg") is False
    assert youtube.calls == []


class Response:
    def __init__(self, status_code, body=None, text=""):
        self.status_code, self.body, self.text = status_code, body, text

    def json(self):
        if self.body is None:
            raise ValueError("no JSON")
        return self.body


def test_client_requests_and_error_parsing(monkeypatch):
    sent = []
    monkeypatch.setattr(up.requests, "post", lambda url, **kw: sent.append((url, kw)) or Response(200, {}))
    monkeypatch.setattr(up.requests, "get", lambda url, **kw: Response(200, {"items": [DONE]}))
    client = up.YouTubeClient("token")
    assert client.video_status("vid") == DONE and client.set_thumbnail("vid", b"jpeg") == 200
    url, request = sent[0]
    assert url == "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
    assert request["params"] == {"videoId": "vid", "uploadType": "media"}
    assert request["data"] == b"jpeg" and request["headers"]["Content-Type"] == "image/jpeg"

    body = {"error": {"message": "Not found", "errors": [{"reason": "videoNotFound"}]}}
    for response, reason in ((Response(404, body), "videoNotFound"), (Response(502, text="Bad gateway"), "unknown")):
        monkeypatch.setattr(up.requests, "post", lambda url, response=response, **kw: response)
        with pytest.raises(up.YouTubeAPIError) as caught:
            client.set_thumbnail("vid", b"jpeg")
        assert (caught.value.status, caught.value.reason) == (response.status_code, reason)


def run_main(monkeypatch, tmp_path, enabled="1"):
    video = tmp_path / "final-1.mp4"
    video.write_bytes(b"video")
    for name in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("THUMBNAIL_ENABLED", enabled)
    monkeypatch.delenv("THUMBNAIL_PATH", raising=False)
    monkeypatch.setattr(up, "get_access_token", lambda *args: "token")
    monkeypatch.setattr(up, "upload_video", lambda **kwargs: {"id": "vid"})
    monkeypatch.setattr(sys, "argv", ["upload_youtube.py", "--video-file", str(video), "--title", "T"])
    up.main()


def test_upload_completes_when_the_thumbnail_fails(monkeypatch, tmp_path, image, sleeps, capsys):
    def offline(*args, **kwargs):
        raise requests.ConnectionError

    monkeypatch.setattr(up.requests, "get", offline)
    monkeypatch.setattr(up.requests, "post", offline)
    run_main(monkeypatch, tmp_path)
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": "vid"}  # the workflow parses stdout
    assert "thumbnail: FAILED (ConnectionError)" in output.err


@pytest.mark.parametrize("enabled, calls", [("1", 1), ("0", 0), ("", 0)])
def test_master_switch(monkeypatch, tmp_path, image, enabled, calls):
    seen = []
    monkeypatch.setattr(up, "set_thumbnail", lambda *args: seen.append(args[1:3]) or True)
    run_main(monkeypatch, tmp_path, enabled)
    assert seen == [("vid", image)] * calls


def test_missing_image_is_only_a_warning(monkeypatch, tmp_path, capsys):
    run_main(monkeypatch, tmp_path)
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": "vid"} and "WARNING: no image" in output.err
