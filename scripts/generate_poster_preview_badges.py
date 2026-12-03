"""Generate the bundled preview labels. Run with Pillow when the badge style changes."""

from pathlib import Path
import sys

from PIL import ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.bin import cover_images


def main():
    directory = ROOT / "app" / "www" / "poster-labels"
    for name, label in (
        ("external", "外挂中文"), ("embedded", "内嵌中文"),
        ("4k", "4K"), ("1080p", "1080P"), ("year", "2025"),
    ):
        badge, = cover_images.poster_badges(1024, 1454, [(label, "top_left")])
        font = ImageFont.truetype(str(cover_images.POSTER_LABEL_FONT), badge.font_size)
        cover_images.render_poster_badge(badge, font).save(directory / f"preview-badge-{name}.png")


if __name__ == "__main__":
    main()
