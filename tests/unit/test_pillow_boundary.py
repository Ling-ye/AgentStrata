"""Keep GHSA-rr9w-vmjp-9cg9 out of the host and plugin image paths."""
from __future__ import annotations

import ast
from dataclasses import replace
from io import BytesIO
from pathlib import Path
import subprocess

import pytest
from PIL import Image

from chatcopilot.core.image_content import ImageContentError, validate_image_bytes
from chatcopilot.core.image_views import model_preview, oriented_pixels
from integrations.live2d_generator.agentstrata_live2d.repository import image_info
from integrations.live2d_generator.agentstrata_live2d.types import GenerationError


def test_runtime_sources_do_not_depend_on_pillow_image_math():
    root = Path(__file__).resolve().parents[2]
    files = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "src/*.py", "integrations/*.py"], cwd=root,
    ).decode().strip("\0").split("\0")
    assert "src/chatcopilot/core/image_views.py" in files
    for name in files:
        source = (root / name).read_text(encoding="utf-8-sig")
        for module in ("ImageMath", "_imagingmath"):
            if module not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    assert module not in ast.unparse(node), f"{name}:{node.lineno}"
                if isinstance(node, ast.Attribute):
                    assert node.attr != module, f"{name}:{node.lineno}"
                if isinstance(node, ast.Constant):
                    assert node.value != f"PIL.{module}", f"{name}:{node.lineno}"


def _image(fmt: str) -> bytes:
    data = BytesIO()
    with Image.new("RGB", (4, 3), "blue") as image:
        image.save(data, format=fmt)
    return data.getvalue()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP", "GIF"])
def test_admitted_formats_still_decode(fmt, tmp_path):
    source = validate_image_bytes(_image(fmt))
    with oriented_pixels(source) as image:
        assert image.size == (4, 3)
    assert model_preview(source).media_type in {"image/png", "image/jpeg"}
    if fmt != "GIF":
        path = tmp_path / "art"
        path.write_bytes(source.data)
        assert image_info(path) == (4, 3)


def test_unexpected_decoder_is_not_invoked(monkeypatch, tmp_path):
    data = _image("TIFF")
    original = validate_image_bytes(_image("PNG"))
    Image.init()
    monkeypatch.setitem(Image.OPEN, "TIFF", (lambda *_: pytest.fail("TIFF decoder invoked"), None))
    with pytest.raises(ImageContentError):
        model_preview(replace(original, data=data))
    path = tmp_path / "art.png"
    path.write_bytes(data)
    with pytest.raises(GenerationError):
        image_info(path)
