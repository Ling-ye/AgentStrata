"""Map between a bounded preview, its oriented source and physical display pixels."""
from __future__ import annotations

from chatcopilot.core.image_views import PREVIEW_EDGE


def image_section(size: tuple[int, int], selected: int | str | None):
    width, height = size
    vertical = height >= width
    extent = max(size)
    span = min(extent, PREVIEW_EDGE)
    step = PREVIEW_EDGE - PREVIEW_EDGE // 8
    count = 1 + (extent - span + step - 1) // step
    index = count if selected == "last" else selected
    layout = {"axis": "y" if vertical else "x", "count": count}
    if index is None:
        return (0, 0, width, height), layout
    if type(index) is not int or not 1 <= index <= count:
        raise ValueError(f"分段序号须在 1 到 {count} 之间")
    start = (index - 1) * (extent - span) // (count - 1) if count > 1 else 0
    box = (0, start, width, start + span) if vertical else (start, 0, start + span, height)
    return box, {**layout, "index": index}


def map_pixel(point, size, box):
    """Map pixel centres, including scaled captures and negative monitor origins."""
    x, y = point
    width, height = size
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError("指定点超出该预览的像素范围")
    left, top, right, bottom = box
    return [left + (2 * x + 1) * (right - left) // (2 * width),
            top + (2 * y + 1) * (bottom - top) // (2 * height)]
