#!/usr/bin/env python3
"""Append one pre-made ending clip to finished videos, in place.

The clip rotates with the publish slot; without a slot it is picked at random.

Usage:
    APPEND_ENDING=1 python scripts/append_ending.py storage/tasks/<id>/final-1.mp4

Environment:
    APPEND_ENDING   "1" enables the script; anything else does nothing.
    ENDING_DIR      Folder with the ending .mp4 files (default resource/endings).
    ENDING_SEED     Optional seed that makes the random choice repeatable.
    YOUTUBE_PUBLISH_AT, PUBLISH_SLOTS_IST   Identify the publish slot.

The original file is replaced only after the new one passes validation. On any
problem it is left untouched and the exit code is still 0, so a missing or broken
ending can never block an upload.
"""

from __future__ import annotations

import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

import rotation

MAX_TOTAL_SECONDS = 175.0  # YouTube Shorts allow 180 s.
DURATION_TOLERANCE = 0.3
JOIN_FADE_SECONDS = 0.08
LOUDNORM = "loudnorm=I=-16:TP=-1.5:LRA=11"
PROBE_TIMEOUT = 60
ENCODE_TIMEOUT = 600


class EndingError(Exception):
    """The ending cannot be added; the original video must be kept."""


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise EndingError("ffmpeg not found") from exc


def find_ffprobe() -> str:
    found = shutil.which("ffprobe")
    if not found:
        raise EndingError("ffprobe not found")
    return found


def run(command: list[str], timeout: int) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )
    if result.returncode != 0:
        tail = " | ".join(result.stderr.strip().splitlines()[-5:])
        raise EndingError(f"{Path(command[0]).name} failed: {tail}")
    return result


def probe(path: Path) -> dict:
    """Return the properties of a file with exactly one video and one audio stream."""
    command = [find_ffprobe(), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]
    data = json.loads(run(command, PROBE_TIMEOUT).stdout)
    streams = data.get("streams", [])
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if len(videos) != 1 or len(audios) != 1:
        raise EndingError(
            f"{path.name}: expected 1 video and 1 audio stream, "
            f"found {len(videos)} and {len(audios)}"
        )
    video, audio = videos[0], audios[0]
    total = float(data["format"]["duration"])
    return {
        "width": int(video["width"]),
        "height": int(video["height"]),
        "fps": Fraction(video["r_frame_rate"]),
        "sample_rate": int(audio["sample_rate"]),
        "duration": total,
        "video_duration": float(video.get("duration", total)),
        "audio_duration": float(audio.get("duration", total)),
        "color_space": video.get("color_space", "unknown"),
        "color_primaries": video.get("color_primaries", "unknown"),
        "color_trc": video.get("color_transfer", "unknown"),
    }


def pick_ending(rng: random.Random) -> Path:
    folder = Path(os.environ.get("ENDING_DIR") or "resource/endings")
    clips = sorted(p for p in folder.glob("*.mp4") if p.is_file() and not p.name.startswith("."))
    if not clips:
        raise EndingError(f"no ending clips found in {folder}")
    slot = rotation.current_slot_number()
    if slot is None:
        return rng.choice(clips)
    return clips[rotation.pick_index(len(clips), slot, "ending")]


def measured_loudnorm(ffmpeg: str, clip: Path) -> str:
    """Measure the clip first: one-pass loudnorm is inaccurate on short clips."""
    command = [
        ffmpeg, "-hide_banner", "-nostats", "-i", str(clip),
        "-map", "0:a:0", "-af", f"{LOUDNORM}:print_format=json", "-f", "null", "-",
    ]
    output = run(command, PROBE_TIMEOUT).stderr
    stats = json.loads(output[output.rindex("{") : output.rindex("}") + 1])
    return (
        f"{LOUDNORM}:linear=true:measured_I={stats['input_i']}"
        f":measured_TP={stats['input_tp']}:measured_LRA={stats['input_lra']}"
        f":measured_thresh={stats['input_thresh']}:offset={stats['target_offset']}"
    )


def build_filter(main: dict, ending: dict, loudnorm: str) -> str:
    fps, rate = main["fps"], main["sample_rate"]
    width, height = main["width"], main["height"]

    def frames(clip: dict) -> int:
        # Whole frames covering both streams, so nothing is cut and A/V stay aligned.
        return math.ceil(max(clip["video_duration"], clip["audio_duration"]) * fps - 0.01)

    def fill_video(clip: dict) -> str:
        # Pad only the known gap: a truncated file must still fail validation.
        gap = float(frames(clip) / fps) - clip["video_duration"] + 0.05
        return (
            f"tpad=stop_mode=clone:stop_duration={gap:.6f},"
            f"trim=end_frame={frames(clip)},setpts=PTS-STARTPTS"
        )

    def fill_audio(clip: dict) -> str:
        length = float(frames(clip) / fps)
        gap = length - clip["audio_duration"] + 0.05
        return f"apad=pad_dur={gap:.6f},atrim=duration={length:.6f},asetpts=PTS-STARTPTS"

    audio_format = (
        f"aresample={rate}:async=1:first_pts=0,"
        f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo"
    )
    fade_out = max(main["audio_duration"] - JOIN_FADE_SECONDS, 0)
    # Convert the ending to the matrix players use for the main video, then give it
    # the main video's tags so ffmpeg never converts the main video's colours.
    if main["color_space"] in ("smpte170m", "bt470bg"):
        matrix = "smpte170m"
    elif main["color_space"] == "unknown" and min(width, height) < 720:
        matrix = "smpte170m"
    else:
        matrix = "bt709"
    return ";".join(
        [
            f"[0:v:0]fps={fps}:start_time=0,{fill_video(main)},setsar=1,format=yuv420p[v0]",
            f"[0:a:0]{audio_format},{fill_audio(main)},"
            f"afade=t=out:st={fade_out:.6f}:d={JOIN_FADE_SECONDS}[a0]",
            f"[1:v:0]fps={fps}:start_time=0,{fill_video(ending)},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease"
            f":flags=lanczos:out_color_matrix={matrix}:out_range=tv,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p,"
            f"setparams=color_primaries={main['color_primaries']}"
            f":color_trc={main['color_trc']}:colorspace={main['color_space']}[v1]",
            f"[1:a:0]{loudnorm},{audio_format},{fill_audio(ending)},"
            f"afade=t=in:st=0:d={JOIN_FADE_SECONDS}[a1]",
            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]",
        ]
    )


def validate(path: Path, main: dict, expected: float) -> dict:
    result = probe(path)
    if (result["width"], result["height"]) != (main["width"], main["height"]):
        raise EndingError(f"resolution changed to {result['width']}x{result['height']}")
    for key in ("duration", "video_duration", "audio_duration"):
        if abs(result[key] - expected) > DURATION_TOLERANCE:
            raise EndingError(f"{key} is {result[key]:.2f}s, expected {expected:.2f}s")
    if result["duration"] >= MAX_TOTAL_SECONDS:
        raise EndingError(f"total {result['duration']:.1f}s is too long")
    return result


def append_ending(video: Path, rng: random.Random) -> None:
    ffmpeg = find_ffmpeg()
    main = probe(video)
    clip = pick_ending(rng)
    log(f"ending: {clip.name}")
    ending = probe(clip)
    expected = main["duration"] + ending["duration"]
    if expected >= MAX_TOTAL_SECONDS:
        raise EndingError(f"total {expected:.1f}s would reach the {MAX_TOTAL_SECONDS:.0f}s limit")

    graph = build_filter(main, ending, measured_loudnorm(ffmpeg, clip))
    handle, name = tempfile.mkstemp(dir=video.parent, prefix=".ending-", suffix=".mp4")
    os.close(handle)
    temporary = Path(name)
    try:
        command = [
            ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error", "-y",
            "-i", str(video), "-i", str(clip),
            "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-r", str(main["fps"]),
            "-c:a", "aac", "-b:a", "192k", "-ar", str(main["sample_rate"]), "-ac", "2",
            "-movflags", "+faststart", str(temporary),
        ]
        run(command, ENCODE_TIMEOUT)
        result = validate(temporary, main, expected)
        shutil.copymode(video, temporary)
        os.replace(temporary, video)
    finally:
        temporary.unlink(missing_ok=True)
    log(f"ending appended to {video}: {main['duration']:.2f}s -> {result['duration']:.2f}s")


def main(arguments: list[str]) -> int:
    if os.environ.get("APPEND_ENDING", "").strip() != "1":
        log("ending: disabled")
        return 0
    if not arguments:
        log("WARNING: ending not added: no video path given")
    rng = random.Random(os.environ.get("ENDING_SEED") or None)
    for argument in arguments:
        try:
            append_ending(Path(argument), rng)
        except Exception as exc:  # An ending problem must never block the upload.
            log(f"WARNING: ending not added to {argument}, keeping the original: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
