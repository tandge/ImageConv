"""T-GUI-02 tests: import files/directories (FR-20, FR-08, AC-36).

All tests run under the offscreen Qt platform and replace the system pickers
with an in-memory ``FakeDialogProvider``.  Background work is awaited through
``qtbot.waitUntil``; no test sleeps for the real 6 s NoticeBar timeout.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

from PIL import Image
from PySide6.QtCore import QModelIndex, QRunnable, Qt
from PySide6.QtWidgets import QApplication, QWidget

from imgconv.core import guiops
from imgconv.gui import models, strings, theme, workers
from imgconv.gui.main_window import MainWindow

_IMPORT_TIMEOUT_MS = 5000

_EXECUTION_ACTIONS = (
    "menu.convert.bmp",
    "menu.convert.png",
    "menu.convert.jpg",
    "menu.convert.webp",
    "menu.convert.tiff",
    "menu.convert.gif",
    "menu.convert.svg",
    "menu.convert.pdf_single",
    "menu.convert.pdf_merge",
    "menu.ocr.merge",
    "menu.ocr.single",
    "menu.process.settings",
    "menu.restore.selected",
    "menu.restore.all",
)


class FakeDialogProvider:
    """Injectable picker double recording calls and returning configured paths."""

    def __init__(
        self,
        files: list[Path] | None = None,
        directory: Path | None = None,
        model_dir: Path | None = None,
    ) -> None:
        self.files = list(files or [])
        self.directory = directory
        self.model_dir = model_dir
        self.calls: list[tuple[str, QWidget | None]] = []

    def pick_files(self, parent: QWidget | None = None) -> list[Path]:
        self.calls.append(("files", parent))
        return [Path(path) for path in self.files]

    def pick_directory(self, parent: QWidget | None = None) -> Path | None:
        self.calls.append(("directory", parent))
        return None if self.directory is None else Path(self.directory)

    def pick_output_directory(self, parent: QWidget | None = None) -> Path | None:
        self.calls.append(("output_directory", parent))
        return None

    def pick_model_directory(self, parent: QWidget | None = None) -> Path | None:
        self.calls.append(("model_directory", parent))
        return self.model_dir


def _window(qtbot, provider: FakeDialogProvider | None = None, **kwargs) -> MainWindow:
    window = MainWindow(dialog_provider=provider, **kwargs)
    qtbot.addWidget(window)
    return window


def _trigger_file_import(window: MainWindow, provider: FakeDialogProvider, files) -> None:
    provider.files = [Path(path) for path in files]
    window.actions["menu.import.file"].trigger()


def _trigger_dir_import(window: MainWindow, provider: FakeDialogProvider, directory: Path) -> None:
    provider.directory = Path(directory)
    window.actions["menu.import.dir"].trigger()


def _wait_import_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._active_import_tasks and window.status_bar.progress_container.isHidden(),
        timeout=_IMPORT_TIMEOUT_MS,
    )


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    snapshot: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            snapshot[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                digest,
            )
    return snapshot


def _item(name: str, *, key: str | None = None) -> models.ImageItem:
    return models.ImageItem(
        uid=f"uid-{name}",
        source_path=Path("sources") / name,
        source_key=key or f"key-{name}",
        display_name=name,
    )


def _failure_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("失败:")]


def test_import_files_preserves_selection_order_and_isolates_corrupt(
    qtbot, tmp_path, make_corrupt_image
):
    valid_b = tmp_path / "valid_b.png"
    valid_a = tmp_path / "valid_a.png"
    Image.new("RGB", (8, 8), (1, 2, 3)).save(valid_b, format="PNG")
    Image.new("RGB", (8, 8), (4, 5, 6)).save(valid_a, format="PNG")
    corrupt = make_corrupt_image("corrupt.jpg")
    provider = FakeDialogProvider(files=[valid_b, corrupt, valid_a])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)

    items = window.image_model.items()
    assert [item.display_name for item in items] == ["valid_b.png", "valid_a.png"]
    assert [item.source_path for item in items] == [valid_b, valid_a]
    assert [item.source_key for item in items] == [
        guiops.normalize_source_key(valid_b),
        guiops.normalize_source_key(valid_a),
    ]
    for item in items:
        assert len(item.uid) == 32
        assert all(char in "0123456789abcdef" for char in item.uid)
        assert item.params is None
        assert item.status is models.ItemStatus.ORIGINAL
        assert item.degraded_steps == []
        assert item.error is None
        assert item.state_rev == 0
    assert len({item.uid for item in items}) == 2

    notice = window.notice_bar
    assert not notice.isHidden()
    assert notice.level == "success"
    text = notice.message_label.text()
    assert text.splitlines()[0] == strings.get(
        "import.done", added=2, duplicate=0, unsupported=0, failed=1
    )
    failure_lines = _failure_lines(text)
    assert len(failure_lines) == 1
    assert failure_lines[0].startswith("失败:corrupt.jpg:")
    reason = failure_lines[0].removeprefix("失败:corrupt.jpg:")
    assert reason.strip()
    assert reason != "path does not exist"

    assert window.grid.empty_state.isHidden()
    assert window.grid.item_count() == 2
    assert window.status_bar.total_label.text() == strings.get("status.total", total=2)
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=0)
    assert window.status_bar.progress_container.isHidden()
    assert not window.is_list_empty()
    for key in _EXECUTION_ACTIONS:
        assert window.actions[key].isEnabled(), key
    assert window.actions["menu.import.file"].isEnabled()
    assert window.actions["menu.import.dir"].isEnabled()
    assert provider.calls == [("files", window)]
    assert window._active_import_tasks == []


def test_import_directory_recursive_sorted_after_existing_items(qtbot, tmp_path, make_mixed_tree):
    tree = make_mixed_tree()
    existing = models.ImageItem(
        uid="existing-uid",
        source_path=tmp_path / "existing.png",
        source_key="existing-key",
        display_name="existing.png",
        params=models.ProcessParams(perspective=True),
        status=models.ItemStatus.PROCESSED,
        degraded_steps=["perspective"],
        error="kept",
        state_rev=5,
    )
    provider = FakeDialogProvider(directory=tree)
    window = _window(qtbot, provider)
    window.image_model.append_items([existing])
    assert window.image_model.rowCount() == 1
    window.actions["menu.import.dir"].trigger()
    _wait_import_done(qtbot, window)

    items = window.image_model.items()
    assert items[0] is existing
    assert existing.display_name == "existing.png"
    assert existing.params == models.ProcessParams(perspective=True)
    assert existing.status is models.ItemStatus.PROCESSED
    assert existing.degraded_steps == ["perspective"]
    assert existing.error == "kept"
    assert existing.state_rev == 5
    assert [item.display_name for item in items[1:]] == ["alpha.png", "beta.jpg", "gamma.gif"]
    assert [item.source_path for item in items[1:]] == [
        tree / "alpha.png",
        tree / "sub" / "beta.jpg",
        tree / "sub" / "deep" / "gamma.gif",
    ]
    assert all(item.status is models.ItemStatus.ORIGINAL for item in items[1:])
    assert window.image_model.rowCount() == 4

    notice = window.notice_bar
    assert notice.level == "success"
    assert not notice.isHidden()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("import.done", added=3, duplicate=0, unsupported=0, failed=1)
    failure_lines = _failure_lines(notice.message_label.text())
    assert len(failure_lines) == 1
    assert failure_lines[0].startswith("失败:corrupt.jpg:")
    assert failure_lines[0].removeprefix("失败:corrupt.jpg:").strip()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=4)
    assert window.grid.item_count() == 4
    assert window.grid.empty_state.isHidden()
    assert window.actions["menu.convert.png"].isEnabled()
    assert provider.calls == [("directory", window)]
    assert window._active_import_tasks == []


def test_import_repeated_path_is_skipped_with_warning(qtbot, make_image):
    image = make_image("PNG")
    provider = FakeDialogProvider(files=[image])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 1
    first_item = window.image_model.items()[0]

    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 1
    assert window.image_model.items()[0] is first_item
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.STRINGS["import.none"] == "未导入任何图片"
    assert lines[1] == strings.get("import.done", added=0, duplicate=1, unsupported=0, failed=0)
    assert not notice.auto_hide_timer.isActive()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=1)
    assert window.grid.item_count() == 1
    assert window.grid.empty_state.isHidden()


def test_import_duplicate_within_batch_and_equivalent_paths(qtbot, tmp_path):
    subdir = tmp_path / "sub"
    subdir.mkdir()
    image = tmp_path / "a.png"
    Image.new("RGB", (8, 8), (7, 8, 9)).save(image, format="PNG")
    equivalent = subdir / ".." / "a.png"
    assert image != equivalent
    assert guiops.normalize_source_key(image) == guiops.normalize_source_key(equivalent)

    window = _window(qtbot, FakeDialogProvider(files=[image, image]))
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 1
    assert [item.display_name for item in window.image_model.items()] == ["a.png"]
    assert window.image_model.items()[0].source_path == image
    notice = window.notice_bar
    assert notice.level == "success"
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("import.done", added=1, duplicate=1, unsupported=0, failed=0)
    assert strings.get("import.duplicate_line", name="a.png") in lines
    assert len(lines) == 2

    existing_window = _window(qtbot, FakeDialogProvider(files=[image]))
    existing_window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, existing_window)
    first_item = existing_window.image_model.items()[0]
    existing_window.dialog_provider.files = [equivalent]
    existing_window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, existing_window)
    assert existing_window.image_model.rowCount() == 1
    assert existing_window.image_model.items()[0] is first_item
    notice = existing_window.notice_bar
    assert notice.level == "warning"
    assert notice.message_label.text().splitlines()[0] == strings.STRINGS["import.none"]
    assert notice.message_label.text().splitlines()[1] == strings.get(
        "import.done", added=0, duplicate=1, unsupported=0, failed=0
    )

    batch_window = _window(qtbot, FakeDialogProvider(files=[image, equivalent]))
    batch_window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, batch_window)
    assert batch_window.image_model.rowCount() == 1
    assert batch_window.image_model.items()[0].source_path == image
    assert batch_window.notice_bar.level == "success"
    assert batch_window.notice_bar.message_label.text().splitlines()[0] == strings.get(
        "import.done", added=1, duplicate=1, unsupported=0, failed=0
    )


def test_import_empty_directory_on_empty_list_warns_with_exact_text(qtbot, tmp_path):
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    provider = FakeDialogProvider(directory=empty_dir)
    window = _window(qtbot, provider)
    window.actions["menu.import.dir"].trigger()
    _wait_import_done(qtbot, window)

    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.STRINGS["import.empty_dir"]
    assert notice.message_label.text() == "所选目录中没有可导入的文件"
    assert not notice.auto_hide_timer.isActive()
    assert window.image_model.rowCount() == 0
    assert window.grid.item_count() == 0
    assert not window.grid.empty_state.isHidden()
    assert window.is_list_empty()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=0)
    assert window.status_bar.progress_container.isHidden()
    assert provider.calls == [("directory", window)]
    assert window._active_import_tasks == []


def test_import_empty_directory_keeps_existing_items_unchanged(qtbot, tmp_path, make_image):
    valid = make_image("PNG")
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    provider = FakeDialogProvider(files=[valid], directory=empty_dir)
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 1
    existing = window.image_model.items()[0]
    window.notice_bar.dismiss()

    window.actions["menu.import.dir"].trigger()
    _wait_import_done(qtbot, window)
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.STRINGS["import.empty_dir"]
    assert not notice.auto_hide_timer.isActive()
    assert window.image_model.rowCount() == 1
    assert window.image_model.items()[0] is existing
    assert window.grid.item_count() == 1
    assert window.grid.empty_state.isHidden()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=1)
    assert window.status_bar.progress_container.isHidden()


def test_import_all_failed_and_skipped_warns_and_keeps_existing_items(
    qtbot, tmp_path, make_image, make_corrupt_image
):
    valid = make_image("PNG")
    corrupt = make_corrupt_image("corrupt.jpg")
    notes = tmp_path / "notes.txt"
    notes.write_text("not an image", encoding="utf-8")
    provider = FakeDialogProvider(files=[valid])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    existing = window.image_model.items()[0]

    provider.files = [corrupt, notes]
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 1
    assert window.image_model.items()[0] is existing
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.STRINGS["import.none"]
    assert lines[1] == strings.get("import.done", added=0, duplicate=0, unsupported=1, failed=1)
    failure_lines = _failure_lines(notice.message_label.text())
    assert len(failure_lines) == 1
    assert failure_lines[0].startswith("失败:corrupt.jpg:")
    assert failure_lines[0].removeprefix("失败:corrupt.jpg:").strip()
    assert window.grid.empty_state.isHidden()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=1)


def test_import_cancel_is_silent_and_starts_no_task(qtbot):
    provider = FakeDialogProvider(files=[], directory=None)
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    window.actions["menu.import.dir"].trigger()

    assert provider.calls == [("files", window), ("directory", window)]
    assert window.notice_bar.isHidden()
    assert window.image_model.rowCount() == 0
    assert window.grid.item_count() == 0
    assert not window.grid.empty_state.isHidden()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=0)
    assert window.status_bar.progress_container.isHidden()
    assert window._active_import_tasks == []
    assert window.batch_pool.activeThreadCount() == 0


def test_import_supported_formats_from_core_including_heic_and_svg(
    qtbot, tmp_path, monkeypatch, make_image, make_heic_image, make_svg
):
    files = [
        make_image("PNG"),
        make_image("JPEG"),
        make_image("BMP"),
        make_image("GIF"),
        make_image("TIFF"),
        make_image("WEBP"),
        make_heic_image(),
        make_svg(),
    ]
    unsupported = tmp_path / "unsupported.ppm"
    Image.new("RGB", (8, 8), (9, 9, 9)).save(unsupported, format="PPM")
    files.append(unsupported)
    seen_skipped_reasons: list[str] = []
    original_inspect = guiops.inspect_import_paths

    def spy_inspect(paths, *, recursive=True, include_pdf=False):
        result = original_inspect(paths, recursive=recursive, include_pdf=include_pdf)
        for candidate in result:
            if candidate.status == "skipped":
                seen_skipped_reasons.append(candidate.reason)
        return result

    monkeypatch.setattr(guiops, "inspect_import_paths", spy_inspect)
    provider = FakeDialogProvider(files=files)
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)

    supported = files[:-1]
    assert [item.source_path for item in window.image_model.items()] == supported
    assert [item.display_name for item in window.image_model.items()] == [
        path.name for path in supported
    ]
    assert seen_skipped_reasons
    assert all(reason.startswith("unsupported format:") for reason in seen_skipped_reasons)
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text().splitlines()[0] == strings.get(
        "import.done", added=len(supported), duplicate=0, unsupported=1, failed=0
    )
    assert window.grid.empty_state.isHidden()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=len(supported))


def test_import_file_accepts_mpo_jpeg_photo(qtbot, tmp_path, make_mpo_image):
    resources = tmp_path / "resources"
    resources.mkdir()
    photo = resources / "book1.jpg"
    photo.write_bytes(make_mpo_image(size=(48, 32), color=(90, 40, 200)).read_bytes())
    provider = FakeDialogProvider(files=[photo])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)

    assert [item.source_path for item in window.image_model.items()] == [photo]
    assert window.notice_bar.level == "success"
    assert _failure_lines(window.notice_bar.message_label.text()) == []


def test_import_directory_accepts_mpo_jpeg_photo(qtbot, tmp_path, make_mpo_image):
    resources = tmp_path / "resources"
    resources.mkdir()
    photo = resources / "book1.jpg"
    photo.write_bytes(make_mpo_image(size=(48, 32), color=(90, 40, 200)).read_bytes())
    provider = FakeDialogProvider(directory=resources)
    window = _window(qtbot, provider)
    window.actions["menu.import.dir"].trigger()
    _wait_import_done(qtbot, window)

    assert [item.source_path for item in window.image_model.items()] == [photo]
    assert window.notice_bar.level == "success"
    assert _failure_lines(window.notice_bar.message_label.text()) == []


def test_import_does_not_modify_or_add_source_files(qtbot, make_mixed_tree):
    tree = make_mixed_tree()
    before = _snapshot_tree(tree)
    provider = FakeDialogProvider(directory=tree)
    window = _window(qtbot, provider)
    window.actions["menu.import.dir"].trigger()
    _wait_import_done(qtbot, window)
    after = _snapshot_tree(tree)

    assert after == before
    assert set(after) == set(before)
    assert window.image_model.rowCount() == 3
    assert window.notice_bar.level == "success"


def test_import_runs_precheck_in_serial_background_pool_with_progress(qtbot, tmp_path, monkeypatch):
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    Image.new("RGB", (8, 8), (11, 22, 33)).save(first, format="PNG")
    Image.new("RGB", (8, 8), (44, 55, 66)).save(second, format="PNG")
    main_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    inspect_calls: list[tuple[int, list[Path], bool]] = []
    normalize_calls: list[int] = []
    original_inspect = guiops.inspect_import_paths
    original_normalize = guiops.normalize_source_key

    def blocking_inspect(paths, *, recursive=True, include_pdf=False):
        inspect_calls.append((threading.get_ident(), [Path(p) for p in paths], recursive))
        entered.set()
        release.wait(timeout=10)
        return original_inspect(paths, recursive=recursive, include_pdf=include_pdf)

    def spy_normalize(path, pdf_page=None):
        normalize_calls.append(threading.get_ident())
        return original_normalize(path, pdf_page=pdf_page)

    monkeypatch.setattr(guiops, "inspect_import_paths", blocking_inspect)
    monkeypatch.setattr(guiops, "normalize_source_key", spy_normalize)
    provider = FakeDialogProvider(files=[first, second])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    try:
        qtbot.waitUntil(entered.is_set, timeout=_IMPORT_TIMEOUT_MS)
        qtbot.waitUntil(
            lambda: not window.status_bar.progress_container.isHidden(),
            timeout=_IMPORT_TIMEOUT_MS,
        )
        assert window.status_bar.progress_label.text() == strings.get(
            "status.progress.import", done=0, total=2
        )
        assert window.status_bar.progress_bar.minimum() == 0
        assert window.status_bar.progress_bar.maximum() == 2
        assert window.status_bar.progress_bar.value() == 0
        assert window.image_model.rowCount() == 0
        assert window.batch_pool.maxThreadCount() == workers.BATCH_POOL_MAX_THREADS == 1
        assert window.batch_pool.activeThreadCount() >= 1
    finally:
        release.set()
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=_IMPORT_TIMEOUT_MS)
    _wait_import_done(qtbot, window)

    assert window.status_bar.progress_container.isHidden()
    assert [item.display_name for item in window.image_model.items()] == [
        first.name,
        second.name,
    ]
    assert [call[1] for call in inspect_calls] == [[first], [second]]
    assert all(call[0] != main_thread for call in inspect_calls)
    assert all(call[2] is True for call in inspect_calls)
    assert len(normalize_calls) == 2
    assert all(ident != main_thread for ident in normalize_calls)
    assert window.notice_bar.level == "success"
    assert window._active_import_tasks == []


def test_consecutive_import_triggers_serialize_and_apply_in_order(qtbot, tmp_path, monkeypatch):
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    Image.new("RGB", (8, 8), (1, 2, 3)).save(first, format="PNG")
    Image.new("RGB", (8, 8), (4, 5, 6)).save(second, format="PNG")
    first_entered = threading.Event()
    release = threading.Event()
    calls: list[list[Path]] = []
    original_inspect = guiops.inspect_import_paths

    def controlled_inspect(paths, *, recursive=True, include_pdf=False):
        calls.append([Path(p) for p in paths])
        if len(calls) == 1:
            first_entered.set()
            release.wait(timeout=10)
        return original_inspect(paths, recursive=recursive, include_pdf=include_pdf)

    monkeypatch.setattr(guiops, "inspect_import_paths", controlled_inspect)
    provider = FakeDialogProvider(files=[first])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    try:
        qtbot.waitUntil(first_entered.is_set, timeout=_IMPORT_TIMEOUT_MS)
        provider.files = [second]
        window.actions["menu.import.file"].trigger()
        assert len(window._active_import_tasks) == 2
        assert calls == [[first]]
        assert window.image_model.rowCount() == 0
    finally:
        release.set()
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=_IMPORT_TIMEOUT_MS)
    _wait_import_done(qtbot, window)

    assert calls == [[first], [second]]
    assert [item.display_name for item in window.image_model.items()] == [
        first.name,
        second.name,
    ]
    assert window._active_import_tasks == []
    assert window.status_bar.progress_container.isHidden()
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text().splitlines()[0] == strings.get(
        "import.done", added=1, duplicate=0, unsupported=0, failed=0
    )


def test_import_unexpected_exception_shows_error_and_keeps_list(qtbot, monkeypatch, make_image):
    existing = _item("existing.png")
    provider = FakeDialogProvider(files=[make_image("PNG")])
    window = _window(qtbot, provider)
    window.image_model.append_items([existing])
    assert window.image_model.rowCount() == 1

    def boom(paths, *, recursive=True, include_pdf=False):
        raise RuntimeError("simulated precheck failure")

    monkeypatch.setattr(guiops, "inspect_import_paths", boom)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert notice.message_label.text() == (
        strings.STRINGS["import.none"] + "\n" + "simulated precheck failure"
    )
    assert notice.message_label.text().startswith("未导入任何图片\n")
    assert not notice.auto_hide_timer.isActive()
    assert window.image_model.rowCount() == 1
    assert window.image_model.items()[0] is existing
    assert window.grid.item_count() == 1
    assert window.grid.empty_state.isHidden()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=1)
    assert window.status_bar.progress_container.isHidden()
    assert window._active_import_tasks == []
    assert QApplication.activeModalWidget() is None


def test_import_success_notice_auto_hides_via_notice_timer(qtbot, make_image):
    image = make_image("PNG")
    provider = FakeDialogProvider(files=[image])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    notice = window.notice_bar
    assert notice.level == "success"
    assert not notice.isHidden()
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS == 6000

    short_window = _window(qtbot, FakeDialogProvider(files=[image]), notice_auto_hide_ms=25)
    short_window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, short_window)
    qtbot.waitUntil(short_window.notice_bar.isHidden, timeout=2000)
    assert short_window.notice_bar.level == "success"
    assert not short_window.notice_bar.auto_hide_timer.isActive()


def test_import_warning_and_error_notices_persist_until_closed_or_replaced(
    qtbot, monkeypatch, make_image, make_corrupt_image
):
    valid = make_image("PNG")
    corrupt_a = make_corrupt_image("corrupt_a.jpg")
    corrupt_b = make_corrupt_image("corrupt_b.jpg")
    provider = FakeDialogProvider(files=[corrupt_a])
    window = _window(qtbot, provider)

    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    assert "失败:corrupt_a.jpg:" in notice.message_label.text()
    notice.close_button.click()
    assert notice.isHidden()
    assert not notice.auto_hide_timer.isActive()

    provider.files = [corrupt_b]
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    assert "失败:corrupt_b.jpg:" in notice.message_label.text()
    assert "corrupt_a.jpg" not in notice.message_label.text()

    def boom(paths, *, recursive=True, include_pdf=False):
        raise RuntimeError("boom message")

    monkeypatch.setattr(guiops, "inspect_import_paths", boom)
    provider.files = [valid]
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    assert notice.message_label.text() == (strings.STRINGS["import.none"] + "\n" + "boom message")
    assert "corrupt_b.jpg" not in notice.message_label.text()
    assert QApplication.activeModalWidget() is None
    notice.close_button.click()
    assert notice.isHidden()


def test_import_notice_truncates_failures_to_ten_lines(qtbot, make_image, make_corrupt_image):
    valid = make_image("PNG")
    corrupts = [make_corrupt_image(f"corrupt_{index:02d}.jpg") for index in range(12)]
    provider = FakeDialogProvider(files=[valid, *corrupts])
    window = _window(qtbot, provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 1
    notice = window.notice_bar
    assert notice.level == "success"
    text = notice.message_label.text()
    lines = text.splitlines()
    assert lines[0] == strings.get("import.done", added=1, duplicate=0, unsupported=0, failed=12)
    failure_lines = _failure_lines(text)
    assert len(failure_lines) == 10
    for index in range(10):
        prefix = f"失败:corrupt_{index:02d}.jpg:"
        matching = [line for line in failure_lines if line.startswith(prefix)]
        assert len(matching) == 1, prefix
        assert matching[0].removeprefix(prefix).strip()
    assert lines[-1] == strings.get("notice.more_failures", n=2)
    assert "…另有 2 张失败" in text
    assert "corrupt_10.jpg" not in text
    assert "corrupt_11.jpg" not in text

    all_failed_window = _window(qtbot, FakeDialogProvider(files=corrupts))
    all_failed_window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, all_failed_window)
    failed_notice = all_failed_window.notice_bar
    assert failed_notice.level == "warning"
    failed_lines = failed_notice.message_label.text().splitlines()
    assert failed_lines[0] == strings.STRINGS["import.none"]
    assert failed_lines[1] == strings.get(
        "import.done", added=0, duplicate=0, unsupported=0, failed=12
    )
    assert len(_failure_lines(failed_notice.message_label.text())) == 10
    assert failed_lines[-1] == strings.get("notice.more_failures", n=2)
    assert all_failed_window.image_model.rowCount() == 0
    assert not all_failed_window.grid.empty_state.isHidden()


def test_image_list_model_append_items_emits_rows_inserted():
    model = models.ImageListModel()
    events: list[tuple[bool, int, int]] = []
    model.rowsInserted.connect(
        lambda parent, first, last: events.append((parent.isValid(), first, last))
    )
    item1 = _item("one.png")
    item2 = _item("two.jpg", key="key-shared")
    item3 = _item("three.bmp")
    model.append_items([])
    assert events == []
    assert model.rowCount() == 0

    model.append_items([item1, item2])
    assert events == [(False, 0, 1)]
    assert model.rowCount() == 2
    assert model.rowCount(QModelIndex()) == 2
    assert model.items() == (item1, item2)
    assert model.source_keys() == {"key-one.png", "key-shared"}
    assert model.data(model.index(0, 0)) == "one.png"
    assert model.data(model.index(1, 0), Qt.ItemDataRole.ToolTipRole) == "two.jpg"
    assert model.data(model.index(1, 0), Qt.ItemDataRole.UserRole) is item2
    assert model.data(model.index(9, 0)) is None

    model.append_items([item3])
    assert events == [(False, 0, 1), (False, 2, 2)]
    assert model.rowCount() == 3
    assert model.items() == (item1, item2, item3)
    assert model.source_keys() == {"key-one.png", "key-shared", "key-three.bmp"}
    assert model.data(model.index(2, 0)) == "three.bmp"


def test_import_task_no_arg_skeleton_compatibility():
    task = workers.ImportTask()
    assert isinstance(task, QRunnable)
    assert task.paths == ()
    assert task.recursive is True
    assert isinstance(task.signals, workers.TaskSignals)
    events: list[object] = []
    task.signals.progress.connect(lambda *args: events.append(args))
    task.signals.finished.connect(events.append)
    task.signals.failed.connect(events.append)
    task.run()
    assert len(events) == 1
    result = events[0]
    assert isinstance(result, workers.ImportResult)
    assert result.candidates == ()
    assert result.source_keys == ()
    assert result.empty_directory is False


def test_import_task_direct_run_reports_candidates_progress_and_keys(tmp_path, make_corrupt_image):
    first = tmp_path / "b.png"
    second = tmp_path / "a.png"
    Image.new("RGB", (8, 8), (1, 1, 1)).save(first, format="PNG")
    Image.new("RGB", (8, 8), (2, 2, 2)).save(second, format="PNG")
    corrupt = make_corrupt_image("bad.jpg")
    signals = workers.TaskSignals()
    progress: list[tuple[int, int, str]] = []
    finished: list[workers.ImportResult] = []
    failed: list[str] = []
    signals.progress.connect(lambda done, total, phase: progress.append((done, total, phase)))
    signals.finished.connect(finished.append)
    signals.failed.connect(failed.append)
    task = workers.ImportTask([first, corrupt, second], recursive=True, signals=signals)
    task.run()

    assert failed == []
    assert progress == [
        (0, 3, "import"),
        (1, 3, "import"),
        (2, 3, "import"),
        (3, 3, "import"),
    ]
    assert len(finished) == 1
    result = finished[0]
    assert isinstance(result, workers.ImportResult)
    assert result.empty_directory is False
    assert [candidate.status for candidate in result.candidates] == ["ok", "failed", "ok"]
    assert [candidate.src for candidate in result.candidates] == [first, corrupt, second]
    assert result.source_keys[0] == guiops.normalize_source_key(first)
    assert result.source_keys[1] is None
    assert result.source_keys[2] == guiops.normalize_source_key(second)


def test_import_task_direct_empty_directory(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    signals = workers.TaskSignals()
    progress: list[tuple[int, int, str]] = []
    finished: list[workers.ImportResult] = []
    signals.progress.connect(lambda done, total, phase: progress.append((done, total, phase)))
    signals.finished.connect(finished.append)
    task = workers.ImportTask([empty], signals=signals)
    task.run()
    assert progress == []
    assert len(finished) == 1
    result = finished[0]
    assert result.empty_directory is True
    assert result.candidates == ()
    assert result.source_keys == ()
