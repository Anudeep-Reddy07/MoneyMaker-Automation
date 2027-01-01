#!/usr/bin/env python3
"""Make a page with one narration sample per Kokoro voice, to choose voices by ear.

    python scripts/voice_preview.py

Writes ~/voice-previews/<voice>.mp3 and index.html. The samples are made by the
pipeline's own voice.tts() with its default speed, so they sound like the videos.
"""

from __future__ import annotations

import html
import re
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import make_thumbnail  # noqa: E402
from app.models.schema import VideoParams  # noqa: E402
from app.services import voice  # noqa: E402

OUTPUT_DIR = Path.home() / "voice-previews"
CURRENT_VOICE = "am_michael"  # Set in .github/workflows/animal-video.yml.
VOICES = (
    "af_heart af_bella af_nicole af_sarah af_kore af_nova af_river af_sky af_jessica "
    "am_michael am_fenrir am_puck am_onyx am_eric am_liam bf_emma bm_george bm_fable bm_lewis"
).split()
FALLBACK_TEXT = (
    "Every year on Christmas Island, millions of red crabs march from the forest to the sea. "
    "Nothing stops them, not roads, not houses, not even a cliff. "
    "And the reason is stranger than you think."
)

PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Kokoro voice previews</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:860px;margin:32px auto;padding:0 16px}}
table{{border-collapse:collapse;width:100%}} th,td{{text-align:left;padding:8px 12px 8px 0;border-bottom:1px solid #ccc}}
audio{{width:320px;max-width:100%;display:block}}
</style>
<h1>Kokoro voice previews</h1>
<p>Sample text: {text}</p>
<table>
<tr><th>Voice</th><th>Gender and accent</th><th>Length</th><th>Sample</th></tr>
{rows}
</table>
</html>
"""


def voice_label(name: str) -> str:
    """Accent and gender from the prefix, for example "bf_emma" -> "British female"."""
    accent = {"a": "American", "b": "British"}.get(name[:1], "Other")
    gender = {"f": "female", "m": "male"}.get(name[1:2], "voice")
    return f"{accent} {gender}"


def sample_text() -> tuple[str, str]:
    """First three sentences of a local narration and its source, else the fallback text."""
    for video in make_thumbnail.find_videos():
        script, _ = make_thumbnail.find_script(video)
        if script:
            sentences = re.split(r"(?<=[.!?])\s+", script.strip())
            return " ".join(sentences[:3]), f"narration of {video.name}"
    return FALLBACK_TEXT, "built-in text"


def installed_voices() -> set[str]:
    """Voice names in the voices file the pipeline uses."""
    model, voices = map(Path, voice._kokoro_cache_paths())
    for path in (model, voices):
        if not path.is_file():  # voice.tts() would start a download here.
            raise SystemExit(f"Kokoro file not found: {path}")
    with np.load(voices) as file:
        return set(file.files)


def make_samples(text: str) -> list[tuple[str, float]]:
    """Write one MP3 per available voice and return (voice, seconds) for each."""
    installed, samples = installed_voices(), []
    rate = VideoParams.model_fields["voice_rate"].default  # The workflow does not set one.
    for name in VOICES:
        if name not in installed:
            print(f"warning: {name} is not in the voices file, skipped", file=sys.stderr)
            continue
        started = time.monotonic()
        result = voice.tts(text, f"kokoro:{name}", rate, str(OUTPUT_DIR / f"{name}.mp3"))
        if result is None:
            print(f"warning: {name} could not be generated, skipped", file=sys.stderr)
            continue
        length = result.sentence_timings[-1][2]
        print(f"{name}: {length:.1f} s of audio, made in {time.monotonic() - started:.1f} s", flush=True)
        samples.append((name, length))
    return samples


def build_page(text: str, samples: list[tuple[str, float]]) -> str:
    rows = "\n".join(
        f"<tr><td><b>{name}</b>{' (used now)' if name == CURRENT_VOICE else ''}</td>"
        f"<td>{voice_label(name)}</td><td>{length:.1f} s</td>"
        f'<td><audio controls preload="none" src="{name}.mp3"></audio></td></tr>'
        for name, length in samples
    )
    return PAGE.format(text=html.escape(text), rows=rows)


def main() -> int:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    text, source = sample_text()
    print(f"Sample text ({source}): {text}")
    samples = make_samples(text)
    if not samples:
        print("No voice could be generated.", file=sys.stderr)
        return 1
    (OUTPUT_DIR / "index.html").write_text(build_page(text, samples), encoding="utf-8")
    print(f"{len(samples)} voices. Output folder: {OUTPUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
