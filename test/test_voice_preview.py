import re
from types import SimpleNamespace

import numpy as np
import pytest

from scripts import voice_preview as vp


@pytest.mark.parametrize("name, label", [
    ("af_heart", "American female"), ("am_michael", "American male"),
    ("bf_emma", "British female"), ("bm_george", "British male"), ("jf_alpha", "Other female"),
])
def test_voice_label(name, label):
    assert vp.voice_label(name) == label


@pytest.fixture
def fake_kokoro(tmp_path, monkeypatch):
    """A voices file with three voices and a tts() that writes dummy files."""
    model, voices = tmp_path / "model.onnx", tmp_path / "voices.bin"
    model.touch()
    with voices.open("wb") as file:
        np.savez(file, af_heart=[0], am_michael=[0], bf_emma=[0])
    calls = []

    def tts(text, voice_name, voice_rate, voice_file):
        calls.append((text, voice_name, voice_rate))
        if voice_name == "kokoro:bf_emma":
            return None
        with open(voice_file, "wb") as file:
            file.write(b"mp3")
        return SimpleNamespace(sentence_timings=[("One.", 0.0, 2.0), ("Two.", 2.2, 12.34)])

    monkeypatch.setattr(vp.voice, "_kokoro_cache_paths", lambda: (str(model), str(voices)))
    monkeypatch.setattr(vp.voice, "tts", tts)
    monkeypatch.setattr(vp, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(vp, "sample_text", lambda: ("Crabs & <ants>.", "test"))
    return SimpleNamespace(out=tmp_path / "out", calls=calls, model=model)


def test_page_has_one_player_per_file(fake_kokoro, capsys):
    assert vp.main() == 0
    page = (fake_kokoro.out / "index.html").read_text(encoding="utf-8")
    players = re.findall(r'<audio controls[^>]* src="([^"]+)"', page)
    assert players == ["af_heart.mp3", "am_michael.mp3"]
    assert sorted(p.name for p in fake_kokoro.out.glob("*.mp3")) == players
    assert "12.3 s" in page and "American male" in page and "Crabs &amp; &lt;ants&gt;." in page
    assert "http" not in page

    # Same settings as the pipeline: default speed 1.0.
    assert ("Crabs & <ants>.", "kokoro:am_michael", 1.0) in fake_kokoro.calls
    warnings = capsys.readouterr().err
    assert "am_puck is not in the voices file, skipped" in warnings
    assert "bf_emma could not be generated, skipped" in warnings
    assert len(fake_kokoro.calls) == 3  # missing voices are never requested


def test_missing_model_stops_without_a_download(fake_kokoro):
    fake_kokoro.model.unlink()
    with pytest.raises(SystemExit, match="Kokoro file not found"):
        vp.main()
    assert fake_kokoro.calls == []


def test_sample_text(tmp_path, monkeypatch):
    monkeypatch.setattr(vp.make_thumbnail, "find_videos", lambda: [tmp_path / "final-1.mp4"])
    assert vp.sample_text() == (vp.FALLBACK_TEXT, "built-in text")
    (tmp_path / "script.txt").write_text("Why? One 1.5 m crab. Two! Three.")
    assert vp.sample_text()[0] == "Why? One 1.5 m crab. Two!"
