#!/usr/bin/env python3
"""Make curiosity-driven 9:16 thumbnails from a video's own footage.

Pipeline (does nothing unless THUMBNAIL_ENABLED=1; always exits with 0):
    python scripts/make_thumbnail.py --video V.mp4 --title "TITLE" \\
        --task-dir storage/tasks/<id> --out storage/tasks/<id>/thumbnail.jpg

Preview every template as a contact sheet in ~/thumbnail-previews:
    python scripts/make_thumbnail.py --preview

The preview uses the 3 newest videos under storage/. It also uses videos placed in
~/thumbnail-previews/videos/, where the file name (without .mp4) is the title.

Hooks come from the title and the narration (script.json, script.txt or narration.txt
next to the video, or a .txt file with the video's name). validate_hook() checks the
rule-based and the LLM texts alike: every word must come, in order, from the title or
from one narration sentence, plus FILLER_WORDS, and one word must name the animal.
Groq is asked only if GROQ_API_KEY is set and THUMBNAIL_HOOK_MODE is not "rules".
"""

from __future__ import annotations

import argparse
import html
import io
import json
import math
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
import urllib.request
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

import rotation

ROOT = Path(__file__).resolve().parents[1]
PREVIEW_DIR = Path.home() / "thumbnail-previews"
WIDTH, HEIGHT = 1080, 1920
MARGIN_X, MARGIN_Y = math.ceil(WIDTH * 0.06), math.ceil(HEIGHT * 0.06)
MAX_BYTES = 1_500_000
FONT_DIR = ROOT / "resource/fonts"
MAX_VIDEOS, FRAME_SAMPLES = 3, 12
GRADIENT_SHARE = 0.28
TEXT_STRETCH = 1.2  # Long hooks already fill the width, so text grows in height.
TEXT_MAX_HEIGHT = 630
CAPTION_SAFE_Y = 1620  # Burned-in captions below this line are hidden by the gradient.
CAPTION_BAND = PANEL_Y = round(HEIGHT * 0.76)  # Captions may sit anywhere below this line.
TEXT_WIDTH = WIDTH - 2 * MARGIN_X
MARK_RADIUS, ARROW_EDGE = 150, 110

Box = tuple[int, int, int, int]  # left, top, right, bottom in pixels
Zone = tuple[float, float, float, float]  # the same as shares of the size


# ── Hook text ────────────────────────────────────────────────────────────────

MAX_HOOK_WORDS = 4
FILLER_WORDS = {"THIS", "WHY", "HOW", "WHAT", "WAIT"}
# Dropping one of these would turn a hedged or negative title into a false claim.
QUALIFIERS = {
    "NOT", "NEVER", "NO", "WITHOUT", "CANNOT", "CAN'T", "DON'T", "DOESN'T", "WON'T",
    "SAID", "MAY", "MIGHT", "ALMOST", "NEARLY", "HARDLY", "RARELY", "NEITHER", "NOR", "SO-CALLED",
}
FUNCTION_WORDS = set(
    "A AN THE AND OR BUT NOR OF TO IN ON AT BY FOR FROM WITH INTO ONTO OVER UNDER UNTIL AFTER "
    "BEFORE WHEN WHILE THAT WHICH WHO IS ARE WAS WERE BE BEEN BEING HAS HAVE HAD DO DOES DID CAN "
    "COULD WILL WOULD MAY MIGHT MUST ITS IT THEIR THEY THEM HIS HER HE SHE AS THAN LIKE BOTH SO "
    "IF THROUGH DURING PER VIA WHY HOW WHAT THIS THESE THOSE SAID JUST ACTUALLY SOME WITHOUT ONLY "
    "AGAINST OTHER UP OUT OFF BACK".split()
)
# These only raise the score of words already in the title; they are never added.
STRONG_WORDS = set(
    "VENOM VENOMOUS TOXIC ACID POISON DEADLIEST DEADLY KILL KILLS KILLER BLOOD ATTACK ATTACKS AMBUSH "
    "HUNT HUNTS HUNTING STEAL STEALS STEALING EXTINCT LOST ANCIENT PREHISTORIC LAST SECRET SECRETS "
    "HIDDEN SURVIVE SURVIVES SURVIVING SURVIVAL FREEZE FROZEN IMMORTAL REGENERATES REGENERATION GIANT "
    "MONSTER THREAT SHIPWRECK THREATENED ESCAPE ESCAPES BATTLE WAR ALONE POOP DUNG CARCASSES DEAD "
    "DEATH DIED GRIEF GRIEVE MOURN MOURNING EATS EATING DRINKS SWALLOWED SHOCKING SURPRISING "
    "SURPRISINGLY CRAZY INVASIVE SWARMS SPRAY SPRAYS IMMOBILIZE IMMOBILIZES AMAZING STRANGE BIGGEST DEEPEST FASTEST LONGEST YOUNGEST RECORD SUPER-HEAVY "
    "SHARP-TOOTHED BREATH PREGNANCY HAREM MAGNETISM RATTLESNAKES HUMAN HUMANS PREDATOR PREDATORS "
    "CANNIBAL PARASITE TRAP PUNCH SPRINT MIDNIGHT GLOWING GLOWS FROSTPROOF LIFELONG FOREVER "
    "GALLOPING SILENT STALK RITUALS VANISHES STRIKES DISAPPEARS DECLARED COLONY".split()
)
# Verbs end the name before them, and a hook must not start with one: "IMMOBILIZE
# CRABS" hides that ants do it.
ACTION_WORDS = set(
    "MIMICS SWIMS STEALS DRINKS EATS SWALLOWED TURNS SURVIVE SURVIVES HUNTS USE USES DEFENDS LEARN "
    "PAUSE SINGS LIVES GETS GRIP CATCH SLICES LOVES BECOMES HOLD HOLDS KILLS FEEDS FILTERS GLOWS "
    "FIRES BREAKS BEATS GROWS STORES SLEEPS ATTACK PRODUCES CHOOSES CHOOSE JOIN RETURN GUARD GUARDS "
    "HEAD LEAVE REACH SPRAY RELEASE ENCOUNTER IMMOBILIZE RULES ESCAPE ESCAPES LURES PARALYZES STUNS OUTSMARTS PROTECT".split()
)
AVOID_WORDS = {"SEX", "ASEXUALITY", "MATING"}  # Risky on a thumbnail for advertisers.
NUMBER_WORDS = set(
    "TWO THREE FOUR FIVE SIX SEVEN EIGHT NINE TEN HUNDRED HUNDREDS THOUSAND THOUSANDS MILLION "
    "MILLIONS BILLION HALF TWICE".split()
)


def title_words(title: str) -> list[str]:
    """Uppercase title words, without hashtags, emoji or edge punctuation."""
    text = re.sub(r"#\w+", " ", title)
    text = re.sub("[’‘ʻʼ`]", "'", text)
    text = re.sub("[‐‑‒–—]", "-", text)
    words = []
    for raw in text.upper().split():
        word = re.sub(r"^[^\w$]+|[^\w%°]+$", "", raw)
        if re.search(r"\w", word):
            words.append(word)
    return words


def _dropped_qualifier(words: list[str], used: list[int]) -> bool:
    """True if a qualifier within three words before a used word was left out."""
    return any(
        words[i] in QUALIFIERS and i not in used
        for position in used
        for i in range(max(0, position - 3), position)
    )


def split_sentences(script: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", script.strip()) if title_words(s)]


def _backed_by(tokens: list[str], words: list[str]) -> bool:
    """True if the tokens appear in this order in words, with no qualifier dropped."""
    used, start = [], 0
    for token in tokens:
        if token in words[start:]:
            start = words.index(token, start) + 1
            used.append(start - 1)
        elif token not in FILLER_WORDS:
            return False
    return bool(used) and not _dropped_qualifier(words, used)


# Words that describe many animals. They do not say which one is meant.
GENERIC_NAME_WORDS = set(
    "RED BLUE GREEN WHITE BLACK YELLOW BROWN GREY GRAY ORANGE PURPLE GOLDEN SILVER PINK COMMON GIANT "
    "GREAT GREATER LESSER LITTLE SMALL LARGE BIG DWARF PYGMY LONG SHORT NORTHERN SOUTHERN EASTERN "
    "WESTERN AMERICAN AFRICAN ASIAN EUROPEAN EURASIAN INDIAN CHINESE JAPANESE AUSTRALIAN ARCTIC "
    "ANTARCTIC ATLANTIC PACIFIC ISLAND ISLANDS SAINT CHRISTMAS SEA WATER MOUNTAIN DESERT FOREST ROCK "
    "SAND RIVER TREE HOUSE WILD ANCIENT FALSE TRUE KING QUEEN OLD NEW WORLD".split()
)
IRREGULAR_PLURALS = {"GEESE": "GOOSE", "MICE": "MOUSE", "WOLVES": "WOLF", "OXEN": "OX", "CALVES": "CALF"}


def _singular(word: str) -> str:
    """Rough singular form, good enough to compare animal names."""
    word = word.removesuffix("'S").removesuffix("'")
    if word in IRREGULAR_PLURALS:
        return IRREGULAR_PLURALS[word]
    if word.endswith("IES") and len(word) > 4:
        return word[:-3] + "Y"
    if re.search(r"(SH|CH|X|SS|US)ES$", word):
        return word[:-2]
    return word[:-1] if re.search(r"[^SUI]S$", word) else word


def name_words(name: str) -> set[str]:
    """The words of a common name that identify the animal, in singular form."""
    words = [w for w in title_words(name) if w not in FUNCTION_WORDS]
    return set(map(_singular, [w for w in words if w not in GENERIC_NAME_WORDS] or words))


def names_animal(hook: str, animal: set[str]) -> bool:
    return any(_singular(word) in animal for word in title_words(hook))


def validate_hook(hook: str, title: str, script: str = "", animal: set[str] | None = None) -> bool:
    """Accept only short caps hooks backed by the title or by one narration sentence.

    Words from different sentences are never combined: that could join two true
    facts into a false one. With animal given, one word must name the animal.
    """
    tokens = re.sub(r"[?!]+(?=\s|$)", "", hook).split()
    if not 1 <= len(tokens) <= MAX_HOOK_WORDS or hook != hook.upper():
        return False
    if animal is not None and not names_animal(hook, animal):
        return False
    return any(_backed_by(tokens, title_words(s)) for s in [title, *split_sentences(script)])


def _score_window(words: list[str], start: int, end: int, whole: bool) -> float:
    window = words[start:end]
    score = {1: -1.0, 2: 2.0, 3: 2.5, 4: 2.0}[len(window)]
    for word in window:
        strong = word in STRONG_WORDS or word.removesuffix("'S") in STRONG_WORDS
        score += 3 if strong else 0
        score += 1.5 if word in NUMBER_WORDS or word[0].isdigit() else 0
        score -= 0.7 if word in FUNCTION_WORDS else 0
        score -= 6 if word in AVOID_WORDS else 0
    score -= 2.5 if "TO" in window else 0  # Joins two halves of different phrases.
    # Prefer complete phrases: nothing that belongs to the hook may follow it.
    following = words[end] if end < len(words) else ""
    if following == "WITHOUT":
        score -= 4
    elif following in {"OF", "A", "AN", "THE", "ITS", "HIS", "THEIR"}:
        score -= 1.5
    else:
        score += 2 if not following or following in FUNCTION_WORDS | ACTION_WORDS else -2
    # "BUTTERFLY TURNS (into a dead leaf)" sounds unfinished.
    score -= 2 if following in {"INTO", "LIKE", "OVER", "TO"} else 0
    before = words[start - 1] if start else ""
    if not before or before in FUNCTION_WORDS or before.endswith("'S"):
        score += 1.5
    if window[-1].endswith("'S"):
        score -= 4
    # The surprise usually comes after the animal's name.
    score += 1.5 * start / len(words)
    return score + (2 if whole else 0)


def _is_surprising(word: str) -> bool:
    """Numbers, superlatives and strong words make a sentence worth quoting."""
    superlative = word in {"MOST", "BEST", "WORST"} or (
        len(word) > 5
        and word.endswith("EST")
        and word not in {"FOREST", "HARVEST", "INTEREST", "DIGEST", "INVEST", "REQUEST", "SUGGEST", "MODEST"}
    )
    number = word[0].isdigit() or word in NUMBER_WORDS
    return number or superlative or word in STRONG_WORDS or word.removesuffix("'S") in STRONG_WORDS


def has_number(hook: str) -> bool:
    return any(word[0].isdigit() or word in NUMBER_WORDS for word in title_words(hook))


def _sentence_hook(sentence: str, animal: set[str]) -> tuple[float, str]:
    """Best (score, hook) of one sentence that names the animal; hook may be empty."""
    options = [(-math.inf, "")]
    # Skipping articles and "that" gives "DRAGON STEALS VENOM" from "dragon that steals
    # venom". Nothing else is skipped, so the animal keeps its own verb.
    words = [w for w in title_words(sentence) if w not in {"A", "AN", "THE", "ITS", "THEIR", "HIS", "HER", "THAT"}]
    for start in range(len(words)):
        for end in range(start + 1, min(len(words), start + MAX_HOOK_WORDS) + 1):
            window, following = words[start:end], words[end] if end < len(words) else ""
            if window[0] in (FUNCTION_WORDS - {"ONLY"}) | ACTION_WORDS or window[-1] in FUNCTION_WORDS:
                continue
            # Never stop inside a phrase or before a word that limits the claim.
            if following in {"OF", "WITHOUT", "ONLY"}:
                continue
            if following and following not in FUNCTION_WORDS | ACTION_WORDS:
                continue
            score = _score_window(words, start, end, len(window) == len(words))
            options.append((score, " ".join(window)))
    # Shorten "millions of Christmas Island red crabs leave" to "MILLIONS OF RED CRABS".
    words = title_words(sentence)
    for start, word in enumerate(words[:-2]):
        if (word in NUMBER_WORDS or word[0].isdigit()) and words[start + 1] == "OF":
            end = start + 2
            while end < len(words) and words[end] not in FUNCTION_WORDS | ACTION_WORDS:
                end += 1
            options.append((8.0, " ".join([word, "OF", *words[start + 2 : end][-2:]])))
    valid = [o for o in options if o[1] and validate_hook(o[1], sentence, animal=animal)]
    return max(valid, key=lambda item: item[0], default=options[0])


def rule_hooks(title: str, script: str, animal: set[str]) -> list[str]:
    """The best hook of the title and of each narration sentence, numbers first."""
    clean = re.sub(r"#\w+", " ", title)
    sentences = [*re.split(r":(?!\d)|\s[–—-]\s", clean), *split_sentences(script)]
    hooks = [_sentence_hook(s, animal) for s in sentences]
    hooks.sort(key=lambda item: (not has_number(item[1]), -item[0]))
    punctuated = (f"{h}?!" if any(map(_is_surprising, h.split())) else h for _, h in hooks if h)
    return list(dict.fromkeys(h for h in punctuated if validate_hook(h, title, script, animal)))


def llm_hooks(title: str, script: str, animal: set[str]) -> list[str]:
    """Ask Groq for 4 hooks; return those that pass validate_hook(), with numbers first."""
    prompt = (
        f"Video title: {title}\nNarration: {script or '(none)'}\n\n"
        "Write 4 different curiosity-driven thumbnail texts that make people want to watch.\n"
        f"Rules: at most {MAX_HOOK_WORDS} words each, ALL CAPS. Each text must be about the animal "
        f"itself and contain one of these words (singular or plural): {', '.join(sorted(animal))}. "
        "Build each text from ONE narration sentence or the title: use its exact words in their "
        f"original order, leaving words out. You may add {', '.join(sorted(FILLER_WORDS))} and end "
        "with ? or ?!. Use only stated facts; never drop a word such as NOT or WITHOUT if that "
        "changes the meaning. Prefer striking numbers. Best text first.\n"
        'Example: "Millions of Christmas Island red crabs leave their burrows" gives '
        '"MILLIONS OF RED CRABS?!"\n'
        'Answer as JSON: {"hooks": ["...", "..."]}'
    )
    request = urllib.request.Request(
        os.environ.get("GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions"),
        data=json.dumps(
            {
                "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
            }
        ).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['GROQ_API_KEY'].strip()}",
            "Content-Type": "application/json",
            "User-Agent": "make-thumbnail/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        content = json.load(response)["choices"][0]["message"]["content"]
    hooks = [h.strip() for h in json.loads(content)["hooks"] if isinstance(h, str)]
    valid = [h for h in dict.fromkeys(hooks) if validate_hook(h, title, script, animal)]
    log(f"thumbnail: {len(valid)} of {len(hooks)} LLM hooks are valid")
    return sorted(valid, key=lambda hook: not has_number(hook))


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def choose_hook(title: str, script: str, animal: set[str]) -> str | None:
    """First valid hook: LLM with a number, other LLM, then rule-based; None if none."""
    hooks = []
    if os.environ.get("GROQ_API_KEY", "").strip() and os.environ.get("THUMBNAIL_HOOK_MODE") != "rules":
        try:
            hooks = llm_hooks(title, script, animal)
        except Exception as exc:  # Never print exception details: they may hold the request.
            log(f"thumbnail: LLM hooks failed ({type(exc).__name__}), using the rule-based text")
    return next(iter([*hooks, *rule_hooks(title, script, animal)]), None)


# ── Frame selection ──────────────────────────────────────────────────────────


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def video_duration(video: Path) -> float:
    # ffmpeg prints the duration itself, so this also works without ffprobe.
    result = subprocess.run(
        [find_ffmpeg(), "-hide_banner", "-i", str(video)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=60,
    )
    match = re.search(r"Duration: (\d+):(\d+):([\d.]+)", result.stderr)
    if not match:
        raise RuntimeError(f"cannot read the duration of {video}")
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def extract_frame(video: Path, second: float) -> Image.Image | None:
    result = subprocess.run(
        [find_ffmpeg(), "-v", "error", "-ss", f"{second:.3f}", "-i", str(video),
         "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
    )
    if not result.stdout:
        return None
    return Image.open(io.BytesIO(result.stdout)).convert("RGB")


def _edge_map(frame: Image.Image) -> np.ndarray:
    gray = np.asarray(frame.convert("L").resize((270, 480), Image.Resampling.BILINEAR), dtype=np.float32)
    return (
        gray[:-2, 1:-1] + gray[2:, 1:-1] + gray[1:-1, :-2] + gray[1:-1, 2:] - 4 * gray[1:-1, 1:-1]
    )


def caption_top(frame: Image.Image) -> int | None:
    """Top of burned-in captions in a 1920 px high frame, or None.

    Captions show as many pure white pixels right next to near-black ones.
    """
    gray = np.asarray(frame.convert("L").resize((540, 960), Image.Resampling.BILINEAR))[480:]
    white, black = gray > 240, gray < 30
    edges = ((white[:, :-4] & black[:, 4:]) | (black[:, :-4] & white[:, 4:])).sum(axis=1)
    if edges.sum() <= 400:
        return None
    return int(480 + np.flatnonzero(edges > 4)[0]) * 2


def score_frame(frame: Image.Image) -> float:
    """Higher is better: sharp, well exposed, detail near the centre, no captions."""
    edges = _edge_map(frame)[:278]  # Skip the lower part, where subtitles look "sharp".
    centre = edges[60:, 50:218]
    sharpness = math.log1p(float(centre.var()))
    # A subject stands out from a soft background; foliage is equally sharp everywhere.
    focus = float(centre.var()) / (float(edges.var()) + 1e-6)
    picture = np.asarray(frame.convert("L").resize((90, 160)), dtype=np.float32)[:93]
    brightness = float(picture.mean())
    exposure = max(0.05, 1 - (abs(brightness - 125) / 125) ** 2)
    caption = 0.5 if caption_top(frame) is not None else 1.0
    return sharpness * exposure * (0.5 + 0.5 * min(focus, 2.0)) * caption


def best_frame(frames: list[Image.Image]) -> Image.Image:
    if not frames:
        raise RuntimeError("no frame could be read from the video")
    return max(frames, key=score_frame)


def pick_frame(video: Path) -> Image.Image:
    duration = video_duration(video)
    steps = [0.15 + 0.55 * i / (FRAME_SAMPLES - 1) for i in range(FRAME_SAMPLES)]
    with ThreadPoolExecutor(4) as pool:
        frames = list(pool.map(lambda s: extract_frame(video, duration * s), steps))
    return best_frame([frame for frame in frames if frame is not None])


# ── Drawing ──────────────────────────────────────────────────────────────────


def find_font(name: str = "Anton-Regular.ttf") -> Path:
    """The wanted font, or the next best one when its file is missing."""
    candidates = [
        FONT_DIR / name,
        FONT_DIR / "Anton-Regular.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        FONT_DIR / "BeVietnamPro-Bold.ttf",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise RuntimeError("no bold font found")


def drawable(text: str, font: ImageFont.FreeTypeFont) -> str:
    """Replace letters the font does not have, for example Ā by A."""
    missing = bytes(font.getmask("\uffff"))
    return "".join(
        unicodedata.normalize("NFKD", c)[0] if bytes(font.getmask(c)) == missing else c for c in text
    )


def fit_text(
    text: str, width: float, height: float, font: str = "Anton-Regular.ttf", stroke_ratio: float = 0,
    angle: float = 0, lines: tuple[int, int] = (1, 2), line_words: int = 9, gap_ratio: float = 0.1,
    max_size: int = 420,
) -> dict:
    """Find the largest layout that stays inside width x height after the rotation."""
    path = str(find_font(font))
    words = drawable(text, ImageFont.truetype(path, 60)).split()
    layouts = []
    for count in range(min(lines[0], len(words)), min(lines[1], len(words)) + 1):
        for cuts in combinations(range(1, len(words)), count - 1):
            rows = [words[a:b] for a, b in zip((0, *cuts), (*cuts, len(words)))]
            if max(map(len, rows)) <= line_words:
                layouts.append(rows)
    cos, sin = math.cos(math.radians(abs(angle))), math.sin(math.radians(abs(angle)))
    for size in range(max_size, 19, -4):
        face, stroke, gap = ImageFont.truetype(path, size), round(size * stroke_ratio), round(size * gap_ratio)
        for rows in layouts:
            bounds = [face.getbbox(" ".join(row), stroke_width=stroke) for row in rows]
            w = max(b[2] - b[0] for b in bounds)
            h = sum(b[3] - b[1] for b in bounds) + gap * len(rows)  # The last gap holds an underline.
            if w * cos + h * sin <= width and w * sin + h * cos <= height:
                return {"font": face, "size": size, "stroke": stroke, "gap": gap, "rows": rows,
                        "bounds": bounds, "width": w, "height": h}
    raise ValueError(f"text does not fit: {text!r}")


def text_layer(
    text: str, width: float, height: float, font: str, fill: str, outline: str | None = None,
    accent: tuple[int, str] | None = None, underline: tuple[int, str] | None = None,
    shadow: tuple[str, int] | None = None, align: str = "center", angle: float = 0, **fit,
) -> Image.Image:
    """Transparent layer with the largest text that fits, cropped to its pixels.

    accent and underline are (word number, colour), shadow is (colour, offset).
    Positive angles turn clockwise.
    """
    offset = shadow[1] if shadow else 0
    space = width - 2 * offset, height - 2 * offset, font
    layout = fit_text(text, *space, angle=angle, **fit)
    if layout["size"] < 120 and "lines" not in fit:  # Long words are easier to read on 3 lines.
        layout = fit_text(text, *space, angle=angle, lines=(1, 3), **fit)
    face, stroke, gap = layout["font"], layout["stroke"], layout["gap"]
    pad = offset + 4
    layer = Image.new("RGBA", (layout["width"] + 2 * pad, layout["height"] + 2 * pad))
    draw = ImageDraw.Draw(layer)

    def draw_rows(shift: int, colour: str | None) -> None:
        y, number = pad + shift, 0
        for row, b in zip(layout["rows"], layout["bounds"]):
            free = layout["width"] - (b[2] - b[0])
            x = pad + shift - b[0] + (free // 2 if align == "center" else 0)
            # Whole rows keep the kerning. Words are only split where colours differ.
            special = {n for n, _ in filter(None, (accent, underline))}
            parts = row if special & set(range(number, number + len(row))) else [" ".join(row)]
            before = ""
            for part in parts:
                left = x + face.getlength(before)
                text_fill = accent[1] if accent and accent[0] == number and len(parts) == len(row) else fill
                draw.text((left, y - b[1]), part, font=face, fill=colour or text_fill,
                          stroke_width=stroke, stroke_fill=colour or outline)
                if underline and underline[0] == number and not colour:
                    brush_stroke(draw, left, left + face.getlength(part.rstrip("?!")),
                                 y + b[3] - b[1] + gap * 0.5, layout["size"] * 0.15, underline[1])
                before += part + " "
                number += len(part.split())
            y += b[3] - b[1] + gap

    if shadow:
        draw_rows(offset, shadow[0])
    draw_rows(0, None)
    if angle:
        layer = layer.rotate(-angle, Image.Resampling.BICUBIC, expand=True)
    return layer.crop(layer.getbbox())


def brush_stroke(draw: ImageDraw.ImageDraw, x0: float, x1: float, y: float, width: float, colour: str) -> None:
    """A slightly wavy line that gets thinner, like one drawn by hand."""
    for i in range(201):
        t = i / 200
        radius = width / 2 * (1 - 0.55 * t)
        x, wave = x0 + radius + (x1 - x0 - 2 * radius) * t, math.sin(t * 5) * width * 0.22
        draw.ellipse((x - radius, y + wave - radius, x + radius, y + wave + radius), fill=colour)


def place(image: Image.Image, layer: Image.Image, x: float, y: float) -> Box:
    """Paste a transparent layer and return the box it covers."""
    x, y = round(x), round(y)
    image.paste(layer, (x, y), layer)
    return x, y, x + layer.width, y + layer.height


def draw_text(image: Image.Image, text: str, fill: str, outline: str, stroke_ratio: float = 0.07) -> int:
    """Draw the hook above the bottom margin and return the y of its top edge."""
    layer = text_layer(text, TEXT_WIDTH, TEXT_MAX_HEIGHT / TEXT_STRETCH, "Anton-Regular.ttf", fill, outline,
                       stroke_ratio=stroke_ratio)
    layer = layer.resize((layer.width, int(layer.height * TEXT_STRETCH)), Image.Resampling.LANCZOS)
    return place(image, layer, (WIDTH - layer.width) / 2, HEIGHT - MARGIN_Y - layer.height)[1]


# ── Picture ──────────────────────────────────────────────────────────────────


def crop_to(full: Image.Image, left: float, top: float, zoom: float) -> Image.Image:
    box = (left, top, left + WIDTH / zoom, top + HEIGHT / zoom)
    return full.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS, box=box)


def cover(frame: Image.Image, zoom: float = 1.0) -> Image.Image:
    """Fill 1080x1920 without distortion, zoomed toward the centre.

    If captions would stay visible above the gradient, the crop moves up (and zooms
    in a little more when needed) so that they end up in its dark part.
    """
    full = ImageOps.fit(frame, (WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    captions = min((caption_top(full) or HEIGHT) - 24, CAPTION_BAND)  # Outlines start higher.
    zoom = max(zoom, CAPTION_SAFE_Y / captions)
    top = min((HEIGHT - HEIGHT / zoom) / 2, captions - CAPTION_SAFE_Y / zoom)
    return crop_to(full, (WIDTH - WIDTH / zoom) / 2, max(0.0, top), zoom)


def sharpest_point(image: Image.Image, zone: Zone = (0.2, 0.2, 0.8, 0.8)) -> tuple[int, int]:
    """Centre of the region with the highest local contrast, inside zone (shares of the size)."""
    detail = np.abs(_edge_map(image))
    size = 54  # A fifth of the 270 px wide map, about as large as the highlight.
    total = np.pad(detail, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
    window = total[size:, size:] - total[:-size, size:] - total[size:, :-size] + total[:-size, :-size]
    scale, offset = WIDTH / 270, size / 2 + 1  # The edge map has lost a 1 px border.
    xs, ys = ((np.arange(n) + offset) * scale for n in (window.shape[1], window.shape[0]))
    left, top, right, bottom = zone
    allowed = np.outer((ys >= HEIGHT * top) & (ys <= HEIGHT * bottom), (xs >= WIDTH * left) & (xs <= WIDTH * right))
    row, column = np.unravel_index(np.where(allowed, window, -1).argmax(), window.shape)
    return round(float(xs[column])), round(float(ys[row]))


def aim(frame: Image.Image, zoom: float, solid_y: float, zone: Zone) -> tuple[Image.Image, tuple[int, int]]:
    """Crop so that the sharpest point lands in zone and captions land below solid_y.

    Zooms in up to 0.5 more when that is needed. If it is still impossible, the
    sharpest point inside the zone becomes the target. Returns (picture, target).
    """
    full = ImageOps.fit(frame, (WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    captions = min((caption_top(full) or HEIGHT) - 24, CAPTION_BAND)  # Outlines start higher.
    zoom = max(zoom, solid_y / captions)
    x, y = sharpest_point(full, (0.2, 0.2, 0.8, (captions - 120) / HEIGHT))
    for z in (zoom + step / 10 for step in range(6)):
        w, h = WIDTH / z, HEIGHT / z
        lowest_top = min(HEIGHT - h, captions - solid_y / z)
        lefts = max(0, x - zone[2] * w), min(WIDTH - w, x - zone[0] * w)
        tops = max(0, y - zone[3] * h), min(lowest_top, y - zone[1] * h)
        if lefts[0] <= lefts[1] and tops[0] <= tops[1]:
            left = min(max(x - (zone[0] + zone[2]) / 2 * w, lefts[0]), lefts[1])
            top = min(max(y - (zone[1] + zone[3]) / 2 * h, tops[0]), tops[1])
            return crop_to(full, left, top, z), (round((x - left) * z), round((y - top) * z))
    w, h = WIDTH / zoom, HEIGHT / zoom
    left = min(max(x - w / 2, 0), WIDTH - w)
    top = max(0, min(y - (zone[1] + zone[3]) / 2 * h, HEIGHT - h, captions - solid_y / zoom))
    picture = crop_to(full, left, top, zoom)
    return picture, sharpest_point(picture, zone)


def shade(image: Image.Image, strength: np.ndarray) -> Image.Image:
    """Darken by strength (0 = unchanged, 1 = black), one value per row or pixel."""
    pixels = np.asarray(image, dtype=np.float32) * (1 - strength)[..., None]
    return Image.fromarray(pixels.astype(np.uint8))


def fade(size: int, start: float, end: float) -> np.ndarray:
    """Smooth 0..1 ramp along size pixels, between two shares of it (either direction)."""
    ramp = np.clip((np.arange(size) / size - start) / (end - start), 0, 1)
    return ramp**2 * (3 - 2 * ramp)


def darken_bottom(image: Image.Image, start: float = 1 - GRADIENT_SHARE, solid: float = CAPTION_SAFE_Y / HEIGHT):
    """Fade to black from start down to solid, and stay there."""
    return shade(image, fade(HEIGHT, start, solid)[:, None])


def shapes(paint: Callable[[ImageDraw.ImageDraw, int], None]) -> Image.Image:
    """Full-size transparent layer with smooth edges; paint(draw, scale) fills it."""
    scale = 2
    layer = Image.new("RGBA", (WIDTH * scale, HEIGHT * scale))
    paint(ImageDraw.Draw(layer), scale)
    return layer.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)


def circle(draw: ImageDraw.ImageDraw, x: float, y: float, radius: float, **style) -> None:
    draw.ellipse((x - radius, y - radius, x + radius, y + radius), **style)


def curved_arrow(draw: ImageDraw.ImageDraw, scale: int, start, bend, tip, colour: str, edge: str) -> None:
    points = [
        tuple(((1 - t) ** 2 * s + 2 * (1 - t) * t * b + t**2 * e) * scale for s, b, e in zip(start, bend, tip))
        for t in (i / 80 for i in range(81))
    ]
    angle = math.atan2(points[-1][1] - points[-10][1], points[-1][0] - points[-10][0])

    def head(length: float, half: float, shift: float) -> list[tuple[float, float]]:
        x, y = points[-1][0] + shift * math.cos(angle), points[-1][1] + shift * math.sin(angle)
        bx, by = x - length * math.cos(angle), y - length * math.sin(angle)
        ox, oy = half * math.sin(angle), -half * math.cos(angle)
        return [(x, y), (bx + ox, by + oy), (bx - ox, by - oy)]

    shaft = [p for p in points if math.dist(p, points[-1]) > 90 * scale]
    for fill, grow in ((edge, 9 * scale), (colour, 0)):
        for x, y in shaft:
            circle(draw, x, y, 24 * scale + grow, fill=fill)
        draw.polygon(head(125 * scale + 2.7 * grow, 78 * scale + 1.9 * grow, 1.7 * grow), fill=fill)


def mark_layer(target: tuple[int, int], text_top: int, colour: str, edge: str) -> Image.Image:
    """Transparent layer with a circle on target and a curved arrow to it."""
    cx, cy = target
    side = 1 if cx <= WIDTH / 2 else -1  # Come from the side with more room,
    up = -1 if cy - ARROW_EDGE >= 330 else 1  # and from above, where there is less to cover.
    dx, dy = side * math.cos(0.35), up * math.sin(0.35)
    start_x = WIDTH - ARROW_EDGE if side == 1 else ARROW_EDGE
    reach = abs(start_x - cx) / math.cos(0.35)

    def inside(y: float) -> float:
        return min(max(y, ARROW_EDGE), text_top - ARROW_EDGE)

    bend = (start_x, inside(cy + reach * dy))
    start = (start_x, inside(bend[1] + up * 330))
    tip = (cx + (MARK_RADIUS + 34) * dx, cy + (MARK_RADIUS + 34) * dy)

    def paint(draw: ImageDraw.ImageDraw, scale: int) -> None:
        circle(draw, cx * scale, cy * scale, (MARK_RADIUS + 9) * scale, outline=edge, width=36 * scale)
        circle(draw, cx * scale, cy * scale, MARK_RADIUS * scale, outline=colour, width=18 * scale)
        curved_arrow(draw, scale, start, bend, tip, colour, edge)

    return shapes(paint)


# ── Templates ────────────────────────────────────────────────────────────────


@dataclass
class Design:
    """A finished thumbnail, with the areas that hold text and highlights."""

    image: Image.Image
    text: list[Box]
    marks: list[Box]


@dataclass(frozen=True)
class Hook:
    text: str
    keyword: int  # Number of the word to emphasise.
    animal: str  # Common name of the animal, or "".


def around(target: tuple[int, int], radius: int) -> Box:
    return target[0] - radius, target[1] - radius, target[0] + radius, target[1] + radius


def solid_panel(image: Image.Image, colour: str) -> None:
    ImageDraw.Draw(image).rectangle((0, PANEL_Y, WIDTH, HEIGHT), fill=colour)


def classic(frame: Image.Image, hook: Hook, outline: str, mark: str, edge: str) -> Design:
    picture = cover(frame, 1.4)
    image = darken_bottom(picture)
    top = draw_text(image, hook.text, "white", outline)
    target = sharpest_point(picture, (0.2, 0.2, 0.8, min(0.8, (top - MARK_RADIUS - 50) / HEIGHT)))
    layer = mark_layer(target, top, mark, edge)
    image.paste(layer, (0, 0), layer)
    return Design(image, [(MARGIN_X, top, WIDTH - MARGIN_X, HEIGHT - MARGIN_Y)], [layer.getbbox()])


def spotlight(frame: Image.Image, hook: Hook, accent: str) -> Design:
    picture, target = aim(frame, 1.1, PANEL_Y, (0.26, 0.47, 0.74, 0.61))
    radius = round(WIDTH * 0.22)
    y, x = np.ogrid[:HEIGHT, :WIDTH]
    distance = np.hypot(x - target[0], y - target[1]) / radius
    light = 1 - np.clip((distance - 0.85) / 0.3, 0, 1)
    dull = Image.blend(picture, ImageOps.grayscale(picture).convert("RGB"), 0.4)
    image = Image.composite(picture, dull, Image.fromarray((light * 255).astype(np.uint8)))
    image = shade(image, 0.65 * (1 - light))
    solid_panel(image, "#0B0D12")
    ImageDraw.Draw(image).rectangle((0, PANEL_Y, WIDTH, PANEL_Y + 9), fill=accent)
    layer = text_layer(hook.text, TEXT_WIDTH, 520, "BebasNeue-Regular.ttf", "white",
                       accent=(hook.keyword, accent), shadow=("#101010", 7))
    box = place(image, layer, (WIDTH - layer.width) / 2, MARGIN_Y)
    return Design(image, [box], [around(target, radius)])


def magnifier(frame: Image.Image, hook: Hook, fill: str, outline: str) -> Design:
    picture, target = aim(frame, 1.1, PANEL_Y, (0.2, 0.36, 0.8, 0.42))
    image = darken_bottom(picture, 0.66, PANEL_Y / HEIGHT)
    radius, ring = round(WIDTH * 0.19), 14
    spot = round(radius / 2.5)
    cx = MARGIN_X + radius + ring
    if target[0] <= WIDTH / 2:
        cx = WIDTH - cx
    centre = (cx, MARGIN_Y + radius + ring)
    inset = picture.resize((2 * radius, 2 * radius), Image.Resampling.LANCZOS, box=around(target, spot))
    length = math.dist(centre, target)
    direction = [(t - c) / length for t, c in zip(target, centre)]

    def paint(draw: ImageDraw.ImageDraw, s: int) -> None:
        line = [(centre[i] + direction[i] * radius) * s for i in (0, 1)]
        line += [(target[i] - direction[i] * spot) * s for i in (0, 1)]
        draw.line(line, fill="black", width=13 * s)
        draw.line(line, fill="white", width=7 * s)
        circle(draw, target[0] * s, target[1] * s, (spot + 3) * s, outline="black", width=13 * s)
        circle(draw, target[0] * s, target[1] * s, spot * s, outline="white", width=7 * s)
        circle(draw, centre[0] * s, centre[1] * s, (radius + ring) * s, fill="white")

    layer = shapes(paint)
    image.paste(layer, (0, 0), layer)
    mask = Image.new("L", (4 * radius, 4 * radius))
    ImageDraw.Draw(mask).ellipse((0, 0, 4 * radius - 1, 4 * radius - 1), fill=255)
    image.paste(inset, (centre[0] - radius, centre[1] - radius),
                mask.resize(inset.size, Image.Resampling.LANCZOS))
    text = text_layer(hook.text, 860, 510, "Bangers-Regular.ttf", fill, outline, angle=-5, align="left",
                      stroke_ratio=0.08, lines=(2, 3), gap_ratio=0.04)
    box = place(image, text, MARGIN_X, 920 + (510 - text.height) / 2)
    return Design(image, [box], [layer.getbbox()])


def sticker(frame: Image.Image, hook: Hook, label: str) -> Design:
    picture, _ = aim(frame, 1.1, PANEL_Y, (0.3, 0.46, 0.7, 0.62))
    image = picture
    solid_panel(image, "#0B0D12")
    ImageDraw.Draw(image).rectangle((0, PANEL_Y, WIDTH, PANEL_Y + 9), fill=label)
    badge, pad = round(WIDTH * 0.09), 52
    out = badge + 25  # How far the badge reaches past the corner of the label.
    # The badge shows the "?!", so the label does not repeat it.
    text = text_layer(hook.text.rstrip("?!"), TEXT_WIDTH - out - 2 * pad, 330, "Oswald-Bold.ttf", "white",
                      underline=(hook.keyword, "#FFD400"), gap_ratio=0.32)
    width, height = text.width + 2 * pad, text.height + 2 * pad
    layer = Image.new("RGBA", (width + out, height + out))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle((0, out, width, out + height), radius=46, fill=label)
    layer.paste(text, (pad, out + pad), text)
    circle(draw, width + 25, badge, badge - 1, fill="#FFE100", outline="black", width=7)
    mark = text_layer("?!", 125, 115, "Oswald-Bold.ttf", "black")
    layer.paste(mark, (width + 25 - mark.width // 2, badge - mark.height // 2), mark)
    layer = layer.rotate(-4, Image.Resampling.BICUBIC, expand=True)
    layer = layer.crop(layer.getbbox())
    layer.thumbnail((TEXT_WIDTH, 560), Image.Resampling.LANCZOS)
    box = place(image, layer, (WIDTH - layer.width) / 2, MARGIN_Y)
    return Design(image, [box], [])


def split(frame: Image.Image, hook: Hook, panel: str) -> Design:
    left_y, right_y = round(HEIGHT * 0.58), round(HEIGHT * 0.66)  # 62% on average.
    image, target = aim(frame, 1.3, right_y, (0.25, 0.25, 0.75, 0.40))
    side = -1 if target[0] > WIDTH / 2 else 1
    start_x = target[0] + side * 200
    start_y = min(left_y + (right_y - left_y) * start_x / WIDTH + 30, 1268)
    bend, tip = (start_x, target[1] + 190), (target[0] + side * 65, target[1] + 65)

    def paint(draw: ImageDraw.ImageDraw, s: int) -> None:
        edge = [(0, left_y * s), (WIDTH * s, right_y * s)]
        draw.polygon([*edge, (WIDTH * s, HEIGHT * s), (0, HEIGHT * s)], fill=panel)
        draw.line(edge, fill="white", width=16 * s)

    layer = shapes(paint)
    image.paste(layer, (0, 0), layer)
    arrow = shapes(lambda draw, s: curved_arrow(draw, s, (start_x, start_y), bend, tip, "#FFD400", "black"))
    image.paste(arrow, (0, 0), arrow)
    text = text_layer(hook.text, TEXT_WIDTH, 460, "LuckiestGuy-Regular.ttf", "white", "#0A0A14",
                      stroke_ratio=0.07)
    top = 1340 + (HEIGHT - MARGIN_Y - 1340 - text.height) / 2
    return Design(image, [place(image, text, (WIDTH - text.width) / 2, top)], [arrow.getbbox()])


def viewfinder(frame: Image.Image, hook: Hook, colour: str) -> Design:
    picture, target = aim(frame, 1.1, PANEL_Y, (0.5, 0.2, 0.78, 0.35))
    image = shade(picture, 0.8 * fade(WIDTH, 0.85, 0.05)[None, :])
    image = darken_bottom(image, 0.68, PANEL_Y / HEIGHT)
    half, arm = round(WIDTH * 0.15), 88

    def paint(draw: ImageDraw.ImageDraw, s: int) -> None:
        for fill, width in (("black", 26), (colour, 16)):
            grow = (width - 16) / 2
            for sx in (-1, 1):
                for sy in (-1, 1):
                    x, y = target[0] + sx * (half - 8), target[1] + sy * (half - 8)
                    for ex, ey in ((x - sx * arm, y), (x, y - sy * arm)):
                        draw.rectangle([v * s for v in (
                            min(x, ex) - 8 - grow, min(y, ey) - 8 - grow,
                            max(x, ex) + 8 + grow, max(y, ey) + 8 + grow)], fill=fill)
        circle(draw, (target[0] - half + 50) * s, (target[1] - half + 50) * s, 17 * s, fill="#FF2020")

    layer = shapes(paint)
    image.paste(layer, (0, 0), layer)
    text = text_layer(hook.text, 800, 540, "BebasNeue-Regular.ttf", "white", "black", align="left",
                      stroke_ratio=0.05, lines=(2, 3), line_words=2, gap_ratio=0.06)
    box = place(image, text, MARGIN_X, 890 + (540 - text.height) / 2)
    return Design(image, [box], [layer.getbbox()])


def zoom_burst(frame: Image.Image, hook: Hook, shadow: str) -> Design:
    image, target = aim(frame, 1.6, HEIGHT * 0.78, (0.3, 0.28, 0.7, 0.45))
    rng = random.Random(7)  # Always the same lines.

    def paint(draw: ImageDraw.ImageDraw, s: int) -> None:
        for i in range(44):
            angle = (i + rng.uniform(-0.35, 0.35)) * math.tau / 44
            inner, spread = rng.uniform(230, 330), rng.uniform(0.006, 0.013)
            points = [(inner, angle), (2300, angle - spread), (2300, angle + spread)]
            draw.polygon([((target[0] + r * math.cos(a)) * s, (target[1] + r * math.sin(a)) * s)
                          for r, a in points], fill="white")

    alpha = np.asarray(shapes(paint).getchannel("A")) * 0.35
    alpha = alpha * fade(HEIGHT, 0.70, 0.62)[:, None]  # No lines behind the text.
    image.paste("white", (0, 0), Image.fromarray(alpha.astype(np.uint8)))
    image = darken_bottom(image, 0.70, 0.78)
    text = text_layer(hook.text, TEXT_WIDTH, 430, "PermanentMarker-Regular.ttf", "white", shadow=(shadow, 8),
                      angle=-3, gap_ratio=0.12)
    box = place(image, text, (WIDTH - text.width) / 2, HEIGHT - MARGIN_Y - text.height)
    return Design(image, [box], [around(target, 230)])


def poster(frame: Image.Image, hook: Hook, tint: str) -> Design:
    picture, target = aim(frame, 1.1, PANEL_Y, (0.28, 0.45, 0.72, 0.61))
    colour = np.array(ImageColor.getrgb(tint), dtype=np.float32)
    grey = np.asarray(picture.convert("L"), dtype=np.float32)[..., None]
    low, high = np.percentile(grey[: PANEL_Y - 20], (1, 99))  # Hidden captions must not count.
    grey = np.clip((grey - low) / max(high - low, 1), 0, 1)
    duotone = colour * 0.3 * (1 - grey) + (colour * 0.5 + 127) * grey
    image = Image.blend(picture, Image.fromarray(duotone.astype(np.uint8)), 0.45)
    image = shade(image, 0.7 * fade(HEIGHT, 0.36, 0.2)[:, None])
    solid_panel(image, tint)

    def paint(draw: ImageDraw.ImageDraw, s: int) -> None:
        for radius, alpha in ((110, 255), (165, 175), (220, 100)):
            circle(draw, target[0] * s, target[1] * s, radius * s, outline=(255, 255, 255, alpha), width=11 * s)

    layer = shapes(paint)
    image.paste(layer, (0, 0), layer)
    draw = ImageDraw.Draw(image)
    draw.rectangle((26, 26, WIDTH - 27, HEIGHT - 27), outline="white", width=24)
    text = text_layer(hook.text, 880, 400, "Oswald-Bold.ttf", "white", shadow=("#101010", 5), gap_ratio=0.14)
    top = MARGIN_Y + 42
    box = place(image, text, (WIDTH - text.width) / 2, top)
    for y in (MARGIN_Y + 8, box[3] + 26):
        draw.rectangle((100, y, WIDTH - 100, y + 6), fill="white")
    texts = [(100, MARGIN_Y + 8, WIDTH - 100, box[3] + 32)]
    if hook.animal:
        name = text_layer(hook.animal.upper(), 840, 90, "Oswald-Bold.ttf", "white", lines=(1, 1), max_size=100)
        if name.height >= 30:  # Longer names would be too small to read.
            texts.append(place(image, name, (WIDTH - name.width) / 2, (PANEL_Y + HEIGHT - 50 - name.height) / 2))
    return Design(image, texts, [around(target, 220)])


@dataclass(frozen=True)
class Template:
    name: str
    draw: Callable[..., Design]
    palettes: tuple[tuple[str, dict[str, str]], ...]  # (name, colours for draw)


# Append new templates at the end. Every template needs two palettes.
TEMPLATES = [
    Template("Classic", classic, (
        ("blue", {"outline": "#1E6FE0", "mark": "#E62117", "edge": "white"}),
        ("red", {"outline": "#E62117", "mark": "#FFD400", "edge": "black"}),
    )),
    Template("Spotlight", spotlight, (("yellow", {"accent": "#FFD400"}), ("cyan", {"accent": "#22E0FF"}))),
    Template("Magnifier", magnifier, (
        ("yellow", {"fill": "#FFD400", "outline": "black"}),
        ("white", {"fill": "white", "outline": "#E62117"}),
    )),
    Template("Sticker", sticker, (("red", {"label": "#E62117"}), ("blue", {"label": "#1E6FE0"}))),
    Template("Split", split, (("deep blue", {"panel": "#12306B"}), ("deep purple", {"panel": "#3A1C71"}))),
    Template("Viewfinder", viewfinder, (("red", {"colour": "#FF2A1F"}), ("green", {"colour": "#35E065"}))),
    Template("Zoom burst", zoom_burst, (("red", {"shadow": "#E62117"}), ("yellow", {"shadow": "#E0A800"}))),
    Template("Poster", poster, (("teal", {"tint": "#0B7A7A"}), ("magenta", {"tint": "#B0165F"}))),
]


def choose_design() -> tuple[Template, int]:
    """Template and palette number for this publish slot; random for immediate uploads."""
    slot = rotation.current_slot_number()
    if slot is None:
        return random.choice(TEMPLATES), random.randrange(2)
    template = TEMPLATES[rotation.pick_index(len(TEMPLATES), slot, "thumb")]
    return template, rotation.pick_index(2, slot // len(TEMPLATES), "palette")


def keyword_index(hook: str, animal: set[str]) -> int:
    """Number of the word to emphasise: a number, else the animal, else the longest."""
    words = hook.split()
    return max(range(len(words)), key=lambda i: (
        has_number(words[i]), names_animal(words[i], animal), len(words[i])))


def render(
    frame: Image.Image, text: str, template: Template, palette: int = 0,
    animal: set[str] = frozenset(), name: str = "",
) -> Design:
    hook = Hook(text, keyword_index(text, animal), name)
    return template.draw(frame, hook, **template.palettes[palette][1])


def save_jpeg(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    for quality in (88, 82, 76, 70, 60, 50):
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality, optimize=True)
        if buffer.tell() < MAX_BYTES:
            break
    path.write_bytes(buffer.getvalue())


# ── Inputs ───────────────────────────────────────────────────────────────────


def load_topics(sql: Path = ROOT / "scripts/animal_topics.sql") -> tuple[list[dict], list[str]]:
    """Topics (newest first) and all common names, read from the dump into memory."""
    with sqlite3.connect(":memory:") as conn:
        conn.executescript(sql.read_text(encoding="utf-8"))
        rows = conn.execute(
            "SELECT t.title, COALESCE(s.common_name, ''), COALESCE(v.task_id, '') FROM topics t "
            "LEFT JOIN species s ON s.id = t.species_id LEFT JOIN videos v ON v.topic_id = t.id "
            "ORDER BY t.id DESC"
        ).fetchall()
        names = [name for (name,) in conn.execute("SELECT common_name FROM species")]
    return [{"title": title, "animal": animal, "task_id": task} for title, animal, task in rows], names


def animal_words(title: str, topics: list[dict], names: list[str]) -> set[str]:
    """Words that name the animal: from its species record, else found in the title."""
    words = title_words(title)
    for topic in topics:
        if topic["animal"] and title_words(topic["title"]) == words:
            return name_words(topic["animal"])
    # A manual topic has no record. "Crab" ends many species names, so it is an animal.
    last_words = Counter(_singular(title_words(name)[-1]) for name in names if title_words(name))
    return {
        _singular(w) for w in words
        if last_words[_singular(w)] and w not in GENERIC_NAME_WORDS | FUNCTION_WORDS
    }


def animal_name(title: str, topics: list[dict], animal: set[str]) -> str:
    """Common name for display: from the species record, else the one animal in the title."""
    for topic in topics:
        if topic["animal"] and title_words(topic["title"]) == title_words(title):
            return topic["animal"]
    return next(iter(animal)) if len(animal) == 1 else ""


def find_script(video: Path, task_dir: Path | None = None) -> tuple[str, dict]:
    """Narration for a video and the task's parameters; empty when there is none."""
    folder = task_dir or video.resolve().parent  # Previews may link to a video elsewhere.
    for path in (video.with_suffix(".txt"), folder / "script.json", folder / "script.txt",
                 folder / "narration.txt"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if path.suffix != ".json":
            return text, {}
        try:
            data = json.loads(text)
            return str(data["script"]), data.get("params") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            log(f"warning: no narration in {path}")
    return "", {}


def find_videos() -> list[Path]:
    """The newest finished videos."""
    stored = [
        p for p in (ROOT / "storage").rglob("*.mp4")
        if p.name.startswith("final-") or "tasks" not in p.parts
    ]
    videos = [*(PREVIEW_DIR / "videos").glob("*.mp4"), *stored]
    videos = [p for p in videos if p.is_file() and not p.name.startswith(".")]
    return sorted(videos, key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_VIDEOS]


def find_title(video: Path, params: dict, topics: list[dict]) -> str:
    if video.parent == PREVIEW_DIR / "videos":
        return video.stem
    by_task = {t["task_id"]: t["title"] for t in topics if t["task_id"]}
    return by_task.get(video.parent.name) or params.get("video_subject") or video.stem


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Thumbnail previews</title>
<style>
body{{font:16px/1.4 system-ui,sans-serif;margin:24px;background:#16181c;color:#eee}}
section{{margin:0 0 40px}} h2{{font-size:20px;margin:0 0 4px}} p{{margin:0 0 12px;color:#aaa}}
.row{{display:flex;flex-wrap:wrap;gap:20px}} figure{{margin:0;width:200px}}
img{{width:200px;display:block;border-radius:8px}} figcaption{{margin-top:6px}}
ol{{margin:0 0 16px;padding-left:22px}} small{{color:#aaa}}
</style>
<h1>Thumbnail previews</h1>
{rows}
</html>
"""


def preview() -> int:
    """Draw every template for the newest videos and write the contact sheet."""
    videos = find_videos()
    if not videos:
        log(
            "No finished videos found. Download one or more of your Shorts from YouTube Studio\n"
            f"and put the .mp4 files in {PREVIEW_DIR / 'videos'}\n"
            "Name each file after its title, for example: Why the Cheetah Runs.mp4\n"
            "Optionally add the narration as a .txt file with the same name."
        )
        return 1

    (topics, names), rows = load_topics(), []
    for number, video in enumerate(videos, start=1):
        script, params = find_script(video)
        title = find_title(video, params, topics)
        note = "narration found" if script else "no narration found, hooks use the title only"
        animal = animal_words(title, topics, names)
        hook = choose_hook(title, script, animal)
        print(f"{title}  [{video.name}; {note}]: {hook or 'no valid hook, skipped'}")
        figures, frame = [], pick_frame(video) if hook else None
        for index, template in enumerate(TEMPLATES if hook else [], start=1):
            for palette, (colours, _) in enumerate(template.palettes):
                label = f"{template.name} / {colours}"
                file = f"templates/{number}-{slug(title)}__{index}-{slug(label)}.jpg"
                design = render(frame, hook, template, palette, animal, animal_name(title, topics, animal))
                save_jpeg(design.image, PREVIEW_DIR / file)
                figures.append(
                    f'<figure><img src="{file}" alt="{html.escape(hook)}, {label}">'
                    f"<figcaption>{label}</figcaption></figure>"
                )
        rows.append(
            f"<section><h2>{html.escape(title)}</h2><p>{html.escape(video.name)} · {note} · "
            f"hook: <b>{html.escape(hook or 'none, skipped')}</b></p>"
            f'<div class="row">{"".join(figures)}</div></section>'
        )
    (PREVIEW_DIR / "index.html").write_text(PAGE.format(rows="\n".join(rows)), encoding="utf-8")
    print(f"Output folder: {PREVIEW_DIR}")
    return 0


def create(video: Path, title: str, task_dir: Path | None, out: Path) -> bool:
    """Make the thumbnail of one video; False when no hook is good enough."""
    script, _ = find_script(video, task_dir)
    if not script:
        log("thumbnail: no narration found, using the title only")
    topics, names = load_topics()
    animal = animal_words(title, topics, names)
    log(f"thumbnail animal words: {', '.join(sorted(animal)) or 'none'}")
    hook = choose_hook(title, script, animal)
    if not hook:
        log("WARNING: no valid thumbnail hook, skipping the custom thumbnail")
        return False
    template, palette = choose_design()
    log(f"thumbnail hook: {hook}")
    log(f"thumbnail template: {template.name} / palette: {template.palettes[palette][0]}")
    name = animal_name(title, topics, animal)
    save_jpeg(render(pick_frame(video), hook, template, palette, animal, name).image, out)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Make a thumbnail from a video's own footage")
    parser.add_argument("--preview", action="store_true", help="write samples of every template")
    parser.add_argument("--video", type=Path)
    parser.add_argument("--title")
    parser.add_argument("--task-dir", type=Path, help="folder with script.json (default: the video's)")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.preview:
        return preview()
    if not (args.video and args.title and args.out):
        parser.error("use --preview, or --video, --title and --out")
    if os.environ.get("THUMBNAIL_ENABLED", "").strip() != "1":
        log("thumbnail: disabled")
        return 0
    try:
        if create(args.video, args.title, args.task_dir, args.out):
            print(args.out)
    except Exception as exc:  # A thumbnail problem must never stop the upload.
        log(f"WARNING: thumbnail not created ({type(exc).__name__}: {exc})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
