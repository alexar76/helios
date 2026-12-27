"""Subtitle generation and burn-in."""

from __future__ import annotations

import subprocess
from pathlib import Path

from helios.renderer import format as fmt


def srt_time(sec: float) -> str:
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int(round((sec - int(sec)) * 1000))
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(entries: list[tuple[float, float, str]]) -> str:
    lines: list[str] = []
    for i, (start, end, text) in enumerate(entries, 1):
        lines += [str(i), f"{srt_time(start)} --> {srt_time(end)}", text, ""]
    return "\n".join(lines)


def _caption_max_w() -> int:
    if fmt.FORMAT != "shorts":
        return fmt.W - 80
    from helios.renderer.still_pipeline import text_safe_rect

    _x, _y, max_w, _h = text_safe_rect((fmt.W, fmt.H))
    return max_w


def _caption_overlay_y() -> int:
    """Sit above YouTube Shorts title chrome so the bar is not covered."""
    if fmt.FORMAT != "shorts":
        return fmt.H - fmt.caption_bar_h()
    from helios.renderer.still_pipeline import text_safe_rect

    _x, y0, _w, max_h = text_safe_rect((fmt.W, fmt.H))
    return y0 + max_h - fmt.caption_bar_h()


# The worker runs on Linux: with the macOS path alone every caption there fell back to Pillow's 10-pixel bitmap font
# (seen 2026-12-26, unreadable on a phone).
CAPTION_FONTS = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def _caption_font(size: int):
    from PIL import ImageFont

    for path in CAPTION_FONTS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def make_caption_png(text: str, out_png: Path) -> None:
    from PIL import Image, ImageDraw

    bar_h = fmt.caption_bar_h()
    img = Image.new("RGBA", (fmt.W, bar_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, fmt.W, bar_h), fill=(11, 14, 23, 210))
    font_size = 44 if fmt.FORMAT == "shorts" else 38
    line_step = 50 if fmt.FORMAT == "shorts" else 44
    max_lines = 3 if fmt.FORMAT == "shorts" else 2
    font = _caption_font(font_size)
    max_w = _caption_max_w()
    words = text.split()
    lines, cur = [], []
    for w in words:
        cur.append(w)
        probe = " ".join(cur)
        bbox = draw.textbbox((0, 0), probe, font=font)
        if bbox[2] - bbox[0] > max_w:
            if len(cur) > 1:
                cur.pop()
                lines.append(" ".join(cur))
                cur = [w]
            else:
                lines.append(probe)
                cur = []
    if cur:
        lines.append(" ".join(cur))
    lines = lines[:max_lines]
    y = (bar_h - line_step * len(lines)) // 2
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((fmt.W - tw) // 2, y), line, fill=(255, 255, 255, 255), font=font)
        y += line_step
    img.save(out_png)


def overlay_caption(video: Path, caption: str, out: Path) -> None:
    cap_png = video.with_name(video.stem + "_cap.png")
    make_caption_png(caption, cap_png)
    bar_h = fmt.caption_bar_h()
    y = _caption_overlay_y()
    cmd = [
        "ffmpeg", "-y", "-i", str(video), "-i", str(cap_png),
        "-filter_complex",
        f"[1:v]scale={fmt.W}:{bar_h}[cap];[0:v][cap]overlay=0:{y}:format=auto",
        "-c:a", "copy", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
