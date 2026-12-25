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
PDFIUM_ROOTS = {"pypdfium2", "pypdfium2_raw"}
DOCX_ROOTS = {"docx", "lxml"}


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


def test_docxops_test_module_does_not_import_qt_or_gui():
    path = ROOT / "tests" / "test_docxops.py"
    roots = _imported_roots(path)
    assert not (roots & QT_ROOTS)
    assert "imgconv.gui" not in path.read_text(encoding="utf-8")


def _import_contexts(path: Path, roots: set[str]) -> list[tuple[str, bool]]:
    """Return ``(file, inside_function)`` for every matching import node."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[str, bool]] = []

    def _visit(node: ast.AST, inside_function: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside_function = True
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in roots:
                    found.append((path.name, inside_function))
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in roots:
                found.append((path.name, inside_function))
        for child in ast.iter_child_nodes(node):
            _visit(child, inside_function)

    _visit(tree, False)
    return found


def _pypdfium_import_contexts(path: Path) -> list[tuple[str, bool]]:
    """Return ``(file, inside_function)`` for every pypdfium import node."""
    return _import_contexts(path, PDFIUM_ROOTS)


def _docx_import_contexts(path: Path) -> list[tuple[str, bool]]:
    """Return ``(file, inside_function)`` for every docx/lxml import node."""
    return _import_contexts(path, DOCX_ROOTS)


def test_pypdfium2_is_only_lazily_imported_inside_core_pdfimport():
    contexts: list[tuple[str, bool]] = []
    for folder in ("cli", "core"):
        for path in sorted((ROOT / "src" / "imgconv" / folder).glob("*.py")):
            contexts.extend(_pypdfium_import_contexts(path))
    assert contexts, "expected the lazy import in core/pdfimport.py"
    assert all(inside_function for _name, inside_function in contexts)
    assert {name for name, _inside in contexts} == {"pdfimport.py"}


def test_gui_sources_never_reference_pypdfium2_directly():
    offenders = []
    for path in sorted((ROOT / "src" / "imgconv" / "gui").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "pypdfium2" in text or _pypdfium_import_contexts(path):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_docx_is_only_lazily_imported_inside_core_docxops():
    contexts: list[tuple[str, bool]] = []
    for folder in ("cli", "core"):
        for path in sorted((ROOT / "src" / "imgconv" / folder).glob("*.py")):
            contexts.extend(_docx_import_contexts(path))
    assert contexts, "expected lazy imports in core/docxops.py"
    assert all(inside_function for _name, inside_function in contexts)
    assert {name for name, _inside in contexts} == {"docxops.py"}


def test_gui_sources_never_import_docx_or_lxml_directly():
    offenders = []
    for path in sorted((ROOT / "src" / "imgconv" / "gui").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        roots = _imported_roots(path)
        if roots & DOCX_ROOTS or "lxml" in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_cli_core_subprocesses_do_not_load_pypdfium2(tmp_path: Path):
    src = tmp_path / "sample.png"
    Image.new("RGB", (8, 6), (12, 34, 56)).save(src, format="PNG")
    code = (
        "import sys, pathlib\n"
        "from imgconv.cli.main import main\n"
        "assert main(['--version']) == 0\n"
        "from imgconv.core import guiops, pdfimport\n"
        "from imgconv.core.converter import ConvertOptions, decode_image\n"
        "opts = ConvertOptions()\n"
        f"src = pathlib.Path({str(src)!r})\n"
        "img = decode_image(src, opts)\n"
        "img.close()\n"
        "items = guiops.inspect_import_paths([src], include_pdf=True)\n"
        "assert [c.status for c in items] == ['ok']\n"
        "assert guiops.normalize_source_key(src)\n"
        "assert pdfimport.PDF_RENDER_DPI == 300\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'pypdfium2', 'pypdfium2_raw'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_cli_pdf_input_subprocess_fails_without_loading_pypdfium(tmp_path: Path, make_pdf):
    pdf = make_pdf("doc.pdf", pages=[(200, 30, 30)], page_size=(100.0, 150.0))
    out = tmp_path / "out"
    out.mkdir()
    before = (pdf.stat().st_size, pdf.read_bytes())
    code = (
        "import sys\n"
        "from imgconv.cli.main import main\n"
        f"rc = main(['-i', {str(pdf)!r}, '-o', {str(out)!r}, '-f', 'jpg'])\n"
        "assert rc == 3, rc\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'pypdfium2', 'pypdfium2_raw'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert list(out.iterdir()) == []
    assert (pdf.stat().st_size, pdf.read_bytes()) == before


def test_cli_mixed_directory_skips_pdf_without_loading_pypdfium(tmp_path: Path, make_pdf):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    Image.new("RGB", (8, 6), (12, 34, 56)).save(src_dir / "sample.png", format="PNG")
    make_pdf("doc.pdf", pages=[(200, 30, 30)], directory=src_dir, page_size=(100.0, 150.0))
    out = tmp_path / "out"
    out.mkdir()
    code = (
        "import sys\n"
        "from imgconv.cli.main import main\n"
        f"rc = main(['-i', {str(src_dir)!r}, '-o', {str(out)!r}, '-f', 'jpg'])\n"
        "assert rc == 0, rc\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'pypdfium2', 'pypdfium2_raw'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert sorted(path.name for path in out.iterdir()) == ["sample.jpg"]


def test_cli_version_subprocess_does_not_load_qt():
    code = (
        "import sys\n"
        "from imgconv.cli.main import main\n"
        "assert main(['--version']) == 0\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'PySide6', 'PySide2', 'PyQt5', 'PyQt6'})\n"
        "assert not bad, bad\n"
        "bad_docx = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'docx', 'lxml'})\n"
        "assert not bad_docx, bad_docx\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "1.4.0" in completed.stdout


def test_cli_and_core_subprocesses_do_not_load_docx_or_lxml(tmp_path: Path):
    src = tmp_path / "sample.png"
    Image.new("RGB", (8, 6), (12, 34, 56)).save(src, format="PNG")
    dst_dir = tmp_path / "out"
    dst_dir.mkdir()
    code = (
        "import sys\n"
        "from imgconv.cli.main import main\n"
        f"rc = main(['-i', {str(src)!r}, '-o', {str(dst_dir)!r}, '-f', 'jpg'])\n"
        "assert rc == 0, rc\n"
        "from imgconv.core import docxops, guiops\n"
        "assert docxops.TABLE_FALLBACK_WARNING\n"
        "items = guiops.inspect_import_paths([\n"
        f"    __import__('pathlib').Path({str(src)!r})], include_pdf=True)\n"
        "assert [c.status for c in items] == ['ok']\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'docx', 'lxml'})\n"
        "assert not bad, bad\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (dst_dir / "sample.jpg").exists()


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
        "bad_docx = sorted(n for n in sys.modules if n.split('.')[0] in "
        "{'docx', 'lxml'})\n"
        "assert not bad_docx, bad_docx\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr


# --- T-GUI-19: phone-photo optimisation isolation guards -----------------------


def test_phoneops_test_module_does_not_import_qt_or_gui():
    path = ROOT / "tests" / "test_phoneops.py"
    roots = _imported_roots(path)
    assert not (roots & QT_ROOTS)
    text = path.read_text(encoding="utf-8")
    assert "imgconv.gui" not in text
    assert "PySide" not in text


def test_cli_sources_never_reference_phone_optimization():
    markers = (
        "phone_optimize",
        "phoneops",
        "--phone-optimize",
        "PhoneStep",
        "apply_phone_pipeline",
        "phone_step_detail",
    )
    offenders = []
    for path in sorted((ROOT / "src" / "imgconv" / "cli").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for marker in markers:
            if marker in text:
                offenders.append(f"{path.relative_to(ROOT)}: {marker}")
    assert offenders == []


def _non_lazy_import_roots(path: Path, roots: set[str]) -> list[str]:
    """Imports of ``roots`` outside functions and outside ``TYPE_CHECKING``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bad: list[str] = []

    def _visit(node: ast.AST, inside_function: bool, type_checking: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside_function = True
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            type_checking = True
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in roots and not inside_function and not type_checking:
                    bad.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in roots and not inside_function and not type_checking:
                bad.append(node.module)
        for child in ast.iter_child_nodes(node):
            _visit(child, inside_function, type_checking)

    _visit(tree, False, False)
    return bad


def test_phoneops_core_imports_opencv_numpy_lazily_and_never_qt():
    path = ROOT / "src" / "imgconv" / "core" / "phoneops.py"
    text = path.read_text(encoding="utf-8")
    assert "cv2" in text
    contexts = _import_contexts(path, {"cv2"})
    assert contexts, "expected lazy cv2 imports inside functions"
    assert all(inside_function for _name, inside_function in contexts)
    assert _non_lazy_import_roots(path, {"cv2", "numpy"}) == []
    roots = _imported_roots(path)
    assert not (roots & QT_ROOTS)
    assert "PySide" not in text


def test_cli_help_and_unknown_phone_option_are_unchanged(tmp_path: Path):
    src = tmp_path / "sample.png"
    Image.new("RGB", (8, 6), (12, 34, 56)).save(src, format="PNG")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    code = (
        "import contextlib, io\n"
        "from imgconv.cli.main import main\n"
        "help_buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(help_buf):\n"
        "    assert main(['--help']) == 0\n"
        "help_text = help_buf.getvalue()\n"
        "assert '--phone-optimize' not in help_text\n"
        "assert 'phone' not in help_text.lower()\n"
        "assert '手机' not in help_text\n"
        "err = io.StringIO()\n"
        "with contextlib.redirect_stderr(err):\n"
        f"    rc = main(['-i', {str(src)!r}, '-o', {str(out_dir)!r}, '-f', 'png', "
        "'--phone-optimize'])\n"
        "assert rc == 2, rc\n"
        "assert 'unrecognized arguments' in err.getvalue()\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert list(out_dir.iterdir()) == []


def test_cli_convert_never_runs_phone_pipeline_even_with_scan_flags(tmp_path: Path):
    # ``--orient auto`` is kept in the flag set but the OCR engine is stubbed
    # offline: without it the CLI would download the PP-OCRv4 models into the
    # user cache as a side effect, changing what later real-model tests see.
    src = tmp_path / "doc.png"
    Image.new("RGB", (64, 48), (220, 220, 220)).save(src, format="PNG")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    code = (
        "import pathlib, sys\n"
        "from imgconv.cli.main import main\n"
        "from imgconv.core import converter, phoneops, scanops\n"
        "class _NoTextEngine:\n"
        "    def detect_orientation(self, _img):\n"
        "        return None\n"
        "scanops.get_ocr_engine = lambda *a, **k: _NoTextEngine()\n"
        "calls = []\n"
        "original = phoneops.apply_phone_pipeline\n"
        "def spy(img):\n"
        "    calls.append(img.size)\n"
        "    return original(img)\n"
        "phoneops.apply_phone_pipeline = spy\n"
        "assert converter.ConvertOptions().phone_optimize is False\n"
        f"rc = main(['-i', {str(src)!r}, '-o', {str(out_dir)!r}, '-f', 'png', '--force', "
        "'--perspective', '--orient', 'auto', '--deskew', '--trim', "
        "'--brightness', '10', '--contrast', '10', '--grayscale', '--bw', '--dpi', '300'])\n"
        "assert rc == 0, rc\n"
        "assert calls == [], calls\n"
        "import imgconv.core.converter as conv\n"
        "assert conv.ConvertOptions().phone_optimize is False\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert sorted(path.name for path in out_dir.iterdir()) == ["doc.png"]


def test_cli_phone_option_never_sets_convert_options_in_process(tmp_path: Path):
    src = tmp_path / "doc.png"
    Image.new("RGB", (64, 48), (220, 220, 220)).save(src, format="PNG")
    code = (
        "import contextlib, io\n"
        "from imgconv.cli.main import main\n"
        "from imgconv.core import converter\n"
        "seen = []\n"
        "original = converter.apply_scan_pipeline\n"
        "def spy(image, opts):\n"
        "    seen.append(opts.phone_optimize)\n"
        "    return original(image, opts)\n"
        "converter.apply_scan_pipeline = spy\n"
        f"rc = main(['-i', {str(src)!r}, '-o', {str(tmp_path / 'out')!r}, '-f', 'png', "
        "'--force', '--trim', '--grayscale'])\n"
        "assert rc == 0, rc\n"
        "assert seen == [False], seen\n"
    )
    completed = _run(code)
    assert completed.returncode == 0, completed.stdout + completed.stderr
