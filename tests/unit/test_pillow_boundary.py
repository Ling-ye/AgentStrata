"""Keep GHSA-rr9w-vmjp-9cg9 out of the host and plugin image paths."""
from __future__ import annotations

import ast
from dataclasses import replace
from io import BytesIO
import os
from pathlib import Path
import stat
import subprocess

import pytest
from PIL import Image

from chatcopilot.core.image_content import ImageContentError, validate_image_bytes
from chatcopilot.core.image_views import model_preview, oriented_pixels
from integrations.live2d_generator.agentstrata_live2d.repository import image_info
from integrations.live2d_generator.agentstrata_live2d.types import GenerationError


def _runtime_sources(root: Path) -> list[str]:
    def listed(*options: str) -> set[str]:
        output = subprocess.check_output(
            ["git", "ls-files", "-z", *options, "--", "src/*.py", "integrations/*.py"], cwd=root,
        )
        return {os.fsdecode(name) for name in output.split(b"\0") if name}

    # Exclude only Git-confirmed deletions. A read failure must not silently pass the check.
    tracked = listed("--cached") - listed("--deleted")
    assert "src/chatcopilot/core/image_views.py" in tracked
    return sorted(tracked | listed("--others", "--exclude-standard"))


def _check_image_math(root: Path):
    for name in _runtime_sources(root):
        path = root / name
        assert stat.S_ISREG(path.lstat().st_mode), name
        source = path.read_text(encoding="utf-8-sig")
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


def test_runtime_sources_do_not_depend_on_pillow_image_math():
    _check_image_math(Path(__file__).resolve().parents[2])


def test_pillow_boundary_checks_worktree_sources(tmp_path, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    required = "src/chatcopilot/core/image_views.py"
    deleted = "src/obsolete.py"
    (tmp_path / required).parent.mkdir(parents=True)
    (tmp_path / required).touch()
    (tmp_path / deleted).touch()
    subprocess.run(["git", "add", "-f", "--", required, deleted], cwd=tmp_path, check=True)
    (tmp_path / deleted).unlink()
    (tmp_path / ".gitignore").write_text("ignored.py\nimage_views.py\n", encoding="utf-8")
    (tmp_path / "src/ignored.py").touch()
    (tmp_path / "outside.py").touch()

    host = "src/new.py"
    plugin = "integrations/示例/new module.py"
    (tmp_path / plugin).parent.mkdir(parents=True)
    for name in (host, plugin):
        (tmp_path / name).touch()
    assert _runtime_sources(tmp_path) == sorted([required, host, plugin])
    _check_image_math(tmp_path)

    for name, code in (
        (host, "from PIL import ImageMath"),
        (plugin, "PIL._imagingmath"),
        (required, 'module = "PIL.ImageMath"'),
    ):
        path = tmp_path / name
        path.write_text(code, encoding="utf-8-sig")
        with pytest.raises(AssertionError) as exc:
            _check_image_math(tmp_path)
        assert f"{name}:1" in str(exc.value)
        path.write_bytes(b"")

    (tmp_path / host).write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        _check_image_math(tmp_path)

    (tmp_path / required).unlink()
    with pytest.raises(AssertionError):
        _runtime_sources(tmp_path)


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
