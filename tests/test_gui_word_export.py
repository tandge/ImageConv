"""T-GUI-15 tests: editable Word export from the GUI (FR-30 / AC-46).

All tests run under the offscreen Qt platform via pytest-qt; sample images and
PDFs are generated at runtime and waits use ``qtbot.waitUntil`` only (no real
display, system dialogs, network or sleep).  A deterministic fake OCR engine
is injected for every export so the suite runs offline on all CI matrix jobs.
"""

from __future__ import annotations

import hashlib
import threading
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QModelIndex, Qt
from PySide6.QtWidgets import QApplication

from imgconv.core import batch, converter, docxops, guiops, scanops
from imgconv.core.converter import ConvertOptions
from imgconv.core.errors import OcrError
from imgconv.core.ocrops import TextBox
from imgconv.gui import strings, theme, workers
from imgconv.gui.main_window import MainWindow, StatusBar
from imgconv.gui.models import ImageItem, ItemStatus, ProcessParams, opts_from_params
from imgconv.gui.workers import ExportTarget, WordExportResult, WordExportTask

_TIMEOUT_MS = 8000
_LABELS = {220: "A", 240: "B", 260: "C"}


@pytest.fixture(autouse=True)
def _offline_environment(monkeypatch):
    """Keep processed orient=auto thumbnails offline and model selection clean."""

    class _NoTextEngine:
        def detect_orientation(self, _img):
            return None

    monkeypatch.setattr(scanops, "get_ocr_engine", lambda *_args, **_kwargs: _NoTextEngine())
    monkeypatch.delenv("IMGCONV_OCR_MODEL_DIR", raising=False)


class FakeDialogProvider:
    """Injectable picker double for output and OCR model directories."""

    def __init__(
        self,
        output_directory: Path | str | None = None,
        model_directory: Path | str | None = None,
    ) -> None:
        self.output_directory = None if output_directory is None else Path(output_directory)
        self.model_directory = None if model_directory is None else Path(model_directory)
        self.calls: list[tuple[str, object]] = []
        self.on_output_pick = None

    def pick_files(self, parent=None):
        self.calls.append(("files", parent))
        return []

    def pick_directory(self, parent=None):
        self.calls.append(("directory", parent))
        return None

    def pick_output_directory(self, parent=None):
        self.calls.append(("output_directory", parent))
        if self.on_output_pick is not None:
            self.on_output_pick()
        return self.output_directory

    def pick_model_directory(self, parent=None):
        self.calls.append(("model_directory", parent))
        return self.model_directory


class FakeOcrEngine:
    """Deterministic offline engine keyed by the processed raster width."""

    def __init__(
        self,
        *,
        fail_widths: set[int] | frozenset[int] = frozenset(),
        empty: bool = False,
        table: bool = False,
        fallback: bool = False,
    ) -> None:
        self.fail_widths = set(fail_widths)
        self.empty = empty
        self.table = table
        self.fallback = fallback
        self.recognize_calls: list[tuple[int, int]] = []

    def recognize(self, img: Image.Image) -> list[TextBox]:
        self.recognize_calls.append((img.width, img.height))
        if img.width in self.fail_widths:
            raise OcrError("识别失败:坏页")
        if self.empty:
            return []
        label = _LABELS.get(img.width, str(img.width))
        if self.table or self.fallback:
            score = 0.2 if self.fallback else 0.99
            return [
                TextBox(
                    points=((10.0, 10.0), (100.0, 10.0), (100.0, 30.0), (10.0, 30.0)),
                    text=f"{label}1",
                    score=score,
                ),
                TextBox(
                    points=((120.0, 10.0), (210.0, 10.0), (210.0, 30.0), (120.0, 30.0)),
                    text=f"{label}2",
                    score=score,
                ),
                TextBox(
                    points=((10.0, 40.0), (100.0, 40.0), (100.0, 60.0), (10.0, 60.0)),
                    text=f"X{label}",
                    score=score,
                ),
                TextBox(
                    points=((120.0, 40.0), (210.0, 40.0), (210.0, 60.0), (120.0, 60.0)),
                    text=f"Y{label}",
                    score=score,
                ),
            ]
        return [
            TextBox(
                points=((10.0, 10.0), (140.0, 10.0), (140.0, 22.0), (10.0, 22.0)),
                text=f"Page {label} Invoice",
                score=0.99,
            ),
            TextBox(
                points=((10.0, 30.0), (90.0, 30.0), (90.0, 46.0), (10.0, 46.0)),
                text=f"中文{label}",
                score=0.98,
            ),
        ]


class FakeTableEngine(FakeOcrEngine):
    """Backwards-friendly alias used by table tests."""

    def __init__(self, *, fallback: bool = False) -> None:
        super().__init__(table=True, fallback=fallback)


def _write_image(
    directory: Path,
    name: str,
    *,
    size: tuple[int, int] = (220, 180),
    color: tuple[int, int, int] = (200, 100, 50),
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    Image.new("RGB", size, color).save(path)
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


def _select_rows(window: MainWindow, *rows: int) -> None:
    selection = window.grid.selection_model
    assert selection is not None
    selection.clearSelection()
    for row in rows:
        index = window.image_model.index(row, 0)
        selection.select(
            index,
            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
        )


def _select_ocr_langs(window: MainWindow, *langs: str) -> None:
    wanted = set(langs)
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


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)


def _snapshot_files(paths: list[Path]) -> dict[Path, tuple[int, int, str]]:
    return {
        path: (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in paths
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _patch_engine(monkeypatch, engine: FakeOcrEngine) -> list[tuple[str, object]]:
    factory_calls: list[tuple[str, object]] = []

    def factory(lang, model_dir=None):
        factory_calls.append((lang, model_dir))
        return engine

    monkeypatch.setattr(converter, "get_ocr_engine", factory)
    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    monkeypatch.setattr(batch, "get_ocr_engine", factory)
    monkeypatch.setattr(docxops, "get_ocr_engine", factory)
    return factory_calls


def _spy_progress(monkeypatch) -> list[tuple[str, int, int, str]]:
    calls: list[tuple[str, int, int, str]] = []
    original = StatusBar.set_progress

    def spy(self, phase: str, done: int, total: int) -> None:
        original(self, phase, done, total)
        calls.append((phase, done, total, self.progress_label.text()))

    monkeypatch.setattr(StatusBar, "set_progress", spy)
    return calls


def _open_doc(path: Path):
    from docx import Document

    return Document(str(path))


def _paragraph_texts(path: Path) -> list[str]:
    document = _open_doc(path)
    return [paragraph.text for paragraph in document.paragraphs if paragraph.text]


def _assert_clean_package(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert "[Content_Types].xml" in names
        assert "word/document.xml" in names
        assert not any(name.startswith("word/media/") for name in names)
        xml = archive.read("word/document.xml")
    root = ET.fromstring(xml)
    local_names = [node.tag.rsplit("}", 1)[-1] for node in root.iter()]
    assert "drawing" not in local_names
    assert "pict" not in local_names


@pytest.fixture
def make_window(qtbot):
    created: list[MainWindow] = []

    def _make(provider: FakeDialogProvider, **kwargs) -> MainWindow:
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


def _make_ocr_window(make_window, provider: FakeDialogProvider, **kwargs) -> MainWindow:
    window = make_window(provider, **kwargs)
    if provider.model_directory is not None:
        window.actions["menu.ocr.model_dir"].trigger()
    return window


def _expected_opts(
    params: ProcessParams | None,
    *,
    ocr_lang: str = "ch",
    ocr_model_dir: Path | None = None,
    pdf_page: int | None = None,
) -> ConvertOptions:
    return replace(
        opts_from_params(params),
        ocr_lang=ocr_lang,
        ocr_model_dir=ocr_model_dir,
        pdf_page=pdf_page,
    )


def _missing_reason(missing: Path, opts: ConvertOptions) -> str:
    try:
        raster, _steps = converter.prepare_page(missing, opts)
    except Exception as exc:  # noqa: BLE001 - mirrors core failure-record reason
        return str(exc) or exc.__class__.__name__
    close = getattr(raster, "close", None)
    if close is not None:
        close()
    raise AssertionError("missing source unexpectedly prepared")


# --- menu entry / enable states ---------------------------------------------


def test_word_submenu_entries_visual_state_and_empty_list_rules(qtbot, make_window, tmp_path):
    provider = FakeDialogProvider()
    window = make_window(provider)
    menu = window.menus["ocr_pdf"]
    texts = [action.text() for action in menu.actions()]
    assert "导出为可编辑 Word…" in texts
    assert texts.index("导出为可编辑 Word…") == texts.index("每张图片单独 PDF…") + 1
    word_action = window.actions["menu.ocr.word"]
    assert word_action.text() == "导出为可编辑 Word…"
    assert word_action.menu() is window.word_menu
    assert word_action.isEnabled()
    assert [action.text() for action in window.word_menu.actions()] == [
        "合并为单个 Word 文档…",
        "每张图片单独 Word…",
    ]
    assert window.actions["menu.ocr.word_merge"].text() == "合并为单个 Word 文档…"
    assert window.actions["menu.ocr.word_single"].text() == "每张图片单独 Word…"
    assert window.word_menu.styleSheet() == window.pdf_menu.styleSheet()
    assert window.buttons["ocr_pdf"].text() == strings.STRINGS["toolbar.ocr_pdf"] == "双层PDF"
    assert not window.actions["menu.ocr.word_merge"].isEnabled()
    assert not window.actions["menu.ocr.word_single"].isEnabled()
    assert window.actions["menu.ocr.lang.ch"].isEnabled()
    assert window.actions["menu.ocr.lang.en"].isEnabled()
    assert window.actions["menu.ocr.model_dir"].isEnabled()
    assert window.buttons["ocr_pdf"].isEnabled()

    source = _write_image(tmp_path / "sources", "page.png")
    window.image_model.append_items([_item("uid-page", source)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    assert window.actions["menu.ocr.word"].isEnabled()
    assert window.actions["menu.ocr.word_merge"].isEnabled()
    assert window.actions["menu.ocr.word_single"].isEnabled()
    window.clear_list()
    assert window.image_model.rowCount() == 0
    assert window.actions["menu.ocr.word"].isEnabled()
    assert not window.actions["menu.ocr.word_merge"].isEnabled()
    assert not window.actions["menu.ocr.word_single"].isEnabled()
    assert window.actions["menu.ocr.lang.ch"].isEnabled()
    assert window.actions["menu.ocr.model_dir"].isEnabled()


# --- cancelled / empty flows ------------------------------------------------


def test_cancelled_output_directory_and_empty_list_are_silent(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_image(tmp_path / "sources", "photo.png")
    provider = FakeDialogProvider(output_directory=None)
    window = make_window(provider)

    def must_not_export(*_args, **_kwargs):
        raise AssertionError("Word export must not run without an output directory")

    monkeypatch.setattr(docxops, "export_docx_item", must_not_export)
    monkeypatch.setattr(docxops, "export_merged_docx", must_not_export)

    window._run_word_export(merged=False)
    window._run_word_export(merged=True)
    assert provider.calls == []

    window.image_model.append_items([_item("uid-photo", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    before = _snapshot_files([src])

    window.actions["menu.ocr.word_single"].trigger()
    assert provider.calls == [("output_directory", window)]
    assert window._active_export_tasks == []
    assert window.notice_bar.isHidden()
    assert window.status_bar.progress_container.isHidden()
    window.actions["menu.ocr.word_merge"].trigger()
    assert provider.calls == [
        ("output_directory", window),
        ("output_directory", window),
    ]
    assert window._active_export_tasks == []
    assert window.notice_bar.isHidden()
    assert window.status_bar.progress_container.isHidden()
    assert window.image_model.uids() == ["uid-photo"]
    assert _snapshot_files([src]) == before
    assert QApplication.activeModalWidget() is None


# --- single-file mode -------------------------------------------------------


def test_word_single_selected_subset_naming_conflicts_notice_and_state(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_image(sources, "alpha.png", color=(200, 60, 40))
    src_b = _write_image(sources, "beta.png", size=(240, 180), color=(40, 180, 80))
    src_c = _write_image(sources, "gamma.png", color=(40, 80, 220))
    params_b = ProcessParams(grayscale=True, brightness=10)
    models = tmp_path / "explicit_models"
    out = tmp_path / "nested" / "out"
    assert not out.exists()
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [
            _item("uid-a", src_a),
            _item(
                "uid-b",
                src_b,
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=2,
            ),
            _item(
                "uid-c",
                src_c,
                params=ProcessParams(orient="auto"),
                status=ItemStatus.DEGRADED,
                degraded_steps=["orient:detect-failed"],
                state_rev=1,
            ),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    for item in window.image_model.items():
        window.thumbnails.request(item)
    _wait_thumbnails_idle(qtbot, window)
    qtbot.waitUntil(lambda: window.thumbnails.cache_count() >= 2, timeout=_TIMEOUT_MS)
    _select_rows(window, 1)
    assert window.grid.selected_uids() == ["uid-b"]
    _select_ocr_langs(window, "en")

    engine = FakeOcrEngine()
    factory_calls = _patch_engine(monkeypatch, engine)
    export_calls: list[tuple[Path, Path, ConvertOptions]] = []
    original_export = docxops.export_docx_item

    def spy_export(src, dst, opts):
        export_calls.append((Path(src), Path(dst), opts))
        return original_export(src, dst, opts)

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

    monkeypatch.setattr(docxops, "export_docx_item", spy_export)
    monkeypatch.setattr(batch, "sanitize_filename", spy_sanitize)
    monkeypatch.setattr(batch, "resolve_conflict", spy_conflict)

    before_items = [
        (
            item.uid,
            item.source_path,
            item.display_name,
            item.params,
            item.status,
            list(item.degraded_steps),
            item.error,
            item.state_rev,
        )
        for item in window.image_model.items()
    ]
    before_cache = dict(window.thumbnails.cache)
    before_cache_bytes = window.thumbnails.cache_bytes
    before_sources = _snapshot_files([src_a, src_b, src_c])
    expected_opts = _expected_opts(params_b, ocr_lang="en", ocr_model_dir=models)

    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    assert export_calls == [(src_b, out / "beta.docx", expected_opts)]
    assert sanitize_calls == ["beta"]
    assert conflict_calls == [(out / "beta.docx", False)]
    assert factory_calls == [("en", models)]
    assert engine.recognize_calls == [(240, 180)]
    assert out.is_dir()
    assert sorted(path.name for path in out.iterdir()) == ["beta.docx"]
    _assert_clean_package(out / "beta.docx")
    assert _paragraph_texts(out / "beta.docx") == ["Page B Invoice", "中文B"]
    notice = window.notice_bar
    assert notice.level == "success"
    assert not notice.isHidden()
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS
    assert notice.message_label.text() == strings.get(
        "export.word_single_done", success=1, failed=0, output_dir=str(out)
    )
    assert QApplication.activeModalWidget() is None

    first_digest = _sha256(out / "beta.docx")
    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out.iterdir()) == ["beta.docx", "beta_1.docx"]
    assert _sha256(out / "beta.docx") == first_digest
    assert sanitize_calls == ["beta", "beta"]
    assert conflict_calls == [(out / "beta.docx", False), (out / "beta.docx", False)]
    assert _paragraph_texts(out / "beta_1.docx") == ["Page B Invoice", "中文B"]
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.word_single_done", success=1, failed=0, output_dir=str(out)
    )

    after_items = [
        (
            item.uid,
            item.source_path,
            item.display_name,
            item.params,
            item.status,
            list(item.degraded_steps),
            item.error,
            item.state_rev,
        )
        for item in window.image_model.items()
    ]
    assert after_items == before_items
    assert window.image_model.uids() == ["uid-a", "uid-b", "uid-c"]
    assert window.grid.selected_uids() == ["uid-b"]
    assert set(window.thumbnails.cache.keys()) == set(before_cache.keys())
    for key, pixmap in before_cache.items():
        assert window.thumbnails.cache[key] is pixmap
    assert window.thumbnails.cache_bytes == before_cache_bytes
    assert _snapshot_files([src_a, src_b, src_c]) == before_sources


def test_word_single_success_notice_auto_hides_with_injected_timeout(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_image(tmp_path / "sources", "photo.png")
    out = tmp_path / "out"
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider, notice_auto_hide_ms=25)
    window.image_model.append_items([_item("uid-photo", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine())

    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.word_single_done", success=1, failed=0, output_dir=str(out)
    )
    qtbot.waitUntil(notice.isHidden, timeout=2000)
    assert not notice.auto_hide_timer.isActive()


def test_word_single_partial_failure_warning_notice_and_all_failed_error(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_image(sources, "good_a.png", size=(220, 180), color=(200, 60, 40))
    missing = sources / "missing.png"
    src_bad = _write_image(sources, "bad.png", size=(240, 180), color=(40, 180, 80))
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [
            _item("uid-a", src_a),
            _item("uid-missing", missing),
            _item("uid-bad", src_bad),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    engine = FakeOcrEngine(fail_widths={240})
    _patch_engine(monkeypatch, engine)

    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out.iterdir()) == ["good_a.docx"]
    missing_reason = _missing_reason(missing, _expected_opts(None))
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get(
        "export.word_single_done", success=1, failed=2, output_dir=str(out)
    )
    assert lines[1] == strings.get("export.failed_line", name="missing.png", reason=missing_reason)
    assert lines[2] == strings.get("export.failed_line", name="bad.png", reason="识别失败:坏页")
    assert len(lines) == 3
    assert QApplication.activeModalWidget() is None

    all_out = tmp_path / "all_out"
    provider = FakeDialogProvider(output_directory=all_out)
    fail_window = make_window(provider)
    fail_window.image_model.append_items([_item("uid-missing", missing), _item("uid-bad", src_bad)])
    qtbot.waitUntil(lambda: fail_window.image_model.rowCount() == 2, timeout=3000)
    fail_window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, fail_window)
    fail_notice = fail_window.notice_bar
    assert fail_notice.level == "error"
    assert not fail_notice.isHidden()
    assert not fail_notice.auto_hide_timer.isActive()
    fail_lines = fail_notice.message_label.text().splitlines()
    assert fail_lines[0] == strings.get(
        "export.word_single_done", success=0, failed=2, output_dir=str(all_out)
    )
    assert len(fail_lines) == 3
    assert not any(all_out.iterdir())


def test_word_single_table_fallback_warning_is_appended_to_success_notice(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_image(tmp_path / "sources", "table.png", size=(220, 180))
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-table", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine(fallback=True))

    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "table.docx"
    assert dst.is_file()
    document = _open_doc(dst)
    assert document.tables == []
    assert [p.text for p in document.paragraphs if p.text] == ["A1 A2", "XA YA"]
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines == [
        strings.get("export.word_single_done", success=1, failed=0, output_dir=str(out)),
        strings.STRINGS["word.table_fallback"],
    ]


# --- merged mode ------------------------------------------------------------


def test_word_merge_after_drag_reorder_default_name_conflicts_and_notice(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_image(sources, "a.png", size=(220, 180), color=(230, 30, 30))
    src_b = _write_image(sources, "b.png", size=(240, 180), color=(30, 210, 30))
    src_c = _write_image(sources, "c.png", size=(260, 180), color=(30, 30, 220))
    params_b = ProcessParams(grayscale=True, brightness=10)
    out = tmp_path / "merge_out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [
            _item("uid-a", src_a),
            _item(
                "uid-b",
                src_b,
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=1,
            ),
            _item("uid-c", src_c),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    model = window.image_model
    mime = model.mimeData([model.index(2, 0)])
    assert mime is not None
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    assert model.uids() == ["uid-c", "uid-a", "uid-b"]

    engine = FakeOcrEngine()
    factory_calls = _patch_engine(monkeypatch, engine)
    merge_calls: list[tuple[list[tuple[Path, ConvertOptions]], Path]] = []
    original_merge = docxops.export_merged_docx

    def spy_merge(items, dst):
        merge_calls.append(([(Path(src), opts) for src, opts in items], Path(dst)))
        return original_merge(items, dst)

    monkeypatch.setattr(docxops, "export_merged_docx", spy_merge)

    window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "合并文档.docx"
    assert merge_calls == [
        (
            [
                (src_c, _expected_opts(None)),
                (src_a, _expected_opts(None)),
                (src_b, _expected_opts(params_b)),
            ],
            dst,
        )
    ]
    assert factory_calls == [("ch", None)]
    assert engine.recognize_calls == [(260, 180), (220, 180), (240, 180)]
    assert dst.is_file()
    _assert_clean_package(dst)
    document = _open_doc(dst)
    assert len(document.sections) == 3
    assert [p.text for p in document.paragraphs if p.text] == [
        "Page C Invoice",
        "中文C",
        "Page A Invoice",
        "中文A",
        "Page B Invoice",
        "中文B",
    ]
    notice = window.notice_bar
    assert notice.level == "success"
    assert not notice.isHidden()
    assert notice.auto_hide_timer.isActive()
    assert notice.message_label.text() == strings.get(
        "export.word_merge_done", path=str(dst), pages=3
    )

    first_digest = _sha256(dst)
    window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, window)

    dst_1 = out / "合并文档_1.docx"
    assert dst_1.is_file()
    assert _sha256(dst) == first_digest
    assert merge_calls[1][1] == dst
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.word_merge_done", path=str(dst_1), pages=3
    )
    assert model.uids() == ["uid-c", "uid-a", "uid-b"]


def test_word_merge_partial_failure_and_fallback_warning_notice(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_image(sources, "first.png", size=(220, 180), color=(230, 30, 30))
    missing = sources / "missing.png"
    src_b = _write_image(sources, "second.png", size=(240, 180), color=(30, 30, 230))
    out = tmp_path / "merge_out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [_item("uid-a", src_a), _item("uid-missing", missing), _item("uid-b", src_b)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine(fallback=True))

    window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "合并文档.docx"
    assert dst.is_file()
    document = _open_doc(dst)
    assert len(document.sections) == 2
    assert document.tables == []
    assert [p.text for p in document.paragraphs if p.text] == [
        "A1 A2",
        "XA YA",
        "B1 B2",
        "XB YB",
    ]
    missing_reason = _missing_reason(missing, _expected_opts(None))
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.word_merge_done", path=str(dst), pages=2)
    assert lines[1] == strings.get("export.failed_line", name="missing.png", reason=missing_reason)
    assert lines[2] == strings.STRINGS["word.table_fallback"]
    assert len(lines) == 3


def test_word_merge_all_failed_error_and_engine_init_ocr_error(
    qtbot, tmp_path, make_window, monkeypatch
):
    missing = tmp_path / "sources" / "missing.png"
    out = tmp_path / "merge_out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-missing", missing)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine())

    window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, window)

    assert not (out / "合并文档.docx").exists()
    missing_reason = _missing_reason(missing, _expected_opts(None))
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.failed_global", reason=missing_reason)
    assert lines[1] == strings.get("export.failed_line", name="missing.png", reason=missing_reason)
    assert len(lines) == 2

    src_a = _write_image(tmp_path / "sources", "a.png", size=(220, 180))
    src_b = _write_image(tmp_path / "sources", "b.png", size=(240, 180))
    err_out = tmp_path / "engine_err_out"
    err_window = make_window(FakeDialogProvider(output_directory=err_out))
    err_window.image_model.append_items([_item("uid-a", src_a), _item("uid-b", src_b)])
    qtbot.waitUntil(lambda: err_window.image_model.rowCount() == 2, timeout=3000)

    def raise_engine(_lang, _model_dir=None):
        raise OcrError("模型缺失")

    monkeypatch.setattr(converter, "get_ocr_engine", raise_engine)
    monkeypatch.setattr(guiops, "get_ocr_engine", raise_engine)
    monkeypatch.setattr(batch, "get_ocr_engine", raise_engine)
    monkeypatch.setattr(docxops, "get_ocr_engine", raise_engine)
    err_window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, err_window)

    err_notice = err_window.notice_bar
    assert err_notice.level == "error"
    assert not err_notice.isHidden()
    assert not err_notice.auto_hide_timer.isActive()
    err_lines = err_notice.message_label.text().splitlines()
    assert err_lines[0] == strings.get("export.failed_global", reason="模型缺失")
    assert err_lines[1] == strings.get("export.failed_line", name="a.png", reason="模型缺失")
    assert err_lines[2] == strings.get("export.failed_line", name="b.png", reason="模型缺失")
    assert not any(err_out.iterdir())
    assert QApplication.activeModalWidget() is None


def test_word_merge_fatal_write_failure_shows_failed_global(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_image(tmp_path / "sources", "photo.png")
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-photo", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)

    def boom(items, dst):
        raise OSError("merge write failed")

    monkeypatch.setattr(docxops, "export_merged_docx", boom)
    window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, window)

    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    assert notice.message_label.text() == strings.get(
        "export.failed_global", reason="merge write failed"
    )
    assert window._active_export_tasks == []
    assert window.status_bar.progress_container.isHidden()
    assert QApplication.activeModalWidget() is None


# --- progress, background execution, options, PDF page items ----------------


def test_word_export_runs_on_serial_pool_with_export_progress(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_image(sources, "a.png", size=(220, 180))
    src_b = _write_image(sources, "b.png", size=(240, 180))
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-a", src_a), _item("uid-b", src_b)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine())
    main_thread = threading.get_ident()
    worker_threads: list[int] = []
    original_export = docxops.export_docx_item

    def spy_export(src, dst, opts):
        worker_threads.append(threading.get_ident())
        return original_export(src, dst, opts)

    monkeypatch.setattr(docxops, "export_docx_item", spy_export)
    progress_calls = _spy_progress(monkeypatch)
    assert workers.BATCH_POOL_MAX_THREADS == 1
    assert window.batch_pool.maxThreadCount() == 1

    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    assert worker_threads and all(ident != main_thread for ident in worker_threads)
    assert progress_calls
    assert {phase for phase, _done, _total, _label in progress_calls} == {"export"}
    assert {(done, total) for _p, done, total, _l in progress_calls} >= {
        (0, 2),
        (1, 2),
        (2, 2),
    }
    for _phase, done, total, label in progress_calls:
        assert label == strings.get("status.progress.export", done=done, total=total)
    assert window.status_bar.progress_container.isHidden()
    assert window.notice_bar.level == "success"


def test_word_export_uses_effective_ocr_language_and_model_directory(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_image(tmp_path / "sources", "page.png", size=(220, 180))
    models = tmp_path / "explicit_models"
    out = tmp_path / "out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items([_item("uid-page", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    engine = FakeOcrEngine()
    factory_calls = _patch_engine(monkeypatch, engine)

    _select_ocr_langs(window, "ch", "en")
    assert window.ocr_lang == "ch"
    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)
    assert factory_calls == [("ch", models)]

    _select_ocr_langs(window, "en")
    assert window.ocr_lang == "en"
    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)
    assert factory_calls == [("ch", models), ("en", models)]
    assert (out / "page.docx").is_file()
    assert (out / "page_1.docx").is_file()


def test_word_export_supports_pdf_page_items_in_single_and_merged_modes(
    qtbot, tmp_path, make_window, monkeypatch, make_pdf
):
    pdf = make_pdf(
        "report.pdf",
        pages=[(220, 30, 30), (30, 220, 30)],
        page_size=(200.0, 300.0),
    )
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [
            _item(
                "uid-p0",
                pdf,
                source_key="pdf#page=0",
                display_name="report.pdf · 第 1 页",
                pdf_page=0,
                pdf_page_count=2,
                render_status="ready",
            ),
            _item(
                "uid-p1",
                pdf,
                source_key="pdf#page=1",
                display_name="report.pdf · 第 2 页",
                pdf_page=1,
                pdf_page_count=2,
                render_status="ready",
            ),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    engine = FakeOcrEngine()
    _patch_engine(monkeypatch, engine)

    window.actions["menu.ocr.word_single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out.iterdir()) == [
        "report.docx",
        "report_1.docx",
    ]
    assert len(_paragraph_texts(out / "report.docx")) == 2
    assert len(_paragraph_texts(out / "report_1.docx")) == 2
    assert len(engine.recognize_calls) == 2
    assert engine.recognize_calls[0] == engine.recognize_calls[1]

    window.actions["menu.ocr.word_merge"].trigger()
    _wait_export_done(qtbot, window)

    merged = out / "合并文档.docx"
    assert merged.is_file()
    document = _open_doc(merged)
    assert len(document.sections) == 2
    for section in document.sections:
        assert section.page_width.pt == pytest.approx(200.0, abs=1.0)
        assert section.page_height.pt == pytest.approx(300.0, abs=1.0)
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.word_merge_done", path=str(merged), pages=2
    )


# --- direct worker task contract -------------------------------------------


def test_word_export_task_zero_arg_empty_cancel_and_errors(tmp_path):
    progress: list[tuple[int, int, str]] = []
    finished: list[WordExportResult] = []
    failed: list[str] = []
    task = WordExportTask()
    task.signals.progress.connect(lambda done, total, phase: progress.append((done, total, phase)))
    task.signals.finished.connect(finished.append)
    task.signals.failed.connect(failed.append)
    assert task.phase == "export"
    task.run()
    assert progress == []
    assert failed == []
    assert len(finished) == 1
    result = finished[0]
    assert isinstance(result, WordExportResult)
    assert result.mode == "files"
    assert result.total == 0 and result.success == 0 and result.failed == 0
    assert result.results == () and result.merged_dst is None and result.pages == 0
    assert result.cancelled is False and result.warnings == ()

    with pytest.raises(ValueError):
        WordExportTask(mode="bogus")

    src = _write_image(tmp_path / "sources", "photo.png")
    missing = tmp_path / "sources" / "missing.png"
    target = ExportTarget("uid-photo", 0, src, src.name)
    missing_target = ExportTarget("uid-missing", 1, missing, missing.name)

    out = tmp_path / "out"
    cancelled_event = threading.Event()
    cancelled_event.set()
    cancelled_task = WordExportTask(
        [target], out, cancel_event=cancelled_event, signals=workers.TaskSignals()
    )
    cancelled_results: list[WordExportResult] = []
    cancelled_task.signals.finished.connect(cancelled_results.append)
    assert cancelled_task.cancelled is True
    cancelled_task.run()
    assert len(cancelled_results) == 1
    assert cancelled_results[0].cancelled is True
    assert cancelled_results[0].total == 1
    assert cancelled_results[0].results == ()
    assert list(out.iterdir()) == []

    merged_out = tmp_path / "merged_out"
    merged_cancel_event = threading.Event()
    merged_cancel_event.set()
    merged_cancel = WordExportTask(
        [target],
        merged_out,
        mode="merged",
        cancel_event=merged_cancel_event,
        signals=workers.TaskSignals(),
    )
    merged_results: list[WordExportResult] = []
    merged_cancel.signals.finished.connect(merged_results.append)
    merged_cancel.run()
    assert merged_results[0].cancelled is True
    assert merged_results[0].mode == "merged"
    assert merged_results[0].results == ()
    assert list(merged_out.iterdir()) == []

    no_out_failed: list[str] = []
    no_out = WordExportTask([target], None, signals=workers.TaskSignals())
    no_out.signals.failed.connect(no_out_failed.append)
    no_out.run()
    assert len(no_out_failed) == 1
    assert "output_dir" in no_out_failed[0]

    fail_out = tmp_path / "fail_out"
    fail_task = WordExportTask(
        [missing_target], fail_out, mode="files", signals=workers.TaskSignals()
    )
    item_results: list[object] = []
    fail_finished: list[WordExportResult] = []
    fail_progress: list[tuple[int, int, str]] = []
    fail_task.signals.item_done.connect(lambda _uid, _rev, payload: item_results.append(payload))
    fail_task.signals.finished.connect(fail_finished.append)
    fail_task.signals.progress.connect(
        lambda done, total, phase: fail_progress.append((done, total, phase))
    )
    fail_task.run()
    assert len(item_results) == 1
    assert getattr(item_results[0], "status") == "failed"
    assert getattr(item_results[0], "reason")
    assert fail_finished[0].total == 1 and fail_finished[0].success == 0
    assert fail_finished[0].failed == 1
    assert fail_progress == [(0, 1, "export"), (1, 1, "export")]
    assert not (fail_out / "missing.docx").exists()
