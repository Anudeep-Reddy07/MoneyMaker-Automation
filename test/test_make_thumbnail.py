import importlib.util
import io
import json
import random
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "make_thumbnail.py"
sys.path.insert(0, str(SCRIPT.parent))  # As when the script is run directly.
spec = importlib.util.spec_from_file_location("make_thumbnail", SCRIPT)
mt = importlib.util.module_from_spec(spec)
sys.modules["make_thumbnail"] = mt  # Needed by dataclasses.
spec.loader.exec_module(mt)

TITLES = [
    "Cheetah's 0‑60 Sprint: How It Beats a Sports Car 🔥 #shorts #animal",
    "Electric Eel's Shocking Hunt: How It Stuns Prey",
    "How the Capybara Eats Its Own Poop",
    "The Blue Dragon That Steals Venom From Portuguese Man-o-War",
    "How the Indian Python Survives Two Years Without Eating",
    "Why the Ancient ʻUla-ʻai-hāwane Died With Its Palm Habitat",
    "Why the Yellow-Throated Marten Is Said To Attack Humans In Packs",
    "Lions",
]
ANIMALS = [
    "Cheetah", "Electric eel", "Capybara", "Blue dragon", "Indian python", "ʻUla-ʻai-hāwane",
    "Yellow-throated marten", "Lion",
]
CRAB_TITLE = "Christmas Island Crab Trek"
CRAB = mt.name_words("Christmas Island red crab")
CRABS = (
    "Why do millions head oceanward? Millions of Christmas Island red crabs leave their burrows. "
    "They encounter swarms of invasive ants that spray formic acid at them. "
    "The crabs do not die from the acid. Males head back to the forest."
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("GROQ_API_KEY", "THUMBNAIL_HOOK_MODE", "THUMBNAIL_ENABLED", "YOUTUBE_PUBLISH_AT"):
        monkeypatch.delenv(name, raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError("unexpected network call")

    monkeypatch.setattr(mt.urllib.request, "urlopen", refuse)


def picture(seed=1):
    noise = np.random.default_rng(seed).integers(60, 200, (96, 54, 3), dtype=np.uint8)
    return Image.fromarray(noise).resize((1080, 1920), Image.Resampling.NEAREST)


# ── Hooks ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("title, name", zip(TITLES, ANIMALS))
def test_rule_hooks_use_title_words_and_name_the_animal(title, name):
    animal = mt.name_words(name)
    for hook in mt.rule_hooks(title, "", animal):
        assert hook == hook.upper() and 1 <= len(hook.split()) <= 4
        assert set(mt.title_words(hook)) <= set(mt.title_words(title))
        assert mt.validate_hook(hook, title, animal=animal) and mt.names_animal(hook, animal)


@pytest.mark.parametrize("title, name, hook", [
    ("Electric Eel's Shocking Hunt: How It Stuns Prey", "Electric eel", "ELECTRIC EEL'S SHOCKING HUNT?!"),
    ("How the Capybara Eats Its Own Poop", "Capybara", "CAPYBARA EATS OWN POOP?!"),
    ("The Blue Dragon That Steals Venom From Portuguese Man-o-War", "Blue dragon", "BLUE DRAGON STEALS VENOM?!"),
    # "SURVIVES TWO YEARS" would hide the point, and the full phrase is too long.
    ("How the Indian Python Survives Two Years Without Eating", "Indian python", "INDIAN PYTHON"),
])
def test_rule_hook_examples(title, name, hook):
    assert mt.rule_hooks(title, "", mt.name_words(name))[0] == hook


def test_narration_hooks():
    assert mt.rule_hooks(CRAB_TITLE, CRABS, CRAB)[0] == "MILLIONS OF RED CRABS?!"
    assert mt.choose_hook("Crab Trek", "Crabs walk. About 50 million crabs march.", CRAB) == (
        "50 MILLION CRABS MARCH?!")
    # The ants do this, so the crab must not be shown with it.
    hooks = mt.rule_hooks("Trek", "That acid can immobilize the migrating crabs.", CRAB)
    assert hooks == ["MIGRATING CRABS"]


@pytest.mark.parametrize("hook, valid", [
    ("MILLIONS OF RED CRABS?!", True), ("RED CRAB", False),  # not the word used there
    ("SPRAY FORMIC ACID?!", False), ("MILLIONS HEAD OCEANWARD?!", False),
    ("MILLIONS OF CHRISTMAS?!", False),  # part of the name, but names no animal
])
def test_hook_must_name_the_animal(hook, valid):
    assert mt.validate_hook(hook, "Christmas Island Red Crabs", CRABS, CRAB) is valid


@pytest.mark.parametrize("name, hook", [
    ("Gray wolf", "WOLVES HUNT"), ("Barnacle goose", "GEESE JUMP"), ("Kit fox", "FOXES"),
    ("Hoary fox", "FOX'S DIET"), ("Common octopus", "OCTOPUSES PLAN"), ("Octopus", "OCTOPUS"),
    ("Grass carp", "CARP"), ("House fly", "FLIES"), ("Green-veined white", "GREEN-VEINED WHITE"),
])
def test_names_match_singular_and_plural(name, hook):
    assert mt.names_animal(hook, mt.name_words(name))


def test_animal_words_come_from_the_record_or_the_title():
    topics = [{"title": "How the Capybara Eats", "animal": "Capybara", "task_id": ""}]
    assert mt.animal_words("How the capybara eats 🔥 #shorts", topics, []) == {"CAPYBARA"}
    assert mt.animal_words(CRAB_TITLE, topics, ["Coconut crab", "Red fox"]) == {"CRAB"}
    assert mt.animal_words("A Strange Story", topics, ["Coconut crab"]) == set()


@pytest.mark.parametrize("hook", [
    "STEALS DEADLY VENOM",  # invented word
    "SHOCKING VENOM", "BANNED", "DEAD DRAGON",
    "VENOM STEALS DRAGON",  # title words, but a different claim
    "THE BLUE DRAGON THAT STEALS",  # too long
    "steals venom", "", "WAIT WHAT",
])
def test_validation_rejects(hook):
    assert not mt.validate_hook(hook, "The Blue Dragon That Steals Venom From Portuguese Man-o-War")


def test_validation_accepts_fillers_and_rejects_dropped_negation():
    assert mt.validate_hook("WAIT WHY DRINKING WATER?", "Why Foxes Love Drinking Water")
    assert not mt.validate_hook("DRINKING WATER", "How Kit Foxes Thrive Without Drinking Water")
    assert not mt.validate_hook("ATTACK HUMANS", "Why the Marten Is Said To Attack Humans In Packs")


@pytest.mark.parametrize("hook, valid", [
    ("50 MILLION CRABS?!", False),  # invented number
    ("MILLIONS OF CRABS?!", True),
    ("WHY CRABS LEAVE BURROWS?", True),
    ("SHOCKING CRABS", False), ("DEAD CRABS", False), ("BANNED", False),
    ("CRABS DIE", False),  # the narration says they do not
    ("MILLIONS SPRAY ACID", False),  # joins two sentences into a false claim
])
def test_truthfulness_with_narration(hook, valid):
    assert mt.validate_hook(hook, CRAB_TITLE, CRABS) is valid
    assert not mt.validate_hook(hook, CRAB_TITLE)  # the title alone backs none of them


def answer_with(monkeypatch, hooks):
    body = {"choices": [{"message": {"content": json.dumps({"hooks": hooks})}}]}
    monkeypatch.setenv("GROQ_API_KEY", "secret-key")
    monkeypatch.setattr(mt.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(body).encode()))


@pytest.mark.parametrize("answer, expected", [
    (["INVENTED CRABS", "CRABS LEAVE BURROWS", "MILLIONS OF CRABS?!"], "MILLIONS OF CRABS?!"),  # number first
    (["SPRAY FORMIC ACID?!", "WHY CRABS LEAVE BURROWS?"], "WHY CRABS LEAVE BURROWS?"),
    (["DEAD CRABS", "way too many words in here", 7], "MILLIONS OF RED CRABS?!"),  # rule-based
    ("not a list", "MILLIONS OF RED CRABS?!"),
])
def test_hook_choice_order(monkeypatch, answer, expected):
    answer_with(monkeypatch, answer)
    assert mt.choose_hook(CRAB_TITLE, CRABS, CRAB) == expected


def test_rules_mode_makes_no_request(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "secret-key")
    monkeypatch.setenv("THUMBNAIL_HOOK_MODE", "rules")
    assert mt.choose_hook(CRAB_TITLE, CRABS, CRAB) == "MILLIONS OF RED CRABS?!"


def test_llm_error_falls_back_without_leaking_the_key(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise OSError("secret-key")

    monkeypatch.setenv("GROQ_API_KEY", "secret-key")
    monkeypatch.setattr(mt.urllib.request, "urlopen", fail)
    assert mt.choose_hook(CRAB_TITLE, CRABS, CRAB) == "MILLIONS OF RED CRABS?!"
    assert "secret-key" not in "".join(capsys.readouterr())


# ── Drawing ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("hook", ["LIONS", "STEALS VENOM?!", "PREHISTORIC LOURINHANOSAURUS SWALLOWED STONES?!"])
def test_classic_text_is_inside_the_margins(hook):
    canvas = Image.new("RGB", (mt.WIDTH, mt.HEIGHT))
    top = mt.draw_text(canvas, hook, "white", "white")
    box = canvas.getbbox()
    assert box[0] >= 0.06 * mt.WIDTH and box[2] <= 0.94 * mt.WIDTH
    assert box[3] <= 0.94 * mt.HEIGHT and abs(box[1] - top) <= 2


def test_gradient_covers_only_the_bottom_28_percent():
    white = Image.new("RGB", (mt.WIDTH, mt.HEIGHT), "white")
    column = np.asarray(mt.darken_bottom(white))[:, 0, 0].astype(int)
    start = round(mt.HEIGHT * 0.72)
    assert (column[:start] == 255).all() and column[start + 40] < 255
    assert (np.diff(column) <= 0).all() and np.diff(column).min() >= -3  # smooth fade
    assert (column[mt.CAPTION_SAFE_Y:] <= 6).all()


@pytest.mark.parametrize("zoom", [1.15, 1.4])
@pytest.mark.parametrize("top", [1190, 1670])  # high captions, and this pipeline's position
def test_captions_are_hidden(zoom, top):
    frame = picture()
    draw, font = ImageDraw.Draw(frame), ImageFont.truetype(str(mt.find_font()), 70)
    for line in range(2):
        draw.text((250, top + 75 * line), "CAPTION TEXT HERE", font=font, fill="white",
                  stroke_width=6, stroke_fill="black")
    assert mt.caption_top(frame) is not None
    result = np.asarray(mt.darken_bottom(mt.cover(frame, zoom)).convert("L"))
    assert result.shape == (1920, 1080)
    assert (result > 240).sum() == 0  # the picture itself is never that bright


def test_sharpest_point_finds_the_detail():
    flat = Image.new("RGB", (mt.WIDTH, mt.HEIGHT), (120, 120, 120))
    flat.paste(picture().crop((0, 0, 200, 200)), (600, 700))
    x, y = mt.sharpest_point(flat)
    assert abs(x - 700) < 40 and abs(y - 800) < 40


DESIGNS = [
    pytest.param(template, palette, id=f"{template.name}-{template.palettes[palette][0]}")
    for template in mt.TEMPLATES for palette in (0, 1)
]
HOOKS = [
    "RED CRABS?!",  # short
    "MILLIONS OF RED CRABS?!",  # 4 words, 2 lines
    "PREHISTORIC LOURINHANOSAURUS SWALLOWED STONES?!",  # the longest seen so far
]
RED_CRAB = {"CRAB"}


def inside(box, x=0.0, y=0.0):
    return (box[0] >= x * mt.WIDTH and box[1] >= y * mt.HEIGHT
            and box[2] <= (1 - x) * mt.WIDTH and box[3] <= (1 - y) * mt.HEIGHT)


def overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


@pytest.mark.parametrize("template, palette", DESIGNS)
@pytest.mark.parametrize("hook", HOOKS)
def test_every_design(tmp_path, template, palette, hook):
    frame = picture(HOOKS.index(hook))  # detail everywhere, so the target moves
    design = mt.render(frame, hook, template, palette, RED_CRAB, "Christmas Island red crab")
    mt.save_jpeg(design.image, tmp_path / "t.jpg")
    with Image.open(tmp_path / "t.jpg") as image:
        assert (image.format, image.size) == ("JPEG", (1080, 1920))
    assert (tmp_path / "t.jpg").stat().st_size < 1_500_000

    assert design.text and all(inside(box, 0.06, 0.06) for box in design.text)
    assert all(inside(box) for box in design.marks)
    assert not any(overlap(text, mark) for text in design.text for mark in design.marks)


@pytest.mark.parametrize("template", mt.TEMPLATES, ids=lambda t: t.name)
@pytest.mark.parametrize("x", [230, 650])
@pytest.mark.parametrize("y", [400, 1000])
def test_highlights_fit_wherever_the_target_is(template, x, y):
    frame = Image.new("RGB", (mt.WIDTH, mt.HEIGHT), (110, 110, 110))
    frame.paste(picture().crop((0, 0, 200, 200)), (x, y))
    design = mt.render(frame, HOOKS[1], template, 0, RED_CRAB)
    assert all(inside(box) for box in design.marks)
    assert not any(overlap(text, mark) for text in design.text for mark in design.marks)


@pytest.mark.parametrize("zone", [(0.26, 0.47, 0.74, 0.61), (0.5, 0.2, 0.78, 0.35)])
def test_aim_brings_the_sharpest_point_into_the_zone(zone):
    frame = Image.new("RGB", (mt.WIDTH, mt.HEIGHT), (110, 110, 110))
    frame.paste(picture().crop((0, 0, 200, 200)), (600, 700))  # centre at 700, 800
    image, (x, y) = mt.aim(frame, 1.1, mt.PANEL_Y, zone)
    assert zone[0] <= x / mt.WIDTH <= zone[2] and zone[1] <= y / mt.HEIGHT <= zone[3]
    found = mt.sharpest_point(image)
    assert abs(found[0] - x) < 60 and abs(found[1] - y) < 60


@pytest.mark.parametrize("template, palette", DESIGNS)
@pytest.mark.parametrize("top", [1464, 1200])  # the bottom 24%, and captions that sit higher
def test_subtitles_are_not_recognisable(monkeypatch, template, palette, top):
    """Any trace of white captions must be weaker than a tenth of full contrast."""
    clean = picture().point(lambda v: v // 2)
    captioned = clean.copy()
    draw, font = ImageDraw.Draw(captioned), ImageFont.truetype(str(mt.find_font()), 90)
    for y in range(top, mt.HEIGHT - 90, 110):
        draw.text((20, y), "WHITE CAPTION TEXT WHITE CAPTION", font=font, fill="white")
    # Same position for both, so that the captions are the only difference.
    monkeypatch.setattr(mt, "caption_top", lambda image: top if top < 1459 else None)
    results = [
        np.asarray(mt.render(frame, HOOKS[1], template, palette, RED_CRAB, "Red crab").image, dtype=int)
        for frame in (clean, captioned)
    ]
    assert np.abs(results[0] - results[1]).max() <= 25


@pytest.mark.parametrize("template", mt.TEMPLATES, ids=lambda t: t.name)
def test_long_hooks_stay_readable(template):
    design = mt.render(picture(), HOOKS[2], template)
    assert design.text[0][3] - design.text[0][1] >= 200


def test_gradient_ends_in_pure_black():
    white = Image.new("RGB", (mt.WIDTH, mt.HEIGHT), "white")
    assert np.asarray(mt.darken_bottom(white))[mt.CAPTION_SAFE_Y :].max() == 0


def test_keyword_is_the_number_or_the_animal():
    assert mt.keyword_index("RED CRABS EAT 50 LEAVES?!", RED_CRAB) == 3
    assert mt.keyword_index("MILLIONS OF CRABS?!", RED_CRAB) == 0
    assert mt.keyword_index("EXTRAORDINARY RED CRABS?!", RED_CRAB) == 2
    design = mt.render(picture(), "SWIMMING RED CRABS", mt.TEMPLATES[1], 1, RED_CRAB)
    pixels = np.asarray(design.image.crop(design.text[0]), dtype=int)
    cyan = (np.abs(pixels - (0x22, 0xE0, 0xFF)).max(axis=2) < 12).nonzero()
    white = (pixels.min(axis=2) > 245).nonzero()
    assert len(cyan[0]) > 2000 and len(white[0]) > 2000


def test_templates_and_palettes_rotate(monkeypatch):
    assert [t.name for t in mt.TEMPLATES] == [
        "Classic", "Spotlight", "Magnifier", "Sticker", "Split", "Viewfinder", "Zoom burst", "Poster"]
    first, designs = 1_479_834, []  # a real slot number
    for slot in range(first, first + 100):
        monkeypatch.setattr(mt.rotation, "current_slot_number", lambda slot=slot: slot)
        template, palette = mt.choose_design()
        assert template is mt.TEMPLATES[mt.rotation.pick_index(8, slot, "thumb")]
        designs.append((template.name, palette))
    names = [name for name, _ in designs]
    assert all(a != b for a, b in zip(names, names[1:]))
    assert len(set(designs)) == 16
    for name in set(names):  # the other palette every time it comes back
        palettes = [palette for other, palette in designs if other == name]
        assert all(a != b for a, b in zip(palettes, palettes[1:]))


def test_random_design_without_a_slot(monkeypatch):
    monkeypatch.setattr(random, "choice", lambda items: items[3])
    monkeypatch.setattr(random, "randrange", lambda n: 1)
    assert mt.choose_design() == (mt.TEMPLATES[3], 1)


def test_all_template_fonts_are_in_the_repository():
    for name in ("Anton-Regular", "BebasNeue-Regular", "Bangers-Regular", "Oswald-Bold",
                 "LuckiestGuy-Regular", "PermanentMarker-Regular"):
        assert mt.find_font(f"{name}.ttf").name == f"{name}.ttf"


def test_missing_font_falls_back(tmp_path, monkeypatch):
    anton = mt.find_font()
    monkeypatch.setattr(mt, "FONT_DIR", tmp_path)
    shutil.copy(anton, tmp_path)
    assert mt.find_font("BebasNeue-Regular.ttf") == tmp_path / "Anton-Regular.ttf"
    design = mt.render(picture(), HOOKS[1], mt.TEMPLATES[1], 0, RED_CRAB)
    assert inside(design.text[0], 0.06, 0.06)

    (tmp_path / "Anton-Regular.ttf").unlink()
    dejavu = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    monkeypatch.setattr(Path, "is_file", lambda self: self == dejavu)
    assert mt.find_font("BebasNeue-Regular.ttf") == dejavu


def test_letters_missing_in_a_font_lose_their_accent():
    font = ImageFont.truetype(str(mt.find_font("BebasNeue-Regular.ttf")), 60)
    assert mt.drawable("HĀWANE É'S", font) == "HAWANE É'S"


# ── Frames, scripts and preview ──────────────────────────────────────────────


def test_frame_choice_prefers_sharp_and_well_exposed():
    sharp = picture()
    blurred = sharp.filter(ImageFilter.GaussianBlur(25))
    dark, bright = sharp.point(lambda v: v // 12), sharp.point(lambda v: 240 + v // 20)
    assert mt.best_frame([blurred, dark, sharp, bright]) is sharp


def test_frame_choice_prefers_no_subtitles():
    clean = picture()
    captioned = clean.copy()
    mt.draw_text(captioned, "SOME CAPTION", "white", "black")
    assert mt.caption_top(captioned) and mt.caption_top(clean) is None
    assert mt.best_frame([captioned, clean]) is clean


def run_pipeline(tmp_path, monkeypatch, script, enabled="1"):
    monkeypatch.setenv("THUMBNAIL_ENABLED", enabled)
    monkeypatch.setattr(mt, "load_topics", lambda: ([], ["Coconut crab"]))
    (tmp_path / "script.json").write_text(json.dumps({"script": script}))
    out = tmp_path / "thumbnail.jpg"
    code = mt.main(["--video", str(tmp_path / "final-1.mp4"), "--title", "Crab Trek" if script else "A Trek",
                    "--task-dir", str(tmp_path), "--out", str(out)])
    assert code == 0
    return out


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required to build the test clip")
def test_pipeline_command(tmp_path, monkeypatch, capsys):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=180x320:rate=10:duration=3",
         "-pix_fmt", "yuv420p", str(tmp_path / "final-1.mp4")], check=True,
    )
    out = run_pipeline(tmp_path, monkeypatch, CRABS)
    output = capsys.readouterr()
    assert output.out == f"{out}\n"
    assert "thumbnail template: " in output.err and " / palette: " in output.err and "thumbnail hook: MILLIONS OF RED CRABS?!" in output.err
    with Image.open(out) as image:
        assert image.size == (1080, 1920)


def test_no_valid_hook_skips_the_thumbnail(tmp_path, monkeypatch, capsys):
    out = run_pipeline(tmp_path, monkeypatch, "")
    output = capsys.readouterr()
    assert not out.exists() and output.out == "" and "no valid thumbnail hook" in output.err


def test_disabled_or_broken_video_still_exits_with_zero(tmp_path, monkeypatch, capsys):
    assert not run_pipeline(tmp_path, monkeypatch, CRABS, enabled="0").exists()
    assert "disabled" in capsys.readouterr().err
    assert not run_pipeline(tmp_path, monkeypatch, CRABS).exists()  # there is no video file
    output = capsys.readouterr()
    assert output.out == "" and "WARNING: thumbnail not created" in output.err


@pytest.mark.parametrize("name, content", [
    ("script.json", json.dumps({"script": CRABS, "params": {"video_subject": CRAB_TITLE}})),
    ("script.txt", CRABS), ("narration.txt", CRABS), ("final-1.txt", CRABS),
])
def test_find_script(tmp_path, name, content):
    assert mt.find_script(tmp_path / "final-1.mp4") == ("", {})
    (tmp_path / name).write_text(content, encoding="utf-8")
    assert mt.find_script(tmp_path / "final-1.mp4")[0] == CRABS


def test_broken_script_falls_back_to_the_title(tmp_path, capsys):
    (tmp_path / "script.json").write_text("{broken")
    assert mt.find_script(tmp_path / "final-1.mp4") == ("", {})
    assert "warning" in capsys.readouterr().err


def test_preview_page_shows_every_design(tmp_path, monkeypatch):
    monkeypatch.setattr(mt, "PREVIEW_DIR", tmp_path)
    monkeypatch.setattr(mt, "load_topics", lambda: ([], ["Coconut crab"]))
    monkeypatch.setattr(mt, "pick_frame", lambda video: picture())
    with_script, without = tmp_path / "a" / "final-1.mp4", tmp_path / "b" / "final-1.mp4"
    for video in (with_script, without):
        video.parent.mkdir()
    (with_script.parent / "script.json").write_text(
        json.dumps({"script": CRABS, "params": {"video_subject": CRAB_TITLE}})
    )
    monkeypatch.setattr(mt, "find_videos", lambda: [with_script, without])
    assert mt.main(["--preview"]) == 0

    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    images = [p.name for p in (tmp_path / "templates").iterdir()]
    assert len(images) == 16 and all(f'src="templates/{name}"' in page for name in images)
    assert CRAB_TITLE in page and "MILLIONS OF RED CRABS?!" in page and "http" not in page
    assert "Zoom burst / yellow" in page and "Poster / teal" in page
    assert "no narration found" in page and "none, skipped" in page


def test_preview_without_videos_explains_what_to_do(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mt, "PREVIEW_DIR", tmp_path / "previews")
    monkeypatch.setattr(mt, "find_videos", lambda: [])
    assert mt.main(["--preview"]) == 1
    assert "YouTube Studio" in capsys.readouterr().err
