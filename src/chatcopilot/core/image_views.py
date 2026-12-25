"""Raster views for model input and explicit, original-coordinate image operations."""
from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
import math
from typing import Iterator

from PIL import Image, ImageOps

from chatcopilot.core.image_content import (
    ImageContentError, SUPPORTED_IMAGE_MEDIA_TYPES, ValidatedImage, validate_image_bytes,
)

PREVIEW_EDGE = 1280
PREVIEW_BYTES = 512 * 1024


def open_validated_image(source: ValidatedImage) -> Image.Image:
    """Use only the decoder selected by the validated file header."""
    if source.media_type not in SUPPORTED_IMAGE_MEDIA_TYPES:
        raise ImageContentError("不支持的图片格式")
    decoder = source.media_type.removeprefix("image/").upper()
    return Image.open(BytesIO(source.data), formats=(decoder,))


@contextmanager
def oriented_pixels(source: ValidatedImage) -> Iterator[Image.Image]:
    """Decode frame zero and apply EXIF once. Coordinates refer to this oriented frame."""
    with open_validated_image(source) as original:
        # Pillow warns before its higher hard cutoff. Enforce its normal pixel budget
        # before allocating an RGB(A) working copy for locally supplied attachments.
        if Image.MAX_IMAGE_PIXELS and original.width * original.height > Image.MAX_IMAGE_PIXELS:
            raise ImageContentError("图片像素数超过可解码范围")
        ImageOps.exif_transpose(original, in_place=True)
        mode = "RGBA" if original.has_transparency_data else "RGB"
        if original.mode == mode:
            yield original
        else:
            with original.convert(mode) as pixels:
                yield pixels


def encode_png(image: Image.Image) -> ValidatedImage:
    output = BytesIO()
    image.save(output, format="PNG")
    return validate_image_bytes(output.getvalue(), declared_media_type="image/png")


def preview_pixels(image: Image.Image, *, photographic: bool = False) -> ValidatedImage:
    view = image.copy()
    try:
        view.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE), Image.Resampling.LANCZOS)
        while True:
            output = BytesIO()
            fmt = "JPEG" if photographic and view.mode == "RGB" else "PNG"
            view.save(output, format=fmt, **({"quality": 88} if fmt == "JPEG" else {}))
            data = output.getvalue()
            if len(data) <= PREVIEW_BYTES:
                return validate_image_bytes(data)
            scale = min(0.9, math.sqrt(PREVIEW_BYTES / len(data)))
            resized = view.resize((max(1, int(view.width * scale)), max(1, int(view.height * scale))),
                                  Image.Resampling.LANCZOS)
            view.close()
            view = resized
    finally:
        view.close()


def model_preview(source: ValidatedImage) -> ValidatedImage:
    try:
        return _model_preview(source)
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ImageContentError("图片无法解码或像素数过大，请重新导出图片后再试") from exc


def _model_preview(source: ValidatedImage) -> ValidatedImage:
    with open_validated_image(source) as header:
        unchanged = (source.media_type in {"image/png", "image/jpeg"}
                     and max(header.size) <= PREVIEW_EDGE and source.size_bytes <= PREVIEW_BYTES
                     and header.getexif().get(274, 1) == 1 and not getattr(header, "is_animated", False))
        if unchanged:
            header.load()
            return source
    with oriented_pixels(source) as image:
        return preview_pixels(image, photographic=source.media_type == "image/jpeg")


def checked_box(value: list[int], size: tuple[int, int]) -> tuple[int, int, int, int]:
    left, top, right, bottom = value
    if not (0 <= left < right <= size[0] and 0 <= top < bottom <= size[1]):
        raise ValueError(f"区域必须落在原图 {size[0]} × {size[1]} 像素内")
    return left, top, right, bottom
