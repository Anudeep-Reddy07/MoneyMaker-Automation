import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "append_ending.py"
sys.path.insert(0, str(SCRIPT.parent))  # As when the script is run directly.
spec = importlib.util.spec_from_file_location("append_ending", SCRIPT)
append_ending = importlib.util.module_from_spec(spec)
spec.loader.exec_module(append_ending)

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="ffmpeg and ffprobe are required to build and check the test clips",
)


def make_clip(path, seconds=1.0, size="180x320", fps=30, rate=44100):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc=size={size}:rate={fps}:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True,
    )
    return path


def info(path):
    output = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    data = json.loads(output)
    video, audio = (
        next(s for s in data["streams"] if s["codec_type"] == kind) for kind in ("video", "audio")
    )
    assert len(data["streams"]) == 2
    return float(data["format"]["duration"]), video, audio


def run_script(*videos, folder, enabled="1", seed=None):
    env = {**os.environ, "APPEND_ENDING": enabled, "ENDING_DIR": str(folder)}
    env.pop("ENDING_SEED", None)
    env.pop("YOUTUBE_PUBLISH_AT", None)
    if seed is not None:
        env["ENDING_SEED"] = seed
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, videos)], capture_output=True, text=True, env=env
    )
    assert result.returncode == 0, result.stderr
    for video in videos:
        assert not list(Path(video).parent.glob(".ending-*"))
    return result.stderr


def assert_untouched(video, **kwargs):
    before = video.read_bytes()
    stderr = run_script(video, **kwargs)
    assert video.read_bytes() == before
    return stderr


@pytest.mark.parametrize("size, fps, rate", [("180x320", 30, 44100), ("240x320", 25, 48000)])
def test_append_keeps_main_format(tmp_path, size, fps, rate):
    ending = make_clip(tmp_path / "endings/end1.mp4", 1.5, "90x160", 24, 48000)
    video = make_clip(tmp_path / "final-1.mp4", 2, size, fps, rate)
    expected = info(video)[0] + info(ending)[0]
    stderr = run_script(video, folder=ending.parent)
    assert "ending: end1.mp4\n" in stderr

    duration, video_stream, audio_stream = info(video)
    assert abs(duration - expected) <= 0.3
    assert f"{video_stream['width']}x{video_stream['height']}" == size
    assert video_stream["r_frame_rate"] == f"{fps}/1"
    assert video_stream["pix_fmt"] == "yuv420p"
    assert (audio_stream["codec_name"], audio_stream["channels"]) == ("aac", 2)
    assert audio_stream["sample_rate"] == str(rate)
    assert abs(float(video_stream["duration"]) - float(audio_stream["duration"])) < 0.1


def test_every_given_video_is_handled(tmp_path):
    ending = make_clip(tmp_path / "endings/end1.mp4")
    videos = [make_clip(tmp_path / f"final-{i}.mp4") for i in (1, 2)]
    run_script(*videos, folder=ending.parent)
    assert all(info(v)[0] > 1.7 for v in videos)


@pytest.mark.parametrize("value", ["0", ""])
def test_disabled_leaves_file_identical(tmp_path, value):
    ending = make_clip(tmp_path / "endings/end1.mp4")
    assert_untouched(make_clip(tmp_path / "final-1.mp4"), folder=ending.parent, enabled=value)


@pytest.mark.parametrize("create", [True, False])
def test_empty_or_missing_folder(tmp_path, create):
    folder = tmp_path / "endings"
    if create:
        folder.mkdir()
    stderr = assert_untouched(make_clip(tmp_path / "final-1.mp4"), folder=folder)
    assert "WARNING" in stderr and "no ending clips" in stderr


def test_broken_ending(tmp_path):
    folder = tmp_path / "endings"
    folder.mkdir()
    (folder / "end1.mp4").write_bytes(b"not a video")
    assert "WARNING" in assert_untouched(make_clip(tmp_path / "final-1.mp4"), folder=folder)


def test_truncated_ending_fails_validation(tmp_path):
    ending = make_clip(tmp_path / "source.mp4", 3)
    folder = tmp_path / "endings"
    folder.mkdir()
    broken = folder / "end1.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(ending), "-c", "copy", "-movflags", "+faststart", str(broken)],
        check=True,
    )
    # The header still promises 3 seconds, but half of the data is gone.
    broken.write_bytes(broken.read_bytes()[: broken.stat().st_size // 2])
    assert "WARNING" in assert_untouched(make_clip(tmp_path / "final-1.mp4"), folder=folder)


def test_too_long_total_is_skipped(tmp_path):
    ending = make_clip(tmp_path / "endings/end1.mp4", 2)
    video = make_clip(tmp_path / "final-1.mp4", 174, "32x32", 5)
    assert "175s limit" in assert_untouched(video, folder=ending.parent)


def test_seed_is_repeatable_and_all_clips_can_be_picked(tmp_path, monkeypatch):
    for index in range(1, 6):
        (tmp_path / f"end{index}.mp4").touch()
    (tmp_path / "._end1.mp4").touch()
    monkeypatch.setenv("ENDING_DIR", str(tmp_path))
    monkeypatch.delenv("YOUTUBE_PUBLISH_AT", raising=False)
    rng = random.Random()
    picked = {append_ending.pick_ending(rng).name for _ in range(500)}
    assert picked == {f"end{i}.mp4" for i in range(1, 6)}

    # The clips are empty, so the script logs its choice and keeps the original.
    video = make_clip(tmp_path / "video" / "final-1.mp4")
    choices = {assert_untouched(video, folder=tmp_path, seed="7").splitlines()[0] for _ in range(3)}
    assert len(choices) == 1 and choices.pop().startswith("ending: end")


def test_endings_rotate_with_the_publish_slot(tmp_path, monkeypatch):
    for index in range(1, 6):
        (tmp_path / f"end{index}.mp4").touch()
    monkeypatch.setenv("ENDING_DIR", str(tmp_path))
    monkeypatch.setenv("PUBLISH_SLOTS_IST", "18:00,23:30")
    picked = []
    for day in range(1, 11):
        for clock in ("12:30", "18:00"):
            publish_at = f"2027-01-{day:02}T{clock}:00Z"
            monkeypatch.setenv("YOUTUBE_PUBLISH_AT", publish_at)
            slot = append_ending.rotation.slot_number_from_publish_at(publish_at, "18:00,23:30")
            name = append_ending.pick_ending(random.Random()).name
            assert name == f"end{append_ending.rotation.pick_index(5, slot, 'ending') + 1}.mp4"
            picked.append(name)
    assert all(a != b for a, b in zip(picked, picked[1:])) and len(set(picked)) == 5
