"""100% Free High-CTR YouTube Thumbnail Generator using Pillow."""

from __future__ import annotations

import os
import textwrap
from io import BytesIO
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageEnhance, ImageFont

from agents.image_fetcher import fetch_real_image_bytes


def _load_bold_font(size: int) -> ImageFont.ImageFont:
    candidates = [
        "C:\\Windows\\Fonts\\impact.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",
        "C:\\Windows\\Fonts\\segoeuib.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def create_viral_thumbnail(
    headline: str,
    out_path: Path,
    bg_image_path: Optional[Path] = None,
    badge_text: str = "BREAKING",
) -> Path:
    """Render a bold 1280x720 YouTube thumbnail with high-contrast text and accent badge."""
    width, height = 1280, 720

    if bg_image_path and Path(bg_image_path).exists():
        base = Image.open(bg_image_path).convert("RGB").resize((width, height), Image.LANCZOS)
        base = ImageEnhance.Contrast(base).enhance(1.18)
        base = ImageEnhance.Color(base).enhance(1.15)
    else:
        img_bytes, _ = fetch_real_image_bytes(headline=headline, orientation="landscape")
        base = Image.open(BytesIO(img_bytes)).convert("RGB").resize((width, height), Image.LANCZOS)
        base = ImageEnhance.Contrast(base).enhance(1.18)
        base = ImageEnhance.Color(base).enhance(1.15)

    # Dark vignette overlay on left/bottom for bold text pop
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay)
    ov_draw.rectangle([(0, 0), (width, height)], fill=(10, 10, 18, 95))
    ov_draw.rectangle([(0, height - 300), (width, height)], fill=(8, 8, 14, 185))

    # Red border frame
    ov_draw.rectangle([(0, 0), (width - 1, height - 1)], outline=(235, 20, 40, 255), width=12)

    # Top-left breaking badge
    font_badge = _load_bold_font(34)
    badge = badge_text.upper()[:18]
    ov_draw.rounded_rectangle([(44, 38), (320, 104)], radius=10, fill=(235, 16, 36, 255))
    ov_draw.text((66, 52), badge, font=font_badge, fill=(255, 255, 255, 255))

    # Headline text (3-6 bold words max for mobile legibility)
    clean_words = headline.replace("#Shorts", "").strip().split()
    short_hook = " ".join(clean_words[:8]).upper()
    wrapped = textwrap.wrap(short_hook, width=20)[:3]

    font_main = _load_bold_font(74)
    y_pos = height - 265
    for idx, line in enumerate(wrapped):
        color = (255, 215, 0, 255) if idx == 0 else (255, 255, 255, 255)
        ov_draw.text((52, y_pos + 4), line, font=font_main, fill=(0, 0, 0, 255))
        ov_draw.text((48, y_pos), line, font=font_main, fill=color)
        y_pos += 82

    composed = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    composed.save(out_path, format="JPEG", quality=92, optimize=True)
    return out_path
