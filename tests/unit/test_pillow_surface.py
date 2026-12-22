"""The Pillow surface this service uses, which the audit exception relies on.

`security.yml` ignores GHSA-rr9w-vmjp-9cg9 (owner, 2026-12-22) only because
nothing here reaches Pillow's `ImageMath`, where that advisory lives. This
fails the moment any module imports it, so the exception cannot quietly
outlive the reason for it.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOTS = ("src", "scripts")
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _pil_names(tree: ast.AST) -> set[str]:
    """Every `PIL` module or name a file imports, as `PIL.<name>`."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("PIL"):
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(a.name for a in node.names if a.name.startswith("PIL"))
    return found


def test_nothing_imports_pillow_imagemath() -> None:
    importers = {
        str(path.relative_to(PROJECT_ROOT))
        for root in ROOTS
        for path in (PROJECT_ROOT / root).rglob("*.py")
        if any("ImageMath" in name for name in _pil_names(ast.parse(path.read_text("utf-8"))))
    }

    assert importers == set(), "remove the pip-audit exception before using ImageMath"


def test_the_scan_sees_pillow_imports() -> None:
    """The scan finds what it looks for: the image module's own import, and an
    ImageMath import written either way."""
    images = (PROJECT_ROOT / "src/app/domain/images.py").read_text("utf-8")

    assert "PIL.Image" in _pil_names(ast.parse(images))
    assert "PIL.ImageMath" in _pil_names(ast.parse("from PIL import ImageMath"))
    assert "PIL.ImageMath" in _pil_names(ast.parse("import PIL.ImageMath"))
