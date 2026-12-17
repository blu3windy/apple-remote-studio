from __future__ import annotations

import shutil
from pathlib import Path
from PIL import Image, ImageDraw

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
ROOT_CANONICAL_ICO = BASE_DIR / "ipad_remote.ico"


def _render_master_icon() -> Image.Image:
    """Fallback renderer matching the canonical dark squircle + cyan border + device + green touch icon."""
    S = 1024
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer dark navy squircle with bright sky-blue border
    draw.rounded_rectangle([40, 40, S - 40, S - 40], radius=220, fill=(15, 23, 42, 255), outline=(56, 189, 248, 255), width=32)

    # Centered device bezel + teal screen
    draw.rounded_rectangle([168, 248, 856, 776], radius=80, fill=(22, 32, 48, 255), outline=(226, 232, 240, 255), width=28)
    draw.rounded_rectangle([232, 304, 792, 720], radius=44, fill=(14, 116, 144, 255))

    # Side home/camera dot
    draw.ellipse([804, 492, 844, 532], fill=(148, 163, 184, 255))

    # Glowing white ring + green center touch dot
    cx, cy = 512, 512
    draw.ellipse([cx - 98, cy - 98, cx + 98, cy + 98], outline=(241, 245, 249, 255), width=26)
    draw.ellipse([cx - 42, cy - 42, cx + 42, cy + 42], fill=(52, 211, 153, 255))

    return img


def render_icon_image(size: int = 1024) -> Image.Image:
    """Return crisp RGBA icon image scaled to requested square size."""
    img = _render_master_icon()
    if size != img.width:
        return img.resize((size, size), Image.Resampling.LANCZOS)
    return img


def ensure_icon(icon_path: Path, force: bool = False) -> Path:
    """Ensure identical canonical icon (ICO + 64px PNG header logo) across Bridge and Use machines."""
    icon_path.parent.mkdir(parents=True, exist_ok=True)
    png_path = icon_path.with_suffix(".png")

    if ROOT_CANONICAL_ICO.exists():
        if force or not icon_path.exists() or icon_path.read_bytes() != ROOT_CANONICAL_ICO.read_bytes():
            if icon_path.resolve() != ROOT_CANONICAL_ICO.resolve():
                shutil.copy2(ROOT_CANONICAL_ICO, icon_path)
        if force or not png_path.exists():
            with Image.open(icon_path) as im:
                im.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS).save(png_path, format="PNG")
        return icon_path

    if not force and icon_path.exists() and png_path.exists():
        return icon_path

    master = _render_master_icon()
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
    master.resize((256, 256), Image.Resampling.LANCZOS).save(icon_path, format="ICO", sizes=sizes)
    master.resize((64, 64), Image.Resampling.LANCZOS).save(png_path, format="PNG")
    return icon_path


if __name__ == "__main__":
    p = ensure_icon(APP_DIR / "ipad_remote.ico", force=True)
    print("Icon ready:", p)
