"""T-GUI-11 tests: NFR-12 GUI/core equivalence closure.

All tests run under the offscreen Qt platform via pytest-qt; sample images
are synthesised at runtime with Pillow and waits use ``qtbot.waitUntil`` only.

The suite closes NFR-12 in two complementary ways:

1. Static + mock/spy guards assert every GUI path calls the public core
   interfaces (``batch.scan_files`` / ``sanitize_filename`` /
   ``resolve_conflict``, ``guiops.inspect_import_paths`` /
   ``normalize_source_key`` / ``export_merged_pdf``,
   ``converter.decode_image`` / ``prepare_page`` / ``apply_scan_pipeline`` /
   ``convert_one`` / ``get_ocr_engine``) and the GUI layer imports no
   encoding/OCR/PDF implementation libraries or core internals.
2. Parity assertions compare GUI exports with direct core calls and the CLI
   for the same parameters: PNG pixels, merged PDF page rasters and OCR PDF
   invisible-text-layer runs (text, size, matrix, encoding).
"""

from __future__ import annotations

import ast
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from PySide6.QtGui import QImage

from imgconv.cli.main import main as cli_main
from imgconv.core import batch, converter, docxops, guiops, phoneops, scanops
from imgconv.core.ocrops import TextBox
from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha, normalize_color_mode
from imgconv.gui import workers
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ImageItem,
    ItemStatus,
    ProcessParams,
    opts_from_params,
)
from imgconv.gui.workers import ProcessTarget, ProcessTask, ThumbTask

_TIMEOUT_MS = 8000
_ROOT = Path(__file__).resolve().parents[1]
_GUI_DIR = _ROOT / "src" / "imgconv" / "gui"

#: Third-party libraries that would mean the GUI re-implemented encoding,
#: OCR or PDF writing instead of calling core public interfaces (NFR-12).
_FORBIDDEN_GUI_ROOTS = {
    "cv2",
    "docx",
    "fitz",
    "img2pdf",
    "lxml",
    "numpy",
    "onnxruntime",
    "pikepdf",
    "pypdf",
    "pypdfium2",
    "PyPDF2",
    "reportlab",
    "svglib",
}
#: The only core modules the GUI presentation layer may import.
_ALLOWED_CORE_MODULES = {
    "imgconv.core",
    "imgconv.core.batch",
    "imgconv.core.converter",
    "imgconv.core.docxops",
    "imgconv.core.guiops",
    "imgconv.core.preprocess",
}
#: Pillow is allowed in the GUI only for in-memory thumbnail scaling and
#: background compositing (ARCHITECTURE.md §10.2/§10.6).
_ALLOWED_PIL_FILES = {"workers.py", "thumbnails.py"}
#: Low-level algorithm/encoder helpers the GUI must call through core (or
#: not implement at all).  Adapter wrappers in ``workers.py`` delegate, and
#: their bodies are covered by the spy assertions below.
_FORBIDDEN_GUI_DEFINITIONS = {
    "add_invisible_text_layer",
    "apply_phone_pipeline",
    "apply_scan_pipeline",
    "blur_score",
    "detect_tables",
    "estimate_char_height",
    "export_docx_item",
    "export_merged_docx",
    "get_ocr_engine",
    "merge_pdf",
    "merge_pdf_pages",
    "phone_step_detail",
    "rasterize_svg",
    "resolve_ocr_model_dir",
    "run_ocr",
    "save_image",
    "save_pdf",
    "save_svg_container",
    "sharpen_amount",
    "unsharp_mask",
    "_denoise",
    "_flatten_illumination",
    "_normalize_line_height",
    "_page_locate",
    "_remove_background",
    "_remove_bleed_through",
    "_sharpen",
}

_OBJ_RE = re.compile(rb"(?m)^(\d+)\s+(\d+)\s+obj\b(.*?)endobj\b", re.DOTALL)
_TRAILER_RE = re.compile(rb"startxref\s+(\d+)\s+%%EOF")


@pytest.fixture(autouse=True)
def _offline_environment(monkeypatch):
    """Keep orient=auto offline and OCR model selection deterministic."""

    class _NoTextEngine:
        def detect_orientation(self, _img):
            return None

    monkeypatch.setattr(scanops, "get_ocr_engine", lambda *_args, **_kwargs: _NoTextEngine())
    monkeypatch.delenv("IMGCONV_OCR_MODEL_DIR", raising=False)


class FakeDialogProvider:
    """Injectable picker double for imports, exports and model selection."""

    def __init__(
        self,
        *,
        files: list[Path] | None = None,
        directory: Path | str | None = None,
        output_directory: Path | str | None = None,
        model_directory: Path | str | None = None,
    ) -> None:
        self.files = [Path(path) for path in (files or [])]
        self.directory = None if directory is None else Path(directory)
        self.output_directory = None if output_directory is None else Path(output_directory)
        self.model_directory = None if model_directory is None else Path(model_directory)
        self.calls: list[tuple[str, object]] = []

    def pick_files(self, parent=None):
        self.calls.append(("files", parent))
        return list(self.files)

    def pick_directory(self, parent=None):
        self.calls.append(("directory", parent))
        return self.directory

    def pick_output_directory(self, parent=None):
        self.calls.append(("output_directory", parent))
        return self.output_directory

    def pick_model_directory(self, parent=None):
        self.calls.append(("model_directory", parent))
        return self.model_directory


class FakeOcrEngine:
    """Deterministic offline engine returning Latin + CJK text boxes."""

    def __init__(self) -> None:
        self.recognize_calls: list[tuple[int, int]] = []

    def recognize(self, img: Image.Image) -> list[TextBox]:
        self.recognize_calls.append((img.width, img.height))
        return [
            TextBox(
                points=((10.0, 10.0), (110.0, 10.0), (110.0, 22.0), (10.0, 22.0)),
                text="Invoice 2026",
                score=0.99,
            ),
            TextBox(
                points=((10.0, 30.0), (90.0, 30.0), (90.0, 46.0), (10.0, 46.0)),
                text="中文发票",
                score=0.98,
            ),
        ]


def _write_document(
    directory: Path,
    name: str,
    *,
    size: tuple[int, int] = (220, 180),
    accent: tuple[int, int, int] = (190, 50, 40),
) -> Path:
    """Create a deterministic non-trivial document-like PNG at runtime."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    img = Image.new("RGB", size, (238, 236, 230))
    draw = ImageDraw.Draw(img)
    for row in range(8, size[1] - 8, 16):
        draw.rectangle([12, row, size[0] - 12, row + 3], fill=(35, 35, 35))
    draw.rectangle([18, 18, min(70, size[0] - 18), 50], fill=accent)
    pixels = img.load()
    for y in range(size[1]):
        for x in range(0, size[0], 2):
            r, g, b = pixels[x, y]
            delta = (x // 10 + y // 14) % 12
            pixels[x, y] = (max(0, r - delta), max(0, g - delta), max(0, b - delta))
    img.save(path, format="PNG")
    return path


def _item(uid: str, path: Path, **kwargs: object) -> ImageItem:
    defaults: dict[str, object] = {
        "uid": uid,
        "source_path": path,
        "source_key": f"key-{uid}",
        "display_name": path.name,
    }
    defaults.update(kwargs)
    return ImageItem(**defaults)  # type: ignore[arg-type]


def _select_ocr_langs(window: MainWindow, *langs: str) -> None:
    wanted = set(langs)
    # Enable wanted languages first so the GUI never observes an empty set
    # (which it rejects by restoring a default), then disable unwanted ones.
    for lang in ("ch", "en"):
        action = window.actions[f"menu.ocr.lang.{lang}"]
        if lang in wanted and not action.isChecked():
            action.trigger()
    for lang in ("ch", "en"):
        action = window.actions[f"menu.ocr.lang.{lang}"]
        if lang not in wanted and action.isChecked():
            action.trigger()


def _wait_export_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._active_export_tasks and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


def _wait_import_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._active_import_tasks and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)


@pytest.fixture
def make_window(qtbot):
    created: list[MainWindow] = []

    def _make(provider: FakeDialogProvider | None = None, **kwargs) -> MainWindow:
        window = MainWindow(dialog_provider=provider, **kwargs)
        qtbot.addWidget(window)
        window.resize(1000, 700)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=3000)
        created.append(window)
        return window

    yield _make
    for window in created:
        window.thumbnails.shutdown(3000)


def _patch_ocr_engines(monkeypatch) -> list[tuple[str, object]]:
    """Patch every core entry point that obtains an OCR engine."""
    calls: list[tuple[str, object]] = []

    def factory(lang, model_dir=None):
        calls.append((lang, model_dir))
        return FakeOcrEngine()

    monkeypatch.setattr(converter, "get_ocr_engine", factory)
    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    monkeypatch.setattr(batch, "get_ocr_engine", factory)
    monkeypatch.setattr(docxops, "get_ocr_engine", factory)
    return calls


def _qimage_rgb_bytes(image: QImage) -> bytes:
    rgb = image.convertToFormat(QImage.Format.Format_RGB888)
    width, height = rgb.width(), rgb.height()
    raw = bytes(rgb.constBits())
    stride = rgb.bytesPerLine()
    return b"".join(raw[row * stride : row * stride + width * 3] for row in range(height))


def _prepared_rgb_bytes(src: Path, opts: converter.ConvertOptions) -> tuple[bytes, int, int]:
    page, _steps = converter.prepare_page(src, opts)
    try:
        page = normalize_color_mode(page)
        if page.mode in ALPHA_MODES:
            page = flatten_alpha(page, (255, 255, 255))
        if page.mode != "RGB":
            page = page.convert("RGB")
        width, height = page.size
        return page.tobytes("raw", "RGB"), width, height
    finally:
        close = getattr(page, "close", None)
        if callable(close):
            close()


def _rgb_bytes(path: Path) -> bytes:
    with Image.open(path) as image:
        image.load()
        return image.convert("RGB").tobytes()


# --- independent PDF page / text-layer parsers (mirrors other GUI suites) ----


def _unescape_literal(raw: bytes) -> bytes:
    out = bytearray()
    idx = 0
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
    while idx < len(raw):
        byte = raw[idx]
        idx += 1
        if byte == 0x5C and idx < len(raw):
            esc = raw[idx]
            idx += 1
            if esc in escapes:
                out.append(escapes[esc])
            elif esc in (10, 13):
                if esc == 13 and idx < len(raw) and raw[idx] == 10:
                    idx += 1
            elif 0x30 <= esc <= 0x37:
                digits = bytearray([esc])
                for _ in range(2):
                    if idx < len(raw) and 0x30 <= raw[idx] <= 0x37:
                        digits.append(raw[idx])
                        idx += 1
                out.append(int(digits, 8) & 0xFF)
            else:
                out.append(esc)
        else:
            out.append(byte)
    return bytes(out)


def _parse_literal_at(data: bytes, start: int) -> tuple[bytes, int]:
    depth = 1
    idx = start + 1
    while idx < len(data):
        if data[idx] == 0x5C:
            idx += 2
            continue
        if data[idx] == 0x28:
            depth += 1
        elif data[idx] == 0x29:
            depth -= 1
            if depth == 0:
                return _unescape_literal(data[start + 1 : idx]), idx + 1
        idx += 1
    raise AssertionError("unterminated literal string in content stream")


def _pdf_pages(data: bytes) -> list[dict]:
    trailers = list(_TRAILER_RE.finditer(data))
    assert trailers, "PDF has no startxref/%%EOF"
    offsets: dict[int, int] = {}
    trailer_body = b""
    xref_pos = int(trailers[-1].group(1))
    seen_xrefs: set[int] = set()
    while xref_pos != -1 and xref_pos not in seen_xrefs:
        seen_xrefs.add(xref_pos)
        assert data.startswith(b"xref", xref_pos)
        pos = xref_pos + 4
        while True:
            pos = re.compile(rb"\s*").match(data, pos).end()
            if data.startswith(b"trailer", pos):
                break
            match = re.compile(rb"\s*(\d+)\s+(\d+)\s*").match(data, pos)
            assert match, f"bad xref header at {pos}"
            first, count = int(match.group(1)), int(match.group(2))
            pos = match.end()
            for obj_num in range(first, first + count):
                entry = re.compile(rb"\s*(\d{10})\s+(\d{5})\s+([nf])").match(data, pos)
                assert entry, f"bad xref entry for object {obj_num}"
                if entry.group(3) == b"n":
                    obj_offset = int(entry.group(1))
                    header = re.compile(rb"(\d+)\s+(\d+)\s+obj\b").match(data, obj_offset)
                    assert (
                        header and int(header.group(1)) == obj_num
                    ), f"xref offset {obj_offset} does not point at object {obj_num}"
                    offsets.setdefault(obj_num, obj_offset)
                pos = entry.end()
        trailer_start = pos + 7
        trailer_end = data.index(b">>", trailer_start) + 2
        current_trailer = data[trailer_start:trailer_end]
        if not trailer_body:
            trailer_body = current_trailer
        prev = re.search(rb"/Prev\s+(\d+)", current_trailer)
        xref_pos = int(prev.group(1)) if prev else -1
    objects: dict[int, tuple[bytes, bytes | None]] = {}
    for num, offset in offsets.items():
        match = _OBJ_RE.match(data, offset)
        assert match, f"object {num} not parseable at {offset}"
        body = match.group(3)
        stream_match = re.search(rb"stream\r?\n(.*?)\r?\nendstream", body, re.DOTALL)
        stream = stream_match.group(1) if stream_match else None
        objects[num] = (body[: stream_match.start()] if stream_match else body, stream)
    root_num = int(re.search(rb"/Root\s+(\d+)\s+\d+\s+R", trailer_body).group(1))
    pages_root = int(re.search(rb"/Pages\s+(\d+)\s+\d+\s+R", objects[root_num][0]).group(1))
    pages: list[dict] = []
    stack = [pages_root]
    while stack:
        node_num = stack.pop(0)
        body = objects[node_num][0]
        kids = re.search(rb"/Kids\s*\[(.*?)\]", body, re.DOTALL)
        if kids:
            refs = [int(m.group(1)) for m in re.finditer(rb"(\d+)\s+\d+\s+R", kids.group(1))]
            stack = refs + stack
        else:
            pages.append({"num": node_num, "body": body, "objects": objects})
    return pages


def _page_content_and_fonts(page: dict) -> tuple[list[bytes], dict[bytes, bytes]]:
    objects = page["objects"]
    body = page["body"]
    contents = re.search(rb"/Contents\s*(\[(.*?)\]|(\d+)\s+\d+\s+R)", body, re.DOTALL)
    assert contents, "page has no /Contents"
    refs = [int(m.group(1)) for m in re.finditer(rb"(\d+)\s+\d+\s+R", contents.group(0))]
    streams = []
    for ref in refs:
        stream = objects[ref][1]
        assert stream is not None and not stream.startswith(b"\xff\xd8"), "not a text stream"
        streams.append(stream)
    font_dict = re.search(rb"/Font\s*(\[(.*?)\]|(\d+)\s+\d+\s+R|<<.*?>>)", body, re.DOTALL)
    fonts: dict[bytes, bytes] = {}
    if font_dict:
        for name, ref in re.findall(rb"/([^\s/]+)\s+(\d+)\s+\d+\s+R", font_dict.group(0)):
            font_body = objects[int(ref)][0]
            base = re.search(rb"/BaseFont\s*/([^\s/]+)", font_body).group(1)
            enc = re.search(rb"/Encoding\s*/([^\s/]+)", font_body)
            fonts[name] = enc.group(1) if enc else base
    return streams, fonts


def _extract_text_runs(page: dict) -> list[dict]:
    streams, fonts = _page_content_and_fonts(page)
    runs: list[dict] = []
    for stream in streams:
        for block in re.findall(rb"BT\b(.*?)\bET", stream, re.DOTALL):
            tj_pos = block.find(b") Tj")
            if tj_pos == -1:
                continue
            assert b"3 Tr" in block, "text layer run must use invisible render mode 3"
            font_match = re.search(rb"/([^\s/]+)\s+([\d.]+)\s+Tf", block)
            tm_matches = re.findall(
                rb"([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)\s+" rb"([\d.-]+)\s+([\d.-]+)\s+Tm",
                block,
            )
            assert font_match and tm_matches, block
            raw, _end = _parse_literal_at(block, block.index(b"(", 0, tj_pos))
            font_name = font_match.group(1)
            encoding = fonts[font_name]
            text = raw.decode("utf-16-be") if encoding == b"UniGB-UCS2-H" else raw.decode("cp1252")
            runs.append(
                {
                    "text": text,
                    "size": float(font_match.group(2)),
                    "matrix": tuple(float(v) for v in tm_matches[-1]),
                    "font": font_name,
                    "encoding": encoding,
                }
            )
    return runs


def _pdf_page_images(data: bytes, count: int) -> list[Image.Image]:
    streams = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)
    assert len(streams) >= count, "not enough embedded page images"
    images: list[Image.Image] = []
    for stream in streams[-count:]:
        with Image.open(io.BytesIO(stream)) as image:
            image.load()
            images.append(image.convert("RGB"))
    return images


def _text_signature(data: bytes) -> list[list[tuple[object, ...]]]:
    signature: list[list[tuple[object, ...]]] = []
    for page in _pdf_pages(data):
        runs = _extract_text_runs(page)
        signature.append(
            [(run["text"], run["size"], run["matrix"], run["encoding"]) for run in runs]
        )
    return signature


# --- static no-reimplementation guard ---------------------------------------


def test_gui_modules_use_only_public_core_interfaces_and_no_reimplementation():
    offenders: list[str] = []
    for path in sorted(_GUI_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        relative = path.relative_to(_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    root = name.split(".")[0]
                    if root in _FORBIDDEN_GUI_ROOTS:
                        offenders.append(f"{relative}: import {name}")
                    elif root == "imgconv" and (
                        name == "imgconv.cli"
                        or name.startswith("imgconv.cli.")
                        or (name.startswith("imgconv.core") and name not in _ALLOWED_CORE_MODULES)
                    ):
                        offenders.append(f"{relative}: import {name}")
                    elif root == "PIL" and path.name not in _ALLOWED_PIL_FILES:
                        offenders.append(f"{relative}: import {name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                root = module.split(".")[0]
                if root in _FORBIDDEN_GUI_ROOTS:
                    offenders.append(f"{relative}: from {module} import ...")
                elif module == "imgconv.core":
                    for alias in node.names:
                        if alias.name not in {"batch", "converter", "docxops", "guiops"}:
                            offenders.append(f"{relative}: from imgconv.core import {alias.name}")
                elif module.startswith("imgconv.core") and module not in _ALLOWED_CORE_MODULES:
                    offenders.append(f"{relative}: from {module} import ...")
                elif module == "imgconv.cli" or module.startswith("imgconv.cli."):
                    offenders.append(f"{relative}: from {module} import ...")
                elif root == "PIL" and path.name not in _ALLOWED_PIL_FILES:
                    offenders.append(f"{relative}: from {module} import ...")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name in _FORBIDDEN_GUI_DEFINITIONS:
                    offenders.append(f"{relative}: def {node.name}")
    assert offenders == []


def test_gui_sources_never_reference_phoneops_or_opencv_algorithms():
    markers = (
        "phoneops",
        "apply_phone_pipeline",
        "estimate_char_height",
        "blur_score",
        "sharpen_amount",
        "unsharp_mask",
        "phone_step_detail",
        "cv2",
        "opencv",
        "numpy",
        "np.",
    )
    offenders: list[str] = []
    for path in sorted(_GUI_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for marker in markers:
            if marker in text:
                offenders.append(f"{path.relative_to(_ROOT).as_posix()}: {marker}")
    assert offenders == []


def test_import_flow_calls_core_scan_inspect_and_key_public_interfaces(
    qtbot, tmp_path, make_window, monkeypatch
):
    directory = tmp_path / "incoming"
    image = _write_document(directory, "a.png")
    notes = directory / "notes.txt"
    notes.write_text("not an image", encoding="utf-8")
    provider = FakeDialogProvider(directory=directory)
    window = make_window(provider)

    scan_calls: list[tuple[Path, bool]] = []
    original_scan = guiops.scan_gui_files

    def spy_scan(path, recursive=True):
        scan_calls.append((Path(path), recursive))
        return original_scan(path, recursive=recursive)

    inspect_calls: list[tuple[tuple[Path, ...], bool, bool]] = []
    original_inspect = guiops.inspect_import_paths

    def spy_inspect(paths, *, recursive=True, include_pdf=False):
        inspect_calls.append((tuple(Path(path) for path in paths), recursive, include_pdf))
        return original_inspect(paths, recursive=recursive, include_pdf=include_pdf)

    normalize_calls: list[Path] = []
    original_normalize = guiops.normalize_source_key

    def spy_normalize(path, pdf_page=None):
        normalize_calls.append(Path(path))
        return original_normalize(path, pdf_page=pdf_page)

    monkeypatch.setattr(guiops, "scan_gui_files", spy_scan)
    monkeypatch.setattr(guiops, "inspect_import_paths", spy_inspect)
    monkeypatch.setattr(guiops, "normalize_source_key", spy_normalize)

    window.actions["menu.import.dir"].trigger()
    _wait_import_done(qtbot, window)

    assert window.image_model.rowCount() == 1
    assert window.image_model.items()[0].display_name == "a.png"
    assert scan_calls == [(directory, True)]
    assert inspect_calls == [((image,), True, True)]
    assert normalize_calls == [image]


def test_thumbnail_task_uses_core_decode_and_prepare_public_interfaces(tmp_path, monkeypatch):
    src = _write_document(tmp_path / "sources", "orig.png")
    params = ProcessParams(orient="90", grayscale=True)

    decode_calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_decode = converter.decode_image

    def spy_decode(path, opts):
        decode_calls.append((Path(path), opts))
        return original_decode(path, opts)

    prepare_calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_prepare = converter.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    monkeypatch.setattr(converter, "decode_image", spy_decode)
    monkeypatch.setattr(converter, "prepare_page", spy_prepare)

    results = []
    for processed in (False, True):
        task = ThumbTask(
            "uid-thumb",
            0,
            src,
            params if processed else None,
            processed=processed,
        )
        task.signals.item_done.connect(lambda _uid, _rev, payload: results.append(payload))
        task.run()

    # The original thumbnail decodes directly; the processed thumbnail goes
    # through prepare_page, which itself decodes via converter.decode_image.
    assert decode_calls == [
        (src, converter.ConvertOptions()),
        (src, opts_from_params(params)),
    ]
    assert prepare_calls == [(src, opts_from_params(params))]
    assert len(results) == 2
    assert all(result.image is not None and not result.image.isNull() for result in results)


def test_process_task_spies_prepare_page_and_scan_pipeline_and_matches_core(tmp_path, monkeypatch):
    src = _write_document(tmp_path / "sources", "doc.png")
    params = ProcessParams(orient="90", brightness=20, contrast=-10, grayscale=True)

    prepare_calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_prepare = converter.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    scan_calls: list[converter.ConvertOptions] = []
    original_scan = converter.apply_scan_pipeline

    def spy_scan(image, opts):
        scan_calls.append(opts)
        return original_scan(image, opts)

    monkeypatch.setattr(converter, "prepare_page", spy_prepare)
    monkeypatch.setattr(converter, "apply_scan_pipeline", spy_scan)

    target = ProcessTarget("uid-doc", 0, src, src.name)
    task = ProcessTask([target], params, dpr=1.0, max_edge=4000)
    results = []
    task.signals.item_done.connect(lambda _uid, _rev, payload: results.append(payload))
    task.run()

    assert len(results) == 1
    result = results[0]
    assert result.status is ItemStatus.PROCESSED
    expected_opts = replace(opts_from_params(params), ocr_lang="ch", ocr_model_dir=None)
    assert prepare_calls == [(src, expected_opts)]
    assert scan_calls == [expected_opts]
    expected_bytes, width, height = _prepared_rgb_bytes(src, opts_from_params(params))
    assert result.image is not None and not result.image.isNull()
    assert (result.image.width(), result.image.height()) == (width, height)
    assert _qimage_rgb_bytes(result.image) == expected_bytes


def test_gui_png_export_matches_core_and_cli_pixels_and_spies_convert_one(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_document(tmp_path / "sources", "sample.png")
    out = tmp_path / "gui_out"
    params = ProcessParams(orient="90", brightness=20, contrast=-10, grayscale=True)
    expected_opts = workers.export_options_from_params(params)
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider)
    window.image_model.append_items(
        [_item("uid-sample", src, params=params, status=ItemStatus.PROCESSED, state_rev=1)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    convert_calls: list[tuple[Path, Path, str, converter.ConvertOptions]] = []
    original_convert = converter.convert_one

    def spy_convert(src_path, dst, fmt, opts):
        convert_calls.append((Path(src_path), Path(dst), fmt, opts))
        return original_convert(src_path, dst, fmt, opts)

    sanitize_calls: list[str] = []
    original_sanitize = batch.sanitize_filename

    def spy_sanitize(name):
        sanitize_calls.append(name)
        return original_sanitize(name)

    conflict_calls: list[tuple[Path, bool]] = []
    original_conflict = batch.resolve_conflict

    def spy_conflict(dst, overwrite=False):
        conflict_calls.append((Path(dst), overwrite))
        return original_conflict(dst, overwrite=overwrite)

    monkeypatch.setattr(converter, "convert_one", spy_convert)
    monkeypatch.setattr(batch, "sanitize_filename", spy_sanitize)
    monkeypatch.setattr(batch, "resolve_conflict", spy_conflict)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    gui_path = out / "sample.png"
    assert convert_calls == [(src, gui_path, "png", expected_opts)]
    assert sanitize_calls == ["sample"]
    assert conflict_calls == [(gui_path, False)]
    assert gui_path.is_file()

    core_path = tmp_path / "core_out" / "sample.png"
    record = original_convert(src, core_path, "png", expected_opts)
    assert record.status == "success", record.reason

    cli_out = tmp_path / "cli_out"
    code = cli_main(
        [
            "-i",
            str(src),
            "-o",
            str(cli_out),
            "-f",
            "png",
            "--force",
            "--orient",
            "90",
            "--brightness",
            "20",
            "--contrast",
            "-10",
            "--grayscale",
        ]
    )
    assert code == 0
    cli_path = cli_out / "sample.png"
    assert cli_path.is_file()
    assert _rgb_bytes(gui_path) == _rgb_bytes(core_path) == _rgb_bytes(cli_path)


def test_gui_merged_plain_pdf_matches_core_and_cli_page_rasters(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_document(sources, "a.png", size=(220, 180), accent=(190, 50, 40))
    src_b = _write_document(sources, "b.png", size=(220, 200), accent=(40, 90, 190))
    params = ProcessParams(orient="90", brightness=10, grayscale=True)
    out = tmp_path / "gui_out"
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider)
    window.image_model.append_items(
        [
            _item("uid-a", src_a, params=params, status=ItemStatus.PROCESSED, state_rev=1),
            _item("uid-b", src_b, params=params, status=ItemStatus.PROCESSED, state_rev=1),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    merge_calls: list[
        tuple[list[tuple[Path, converter.ConvertOptions]], Path, bool, str, object]
    ] = []
    original_merge = guiops.export_merged_pdf

    def spy_merge(items, dst, *, ocr=False, ocr_lang="ch", ocr_model_dir=None):
        merge_calls.append(
            (
                [(Path(src), opts) for src, opts in items],
                Path(dst),
                ocr,
                ocr_lang,
                ocr_model_dir,
            )
        )
        return original_merge(items, dst, ocr=ocr, ocr_lang=ocr_lang, ocr_model_dir=ocr_model_dir)

    monkeypatch.setattr(guiops, "export_merged_pdf", spy_merge)

    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)

    expected_item_opts = workers.export_options_from_params(params)
    gui_pdf = out / "合并文档.pdf"
    assert merge_calls == [
        ([(src_a, expected_item_opts), (src_b, expected_item_opts)], gui_pdf, False, "ch", None)
    ]
    assert gui_pdf.is_file()

    core_pdf = tmp_path / "core_out" / "merged.pdf"
    merged = original_merge(
        [(src_a, expected_item_opts), (src_b, expected_item_opts)], core_pdf, ocr=False
    )
    assert merged.pages == 2 and merged.dst == core_pdf

    cli_out = tmp_path / "cli_out"
    code = cli_main(
        [
            "-i",
            str(sources),
            "-o",
            str(cli_out),
            "-f",
            "pdf",
            "--pdf-merge",
            "--force",
            "--orient",
            "90",
            "--brightness",
            "10",
            "--grayscale",
        ]
    )
    assert code == 0
    cli_pdfs = list(cli_out.glob("*.pdf"))
    assert len(cli_pdfs) == 1
    cli_pdf = cli_pdfs[0]

    gui_data = gui_pdf.read_bytes()
    core_data = core_pdf.read_bytes()
    cli_data = cli_pdf.read_bytes()
    for data in (gui_data, core_data, cli_data):
        assert data.startswith(b"%PDF-")
        assert len(_pdf_pages(data)) == 2
        assert b"3 Tr" not in data
    gui_pages = _pdf_page_images(gui_data, 2)
    core_pages = _pdf_page_images(core_data, 2)
    cli_pages = _pdf_page_images(cli_data, 2)
    for gui_page, core_page, cli_page in zip(gui_pages, core_pages, cli_pages):
        assert gui_page.tobytes() == core_page.tobytes() == cli_page.tobytes()
    assert gui_pages[0].tobytes() != gui_pages[1].tobytes()


def test_gui_ocr_single_pdf_matches_core_and_cli_pixels_and_text_layer(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_document(tmp_path / "sources", "page.png")
    out = tmp_path / "gui_out"
    models = tmp_path / "explicit_models"
    params = ProcessParams(orient="90", grayscale=True)
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = make_window(provider)
    window.actions["menu.ocr.model_dir"].trigger()
    _select_ocr_langs(window, "en")
    window.image_model.append_items(
        [_item("uid-page", src, params=params, status=ItemStatus.PROCESSED, state_rev=1)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    factory_calls = _patch_ocr_engines(monkeypatch)
    expected_opts = workers.export_options_from_params(
        params, ocr=True, ocr_lang="en", ocr_model_dir=models
    )
    convert_calls: list[tuple[Path, Path, str, converter.ConvertOptions]] = []
    original_convert = converter.convert_one

    def spy_convert(src_path, dst, fmt, opts):
        convert_calls.append((Path(src_path), Path(dst), fmt, opts))
        return original_convert(src_path, dst, fmt, opts)

    monkeypatch.setattr(converter, "convert_one", spy_convert)

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    gui_pdf = out / "page.pdf"
    assert convert_calls == [(src, gui_pdf, "pdf", expected_opts)]
    assert factory_calls == [("en", models)]
    assert gui_pdf.is_file()

    core_pdf = tmp_path / "core_out" / "page.pdf"
    record = original_convert(src, core_pdf, "pdf", expected_opts)
    assert record.status == "success", record.reason

    cli_out = tmp_path / "cli_out"
    code = cli_main(
        [
            "-i",
            str(src),
            "-o",
            str(cli_out),
            "-f",
            "pdf",
            "--force",
            "--orient",
            "90",
            "--grayscale",
            "--ocr",
            "--ocr-lang",
            "en",
            "--ocr-model-dir",
            str(models),
        ]
    )
    assert code == 0
    cli_pdf = cli_out / "page.pdf"
    assert cli_pdf.is_file()
    assert factory_calls == [("en", models), ("en", models), ("en", models)]

    gui_data = gui_pdf.read_bytes()
    core_data = core_pdf.read_bytes()
    cli_data = cli_pdf.read_bytes()
    for data in (gui_data, core_data, cli_data):
        assert data.startswith(b"%PDF-") and b"3 Tr" in data
        assert len(_pdf_pages(data)) == 1
    assert _text_signature(gui_data) == _text_signature(core_data) == _text_signature(cli_data)
    gui_runs = _extract_text_runs(_pdf_pages(gui_data)[0])
    assert [run["text"] for run in gui_runs] == ["Invoice 2026", "中文发票"]
    gui_pages = _pdf_page_images(gui_data, 1)
    core_pages = _pdf_page_images(core_data, 1)
    cli_pages = _pdf_page_images(cli_data, 1)
    assert gui_pages[0].tobytes() == core_pages[0].tobytes() == cli_pages[0].tobytes()


def test_gui_ocr_merged_pdf_matches_core_and_cli_pixels_and_text_layer(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_document(sources, "a.png", size=(220, 180), accent=(190, 50, 40))
    src_b = _write_document(sources, "b.png", size=(220, 200), accent=(40, 90, 190))
    out = tmp_path / "gui_out"
    models = tmp_path / "explicit_models"
    params = ProcessParams(orient="90", grayscale=True)
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = make_window(provider)
    window.actions["menu.ocr.model_dir"].trigger()
    _select_ocr_langs(window, "en")
    window.image_model.append_items(
        [
            _item("uid-a", src_a, params=params, status=ItemStatus.PROCESSED, state_rev=1),
            _item("uid-b", src_b, params=params, status=ItemStatus.PROCESSED, state_rev=1),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    factory_calls = _patch_ocr_engines(monkeypatch)
    merge_calls: list[
        tuple[list[tuple[Path, converter.ConvertOptions]], Path, bool, str, object]
    ] = []
    original_merge = guiops.export_merged_pdf

    def spy_merge(items, dst, *, ocr=False, ocr_lang="ch", ocr_model_dir=None):
        merge_calls.append(
            (
                [(Path(src), opts) for src, opts in items],
                Path(dst),
                ocr,
                ocr_lang,
                ocr_model_dir,
            )
        )
        return original_merge(items, dst, ocr=ocr, ocr_lang=ocr_lang, ocr_model_dir=ocr_model_dir)

    monkeypatch.setattr(guiops, "export_merged_pdf", spy_merge)

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    expected_item_opts = opts_from_params(params)
    gui_pdf = out / "合并文档.pdf"
    assert merge_calls == [
        ([(src_a, expected_item_opts), (src_b, expected_item_opts)], gui_pdf, True, "en", models)
    ]
    assert factory_calls == [("en", models)]
    assert gui_pdf.is_file()

    core_pdf = tmp_path / "core_out" / "merged_ocr.pdf"
    merged = original_merge(
        [(src_a, expected_item_opts), (src_b, expected_item_opts)],
        core_pdf,
        ocr=True,
        ocr_lang="en",
        ocr_model_dir=models,
    )
    assert merged.pages == 2 and merged.dst == core_pdf

    cli_out = tmp_path / "cli_out"
    code = cli_main(
        [
            "-i",
            str(sources),
            "-o",
            str(cli_out),
            "-f",
            "pdf",
            "--pdf-merge",
            "--force",
            "--orient",
            "90",
            "--grayscale",
            "--ocr",
            "--ocr-lang",
            "en",
            "--ocr-model-dir",
            str(models),
        ]
    )
    assert code == 0
    cli_pdfs = list(cli_out.glob("*.pdf"))
    assert len(cli_pdfs) == 1
    cli_pdf = cli_pdfs[0]
    assert factory_calls == [("en", models), ("en", models), ("en", models)]

    gui_data = gui_pdf.read_bytes()
    core_data = core_pdf.read_bytes()
    cli_data = cli_pdf.read_bytes()
    for data in (gui_data, core_data, cli_data):
        assert data.startswith(b"%PDF-") and b"3 Tr" in data
        assert len(_pdf_pages(data)) == 2
    assert _text_signature(gui_data) == _text_signature(core_data) == _text_signature(cli_data)
    for page in _pdf_pages(gui_data):
        assert [run["text"] for run in _extract_text_runs(page)] == [
            "Invoice 2026",
            "中文发票",
        ]
    gui_pages = _pdf_page_images(gui_data, 2)
    core_pages = _pdf_page_images(core_data, 2)
    cli_pages = _pdf_page_images(cli_data, 2)
    for gui_page, core_page, cli_page in zip(gui_pages, core_pages, cli_pages):
        assert gui_page.tobytes() == core_page.tobytes() == cli_page.tobytes()
    assert gui_pages[0].tobytes() != gui_pages[1].tobytes()


# --- editable Word export equivalence (T-GUI-15; FR-30/AC-46) ---------------


def _docx_snapshot(path: Path) -> tuple[object, ...]:
    """Read back a .docx through the package XML and python-docx."""
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert "[Content_Types].xml" in names
        assert "word/document.xml" in names
        assert not any(name.startswith("word/media/") for name in names)
        document_xml = archive.read("word/document.xml")

    from docx import Document

    document = Document(str(path))
    paragraphs = tuple(
        (
            paragraph.text,
            (
                None
                if paragraph.paragraph_format.left_indent is None
                else round(paragraph.paragraph_format.left_indent.pt, 3)
            ),
            (
                None
                if paragraph.paragraph_format.space_before is None
                else round(paragraph.paragraph_format.space_before.pt, 3)
            ),
        )
        for paragraph in document.paragraphs
    )
    tables = tuple(
        tuple(tuple(cell.text for cell in row.cells) for row in table.rows)
        for table in document.tables
    )
    sections = tuple(
        (
            round(section.page_width.pt, 2),
            round(section.page_height.pt, 2),
            section.orientation,
        )
        for section in document.sections
    )
    return document_xml, paragraphs, tables, sections


def test_gui_sources_never_build_ooxml_or_word_layout():
    markers = (
        "add_table(",
        "<w:tbl",
        "w:drawing",
        "w:pict",
        "word/document.xml",
        "word/media/",
        "new Document(",
    )
    offenders: list[str] = []
    for path in sorted(_GUI_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for marker in markers:
            if marker in text:
                offenders.append(f"{path.relative_to(_ROOT).as_posix()}: {marker}")
    assert offenders == []


def test_gui_word_single_export_matches_core_and_spies_docxops_and_ocr(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_document(tmp_path / "sources", "page.png")
    out = tmp_path / "gui_out"
    models = tmp_path / "explicit_models"
    params = ProcessParams(orient="90", grayscale=True)
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = make_window(provider)
    window.actions["menu.ocr.model_dir"].trigger()
    _select_ocr_langs(window, "en")
    window.image_model.append_items(
        [_item("uid-page", src, params=params, status=ItemStatus.PROCESSED, state_rev=1)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    factory_calls = _patch_ocr_engines(monkeypatch)
    expected_opts = replace(opts_from_params(params), ocr_lang="en", ocr_model_dir=models)
    export_calls: list[tuple[Path, Path, converter.ConvertOptions]] = []
    original_export = docxops.export_docx_item

    def spy_export(src_path, dst, opts):
        export_calls.append((Path(src_path), Path(dst), opts))
        return original_export(src_path, dst, opts)

    prepare_calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_prepare = converter.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    monkeypatch.setattr(docxops, "export_docx_item", spy_export)
    monkeypatch.setattr(converter, "prepare_page", spy_prepare)

    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    gui_docx = out / "page.docx"
    assert export_calls == [(src, gui_docx, expected_opts)]
    assert prepare_calls == [(src, expected_opts)]
    assert factory_calls == [("en", models)]
    assert gui_docx.is_file()

    core_docx = tmp_path / "core_out" / "page.docx"
    core_docx.parent.mkdir(parents=True, exist_ok=True)
    result = original_export(src, core_docx, expected_opts)
    assert result.dst == core_docx and result.pages == 1
    assert factory_calls == [("en", models), ("en", models)]

    gui_snapshot = _docx_snapshot(gui_docx)
    core_snapshot = _docx_snapshot(core_docx)
    assert gui_snapshot == core_snapshot
    xml_names = [node.tag.rsplit("}", 1)[-1] for node in ET.fromstring(gui_snapshot[0]).iter()]
    assert "drawing" not in xml_names and "pict" not in xml_names


def test_gui_word_merged_export_matches_core_and_spies_docxops_order(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_document(sources, "a.png", size=(220, 180), accent=(190, 50, 40))
    src_b = _write_document(sources, "b.png", size=(240, 200), accent=(40, 90, 190))
    params_b = ProcessParams(orient="90", brightness=15)
    out = tmp_path / "gui_out"
    models = tmp_path / "explicit_models"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = make_window(provider)
    window.actions["menu.ocr.model_dir"].trigger()
    _select_ocr_langs(window, "en")
    window.image_model.append_items(
        [
            _item("uid-a", src_a, status=ItemStatus.PROCESSED, state_rev=1),
            _item(
                "uid-b",
                src_b,
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=1,
            ),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    factory_calls = _patch_ocr_engines(monkeypatch)
    expected_a = replace(opts_from_params(None), ocr_lang="en", ocr_model_dir=models)
    expected_b = replace(opts_from_params(params_b), ocr_lang="en", ocr_model_dir=models)
    merge_calls: list[tuple[list[tuple[Path, converter.ConvertOptions]], Path]] = []
    original_merge = docxops.export_merged_docx

    def spy_merge(items, dst):
        merge_calls.append(([(Path(src), opts) for src, opts in items], Path(dst)))
        return original_merge(items, dst)

    prepare_calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_prepare = converter.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    monkeypatch.setattr(docxops, "export_merged_docx", spy_merge)
    monkeypatch.setattr(converter, "prepare_page", spy_prepare)

    window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, window)

    gui_docx = out / "合并文档.docx"
    assert merge_calls == [([(src_a, expected_a), (src_b, expected_b)], gui_docx)]
    assert prepare_calls == [(src_a, expected_a), (src_b, expected_b)]
    assert factory_calls == [("en", models)]
    assert gui_docx.is_file()

    core_docx = tmp_path / "core_out" / "merged.docx"
    core_docx.parent.mkdir(parents=True, exist_ok=True)
    result = original_merge([(src_a, expected_a), (src_b, expected_b)], core_docx)
    assert result.dst == core_docx and result.pages == 2
    assert factory_calls == [("en", models), ("en", models)]

    gui_snapshot = _docx_snapshot(gui_docx)
    core_snapshot = _docx_snapshot(core_docx)
    assert gui_snapshot == core_snapshot
    assert len(gui_snapshot[3]) == 2


# --- phone-photo optimisation equivalence (T-GUI-19; FR-31/AC-47) -----------


def test_gui_phone_process_task_spies_core_pipeline_and_matches_core(
    tmp_path, monkeypatch, make_phone_document_photo
):
    src = make_phone_document_photo()
    params = ProcessParams(phone_optimize=True)
    expected_opts = opts_from_params(params)
    assert expected_opts.phone_optimize is True
    assert workers.export_options_from_params(params).phone_optimize is True

    prepare_calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_prepare = converter.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    phone_calls: list[tuple[str, tuple[int, int], str, tuple[int, int]]] = []
    original_phone = phoneops.apply_phone_pipeline

    def spy_phone(img):
        out, steps = original_phone(img)
        phone_calls.append((img.mode, img.size, out.mode, out.size))
        return out, steps

    monkeypatch.setattr(converter, "prepare_page", spy_prepare)
    monkeypatch.setattr(phoneops, "apply_phone_pipeline", spy_phone)

    target = ProcessTarget("uid-phone", 0, src, src.name)
    task = ProcessTask([target], params, dpr=1.0, max_edge=4000)
    results = []
    task.signals.item_done.connect(lambda _uid, _rev, payload: results.append(payload))
    task.run()

    assert len(results) == 1
    result = results[0]
    assert result.status is ItemStatus.PROCESSED
    assert prepare_calls == [(src, expected_opts)]
    assert phone_calls == [("RGB", (360, 460), "L", (240, 360))]

    expected_bytes, width, height = _prepared_rgb_bytes(src, expected_opts)
    assert (width, height) == (240, 360)
    assert result.image is not None and not result.image.isNull()
    assert (result.image.width(), result.image.height()) == (width, height)
    assert _qimage_rgb_bytes(result.image) == expected_bytes


def test_gui_phone_png_export_matches_core_without_cli_support(
    qtbot, tmp_path, make_window, monkeypatch, make_phone_document_photo
):
    src = make_phone_document_photo()
    out = tmp_path / "gui_out"
    params = ProcessParams(phone_optimize=True)
    expected_opts = workers.export_options_from_params(params)
    assert expected_opts.phone_optimize is True
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider)
    window.image_model.append_items(
        [_item("uid-phone", src, params=params, status=ItemStatus.PROCESSED, state_rev=1)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    convert_calls: list[tuple[Path, Path, str, converter.ConvertOptions]] = []
    original_convert = converter.convert_one

    def spy_convert(src_path, dst, fmt, opts):
        convert_calls.append((Path(src_path), Path(dst), fmt, opts))
        return original_convert(src_path, dst, fmt, opts)

    monkeypatch.setattr(converter, "convert_one", spy_convert)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    gui_path = out / "phone_doc_0.png"
    assert gui_path.is_file()
    assert convert_calls == [(src, gui_path, "png", expected_opts)]
    assert convert_calls[0][3].phone_optimize is True

    core_path = tmp_path / "core_out" / "phone_doc_0.png"
    core_path.parent.mkdir(parents=True, exist_ok=True)
    record = original_convert(src, core_path, "png", expected_opts)
    assert record.status == "success", record.reason
    assert _rgb_bytes(gui_path) == _rgb_bytes(core_path)
    with Image.open(gui_path) as saved:
        assert saved.mode == "L" and saved.size == (240, 360)


def test_gui_phone_merged_pdf_forwards_phone_option_and_matches_core(
    qtbot, tmp_path, make_window, monkeypatch, make_phone_document_photo
):
    src_a = make_phone_document_photo()
    src_b = make_phone_document_photo()
    out = tmp_path / "gui_out"
    params = ProcessParams(phone_optimize=True)
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider)
    window.image_model.append_items(
        [
            _item("uid-a", src_a, params=params, status=ItemStatus.PROCESSED, state_rev=1),
            _item("uid-b", src_b, params=params, status=ItemStatus.PROCESSED, state_rev=1),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    merge_calls: list[tuple[list[tuple[Path, converter.ConvertOptions]], Path]] = []
    original_merge = guiops.export_merged_pdf

    def spy_merge(items, dst, *, ocr=False, ocr_lang="ch", ocr_model_dir=None):
        merge_calls.append(([(Path(src), opts) for src, opts in items], Path(dst)))
        return original_merge(items, dst, ocr=ocr, ocr_lang=ocr_lang, ocr_model_dir=ocr_model_dir)

    monkeypatch.setattr(guiops, "export_merged_pdf", spy_merge)

    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)

    expected_item_opts = workers.export_options_from_params(params)
    gui_pdf = out / "合并文档.pdf"
    assert merge_calls == [([(src_a, expected_item_opts), (src_b, expected_item_opts)], gui_pdf)]
    assert all(opts.phone_optimize is True for _src, opts in merge_calls[0][0])
    assert gui_pdf.is_file()

    core_pdf = tmp_path / "core_out" / "merged_phone.pdf"
    core_pdf.parent.mkdir(parents=True, exist_ok=True)
    merged = original_merge(
        [(src_a, expected_item_opts), (src_b, expected_item_opts)], core_pdf, ocr=False
    )
    assert merged.pages == 2
    gui_pages = _pdf_page_images(gui_pdf.read_bytes(), 2)
    core_pages = _pdf_page_images(core_pdf.read_bytes(), 2)
    for gui_page, core_page in zip(gui_pages, core_pages):
        assert gui_page.tobytes() == core_page.tobytes()
        assert gui_page.size == (240, 360)
