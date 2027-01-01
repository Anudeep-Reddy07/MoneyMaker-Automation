#!/usr/bin/env python3
"""Print the Kokoro voice for the next video, for example "kokoro:af_heart".

The voice rotates with the publish slot, so consecutive slots never share one.

    python scripts/pick_voice.py [--next-slot]

The voice is needed before the publish time is set. --next-slot predicts that time
with next_publish_slot.py, on a copy of the database. Without a publish time
(immediate uploads) the voice is random.

Environment:
    KOKORO_VOICE_ROTATION   "1" rotates; anything else prints the default voice.
    KOKORO_VOICES           Comma-separated voices (default: VOICES below).
    PUBLISH_SLOTS_IST       Publish slots, for example "18:00,23:30".
    YOUTUBE_PUBLISH_AT      Publish time, used instead of a prediction when set.

Stdout is always exactly one line and the exit code is always 0.
"""

from __future__ import annotations

import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import rotation

DEFAULT_VOICE = "am_michael"
VOICES = (
    "af_heart,af_bella,af_sarah,af_kore,af_river,af_sky,af_jessica,"
    "am_michael,am_fenrir,am_puck,am_eric,am_liam,bm_george,bm_fable"
)
REJECTED = {"af_nicole", "af_nova", "am_onyx", "bf_emma", "bm_lewis"}
# The publish slot is set after the video is made, usually about this much later.
GENERATION_MINUTES = 8


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def installed_voices() -> set[str] | None:
    """Names in the voices file, or None if it is not there (first run without a cache)."""
    folder = os.environ.get("KOKORO_CACHE_DIR", "~/.cache/kokoro")
    override = os.environ.get("KOKORO_VOICES_PATH", "").strip()
    path = Path(override or Path(folder).expanduser() / "voices-v1.0.bin")
    try:
        with zipfile.ZipFile(path) as file:  # A NumPy .npz archive: one .npy per voice.
            return {name.removesuffix(".npy") for name in file.namelist()}
    except (OSError, zipfile.BadZipFile) as error:
        log(f"warning: voices file not readable ({type(error).__name__}), names not checked")
        return None


def allowed_voices() -> list[str]:
    wanted = (os.environ.get("KOKORO_VOICES", "").strip() or VOICES).split(",")
    installed, voices = installed_voices(), []
    for name in dict.fromkeys(v.strip() for v in wanted if v.strip()):
        if name in REJECTED:
            log(f"warning: voice {name} is rejected, dropped")
        elif not re.fullmatch(r"[a-z]{2}_[a-z]+", name) or (installed is not None and name not in installed):
            log(f"warning: voice {name} is not installed, dropped")
        else:
            voices.append(name)
    return voices


def predicted_publish_at() -> str:
    """The time next_publish_slot.py will print once the video is ready."""
    script = Path(__file__).with_name("next_publish_slot.py")
    database = Path(os.environ.get("ANIMAL_DB_PATH", "scripts/animal_topics.db"))
    ready = datetime.now(timezone.utc) + timedelta(minutes=GENERATION_MINUTES)
    with tempfile.TemporaryDirectory() as folder:
        # The script also cleans up old slots, so it must not see the real database.
        copy = Path(folder) / "slots.db"
        if database.is_file():
            shutil.copy(database, copy)
        result = subprocess.run(
            [sys.executable, str(script), "--now", ready.strftime("%Y-%m-%dT%H:%M:%SZ")],
            env={**os.environ, "ANIMAL_DB_PATH": str(copy)},
            capture_output=True, text=True, check=True, timeout=60,
        )
    return result.stdout.strip()


def pick_voice(next_slot: bool) -> str:
    voices = allowed_voices()
    if len(voices) < 2:
        log("warning: fewer than 2 voices left, no rotation")
        return voices[0] if voices else DEFAULT_VOICE
    publish_at = os.environ.get("YOUTUBE_PUBLISH_AT", "").strip()
    if not publish_at and next_slot:
        publish_at = predicted_publish_at()
    slot = rotation.slot_number_from_publish_at(publish_at, os.environ.get("PUBLISH_SLOTS_IST"))
    log(f"voice slot: {publish_at or 'none, picking at random'}")
    if slot is None:
        return random.choice(voices)
    return voices[rotation.pick_index(len(voices), slot, "voice")]


def main(argv: list[str] | None = None) -> int:
    voice = DEFAULT_VOICE
    if os.environ.get("KOKORO_VOICE_ROTATION", "").strip() != "1":
        log("voice rotation is off")
    else:
        try:
            voice = pick_voice("--next-slot" in (sys.argv[1:] if argv is None else argv))
        except Exception as error:  # The video matters more than the rotation.
            log(f"warning: voice rotation failed ({type(error).__name__}: {error})")
    log(f"voice: {voice}")
    print(f"kokoro:{voice}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
