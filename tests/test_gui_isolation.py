"""T-GUI-01 isolation guards: CLI/core never import or load Qt.

This test module deliberately does not import PySide6 itself.  The
production guarantee is checked with an AST scan of ``src/imgconv/cli`` and
``src/imgconv/core`` plus real CLI/core subprocesses that assert no Qt
module is present in ``sys.modules`` after execution.  The GUI's pure-data
modules (``imgconv.gui``, ``theme``, ``strings``) are also verified not to
pull Qt into ``sys.modules`` when imported on their own.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
QT_ROOTS = {"PySide6", "PySide2", "PyQt5", "PyQt6"}


def _env() -> dict[str, str]:
    env = dict(os.environ)
    src = str(ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src if not existing else src + os.pathsep + existing
    return env


def _run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        cwd=ROOT,
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_cli_and_core_sources_never_import_qt():
    offenders = []
    for folder in ("cli", "core"):
        for path in sorted((ROOT / "src" / "imgconv" / folder).glob("*.py")):
            roots = _imported_roots(path)
            if roots & QT_ROOTS:
                offenders.append(str(path.relative_to(ROOT)))
            if "PySide6" in path.read_text(encoding="utf-8"):
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_isolation_test_module_does_not_import_qt():
    roots = _imported_roots(Path(__file__))
    assert not (roots & QT_ROOTS)


def test_cli_version_subprocess_does_not_load_qt():
    code = (
        "import sys\n"
        "from imgconv.cli.main import main\n"
        "assert main(['--version']) == 0\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'PySide6', 'PySide2', 'PyQt5', 'PyQt6'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "1.3.0" in completed.stdout


def test_cli_convert_subprocess_does_not_load_qt(tmp_path: Path):
    src = tmp_path / "sample.png"
    Image.new("RGB", (8, 6), (12, 34, 56)).save(src, format="PNG")
    dst_dir = tmp_path / "out"
    dst_dir.mkdir()
    code = (
        "import sys, pathlib\n"
        "from imgconv.cli.main import main\n"
        f"rc = main(['-i', {str(src)!r}, '-o', {str(dst_dir)!r}, '-f', 'jpg'])\n"
        "assert rc == 0, rc\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'PySide6', 'PySide2', 'PyQt5', 'PyQt6'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (dst_dir / "sample.jpg").exists()


def test_core_subprocess_operations_do_not_load_qt(tmp_path: Path):
    src = tmp_path / "sample.png"
    Image.new("RGB", (8, 6), (12, 34, 56)).save(src, format="PNG")
    out = tmp_path / "out.bmp"
    code = (
        "import sys, pathlib\n"
        "from imgconv.core.converter import ConvertOptions, convert_one\n"
        "from imgconv.core.pdfops import save_pdf\n"
        "from PIL import Image\n"
        f"record = convert_one(pathlib.Path({str(src)!r}), "
        f"pathlib.Path({str(out)!r}), 'BMP', ConvertOptions())\n"
        "assert record.status == 'success', record\n"
        f"save_pdf(Image.new('RGB', (4, 4)), pathlib.Path({str(tmp_path / 'a.pdf')!r}))\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'PySide6', 'PySide2', 'PyQt5', 'PyQt6'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert out.exists()


def test_gui_data_modules_import_without_loading_qt():
    code = (
        "import sys\n"
        "import imgconv.gui\n"
        "from imgconv.gui import strings, theme\n"
        "assert theme.parse_color(theme.ACCENT) == (0, 122, 255, 255)\n"
        "assert strings.ocr_lang_status('ch') == 'OCR: 中文(ch)'\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'PySide6', 'PySide2', 'PyQt5', 'PyQt6'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
