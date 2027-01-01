import re
import sqlite3
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))  # As when the script is run directly.
import pick_voice as pv  # noqa: E402
from app.services import voice  # noqa: E402

ALL = pv.VOICES.split(",")
IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture(autouse=True)
def environment(tmp_path, monkeypatch):
    for name in ("KOKORO_VOICES", "YOUTUBE_PUBLISH_AT", "PUBLISH_MIN_LEAD_MINUTES", "KOKORO_CACHE_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KOKORO_VOICE_ROTATION", "1")
    monkeypatch.setenv("PUBLISH_SLOTS_IST", "18:00,23:30")
    monkeypatch.setenv("ANIMAL_DB_PATH", str(tmp_path / "animal.db"))
    path = tmp_path / "voices.bin"
    with zipfile.ZipFile(path, "w") as file:
        for name in [*ALL, *pv.REJECTED]:
            file.writestr(f"{name}.npy", b"")
    monkeypatch.setenv("KOKORO_VOICES_PATH", str(path))


def run(capsys, *args):
    """Run the command and return (voice, stderr)."""
    assert pv.main(list(args)) == 0
    output = capsys.readouterr()
    assert re.fullmatch(r"kokoro:[a-z_]+\n", output.out)  # exactly one line
    name = output.out.strip().removeprefix("kokoro:")
    assert f"voice: {name}\n" in output.err
    return name, output.err


def test_100_slots_never_repeat_and_use_every_voice(monkeypatch, capsys):
    picked = []
    for day in range(50):
        for hour, minute in ((18, 0), (23, 30)):
            publish_at = datetime(2027, 1, 1, hour, minute, tzinfo=IST) + timedelta(days=day)
            monkeypatch.setenv("YOUTUBE_PUBLISH_AT", publish_at.astimezone(timezone.utc).isoformat())
            picked.append(run(capsys)[0])
    assert len(picked) == 100 and set(picked) == set(ALL) and len(ALL) == 14
    assert all(a != b for a, b in zip(picked, picked[1:]))


def test_rejected_and_unknown_voices_are_dropped(monkeypatch, capsys):
    monkeypatch.setenv("KOKORO_VOICES", "af_nova, af_heart ,af_unknown,x; rm,am_puck,af_heart")
    assert pv.allowed_voices() == ["af_heart", "am_puck"]
    log = capsys.readouterr().err
    assert "af_nova is rejected" in log and "af_unknown is not installed" in log
    assert not pv.REJECTED & set(ALL)


def test_missing_voices_file_keeps_the_list(monkeypatch, capsys):
    monkeypatch.setenv("KOKORO_VOICES_PATH", "/nowhere/voices.bin")
    assert pv.allowed_voices() == ALL
    assert "voices file not readable" in capsys.readouterr().err


@pytest.mark.parametrize("voices, expected", [
    ("af_sky", "af_sky"), ("af_sky,am_onyx", "af_sky"), ("am_onyx,nobody", "am_michael"),
])
def test_fewer_than_two_voices(monkeypatch, capsys, voices, expected):
    monkeypatch.setenv("KOKORO_VOICES", voices)
    name, log = run(capsys)
    assert name == expected and "fewer than 2 voices" in log


@pytest.mark.parametrize("switch", ["", "0", "true"])
def test_switch_off_keeps_the_current_voice(monkeypatch, capsys, switch):
    monkeypatch.setenv("KOKORO_VOICE_ROTATION", switch)
    monkeypatch.setenv("KOKORO_VOICES", "af_sky,af_heart")
    assert run(capsys, "--next-slot")[0] == "am_michael"


def test_immediate_uploads_are_random(monkeypatch, capsys):
    monkeypatch.setattr(pv.random, "choice", lambda voices: voices[3])
    assert run(capsys)[0] == ALL[3]


def test_errors_print_the_default_voice(monkeypatch, capsys):
    monkeypatch.setenv("PUBLISH_SLOTS_IST", "nonsense")  # next_publish_slot.py exits with 1
    name, log = run(capsys, "--next-slot")
    assert name == "am_michael" and "voice rotation failed" in log


def test_next_slot_is_predicted_without_touching_the_database(tmp_path, monkeypatch, capsys):
    database = tmp_path / "animal.db"

    def next_slot(*args):
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "next_publish_slot.py"), *args],
            capture_output=True, text=True, check=True,
        )
        return result.stdout.strip()

    monkeypatch.setattr(pv, "GENERATION_MINUTES", 0)  # Compare with the script at the same moment.
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        # An old slot, which the script would remove from the real database.
        conn.execute("INSERT INTO meta VALUES ('publish_slots_taken', '2026-01-01T12:30:00Z')")
    conn.close()
    picked = []
    for _ in range(4):  # Each run reserves its slot, as in the workflow.
        before = database.read_bytes()
        name, log = run(capsys, "--next-slot")
        assert database.read_bytes() == before
        publish_at = next_slot()
        assert f"voice slot: {publish_at}\n" in log
        next_slot("--reserve", publish_at)
        picked.append(name)
    assert all(a != b for a, b in zip(picked, picked[1:]))


def test_runs_as_a_command():
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "pick_voice.py"), "--next-slot"], capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout.strip().removeprefix("kokoro:") in ALL


# ── Loudness ─────────────────────────────────────────────────────────────────


SINE = (0.2 * np.sin(np.arange(24000) * 440 * 2 * np.pi / 24000)).astype(np.float32)


def level(samples):
    return 20 * np.log10(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))


@pytest.mark.parametrize("name", ["am_michael", "af_kore"])
def test_gain_changes_loudness_but_not_duration(name):
    result = voice.apply_kokoro_voice_gain(SINE, name)
    assert result.shape == SINE.shape and result.dtype == SINE.dtype
    assert level(result) - level(SINE) == pytest.approx(voice.VOICE_GAIN_DB[name], abs=0.01)


def test_no_gain_without_an_entry_or_with_the_switch_off(monkeypatch):
    assert voice.apply_kokoro_voice_gain(SINE, "af_alloy") is SINE
    monkeypatch.setenv("KOKORO_VOICE_ROTATION", "0")
    assert voice.apply_kokoro_voice_gain(SINE, "am_michael") is SINE


def test_gain_never_wraps_loud_samples():
    loud = np.array([0.99, -0.99], dtype=np.float32)
    assert voice.apply_kokoro_voice_gain(loud, "am_michael").tolist() == [1.0, -1.0]


def test_gain_table():
    assert set(voice.VOICE_GAIN_DB) == set(ALL)
    assert all(-6 <= gain <= 6 and gain * 2 == int(gain * 2) for gain in voice.VOICE_GAIN_DB.values())


def test_kokoro_tts_applies_the_gain_and_keeps_the_timing(tmp_path, monkeypatch):
    import kokoro_onnx
    import soundfile

    class Kokoro:
        def __init__(self, *paths):
            pass

        def create(self, text, **settings):
            return SINE, 24000

    written = []
    monkeypatch.setattr(kokoro_onnx, "Kokoro", Kokoro)
    monkeypatch.setattr(voice, "_ensure_kokoro_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(soundfile, "write", lambda path, samples, *args, **kwargs: written.append(samples))
    monkeypatch.setattr(voice.subprocess, "run", lambda *args, **kwargs: None)
    timings = []
    for switch in ("0", "1"):
        monkeypatch.setenv("KOKORO_VOICE_ROTATION", switch)
        result = voice.tts("One crab. Two crabs.", "kokoro:am_michael", 1.0, str(tmp_path / "a.mp3"))
        timings.append(result.sentence_timings)
    assert timings[0] == timings[1] and len(written[0]) == len(written[1])
    assert level(written[1]) - level(written[0]) == pytest.approx(2.5, abs=0.01)
