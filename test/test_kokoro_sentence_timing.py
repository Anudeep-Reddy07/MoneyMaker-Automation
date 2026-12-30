import os
from pathlib import Path

import pytest
from app.services import voice
from moviepy.video.tools.subtitles import file_to_subtitles

SCRIPT = ('The fox walks across the quiet forest. '
          'At sunrise, birds gather near the river to find their morning food. '
          'A small deer watches from behind the trees. '
          'The water flows slowly, carrying leaves toward the distant lake. '
          'Above the valley an eagle circles in the warm air. '
          'As evening arrives the animals return to their sheltered homes.')


def check_cues(maker, audio, srt):
    assert voice.create_kokoro_subtitle(maker, SCRIPT, str(audio), str(srt))
    cues = file_to_subtitles(str(srt))
    assert cues
    for i, ((start, end), text) in enumerate(cues):
        assert start < end and len(text.split()) <= 8
        if i:
            assert start >= cues[i-1][0][1]
            assert start > cues[i-1][0][0]
    for _, start, _ in maker.sentence_timings:
        assert any(abs(bounds[0] - start) <= .001 for bounds, _ in cues)
    return cues


def test_sentence_boundaries_and_commas(tmp_path):
    from types import SimpleNamespace
    maker = SimpleNamespace(sentence_timings=[('One two, three four five six seven eight nine.', 0, 4),
                                             ('A second sentence ends here.', 4.15, 7)])
    cues = check_cues(maker, tmp_path / 'unused.mp3', tmp_path / 'sample.srt')
    assert cues[0][1] == 'One two,'
    assert cues[-1][0][1] == 7


@pytest.mark.skipif(os.environ.get('RUN_REAL_KOKORO') != '1', reason='explicit local synthesis integration check')
def test_real_kokoro_sentence_timing(tmp_path):
    audio, srt = tmp_path / 'sample.mp3', tmp_path / 'sample.srt'
    maker = voice.tts(SCRIPT, 'kokoro:am_michael', 1.0, str(audio))
    assert maker is not None and len(maker.sentence_timings) >= 6
    cues = check_cues(maker, audio, srt)
    assert abs(cues[-1][0][1] - voice._get_audio_duration_from_file(str(audio))) < .3
    print('SUBTITLE_SAMPLE\n' + '\n\n'.join(srt.read_text().split('\n\n')[:5]))


def test_missing_timing_uses_fallback(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch
    with patch.object(voice, 'create_subtitle_fallback', return_value=True) as fallback:
        assert voice.create_kokoro_subtitle(SimpleNamespace(), 'text', 'audio', str(tmp_path / 'x.srt'))
        fallback.assert_called_once()


def test_task_prefers_kokoro_timings(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch
    from app.services import task
    from app.models.schema import VideoParams
    maker = SimpleNamespace(kokoro=True, sentence_timings=[('A fox walks.', 0, 2)])
    with patch.object(task.utils, 'task_dir', return_value=str(tmp_path)), \
         patch.object(voice, 'create_subtitle_fallback', side_effect=AssertionError('unexpected fallback')):
        path = task.generate_subtitle('sample', VideoParams(video_subject="fox", subtitle_enabled=True), 'A fox walks.', maker, 'unused.mp3')
    assert path and Path(path).exists()


@pytest.mark.parametrize('value, expected, warns', [
    ('proportional', 'proportional', False),
    ('sentence', 'sentence', False),
    (None, 'sentence', False),
    ('bogus', 'sentence', True),
])
def test_kokoro_subtitle_mode(tmp_path, monkeypatch, capsys, value, expected, warns):
    from types import SimpleNamespace
    if value is None:
        monkeypatch.delenv('KOKORO_SUBTITLE_MODE', raising=False)
    else:
        monkeypatch.setenv('KOKORO_SUBTITLE_MODE', value)
    monkeypatch.setattr(voice, '_get_audio_duration_from_file', lambda _: 10.0)
    maker = SimpleNamespace(sentence_timings=[('One two, three four.', 0, 4), ('Five six.', 4.15, 7)])
    text = 'One two, three four. Five six.'
    actual, reference = tmp_path / 'actual.srt', tmp_path / 'reference.srt'

    assert voice.create_kokoro_subtitle(maker, text, 'unused.mp3', str(actual))
    stderr = capsys.readouterr().err
    assert f'kokoro subtitle mode: {expected}\n' in stderr
    assert ('invalid KOKORO_SUBTITLE_MODE' in stderr) is warns

    cues = file_to_subtitles(str(actual))
    if expected == 'proportional':
        assert voice.create_subtitle_fallback(text, 'unused.mp3', str(reference))
        assert actual.read_text() == reference.read_text()
        assert cues == [([0.0, 10.0], text)]
    else:
        assert cues[0][1] == 'One two,'
        assert cues[-1] == ([4.15, 7.0], 'Five six.')
