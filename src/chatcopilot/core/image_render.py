"""Fixed local raster templates for annotated images and text cards."""
from __future__ import annotations

import os
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

from chatcopilot.core.image_views import checked_box


def _font(size: int, text: str):
    windows = Path(os.environ.get("WINDIR", "/mnt/c/Windows")) / "Fonts"
    for path in ("NotoSansCJK-Regular.ttc", "SourceHanSansSC-Regular.otf", str(windows / "msyh.ttc"),
                 str(windows / "simsun.ttc"), "/System/Library/Fonts/PingFang.ttc"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    if any(ord(ch) > 127 for ch in text):
        raise ValueError("请在部署机安装 Noto Sans CJK 字体，以渲染中文或其他非 ASCII 文字")
    return ImageFont.load_default(size=size)


def annotate(image: Image.Image, marks: list[dict]) -> None:
    draw = ImageDraw.Draw(image)
    width = max(2, min(12, round(min(image.size) / 240)))
    font = _font(max(14, min(44, width * 5)), "".join(mark.get("label", "") for mark in marks))
    for index, mark in enumerate(marks, start=1):
        left, top, right, bottom = checked_box(mark["box"], image.size)
        draw.rectangle((left, top, right - 1, bottom - 1), outline="#e84436", width=width)
        label = mark.get("label") or str(index)
        x0, y0, x1, y1 = draw.textbbox((0, 0), label, font=font)
        w, h = x1 - x0 + 8, y1 - y0 + 6
        if w > image.width or h > image.height:
            raise ValueError("标注文字超出画布，请缩短标签或只使用编号")
        x = max(0, min(left, image.width - w))
        y = top - h if top >= h else min(top + width, max(0, image.height - h))
        draw.rectangle((x, y, x + w - 1, y + h - 1), fill="#a52920")
        draw.text((x + 4 - x0, y + 3 - y0), label, font=font, fill="white")


def _wrap(text: str, font, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        if not paragraph:
            lines.append("")
        while paragraph:
            # Find a fitting prefix; this also handles long CJK lines and unbroken URLs.
            lo, hi = 1, len(paragraph)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if font.getlength(paragraph[:mid]) <= width:
                    lo = mid
                else:
                    hi = mid - 1
            lines.append(paragraph[:lo])
            paragraph = paragraph[lo:]
    return lines


def text_card(title: str, rows: list[dict]) -> Image.Image:
    width, margin = 960, 36
    content = title + "".join(row["label"] + row["value"] for row in rows)
    title_font, body_font = _font(34, content), _font(25, content)
    title_lines = _wrap(title, title_font, width - 2 * margin)
    items = [(_wrap(row["label"], body_font, 250), _wrap(row["value"], body_font, 610)) for row in rows]
    top = margin + len(title_lines) * 52 + 20
    height = top + sum(max(len(a), len(b)) * 39 + 26 for a, b in items) + margin
    if height > 8192:
        raise ValueError("卡片超过 8192 像素高，请拆分内容后生成")
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(title_lines):
        draw.text((margin, margin + i * 52), line, font=title_font, fill="#14283b")
    for labels, values in items:
        draw.line((margin, top, width - margin, top), fill="#cbd5dc", width=1)
        for x, lines, color in ((margin, labels, "#425b6e"), (312, values, "#14283b")):
            for i, line in enumerate(lines):
                draw.text((x, top + 10 + 39 * i), line, font=body_font, fill=color)
        top += max(len(labels), len(values)) * 39 + 26
    return image
