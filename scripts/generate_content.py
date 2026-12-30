#!/usr/bin/env python3
"""Multi-niche Bangla video and photocard studio with optional edge-tts voiceover.

Modes:
  1. Queue mode (default): reads the first row from content/queue.csv, renders
     the asset into output/, and moves the processed row to content/used.csv.
  2. Row mode (--row N): processes 1-based data row N from content/queue.csv.
  3. CLI mode (--headline ... --body ...): renders a custom item on demand
     without touching content/queue.csv.

Formats:
  - news_card:  1080x1350 (4:5) bold editorial PNG photocard
  - story_reel: 1080x1920 (9:16) vertical MP4 with Ken Burns zoom & dark overlay
  - quote_reel: 1080x1920 (9:16) vertical MP4 with Ken Burns zoom & dark overlay

Audio logic:
  - voiceover=yes: generates Bangladeshi Bangla TTS via edge-tts
      male   -> bn-BD-PradeepNeural
      female -> bn-BD-NabanitaNeural
    matches Reel duration to the voiceover (with gentle start/end breathing
    padding), loops background music from content/music/ at 15% volume with
    subtle sidechain ducking underneath the voice, and normalizes to -14 LUFS.
  - voiceover=no: skips TTS and creates a clean 8-second Reel with music from
    content/music/ at normal volume (or a silent stereo track if none exists).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import html
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont, features

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_QUEUE = ROOT / "content" / "queue.csv"
DEFAULT_USED = ROOT / "content" / "used.csv"
DEFAULT_MUSIC_DIR = ROOT / "content" / "music"
DEFAULT_BG_DIR = ROOT / "content" / "backgrounds"
DEFAULT_OUTPUT_DIR = ROOT / "output"

CSV_COLUMNS = ["niche", "format", "voiceover", "voice_gender", "headline", "body_text"]
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

VOICES = {
    "male": "bn-BD-PradeepNeural",
    "female": "bn-BD-NabanitaNeural",
}

NICHE_THEMES = {
    "news": {
        "kicker": "সংবাদ আপডেট",
        "bg_top": (12, 18, 30),
        "bg_bottom": (24, 16, 26),
        "accent": (229, 57, 53),
        "accent_soft": (255, 138, 128),
        "glow": (180, 48, 52),
        "text": (248, 249, 250),
        "muted": (212, 218, 226),
        "motif": "editorial",
    },
    "storytelling": {
        "kicker": "অজানা তথ্য",
        "bg_top": (10, 26, 38),
        "bg_bottom": (14, 18, 28),
        "accent": (245, 176, 65),
        "accent_soft": (126, 200, 214),
        "glow": (224, 146, 56),
        "text": (248, 246, 240),
        "muted": (216, 222, 226),
        "motif": "bridge",
    },
    "motivation": {
        "kicker": "অনুপ্রেরণা",
        "bg_top": (18, 14, 12),
        "bg_bottom": (30, 20, 14),
        "accent": (244, 185, 66),
        "accent_soft": (252, 220, 136),
        "glow": (206, 136, 38),
        "text": (250, 247, 240),
        "muted": (222, 214, 200),
        "motif": "rays",
    },
    "tech": {
        "kicker": "প্রযুক্তি",
        "bg_top": (9, 16, 28),
        "bg_bottom": (11, 30, 42),
        "accent": (56, 189, 248),
        "accent_soft": (125, 211, 252),
        "glow": (20, 130, 180),
        "text": (244, 249, 252),
        "muted": (198, 216, 228),
        "motif": "grid",
    },
    "finance": {
        "kicker": "অর্থনীতি",
        "bg_top": (10, 24, 20),
        "bg_bottom": (14, 30, 26),
        "accent": (52, 211, 153),
        "accent_soft": (167, 243, 208),
        "glow": (24, 140, 102),
        "text": (244, 250, 248),
        "muted": (200, 220, 214),
        "motif": "grid",
    },
    "default": {
        "kicker": "বিশেষ প্রতিবেদন",
        "bg_top": (14, 20, 32),
        "bg_bottom": (22, 26, 38),
        "accent": (245, 166, 35),
        "accent_soft": (253, 211, 128),
        "glow": (120, 100, 200),
        "text": (248, 249, 250),
        "muted": (214, 220, 228),
        "motif": "rays",
    },
}


# ---------------------------------------------------------------------------
# System / Font helpers
# ---------------------------------------------------------------------------

def run_cmd(cmd: list[str], capture: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        check=False,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{err}")
    return proc


def check_binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required binary '{name}' not found on PATH.")
    return path


def find_bengali_font(bold: bool = False) -> str:
    """Locate Noto Sans Bengali via known paths or fc-match."""
    candidates = (
        [
            "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansBengali-Bold.otf",
            "/usr/share/fonts/truetype/noto/NotoSerifBengali-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansBengali-Regular.otf",
            "/usr/share/fonts/truetype/noto/NotoSerifBengali-Regular.ttf",
        ]
    )
    for c in candidates:
        if Path(c).is_file():
            return c

    if shutil.which("fc-match"):
        weight = "bold" if bold else "regular"
        proc = subprocess.run(
            ["fc-match", "-f", "%{file}", f"Noto Sans Bengali:weight={weight}"],
            capture_output=True,
            text=True,
        )
        font_path = proc.stdout.strip()
        if font_path and Path(font_path).is_file():
            return font_path

    raise RuntimeError(
        "Noto Sans Bengali font not found. Install 'fonts-noto-core' (Ubuntu/Debian)."
    )


def find_latin_font(bold: bool = False) -> str:
    """Locate Noto Sans (Latin) for English badges/footers, avoiding tofu in Bengali-only fonts."""
    candidates = (
        [
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        ]
    )
    for c in candidates:
        if Path(c).is_file():
            return c
    if shutil.which("fc-match"):
        weight = "bold" if bold else "regular"
        proc = subprocess.run(
            ["fc-match", "-f", "%{file}", f"Noto Sans:weight={weight}"],
            capture_output=True,
            text=True,
        )
        font_path = proc.stdout.strip()
        if font_path and Path(font_path).is_file():
            return font_path
    return find_bengali_font(bold=bold)


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", text.strip().lower()).strip("_")
    return cleaned or "content"


def bangla_date(d: dt.date) -> str:
    digits = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
    months = [
        "জানুয়ারি", "ফেব্রুয়ারি", "মার্চ", "এপ্রিল", "মে", "জুন",
        "জুলাই", "আগস্ট", "সেপ্টেম্বর", "অক্টোবর", "নভেম্বর", "ডিসেম্বর",
    ]
    return f"{d.day} {months[d.month - 1]} {d.year}".translate(digits)


def next_output_path(output_dir: Path, niche: str, fmt: str, ext: str) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    today = dt.date.today().isoformat()
    base = f"{today}_{slugify(niche)}_{slugify(fmt)}"
    candidate = output_dir / f"{base}{ext}"
    idx = 2
    while candidate.exists():
        candidate = output_dir / f"{base}_{idx}{ext}"
        idx += 1
    return candidate


def probe_duration(media_path: Path) -> float:
    proc = run_cmd(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        capture=True,
    )
    dur = float(proc.stdout.strip())
    if dur <= 0:
        raise RuntimeError(f"Invalid media duration for {media_path}: {dur}")
    return dur


# ---------------------------------------------------------------------------
# Queue / CSV helpers
# ---------------------------------------------------------------------------

def read_queue(queue_path: Path) -> list[dict[str, str]]:
    if not queue_path.is_file():
        raise FileNotFoundError(f"Queue file not found: {queue_path}")
    with queue_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = []
        for row in reader:
            if not any((v or "").strip() for v in row.values()):
                continue
            rows.append({col: (row.get(col) or "").strip() for col in CSV_COLUMNS})
    return rows


def move_row_to_used(queue_path: Path, used_path: Path, row_index: int) -> None:
    rows = read_queue(queue_path)
    if row_index < 0 or row_index >= len(rows):
        return
    processed = rows.pop(row_index)

    with queue_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    write_header = not used_path.is_file() or used_path.stat().st_size == 0
    used_path.parent.mkdir(parents=True, exist_ok=True)
    with used_path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        if write_header:
            writer.writeheader()
        writer.writerow(processed)


# ---------------------------------------------------------------------------
# Asset discovery (background & music)
# ---------------------------------------------------------------------------

def pick_music(music_dir: Path, explicit: Optional[str]) -> Optional[Path]:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise FileNotFoundError(f"Music file not found: {p}")
        return p
    if not music_dir.is_dir():
        return None
    tracks = sorted(p for p in music_dir.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS)
    if not tracks:
        return None
    return random.choice(tracks)


def pick_background(bg_dir: Path, niche: str, explicit: Optional[str]) -> Optional[Path]:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise FileNotFoundError(f"Background image not found: {p}")
        return p
    if not bg_dir.is_dir():
        return None
    key = slugify(niche)
    for ext in IMAGE_EXTS:
        candidate = bg_dir / f"{key}{ext}"
        if candidate.is_file():
            return candidate
    matches = sorted(
        p for p in bg_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS and p.stem.lower().startswith(key)
    )
    return matches[0] if matches else None


# ---------------------------------------------------------------------------
# Artwork & Bengali typography rendering
# ---------------------------------------------------------------------------

def get_theme(niche: str) -> dict:
    return NICHE_THEMES.get(niche.strip().lower(), NICHE_THEMES["default"])


def draw_gradient(width: int, height: int, top_rgb: tuple, bottom_rgb: tuple) -> Image.Image:
    base = Image.new("RGB", (width, height), top_rgb)
    grad = Image.new("RGB", (1, height))
    for y in range(height):
        t = y / max(1, height - 1)
        r = int(top_rgb[0] + (bottom_rgb[0] - top_rgb[0]) * t)
        g = int(top_rgb[1] + (bottom_rgb[1] - top_rgb[1]) * t)
        b = int(top_rgb[2] + (bottom_rgb[2] - top_rgb[2]) * t)
        grad.putpixel((0, y), (r, g, b))
    return grad.resize((width, height), Image.Resampling.BILINEAR)


def add_radial_glow(img: Image.Image, center: tuple[int, int], radius: int, color: tuple, alpha: int) -> Image.Image:
    # Draw on a downscaled canvas and blur heavily for silky, banding-free gradients
    w, h = img.size
    sw, sh = max(64, w // 4), max(64, h // 4)
    overlay = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    cx, cy = center[0] // 4, center[1] // 4
    rad = max(8, radius // 4)
    draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=(*color, min(255, int(alpha * 1.15))))
    overlay = overlay.filter(ImageFilter.GaussianBlur(radius=max(12, rad // 2)))
    overlay = overlay.resize((w, h), Image.Resampling.BICUBIC)
    return Image.alpha_composite(img.convert("RGBA"), overlay)


def build_procedural_background(width: int, height: int, niche: str) -> Image.Image:
    theme = get_theme(niche)
    img = draw_gradient(width, height, theme["bg_top"], theme["bg_bottom"]).convert("RGBA")

    # Atmospheric soft lighting
    img = add_radial_glow(img, (int(width * 0.72), int(height * 0.28)), int(max(width, height) * 0.38), theme["glow"], 135)
    img = add_radial_glow(img, (int(width * 0.22), int(height * 0.70)), int(max(width, height) * 0.34), theme["accent_soft"], 52)

    motif_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    mdraw = ImageDraw.Draw(motif_layer)
    motif = theme["motif"]
    accent = theme["accent"]
    accent_soft = theme["accent_soft"]

    if motif == "bridge":
        # Stylized twilight bridge arches & river horizon (sits prominently above lower text card)
        horizon_y = int(height * 0.45)
        # Water sheen gradient bars
        for i in range(0, int(height * 0.36), 10):
            y = horizon_y + i
            a = max(6, int(52 * (1 - i / (height * 0.36))))
            w_span = int(width * (0.24 + 0.50 * (i / (height * 0.36))))
            cx = int(width * 0.58)
            mdraw.rectangle((cx - w_span // 2, y, cx + w_span // 2, y + 3), fill=(*accent, a))

        # Distant mountain/skyline band
        mdraw.polygon(
            [
                (0, horizon_y),
                (int(width * 0.14), horizon_y - 36),
                (int(width * 0.30), horizon_y - 12),
                (int(width * 0.48), horizon_y - 46),
                (int(width * 0.72), horizon_y - 18),
                (width, horizon_y - 34),
                (width, horizon_y + 10),
                (0, horizon_y + 10),
            ],
            fill=(8, 16, 26, 175),
        )

        # Bridge deck
        deck_y = int(height * 0.41)
        mdraw.rectangle((0, deck_y, width, deck_y + 16), fill=(18, 28, 40, 220))
        mdraw.rectangle((0, deck_y, width, deck_y + 3), fill=(*accent, 140))

        # Truss triangles across the span
        span_step = max(72, width // 12)
        truss_h = int(height * 0.045)
        for x in range(-span_step, width + span_step, span_step):
            mdraw.line((x, deck_y, x + span_step // 2, deck_y - truss_h), fill=(*accent_soft, 85), width=3)
            mdraw.line((x + span_step // 2, deck_y - truss_h, x + span_step, deck_y), fill=(*accent_soft, 85), width=3)
            mdraw.line((x, deck_y - truss_h, x + span_step, deck_y - truss_h), fill=(*accent_soft, 65), width=2)

        # Deep river piers
        for px_frac in (0.16, 0.38, 0.62, 0.84):
            px = int(width * px_frac)
            pw = max(22, width // 36)
            mdraw.rectangle((px - pw // 2, deck_y + 16, px + pw // 2, int(height * 0.82)), fill=(10, 18, 28, 200))
            mdraw.line((px - pw // 2, deck_y + 16, px - pw // 2, int(height * 0.82)), fill=(*accent, 75), width=2)
            # Small warm bridge light
            mdraw.ellipse((px - 7, deck_y - truss_h - 14, px + 7, deck_y - truss_h), fill=(*accent, 195))

        # Soft stars / dust particles
        rng = random.Random(42)
        for _ in range(55):
            sx = rng.randint(0, width)
            sy = rng.randint(0, int(height * 0.44))
            sr = rng.choice([1, 2, 2, 3])
            sa = rng.randint(45, 130)
            mdraw.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=(255, 245, 225, sa))

    elif motif == "editorial":
        # Subtle editorial halftone & architectural grid rules
        step = max(64, width // 14)
        for x in range(0, width, step):
            mdraw.line((x, 0, x, height), fill=(255, 255, 255, 14), width=1)
        for y in range(0, height, step):
            mdraw.line((0, y, width, y), fill=(255, 255, 255, 14), width=1)
        # Bold diagonal newsroom ribbon
        mdraw.polygon(
            [
                (int(width * 0.62), 0),
                (width, 0),
                (width, int(height * 0.36)),
                (int(width * 0.48), int(height * 0.22)),
            ],
            fill=(*accent, 34),
        )
        # Subtle concentric accent rings top right
        cx, cy = int(width * 0.86), int(height * 0.14)
        for r in range(120, 480, 90):
            mdraw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*accent_soft, 28), width=2)

    elif motif == "grid":
        step = max(56, width // 15)
        for x in range(0, width, step):
            mdraw.line((x, 0, x, height), fill=(*accent_soft, 22), width=1)
        for y in range(0, height, step):
            mdraw.line((0, y, width, y), fill=(*accent_soft, 22), width=1)
        cx, cy = int(width * 0.5), int(height * 0.34)
        for r in (160, 280, 410):
            mdraw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*accent, 34), width=2)

    else:
        # Warm cinematic light rays & horizon circles for motivation / quotes
        cx, cy = int(width * 0.5), int(height * 0.28)
        for angle_deg in range(-65, 66, 13):
            rad = math.radians(angle_deg)
            dx = math.sin(rad) * height * 1.15
            dy = math.cos(rad) * height * 1.15
            spread = math.tan(math.radians(3.5)) * height * 1.15
            perp_x, perp_y = math.cos(rad) * spread, -math.sin(rad) * spread
            mdraw.polygon(
                [
                    (cx, cy),
                    (cx + dx - perp_x, cy + dy - perp_y),
                    (cx + dx + perp_x, cy + dy + perp_y),
                ],
                fill=(*accent, 14),
            )
        for r in (190, 320, 470):
            mdraw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*accent_soft, 26), width=2)

    # Gentle blur on background motif so foreground typography pops cleanly
    motif_layer = motif_layer.filter(ImageFilter.GaussianBlur(radius=0.8))
    return Image.alpha_composite(img, motif_layer)


def load_cover_background(bg_path: Path, width: int, height: int) -> Image.Image:
    src = Image.open(bg_path).convert("RGBA")
    src_ratio = src.width / src.height
    dst_ratio = width / height
    if src_ratio > dst_ratio:
        new_h = height
        new_w = int(new_h * src_ratio)
    else:
        new_w = width
        new_h = int(new_w / src_ratio)
    resized = src.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = (new_w - width) // 2
    top = (new_h - height) // 2
    return resized.crop((left, top, left + width, top + height))


def apply_cinematic_overlay(img: Image.Image, strong_bottom: bool = True) -> Image.Image:
    w, h = img.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    grad = Image.new("RGBA", (1, h), (0, 0, 0, 0))
    for y in range(h):
        t = y / max(1, h - 1)
        if strong_bottom:
            # Darker top & lower center/bottom for crisp 9:16 mobile readability
            top_dark = 145 * max(0.0, 1.0 - t / 0.28)
            mid_dark = 95
            bot_dark = 190 * max(0.0, (t - 0.35) / 0.65)
            alpha = int(min(220, max(top_dark, mid_dark + bot_dark * 0.65)))
        else:
            alpha = int(95 + 110 * (t ** 1.25))
        grad.putpixel((0, y), (8, 11, 18, alpha))
    overlay = grad.resize((w, h), Image.Resampling.BILINEAR)
    return Image.alpha_composite(img.convert("RGBA"), overlay)


def wrap_bengali_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """Word-wrap Unicode text cleanly using real shaped glyph widths."""
    paragraphs = [p.strip() for p in text.strip().splitlines() if p.strip()]
    lines: list[str] = []
    for para in paragraphs:
        words = para.split()
        if not words:
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines


def measure_text_block(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    line_spacing: float,
) -> tuple[int, int]:
    if not lines:
        return 0, 0
    step = int(font.size * line_spacing)
    max_w = 0
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        max_w = max(max_w, bbox[2] - bbox[0])
    total_h = step * (len(lines) - 1) + int(font.size * 1.15)
    return max_w, total_h


def draw_text_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    x: int,
    y: int,
    fill: tuple,
    line_spacing: float = 1.32,
    align: str = "left",
    box_width: int = 0,
    shadow: bool = True,
) -> int:
    step = int(font.size * line_spacing)
    cur_y = y
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        line_w = bbox[2] - bbox[0]
        draw_x = x
        if align == "center" and box_width > 0:
            draw_x = x + (box_width - line_w) // 2
        if shadow:
            draw.text((draw_x + 2, cur_y + 4), line, font=font, fill=(0, 0, 0, 145))
        draw.text((draw_x, cur_y), line, font=font, fill=fill)
        cur_y += step
    return cur_y


def _ensure_raqm() -> None:
    if not features.check("raqm"):
        raise RuntimeError(
            "Pillow does not have HarfBuzz/raqm support compiled in. "
            "Install libraqm/harfbuzz or a newer Pillow wheel for accurate Bengali shaping."
        )


def render_news_card(
    out_path: Path,
    niche: str,
    headline: str,
    body_text: str,
    bg_path: Optional[Path] = None,
) -> Path:
    """Render 1080x1350 (4:5) bold editorial Bangla photocard (PNG)."""
    _ensure_raqm()
    W, H = 1080, 1350
    theme = get_theme(niche)

    if bg_path:
        canvas = load_cover_background(bg_path, W, H)
    else:
        canvas = build_procedural_background(W, H, niche)
    canvas = apply_cinematic_overlay(canvas, strong_bottom=False)

    draw = ImageDraw.Draw(canvas)
    font_bold_path = find_bengali_font(bold=True)
    font_reg_path = find_bengali_font(bold=False)

    # Top accent bar & editorial frame border
    draw.rectangle((0, 0, W, 14), fill=(*theme["accent"], 255))
    pad = 84
    draw.rectangle((40, 40, W - 40, H - 40), outline=(255, 255, 255, 34), width=2)

    # Kicker pill
    kicker_font = ImageFont.truetype(font_bold_path, 32)
    kicker_text = theme["kicker"]
    kb = draw.textbbox((0, 0), kicker_text, font=kicker_font)
    pill_w = (kb[2] - kb[0]) + 48
    pill_h = 62
    pill_y = 106
    draw.rounded_rectangle((pad, pill_y, pad + pill_w, pill_y + pill_h), radius=10, fill=(*theme["accent"], 255))
    draw.text((pad + 24, pill_y + 10), kicker_text, font=kicker_font, fill=(255, 255, 255, 255))

    # Date stamp on the top right
    date_font = ImageFont.truetype(font_reg_path, 28)
    date_str = bangla_date(dt.date.today())
    db = draw.textbbox((0, 0), date_str, font=date_font)
    draw.text((W - pad - (db[2] - db[0]), pill_y + 14), date_str, font=date_font, fill=(*theme["muted"], 230))

    # Content card backdrop for razor-sharp readability
    max_text_w = W - pad * 2
    head_size = 78
    while head_size >= 54:
        head_font = ImageFont.truetype(font_bold_path, head_size)
        head_lines = wrap_bengali_text(draw, headline, head_font, max_text_w)
        if len(head_lines) <= 3:
            break
        head_size -= 6

    body_font = ImageFont.truetype(font_reg_path, 42)
    body_lines = wrap_bengali_text(draw, body_text, body_font, max_text_w)

    _, head_h = measure_text_block(draw, head_lines, head_font, 1.32)
    _, body_h = measure_text_block(draw, body_lines, body_font, 1.42)
    block_h = head_h + 44 + 6 + 38 + body_h
    start_y = max(320, int((H - block_h) * 0.56))

    # Vertical accent stripe beside headline
    draw.rectangle((pad - 26, start_y + 12, pad - 16, start_y + head_h - 6), fill=(*theme["accent"], 255))

    after_head_y = draw_text_lines(
        draw, head_lines, head_font, pad, start_y, (*theme["text"], 255), line_spacing=1.32
    )

    rule_y = after_head_y + 24
    draw.rectangle((pad, rule_y, pad + 220, rule_y + 6), fill=(*theme["accent"], 255))
    draw.rectangle((pad + 234, rule_y + 2, W - pad, rule_y + 4), fill=(255, 255, 255, 58))

    draw_text_lines(
        draw, body_lines, body_font, pad, rule_y + 42, (*theme["muted"], 250), line_spacing=1.42
    )

    # Bottom footer bar
    footer_y = H - 124
    draw.line((pad, footer_y, W - pad, footer_y), fill=(255, 255, 255, 44), width=2)
    footer_font = ImageFont.truetype(find_latin_font(bold=True), 24)
    draw.text((pad, footer_y + 26), "AUTO VIDEO STUDIO", font=footer_font, fill=(*theme["accent_soft"], 230))
    niche_label = slugify(niche).upper()
    nb = draw.textbbox((0, 0), niche_label, font=footer_font)
    draw.text((W - pad - (nb[2] - nb[0]), footer_y + 26), niche_label, font=footer_font, fill=(*theme["muted"], 200))

    canvas.convert("RGB").save(out_path, "PNG", optimize=True)
    return out_path


def render_reel_layers(
    bg_out: Path,
    overlay_out: Path,
    niche: str,
    fmt: str,
    headline: str,
    body_text: str,
    bg_path: Optional[Path] = None,
) -> tuple[Path, Path]:
    """Render supersampled background (for smooth Ken Burns) + transparent 1080x1920 text overlay."""
    _ensure_raqm()
    W, H = 1080, 1920
    # Supersampled background (1.25x) avoids pixelation during zoompan
    BG_W, BG_H = 1350, 2400
    theme = get_theme(niche)

    if bg_path:
        bg_img = load_cover_background(bg_path, BG_W, BG_H)
    else:
        bg_img = build_procedural_background(BG_W, BG_H, niche)
    bg_img.convert("RGB").save(bg_out, "PNG")

    # Transparent overlay containing dark cinematic scrim + locked sharp Bengali text
    overlay = apply_cinematic_overlay(Image.new("RGBA", (W, H), (0, 0, 0, 0)), strong_bottom=True)
    draw = ImageDraw.Draw(overlay)
    font_bold_path = find_bengali_font(bold=True)
    font_reg_path = find_bengali_font(bold=False)

    # Safe margins for YouTube Shorts / Instagram Reels / TikTok UI chrome
    left_x = 86
    right_margin = 110
    max_text_w = W - left_x - right_margin

    # Top accent line & subtle kicker pill (below status bar / top UI chrome)
    draw.rectangle((0, 0, W, 10), fill=(*theme["accent"], 255))
    kicker_font = ImageFont.truetype(font_bold_path, 34)
    kicker_text = theme["kicker"]
    kb = draw.textbbox((0, 0), kicker_text, font=kicker_font)
    pill_w = (kb[2] - kb[0]) + 52
    pill_h = 64

    if fmt == "quote_reel":
        # Centered editorial quote composition
        head_size = 76
        while head_size >= 52:
            head_font = ImageFont.truetype(font_bold_path, head_size)
            head_lines = wrap_bengali_text(draw, headline, head_font, max_text_w - 20)
            if len(head_lines) <= 2:
                break
            head_size -= 6
        body_font = ImageFont.truetype(font_reg_path, 52)
        body_lines = wrap_bengali_text(draw, body_text, body_font, max_text_w - 20)

        _, head_h = measure_text_block(draw, head_lines, head_font, 1.32)
        _, body_h = measure_text_block(draw, body_lines, body_font, 1.48)

        quote_font = ImageFont.truetype(font_bold_path, 168)
        total_h = pill_h + 64 + 100 + head_h + 44 + body_h
        top_y = max(320, int((H - total_h) * 0.44))

        pill_x = (W - pill_w) // 2
        draw.rounded_rectangle((pill_x, top_y, pill_x + pill_w, top_y + pill_h), radius=32, fill=(*theme["accent"], 255))
        draw.text((pill_x + 26, top_y + 10), kicker_text, font=kicker_font, fill=(18, 16, 12, 255))

        qb = draw.textbbox((0, 0), "“", font=quote_font)
        q_x = (W - (qb[2] - qb[0])) // 2
        draw.text((q_x, top_y + pill_h + 18), "“", font=quote_font, fill=(*theme["accent"], 210))

        head_y = top_y + pill_h + 148
        after_head_y = draw_text_lines(
            draw, head_lines, head_font, left_x, head_y, (*theme["accent_soft"], 255),
            line_spacing=1.32, align="center", box_width=max_text_w,
        )
        draw.rectangle((W // 2 - 90, after_head_y + 18, W // 2 + 90, after_head_y + 24), fill=(*theme["accent"], 240))
        draw_text_lines(
            draw, body_lines, body_font, left_x, after_head_y + 62, (*theme["text"], 255),
            line_spacing=1.48, align="center", box_width=max_text_w,
        )
    else:
        # Story Reel: left-aligned documentary layout inside vertical safe zones
        pill_y = 250
        draw.rounded_rectangle((left_x, pill_y, left_x + pill_w, pill_y + pill_h), radius=10, fill=(*theme["accent"], 255))
        draw.text((left_x + 26, pill_y + 10), kicker_text, font=kicker_font, fill=(16, 18, 22, 255))

        date_font = ImageFont.truetype(font_reg_path, 28)
        date_str = bangla_date(dt.date.today())
        db = draw.textbbox((0, 0), date_str, font=date_font)
        draw.text((W - right_margin - (db[2] - db[0]), pill_y + 16), date_str, font=date_font, fill=(*theme["muted"], 220))

        # Headline & body in lower-middle safe zone (leaves upper art visible & bottom UI clear)
        head_size = 86
        while head_size >= 58:
            head_font = ImageFont.truetype(font_bold_path, head_size)
            head_lines = wrap_bengali_text(draw, headline, head_font, max_text_w)
            if len(head_lines) <= 3:
                break
            head_size -= 6

        body_font = ImageFont.truetype(font_reg_path, 46)
        body_lines = wrap_bengali_text(draw, body_text, body_font, max_text_w)

        _, head_h = measure_text_block(draw, head_lines, head_font, 1.32)
        _, body_h = measure_text_block(draw, body_lines, body_font, 1.46)
        block_h = head_h + 44 + 6 + 38 + body_h
        # Keep bottom edge above ~1460px to clear TikTok/Reels/Shorts caption area
        bottom_safe = 1480
        start_y = max(620, bottom_safe - block_h)

        # Crisp subtle frosted panel behind text for ultra-high readability on any photo
        panel_pad_x = 34
        panel_pad_y = 38
        draw.rounded_rectangle(
            (
                left_x - panel_pad_x,
                start_y - panel_pad_y,
                left_x + max_text_w + panel_pad_x,
                start_y + block_h + panel_pad_y,
            ),
            radius=22,
            fill=(10, 14, 22, 148),
            outline=(255, 255, 255, 42),
            width=2,
        )

        # Bold accent left bar on headline
        draw.rectangle((left_x - 2, start_y + 10, left_x + 8, start_y + head_h - 4), fill=(*theme["accent"], 255))

        after_head_y = draw_text_lines(
            draw, head_lines, head_font, left_x + 28, start_y, (*theme["text"], 255), line_spacing=1.32
        )
        rule_y = after_head_y + 22
        draw.rectangle((left_x + 28, rule_y, left_x + 230, rule_y + 6), fill=(*theme["accent"], 255))

        draw_text_lines(
            draw, body_lines, body_font, left_x + 28, rule_y + 40, (*theme["muted"], 255), line_spacing=1.46
        )

    # Subtle bottom branding label inside safe zone
    brand_font = ImageFont.truetype(find_latin_font(bold=True), 24)
    brand_text = f"AUTO VIDEO STUDIO  •  {slugify(niche).upper()}"
    bb = draw.textbbox((0, 0), brand_text, font=brand_font)
    bx = (W - (bb[2] - bb[0])) // 2
    draw.text((bx, 1612), brand_text, font=brand_font, fill=(*theme["muted"], 215))

    overlay.save(overlay_out, "PNG")
    return bg_out, overlay_out


# ---------------------------------------------------------------------------
# Voiceover & audio mixing (edge-tts + FFmpeg)
# ---------------------------------------------------------------------------

async def _synthesize_edge_tts(text: str, voice: str, out_mp3: Path) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice)
    await communicate.save(str(out_mp3))


def build_spoken_text(headline: str, body_text: str) -> str:
    h = headline.strip().rstrip("।.")
    b = body_text.strip()
    if h and b:
        return f"{h}। {b}"
    return h or b


def generate_voiceover(headline: str, body_text: str, gender: str, out_mp3: Path) -> float:
    voice = VOICES.get(gender.strip().lower(), VOICES["female"])
    spoken = build_spoken_text(headline, body_text)
    print(f"[TTS] Voice: {voice} | Text: {spoken}")
    asyncio.run(_synthesize_edge_tts(spoken, voice, out_mp3))
    if not out_mp3.is_file() or out_mp3.stat().st_size == 0:
        raise RuntimeError("edge-tts returned an empty audio file.")
    return probe_duration(out_mp3)


def build_audio_track(
    out_m4a: Path,
    voice_mp3: Optional[Path],
    music_path: Optional[Path],
    duration: float,
) -> None:
    """Create mastered 48kHz stereo AAC audio matching exact target duration."""
    fade_out_len = min(1.2, duration * 0.25)
    fade_out_start = max(0.0, duration - fade_out_len)

    if voice_mp3 is not None and music_path is not None:
        # Voiceover + looped BGM at 15% volume with subtle sidechain ducking
        print(f"[Audio] Mixing voiceover + music ({music_path.name}) at 15% volume -> {duration:.2f}s")
        fc = (
            f"[0:a]aresample=48000,highpass=f=80,adelay=400|400,"
            f"apad=whole_dur={duration:.3f},atrim=0:{duration:.3f},asplit=2[vo_mix][vo_sc];"
            f"[1:a]aresample=48000,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
            f"volume=0.15,afade=t=in:st=0:d=0.500,afade=t=out:st={fade_out_start:.3f}:d={fade_out_len:.3f}[bgm];"
            f"[bgm][vo_sc]sidechaincompress=threshold=0.025:ratio=4:attack=25:release=300:makeup=1[bgm_duck];"
            f"[vo_mix][bgm_duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"loudnorm=I=-14:TP=-1.0:LRA=11[out]"
        )
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(voice_mp3),
            "-stream_loop", "-1", "-i", str(music_path),
            "-filter_complex", fc,
            "-map", "[out]",
            "-t", f"{duration:.3f}",
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
            str(out_m4a),
        ])
    elif voice_mp3 is not None:
        # Voiceover only (no music file in content/music/ yet)
        print(f"[Audio] Voiceover only (no music found in content/music/) -> {duration:.2f}s")
        af = (
            f"aresample=48000,highpass=f=80,adelay=400|400,"
            f"apad=whole_dur={duration:.3f},atrim=0:{duration:.3f},"
            f"loudnorm=I=-14:TP=-1.0:LRA=11"
        )
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(voice_mp3),
            "-af", af,
            "-t", f"{duration:.3f}",
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
            str(out_m4a),
        ])
    elif music_path is not None:
        # No voiceover: music at normal volume for full duration (default 8s)
        print(f"[Audio] Music only ({music_path.name}) at normal volume -> {duration:.2f}s")
        af = (
            f"aresample=48000,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d=0.500,afade=t=out:st={fade_out_start:.3f}:d={fade_out_len:.3f},"
            f"loudnorm=I=-14:TP=-1.0:LRA=11"
        )
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-stream_loop", "-1", "-i", str(music_path),
            "-af", af,
            "-t", f"{duration:.3f}",
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
            str(out_m4a),
        ])
    else:
        # No voiceover and no music file: clean silent stereo track
        print(f"[Audio] Silent stereo track (no voiceover and no music file yet) -> {duration:.2f}s")
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", f"{duration:.3f}",
            "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000",
            str(out_m4a),
        ])


# ---------------------------------------------------------------------------
# Video assembly (Ken Burns zoom + sharp locked overlay + progress bar)
# ---------------------------------------------------------------------------

def render_reel_video(
    bg_png: Path,
    overlay_png: Path,
    audio_m4a: Path,
    out_mp4: Path,
    duration: float,
    accent_rgb: tuple[int, int, int],
    fps: int = 30,
) -> Path:
    total_frames = max(1, int(round(duration * fps)))
    accent_hex = "0x%02X%02X%02X" % accent_rgb
    # Smooth zoom-in 1.00x -> 1.12x on supersampled background, downscaled cleanly to 1080x1920
    zoom_step = 0.12 / max(1, total_frames - 1)
    # Animated bottom progress bar along safe zone y=1664
    bar_w = 900
    bar_x = (1080 - bar_w) // 2

    fc = (
        f"[0:v]zoompan=z='min(1.12,1.0+{zoom_step:.8f}*on)':"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={total_frames}:s=1080x1920:fps={fps},format=rgba[bg];"
        f"[1:v]format=rgba,fade=t=in:st=0:d=0.450:alpha=1[ov];"
        f"color=c={accent_hex}:s={bar_w}x6:r={fps}:d={duration:.3f},format=rgba,"
        f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='if(lte(X,{bar_w}*T/{duration:.3f}),242,0)'[pbar];"
        f"[bg][ov]overlay=0:0:eof_action=repeat,"
        f"drawbox=x={bar_x}:y=1666:w={bar_w}:h=6:color=white@0.22:t=fill[base];"
        f"[base][pbar]overlay=x={bar_x}:y=1666:eof_action=repeat,"
        f"format=yuv420p[v]"
    )

    run_cmd([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(bg_png),
        "-loop", "1", "-framerate", str(fps), "-i", str(overlay_png),
        "-i", str(audio_m4a),
        "-filter_complex", fc,
        "-map", "[v]",
        "-map", "2:a:0",
        "-t", f"{duration:.3f}",
        "-r", str(fps),
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(out_mp4),
    ])
    return out_mp4


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Multi-niche Bangla video and photocard studio.")
    p.add_argument("--niche", help="Content niche (e.g. news, storytelling, motivation)")
    p.add_argument("--format", dest="fmt", choices=["news_card", "story_reel", "quote_reel"], help="Output format")
    p.add_argument("--voiceover", choices=["yes", "no"], help="Enable Bangla edge-tts voiceover")
    p.add_argument("--voice_gender", choices=["male", "female"], default=None, help="Voice gender for edge-tts")
    p.add_argument("--headline", help="Main Bangla headline")
    p.add_argument("--body", dest="body_text", help="Supporting Bangla body text")
    p.add_argument("--bg", help="Optional custom background image path")
    p.add_argument("--music", help="Optional background music file path")
    p.add_argument("--duration", type=float, default=8.0, help="Reel duration when voiceover=no (default: 8s)")
    p.add_argument("--row", type=int, default=1, help="1-based row index from content/queue.csv (default: 1)")
    p.add_argument("--keep-queue", action="store_true", help="Do not move the processed row to content/used.csv")
    p.add_argument("--queue", default=str(DEFAULT_QUEUE), help="Path to queue.csv")
    p.add_argument("--used", default=str(DEFAULT_USED), help="Path to used.csv")
    p.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR), help="Output directory")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    check_binary("ffmpeg")
    check_binary("ffprobe")

    queue_path = Path(args.queue)
    used_path = Path(args.used)
    output_dir = Path(args.output_dir)

    cli_mode = any([args.headline, args.body_text])
    row_idx: Optional[int] = None

    if cli_mode:
        niche = args.niche or "storytelling"
        fmt = args.fmt or "story_reel"
        voiceover = (args.voiceover or "no").lower()
        voice_gender = (args.voice_gender or "female").lower()
        headline = args.headline or ""
        body_text = args.body_text or ""
        if not headline and not body_text:
            raise SystemExit("CLI mode requires --headline and/or --body.")
    else:
        rows = read_queue(queue_path)
        if not rows:
            print(f"[Queue] {queue_path} is empty. Nothing to generate.")
            return 0
        row_idx = args.row - 1
        if row_idx < 0 or row_idx >= len(rows):
            raise SystemExit(f"Requested --row {args.row} is out of range (1..{len(rows)}).")
        row = rows[row_idx]
        niche = args.niche or row["niche"] or "storytelling"
        fmt = args.fmt or row["format"] or "story_reel"
        voiceover = (args.voiceover or row["voiceover"] or "no").strip().lower()
        voice_gender = (args.voice_gender or row["voice_gender"] or "female").strip().lower()
        headline = row["headline"]
        body_text = row["body_text"]

    if fmt not in {"news_card", "story_reel", "quote_reel"}:
        raise SystemExit(f"Unsupported format: {fmt}")
    if voiceover not in {"yes", "no"}:
        voiceover = "yes" if voiceover in {"true", "1", "y"} else "no"
    if voice_gender not in {"male", "female"}:
        voice_gender = "female"

    bg_path = pick_background(DEFAULT_BG_DIR, niche, args.bg)
    music_path = pick_music(DEFAULT_MUSIC_DIR, args.music)
    theme = get_theme(niche)

    print(f"[Studio] niche={niche} | format={fmt} | voiceover={voiceover} | voice_gender={voice_gender}")
    if bg_path:
        print(f"[Studio] Using custom background: {bg_path}")

    if fmt == "news_card":
        out_path = next_output_path(output_dir, niche, fmt, ".png")
        render_news_card(out_path, niche, headline, body_text, bg_path=bg_path)
        print(f"[Done] Saved photocard: {out_path}")
    else:
        out_path = next_output_path(output_dir, niche, fmt, ".mp4")
        with tempfile.TemporaryDirectory(prefix="auto_video_studio_") as tmpdir:
            tmp = Path(tmpdir)
            voice_mp3: Optional[Path] = None
            if voiceover == "yes":
                voice_mp3 = tmp / "voice.mp3"
                vo_dur = generate_voiceover(headline, body_text, voice_gender, voice_mp3)
                duration = max(3.0, round(vo_dur + 1.0, 2))  # 0.4s lead + 0.6s tail breathing room
                print(f"[TTS] Raw voiceover duration: {vo_dur:.2f}s -> Reel duration: {duration:.2f}s")
            else:
                duration = max(1.0, float(args.duration))

            audio_m4a = tmp / "audio_master.m4a"
            build_audio_track(audio_m4a, voice_mp3, music_path, duration)

            bg_png = tmp / "bg.png"
            overlay_png = tmp / "overlay.png"
            render_reel_layers(bg_png, overlay_png, niche, fmt, headline, body_text, bg_path=bg_path)

            render_reel_video(
                bg_png=bg_png,
                overlay_png=overlay_png,
                audio_m4a=audio_m4a,
                out_mp4=out_path,
                duration=duration,
                accent_rgb=theme["accent"],
            )
        print(f"[Done] Saved reel: {out_path}")

    if row_idx is not None and not args.keep_queue:
        move_row_to_used(queue_path, used_path, row_idx)
        print(f"[Queue] Moved row {args.row} from {queue_path} to {used_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
