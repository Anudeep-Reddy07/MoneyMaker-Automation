import contextlib
from copy import deepcopy
import io
import os
import tempfile
import unittest
from unittest.mock import patch

from scripts import upload_youtube


class FakeResponse:
    def __init__(self, status_code, *, headers=None, body=None, text=""):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body or {}
        self.text = text

    def json(self):
        return self._body


class TestYouTubePublishAt(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.video_file = os.path.join(self.temp_dir.name, "video.mp4")
        with open(self.video_file, "wb") as file:
            file.write(b"video")
        self.successful_init = FakeResponse(
            200, headers={"Location": "https://upload.example/session"}
        )
        self.successful_upload = FakeResponse(201, body={"id": "video-id"})

    def tearDown(self):
        self.temp_dir.cleanup()

    def upload_with(self, env_value, init_responses):
        stderr = io.StringIO()
        request_bodies = []

        def fake_post(*_args, **kwargs):
            request_bodies.append(deepcopy(kwargs["json"]))
            return init_responses.pop(0)

        with patch.dict(os.environ, {"YOUTUBE_PUBLISH_AT": env_value}), \
                patch.object(
                    upload_youtube.requests, "post", side_effect=fake_post
                ) as post, \
                patch.object(
                    upload_youtube.requests,
                    "put",
                    return_value=self.successful_upload,
                ) as put, \
                patch.object(upload_youtube, "NICHE", "animal"), \
                contextlib.redirect_stderr(stderr):
            result = upload_youtube.upload_video(
                access_token="test-token",
                video_file=self.video_file,
                title="Animal title",
                description="Description",
                tags=["animal"],
                category_id="15",
                privacy_status="public",
            )
        return result, post, put, stderr.getvalue(), request_bodies

    def test_scheduled_upload_is_private_with_exact_publish_time(self):
        result, post, put, _stderr, bodies = self.upload_with(
            "2026-11-30T05:00:00Z", [self.successful_init]
        )

        body = bodies[0]
        self.assertEqual(
            body,
            {
                "snippet": {
                    "title": "Animal title",
                    "description": "Description",
                    "tags": ["animal"],
                    "categoryId": "15",
                },
                "status": {
                    "privacyStatus": "private",
                    "selfDeclaredMadeForKids": False,
                    "embeddable": True,
                    "publishAt": "2026-11-30T05:00:00Z",
                },
            },
        )
        self.assertEqual(result, {"id": "video-id"})
        post.assert_called_once()
        put.assert_called_once()

    def test_without_publish_time_preserves_previous_request_body(self):
        _result, post, _put, _stderr, bodies = self.upload_with(
            "", [self.successful_init]
        )

        self.assertEqual(
            bodies[0],
            {
                "snippet": {
                    "title": "Animal title",
                    "description": "Description",
                    "tags": ["animal"],
                    "categoryId": "15",
                },
                "status": {
                    "privacyStatus": "public",
                    "selfDeclaredMadeForKids": False,
                    "embeddable": True,
                },
            },
        )

    def test_invalid_publish_time_retries_once_with_previous_body(self):
        rejected = FakeResponse(
            400,
            body={
                "error": {
                    "errors": [
                        {
                            "reason": "invalidPublishAt",
                            "message": "Invalid publish time",
                        }
                    ]
                }
            },
            text="invalidPublishAt",
        )
        _result, post, put, stderr, bodies = self.upload_with(
            "2026-11-30T05:00:00Z", [rejected, self.successful_init]
        )

        self.assertEqual(post.call_count, 2)
        first_status = bodies[0]["status"]
        fallback_status = bodies[1]["status"]
        self.assertEqual(first_status["privacyStatus"], "private")
        self.assertEqual(first_status["publishAt"], "2026-11-30T05:00:00Z")
        self.assertEqual(
            fallback_status,
            {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False,
                "embeddable": True,
            },
        )
        self.assertEqual(put.call_count, 1)
        self.assertIn(
            "publishAt rejected, uploading with the previous behaviour", stderr
        )

    def test_other_http_errors_are_not_retried(self):
        denied = FakeResponse(403, text="Forbidden")
        stderr = io.StringIO()
        with patch.dict(os.environ, {"YOUTUBE_PUBLISH_AT": "2026-11-30T05:00:00Z"}), \
                patch.object(
                    upload_youtube.requests, "post", return_value=denied
                ) as post, \
                patch.object(upload_youtube.requests, "put") as put, \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as exc:
                upload_youtube.upload_video(
                    access_token="test-token",
                    video_file=self.video_file,
                    title="Title",
                    description="Description",
                    tags=[],
                )

        self.assertEqual(exc.exception.code, 1)
        post.assert_called_once()
        put.assert_not_called()
        self.assertNotIn("publishAt rejected", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
