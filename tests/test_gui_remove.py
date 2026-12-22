"""T-GUI-12 tests: remove / clear session list items (FR-28 / AC-44).

All tests run under the offscreen Qt platform via pytest-qt; sample images
are generated at runtime with Pillow and waits use ``qtbot.waitUntil`` /
``qtbot.waitSignal`` only (no real display, system dialogs, network or
sleep).  Removal and clear operate strictly on the in-memory session list:
disk source files are never modified, remaining rows keep their relative
order and processing state, in-flight background results for removed rows are
discarded, and the grid context menu / Delete key share one action path.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QPoint, Qt
from PySide6.QtGui import QContextMenuEvent, QImage, QKeySequence
from PySide6.QtWidgets import QApplication, QDialog

from imgconv.gui import strings, theme, workers
from imgconv.gui.grid_view import context_menu_icon, menu_stylesheet
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ImageItem,
    ImageListModel,
    ItemStatus,
    ProcessParams,
    format_process_summary,
)
from imgconv.gui.thumbnails import ThumbnailManager, dpr_bucket

_TIMEOUT_MS = 8000

# Mirrors imgconv.gui.main_window action groups (FR-19 / T-GUI-01 contract).
_EXECUTION_ACTION_KEYS = (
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
_ALWAYS_ENABLED_ACTION_KEYS = (
    "menu.import.file",
    "menu.import.dir",
    "menu.convert.pdf",
    "menu.ocr.lang.ch",
    "menu.ocr.lang.en",
    "menu.ocr.model_dir",
)


class FakeDialogProvider:
    """Injectable picker double covering import, export and OCR model picks."""

    def __init__(
        self,
        *,
        files: list[Path] | None = None,
        directory: Path | None = None,
        output_directory: Path | None = None,
        model_directory: Path | None = None,
    ) -> None:
        self.files = list(files or [])
        self.directory = directory
        self.output_directory = output_directory
        self.model_directory = model_directory
        self.calls: list[tuple[str, object]] = []

    def pick_files(self, parent=None):
        self.calls.append(("files", parent))
        return [Path(path) for path in self.files]

    def pick_directory(self, parent=None):
        self.calls.append(("directory", parent))
        return None if self.directory is None else Path(self.directory)

    def pick_output_directory(self, parent=None):
        self.calls.append(("output_directory", parent))
        if self.output_directory is None:
            return None
        return Path(self.output_directory)

    def pick_model_directory(self, parent=None):
        self.calls.append(("model_directory", parent))
        if self.model_directory is None:
            return None
        return Path(self.model_directory)


def _write_image(
    directory: Path,
    name: str,
    *,
    size: tuple[int, int] = (80, 60),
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


def _dpr(window: MainWindow) -> float:
    return dpr_bucket(float(window.grid.view.devicePixelRatioF()))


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


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)


def _wait_process_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._process_running
        and not window._active_process_tasks
        and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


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


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    snapshot: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            snapshot[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return snapshot


def _cell_center(view, row: int) -> QPoint:
    index = view.model().index(row, 0)
    view.scrollTo(index)
    return view.visualRect(index).center()


def _blank_pos(view) -> QPoint:
    viewport = view.viewport()
    blank = QPoint(viewport.width() - 5, viewport.height() - 5)
    assert not view.indexAt(blank).isValid()
    return blank


def _patch_menu_show(monkeypatch, view):
    """Capture context-menu openings without entering the modal popup loop."""
    shown: list[tuple[QPoint, object]] = []

    def fake_show(global_pos: QPoint) -> None:
        shown.append((QPoint(global_pos), view.build_context_menu()))

    monkeypatch.setattr(view, "show_context_menu", fake_show)
    return shown


def _context_entries(menu):
    actions = menu.actions()
    assert len(actions) == 3, [action.text() for action in actions]
    remove_action, separator, clear_action = actions
    assert not remove_action.isSeparator()
    assert separator.isSeparator()
    assert not clear_action.isSeparator()
    assert remove_action.objectName() == "contextRemoveSelected"
    assert clear_action.objectName() == "contextClearList"
    return remove_action, separator, clear_action


def _assert_menu_style(menu) -> None:
    assert menu.objectName() == "gridContextMenu"
    assert menu.minimumWidth() == theme.MENU_MIN_WIDTH
    assert menu.font().pixelSize() == theme.FONT_BODY_SIZE
    qss = menu.styleSheet()
    assert qss == menu_stylesheet()
    assert theme.MENU_RADIUS == 12
    assert theme.MENU_ITEM_HEIGHT == 30
    assert theme.ICON_SIZE_SM == 16
    assert f"background-color: {theme.MENU_MATERIAL};" in qss
    assert f"border: 1px solid {theme.SEP};" in qss
    assert f"border-radius: {theme.MENU_RADIUS}px;" in qss
    assert f"height: {theme.MENU_ITEM_HEIGHT}px;" in qss
    assert f"width: {theme.ICON_SIZE_SM}px;" in qss
    assert f"height: {theme.ICON_SIZE_SM}px;" in qss
    assert f"background-color: {theme.ACCENT};" in qss
    assert f"background-color: {theme.ACCENT_PRESSED};" in qss
    assert f"color: {theme.LABEL_ON_ACCENT};" in qss
    assert f"color: {theme.LABEL_DISABLED};" in qss
    assert "background-color: transparent;" in qss
    assert f"height: 1px; background-color: {theme.SEP};" in qss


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


# --- model: remove_uids / clear_list (FR-28, ARCHITECTURE §10.11) ------------


def test_remove_uids_contiguous_ranges_preserve_order_state_and_identity():
    model = ImageListModel()
    originals = [
        _item("u0", Path("0.png")),
        _item(
            "u1",
            Path("1.png"),
            params=ProcessParams(grayscale=True),
            status=ItemStatus.PROCESSED,
            state_rev=2,
        ),
        _item(
            "u2",
            Path("2.png"),
            params=ProcessParams(perspective=True),
            status=ItemStatus.DEGRADED,
            degraded_steps=["perspective:detect-failed"],
            state_rev=1,
        ),
        _item("u3", Path("3.png"), status=ItemStatus.FAILED, error="decode failed", state_rev=3),
        _item(
            "u4",
            Path("4.png"),
            params=ProcessParams(bw=True),
            status=ItemStatus.PROCESSED,
            state_rev=4,
        ),
    ]
    model.append_items(originals)

    events: list[tuple[int, int]] = []
    resets: list[bool] = []
    layouts: list[bool] = []
    model.rowsRemoved.connect(lambda _parent, first, last: events.append((first, last)))
    model.modelReset.connect(lambda *_: resets.append(True))
    model.layoutChanged.connect(lambda *_: layouts.append(True))

    removed = model.remove_uids(["u1", "u2", "u4", "missing", "u1"])

    assert removed == 3
    # Rows 1..2 and 4 are removed as two contiguous spans, never a reset.
    assert sorted(events) == [(1, 2), (4, 4)]
    assert len(events) == 2
    assert resets == [] and layouts == []

    remaining = model.items()
    assert [item.uid for item in remaining] == ["u0", "u3"]
    assert remaining[0] is originals[0]
    assert remaining[1] is originals[3]
    assert remaining[0].params is None and remaining[0].state_rev == 0
    assert remaining[1].status is ItemStatus.FAILED
    assert remaining[1].error == "decode failed"
    assert remaining[1].degraded_steps == []
    assert remaining[1].state_rev == 3
    assert model.uids() == ["u0", "u3"]
    assert model.row_for_uid("u1") is None

    events.clear()
    assert model.remove_uids([]) == 0
    assert model.remove_uids(["unknown"]) == 0
    assert model.remove_uids(["u1", "u2"]) == 0
    assert events == [] and resets == [] and layouts == []


def test_clear_list_emits_single_rows_removed_no_reset_and_allows_append():
    model = ImageListModel()
    model.append_items([_item(f"u{index}", Path(f"{index}.png")) for index in range(4)])
    events: list[tuple[int, int]] = []
    resets: list[bool] = []
    layouts: list[bool] = []
    model.rowsRemoved.connect(lambda _parent, first, last: events.append((first, last)))
    model.modelReset.connect(lambda *_: resets.append(True))
    model.layoutChanged.connect(lambda *_: layouts.append(True))

    assert model.clear_list() == 4
    assert events == [(0, 3)]
    assert resets == [] and layouts == []
    assert model.rowCount() == 0
    assert model.items() == ()

    events.clear()
    assert model.clear_list() == 0
    assert events == [] and resets == [] and layouts == []

    fresh = _item(
        "u-new",
        Path("new.png"),
        params=ProcessParams(bw=True),
        status=ItemStatus.PROCESSED,
        state_rev=5,
    )
    model.append_items([fresh])
    assert model.rowCount() == 1
    assert model.items()[0] is fresh
    assert model.items()[0].params == ProcessParams(bw=True)
    assert model.items()[0].status is ItemStatus.PROCESSED
    assert model.items()[0].state_rev == 5


# --- context menu surface, entries, enabled rules and right-click ------------


def test_grid_context_menu_entries_style_icons_and_shortcut(qtbot, tmp_path, make_window):
    provider = FakeDialogProvider()
    window = make_window(provider)
    paths = [_write_image(tmp_path / "sources", f"img{index}.png") for index in range(2)]
    window.image_model.append_items([_item(f"u{index}", path) for index, path in enumerate(paths)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    _select_rows(window, 0)

    menu = window.grid.build_context_menu()

    _assert_menu_style(menu)
    remove_action, separator, clear_action = _context_entries(menu)
    assert remove_action.text() == strings.STRINGS["menu.context.remove_selected"] == "移除选中图片"
    assert clear_action.text() == strings.STRINGS["menu.context.clear_list"] == "清空列表"
    assert remove_action.isEnabled() is True
    assert clear_action.isEnabled() is True
    assert remove_action.shortcut() == QKeySequence(Qt.Key.Key_Delete)
    assert remove_action.shortcutContext() == Qt.ShortcutContext.WidgetShortcut
    assert remove_action.isShortcutVisibleInContextMenu() is True
    assert clear_action.shortcut().isEmpty()
    for action in (remove_action, clear_action):
        icon = action.icon()
        assert icon.isNull() is False
        assert icon.pixmap(16, 16).isNull() is False
    assert context_menu_icon("remove").isNull() is False
    assert context_menu_icon("clear").isNull() is False


def test_context_menu_enabled_rules_and_no_toolbar_mutation(qtbot, tmp_path, make_window):
    provider = FakeDialogProvider()
    window = make_window(provider)

    menu = window.grid.build_context_menu()
    remove_action, _separator, clear_action = _context_entries(menu)
    assert remove_action.isEnabled() is False
    assert clear_action.isEnabled() is False
    remove_action.trigger()
    clear_action.trigger()
    assert window.image_model.rowCount() == 0
    assert window.notice_bar.isHidden()

    paths = [_write_image(tmp_path / "sources", f"img{index}.png") for index in range(2)]
    window.image_model.append_items([_item(f"u{index}", path) for index, path in enumerate(paths)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)

    menu = window.grid.build_context_menu()
    remove_action, _separator, clear_action = _context_entries(menu)
    assert remove_action.isEnabled() is False
    assert clear_action.isEnabled() is True
    remove_action.trigger()
    assert window.image_model.rowCount() == 2
    assert window.notice_bar.isHidden()

    _select_rows(window, 1)
    menu = window.grid.build_context_menu()
    remove_action, _separator, clear_action = _context_entries(menu)
    assert remove_action.isEnabled() is True
    assert clear_action.isEnabled() is True

    window.grid.clear_selection()
    menu = window.grid.build_context_menu()
    remove_action, _separator, clear_action = _context_entries(menu)
    assert remove_action.isEnabled() is False
    assert clear_action.isEnabled() is True

    window.clear_list()
    menu = window.grid.build_context_menu()
    remove_action, _separator, clear_action = _context_entries(menu)
    assert remove_action.isEnabled() is False
    assert clear_action.isEnabled() is False

    # The top toolbar stays the five business big buttons; remove/clear are
    # never registered as global window actions (FR-28, UI-Spec §3.3).
    assert len(window.tool_buttons) == 5
    assert "menu.context.remove_selected" not in window.actions
    assert "menu.context.clear_list" not in window.actions
    forbidden = {
        strings.STRINGS["menu.context.remove_selected"],
        strings.STRINGS["menu.context.clear_list"],
    }
    assert all(action.text() not in forbidden for action in window.actions.values())


def test_right_click_selects_unselected_preserves_multi_and_blank_menu(
    qtbot, tmp_path, make_window, monkeypatch
):
    provider = FakeDialogProvider()
    window = make_window(provider)
    paths = [_write_image(tmp_path / "sources", f"img{index}.png") for index in range(4)]
    window.image_model.append_items([_item(f"u{index}", path) for index, path in enumerate(paths)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 4, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    view = window.grid.view
    shown = _patch_menu_show(monkeypatch, view)

    # Right-clicking an unselected cell single-selects it before the menu.
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=_cell_center(view, 1))
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=3000)
    assert window.grid.selected_uids() == ["u1"]
    assert view.hasFocus() is True
    remove_action, _separator, clear_action = _context_entries(shown[-1][1])
    assert remove_action.isEnabled() is True and clear_action.isEnabled() is True

    # Right-clicking inside a multi-selection preserves all selected rows.
    _select_rows(window, 0, 2)
    assert window.grid.selected_uids() == ["u0", "u2"]
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=_cell_center(view, 0))
    qtbot.waitUntil(lambda: len(shown) == 2, timeout=3000)
    assert window.grid.selected_uids() == ["u0", "u2"]

    # Right-clicking an unselected cell while several are selected narrows it.
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=_cell_center(view, 3))
    qtbot.waitUntil(lambda: len(shown) == 3, timeout=3000)
    assert window.grid.selected_uids() == ["u3"]

    # Right-clicking blank space opens the same menu without changing selection.
    blank = _blank_pos(view)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=blank)
    qtbot.waitUntil(lambda: len(shown) == 4, timeout=3000)
    assert window.grid.selected_uids() == ["u3"]
    remove_action, _separator, clear_action = _context_entries(shown[-1][1])
    assert remove_action.isEnabled() is True and clear_action.isEnabled() is True

    # A context-menu event on an unselected cell follows the same selection rule.
    _select_rows(window, 0, 2)
    pos = _cell_center(view, 1)
    global_pos = view.viewport().mapToGlobal(pos)
    event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, global_pos)
    QApplication.sendEvent(view.viewport(), event)
    qtbot.waitUntil(lambda: len(shown) == 5, timeout=3000)
    assert window.grid.selected_uids() == ["u1"]


def test_empty_state_and_blank_context_menu_open_disabled_without_selection(
    qtbot, make_window, monkeypatch
):
    provider = FakeDialogProvider()
    window = make_window(provider)
    view = window.grid.view
    shown = _patch_menu_show(monkeypatch, view)
    assert not window.grid.empty_state.isHidden()

    qtbot.mouseClick(window.grid.empty_state, Qt.MouseButton.RightButton, pos=QPoint(5, 5))
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=3000)
    remove_action, _separator, clear_action = _context_entries(shown[-1][1])
    assert remove_action.isEnabled() is False
    assert clear_action.isEnabled() is False
    remove_action.trigger()
    clear_action.trigger()
    assert window.image_model.rowCount() == 0
    assert window.notice_bar.isHidden()

    empty_global = window.grid.empty_state.mapToGlobal(QPoint(40, 40))
    event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(40, 40), empty_global)
    QApplication.sendEvent(window.grid.empty_state, event)
    qtbot.waitUntil(lambda: len(shown) == 2, timeout=3000)
    remove_action, _separator, clear_action = _context_entries(shown[-1][1])
    assert remove_action.isEnabled() is False and clear_action.isEnabled() is False

    grid_global = window.grid.mapToGlobal(QPoint(8, 8))
    grid_event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(8, 8), grid_global)
    QApplication.sendEvent(window.grid, grid_event)
    qtbot.waitUntil(lambda: len(shown) == 3, timeout=3000)
    assert window.grid.selected_count() == 0


# --- window remove / clear flows --------------------------------------------


def test_remove_selected_via_context_menu_updates_notice_status_and_keeps_sources(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    paths = [
        _write_image(sources, f"img{index}.png", color=(30 + index * 40, 90, 160))
        for index in range(4)
    ]
    provider = FakeDialogProvider()
    window = make_window(provider)
    originals = [
        _item("u0", paths[0]),
        _item(
            "u1",
            paths[1],
            params=ProcessParams(grayscale=True),
            status=ItemStatus.PROCESSED,
            state_rev=2,
        ),
        _item(
            "u2",
            paths[2],
            params=ProcessParams(perspective=True),
            status=ItemStatus.DEGRADED,
            degraded_steps=["perspective:detect-failed"],
            state_rev=1,
        ),
        _item("u3", paths[3], status=ItemStatus.FAILED, error="decode failed", state_rev=3),
    ]
    window.image_model.append_items(originals)
    qtbot.waitUntil(lambda: window.grid.item_count() == 4, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    before = _snapshot_tree(sources)

    view = window.grid.view
    shown = _patch_menu_show(monkeypatch, view)
    _select_rows(window, 1, 3)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=_cell_center(view, 3))
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=3000)
    assert window.grid.selected_uids() == ["u1", "u3"]
    remove_action, _separator, clear_action = _context_entries(shown[-1][1])
    assert remove_action.isEnabled() is True and clear_action.isEnabled() is True

    remove_action.trigger()
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)

    remaining = window.image_model.items()
    assert [item.uid for item in remaining] == ["u0", "u2"]
    assert remaining[0] is originals[0]
    assert remaining[1] is originals[2]
    assert remaining[1].params == ProcessParams(perspective=True)
    assert remaining[1].status is ItemStatus.DEGRADED
    assert remaining[1].degraded_steps == ["perspective:detect-failed"]
    assert remaining[1].state_rev == 1

    assert window.grid.selected_count() == 0
    assert window.status_bar.total_label.text() == strings.get("status.total", total=2)
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=0)
    assert window.process_dialog.scope_label.text() == strings.get("dialog.process.scope.all", n=2)
    assert window.grid.empty_state.isHidden()
    assert window.grid.item_count() == 2

    notice = window.notice_bar
    assert notice.level == "info"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.get("remove.done", n=2)
    assert notice.message_label.text() == "已移除 2 张图片"
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS == 6000

    assert _snapshot_tree(sources) == before
    assert all(path.is_file() for path in paths)
    for key in _EXECUTION_ACTION_KEYS:
        assert window.actions[key].isEnabled(), key
    assert QApplication.activeModalWidget() is None


def test_clear_list_via_blank_context_menu_enters_empty_state_preserves_settings_and_sources(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    paths = [
        _write_image(sources, f"img{index}.png", color=(50 + index * 30, 120, 200))
        for index in range(3)
    ]
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    provider = FakeDialogProvider(model_directory=model_dir)
    window = make_window(provider)
    items = [_item(f"u{index}", path) for index, path in enumerate(paths)]
    window.image_model.append_items(items)
    qtbot.waitUntil(lambda: window.grid.item_count() == 3, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    before = _snapshot_tree(sources)

    zoom_width = window.grid.zoom_in()
    assert zoom_width != theme.CELL_DEFAULT
    assert window.grid.cell_width == zoom_width
    assert window.status_bar.zoom_label.text() == strings.get("status.zoom", width=zoom_width)

    dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    dialog.perspective_check.setChecked(True)
    dialog.grayscale_check.setChecked(True)
    dialog.brightness_check.setChecked(True)
    dialog.brightness_manual_radio.setChecked(True)
    dialog.brightness_spin.lineEdit().setText("25")
    params_before = dialog.build_params()
    assert params_before == ProcessParams(perspective=True, brightness=25, grayscale=True)
    dialog.cancel_button.click()
    qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=2000)

    window._set_ocr_lang("en")
    window.actions["menu.ocr.model_dir"].trigger()
    assert window.ocr_lang == "en"
    assert window.ocr_langs == ("en",)
    assert window.actions["menu.ocr.lang.en"].isChecked() is True
    assert window.ocr_model_dir == model_dir
    assert window.effective_ocr_model_dir() == model_dir
    assert window.status_bar.ocr_lang_label.text() == strings.ocr_lang_status("en")
    assert window.status_bar.model_label.text() == strings.STRINGS["status.ocr.custom"]
    assert window.actions["menu.ocr.model_reset"].isEnabled() is True

    _select_rows(window, 1)
    window.grid.set_running_uids({"u0", "u1", "u2"})
    view = window.grid.view
    shown = _patch_menu_show(monkeypatch, view)
    blank = _blank_pos(view)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=blank)
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=3000)
    assert window.grid.selected_uids() == ["u1"]
    remove_action, _separator, clear_action = _context_entries(shown[-1][1])
    assert remove_action.isEnabled() is True and clear_action.isEnabled() is True

    clear_action.trigger()
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 0, timeout=3000)

    assert window.is_list_empty()
    assert window.image_model.uids() == []
    assert window.grid.item_count() == 0
    assert not window.grid.empty_state.isHidden()
    assert window.grid.view.isHidden()
    assert window.grid.selected_count() == 0
    assert window.grid.running_uids == set()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=0)
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=0)
    assert dialog.scope_label.text() == strings.get("dialog.process.scope.all", n=0)

    # Zoom, process-panel parameters and OCR config survive the clear.
    assert window.grid.cell_width == zoom_width
    assert window.status_bar.zoom_label.text() == strings.get("status.zoom", width=zoom_width)
    assert dialog.build_params() == params_before
    assert window.ocr_lang == "en"
    assert window.actions["menu.ocr.lang.en"].isChecked() is True
    assert window.status_bar.ocr_lang_label.text() == strings.ocr_lang_status("en")
    assert window.ocr_model_dir == model_dir
    assert window.effective_ocr_model_dir() == model_dir
    assert window.status_bar.model_label.text() == strings.STRINGS["status.ocr.custom"]
    assert window.actions["menu.ocr.model_reset"].isEnabled() is True

    for key in _EXECUTION_ACTION_KEYS:
        assert window.actions[key].isEnabled() is False, key
    for key in _ALWAYS_ENABLED_ACTION_KEYS:
        assert window.actions[key].isEnabled() is True, key
    assert len(window.tool_buttons) == 5
    assert all(button.isEnabled() for button in window.tool_buttons)

    notice = window.notice_bar
    assert notice.level == "info"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.STRINGS["clear.done"] == "已清空列表"
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS == 6000

    assert _snapshot_tree(sources) == before
    assert all(path.is_file() for path in paths)
    assert QApplication.activeModalWidget() is None


def test_exports_after_removal_exclude_removed_items(qtbot, tmp_path, make_window):
    sources = tmp_path / "sources"
    paths = [
        _write_image(sources, f"{name}.png", color=(80 + index * 40, 60, 180))
        for index, name in enumerate(("a", "b", "c"))
    ]
    out = tmp_path / "out"
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider)
    window.image_model.append_items([_item(f"u-{name}", path) for name, path in zip("abc", paths)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 3, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    before = _snapshot_tree(sources)

    _select_rows(window, 1)
    assert window.remove_selected() == 1
    assert [item.uid for item in window.image_model.items()] == ["u-a", "u-c"]
    assert window.selected_uids() == []
    assert window.target_uids() == ["u-a", "u-c"]
    assert [target.uid for target in window._export_target_snapshot()] == ["u-a", "u-c"]

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out.iterdir()) == ["a.png", "c.png"]
    assert (out / "a.png").is_file()
    assert (out / "c.png").is_file()
    assert not (out / "b.png").exists()
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.done", success=2, failed=0, output_dir=str(out)
    )
    assert _snapshot_tree(sources) == before
    assert QApplication.activeModalWidget() is None


def test_clear_then_reimport_process_and_export_works(qtbot, tmp_path, make_window):
    sources = tmp_path / "sources"
    old_a = _write_image(sources, "old_a.png", color=(120, 40, 60))
    old_b = _write_image(sources, "old_b.png", color=(40, 140, 80))
    new = _write_image(sources, "new.png", color=(30, 80, 210))
    out = tmp_path / "out"
    provider = FakeDialogProvider(files=[old_a, old_b], output_directory=out)
    window = make_window(provider)
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 2
    _wait_thumbnails_idle(qtbot, window)
    before = _snapshot_tree(sources)

    assert window.clear_list() == 2
    qtbot.waitUntil(lambda: window.is_list_empty(), timeout=3000)
    assert window.image_model.rowCount() == 0
    assert not window.grid.empty_state.isHidden()
    assert window.grid.item_count() == 0
    for key in _EXECUTION_ACTION_KEYS:
        assert window.actions[key].isEnabled() is False, key
    for key in _ALWAYS_ENABLED_ACTION_KEYS:
        assert window.actions[key].isEnabled() is True, key

    provider.files = [new]
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)
    assert window.image_model.rowCount() == 1
    imported = window.image_model.items()[0]
    assert imported.source_path == new
    assert window.grid.empty_state.isHidden()
    assert window.grid.item_count() == 1
    for key in _EXECUTION_ACTION_KEYS:
        assert window.actions[key].isEnabled() is True, key
    _wait_thumbnails_idle(qtbot, window)

    window.actions["menu.process.settings"].trigger()
    dialog = window.process_dialog
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    dialog.grayscale_check.setChecked(True)
    dialog.execute_button.click()
    _wait_process_done(qtbot, window)
    processed = window.image_model.items()[0]
    assert processed.status is ItemStatus.PROCESSED
    assert processed.state_rev == 1
    assert processed.params == ProcessParams(grayscale=True)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)
    assert sorted(path.name for path in out.iterdir()) == ["new.png"]
    assert (out / "new.png").is_file()
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.done", success=1, failed=0, output_dir=str(out)
    )
    assert _snapshot_tree(sources) == before
    assert QApplication.activeModalWidget() is None


# --- Delete shortcut focus / modal rules ------------------------------------


def test_delete_key_requires_grid_focus_selection_and_no_modal_or_panel_input(
    qtbot, tmp_path, make_window
):
    provider = FakeDialogProvider()
    window = make_window(provider)
    paths = [_write_image(tmp_path / "sources", f"img{index}.png") for index in range(3)]
    window.image_model.append_items([_item(f"u{index}", path) for index, path in enumerate(paths)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 3, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    view = window.grid.view

    # No selection: Delete does nothing even with grid focus.
    view.setFocus()
    qtbot.waitUntil(view.hasFocus, timeout=2000)
    qtbot.keyClick(view, Qt.Key.Key_Delete)
    assert window.image_model.rowCount() == 3
    assert window.notice_bar.isHidden()

    _select_rows(window, 1)
    view.setFocus()
    qtbot.waitUntil(view.hasFocus, timeout=2000)
    qtbot.keyClick(view, Qt.Key.Key_Delete)
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    assert [item.uid for item in window.image_model.items()] == ["u0", "u2"]
    assert window.notice_bar.message_label.text() == strings.get("remove.done", n=1)

    # Panel input focus: Delete belongs to the editor and the grid ignores it.
    _select_rows(window, 0)
    window.actions["menu.process.settings"].trigger()
    dialog = window.process_dialog
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    dialog.brightness_check.setChecked(True)
    dialog.brightness_manual_radio.setChecked(True)
    edit = dialog.brightness_spin.lineEdit()
    edit.setFocus()
    qtbot.waitUntil(edit.hasFocus, timeout=2000)
    assert view.hasFocus() is False
    qtbot.keyClick(edit, Qt.Key.Key_Delete)
    qtbot.keyClick(view, Qt.Key.Key_Delete)
    assert window.image_model.rowCount() == 2
    assert window.grid.selected_uids() == ["u0"]

    # A modal dialog blocks the shortcut even if an event reaches the grid.
    modal = QDialog(window)
    modal.setModal(True)
    modal.show()
    qtbot.waitUntil(lambda: QApplication.activeModalWidget() is modal, timeout=2000)
    try:
        assert view.hasFocus() is False
        qtbot.keyClick(view, Qt.Key.Key_Delete)
        assert window.image_model.rowCount() == 2
        assert window.grid.selected_uids() == ["u0"]
    finally:
        modal.close()

    qtbot.waitUntil(lambda: QApplication.activeModalWidget() is None, timeout=2000)
    dialog.cancel_button.click()
    qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=2000)
    window.activateWindow()
    view.setFocus()
    qtbot.waitUntil(view.hasFocus, timeout=2000)
    qtbot.keyClick(view, Qt.Key.Key_Delete)
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    assert [item.uid for item in window.image_model.items()] == ["u2"]


# --- NoticeBar timing --------------------------------------------------------


def test_remove_and_clear_notices_use_6s_timer_and_auto_hide_via_injected_timeout(
    qtbot, tmp_path, make_window
):
    paths = [_write_image(tmp_path / "sources", f"img{index}.png") for index in range(2)]
    provider = FakeDialogProvider()
    window = make_window(provider)
    window.image_model.append_items([_item(f"u{index}", path) for index, path in enumerate(paths)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    _select_rows(window, 0)
    assert window.remove_selected() == 1
    notice = window.notice_bar
    assert notice.level == "info"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.get("remove.done", n=1)
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS == 6000

    assert window.clear_list() == 1
    assert notice.level == "info"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.STRINGS["clear.done"]
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS == 6000

    short_paths = [
        _write_image(tmp_path / "short_sources", f"img{index}.png") for index in range(2)
    ]
    short = make_window(FakeDialogProvider(), notice_auto_hide_ms=30)
    short.image_model.append_items(
        [_item(f"u{index}", path) for index, path in enumerate(short_paths)]
    )
    qtbot.waitUntil(lambda: short.grid.item_count() == 2, timeout=3000)

    _select_rows(short, 0)
    assert short.remove_selected() == 1
    short_notice = short.notice_bar
    assert short_notice.level == "info"
    assert short_notice.message_label.text() == strings.get("remove.done", n=1)
    assert short_notice.auto_hide_timer.isActive()
    qtbot.waitUntil(short_notice.isHidden, timeout=2000)
    assert short_notice.auto_hide_timer.isActive() is False

    assert short.clear_list() == 1
    assert short_notice.level == "info"
    assert not short_notice.isHidden()
    assert short_notice.message_label.text() == strings.STRINGS["clear.done"]
    assert short_notice.auto_hide_timer.isActive()
    qtbot.waitUntil(short_notice.isHidden, timeout=2000)
    assert short_notice.auto_hide_timer.isActive() is False


# --- thumbnail cache / pending / failed cleanup -----------------------------


def test_remove_and_clear_cleanup_thumbnail_cache_pending_failed_and_inflight(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    good = _write_image(sources, "good.png", color=(20, 150, 90))
    missing = sources / "missing.png"
    pending_path = _write_image(sources, "pending.png", color=(190, 70, 30))
    provider = FakeDialogProvider()
    window = make_window(provider)
    manager = window.thumbnails
    dpr = _dpr(window)
    items = [
        _item("uid-good", good),
        _item("uid-failed", missing),
        _item("uid-pending", pending_path),
    ]
    window.image_model.append_items(items[:2])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    good_source_key = ThumbnailManager.source_key("uid-good", dpr)
    failed_key = ThumbnailManager.source_key("uid-failed", dpr)
    assert good_source_key in manager.cache
    assert failed_key in manager.failed_keys

    image = QImage(8, 8, QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.white)
    processed_key = ThumbnailManager.processed_key("uid-good", 1, dpr)
    assert manager.store_processed("uid-good", 1, image, dpr) is not None
    assert processed_key in manager.cache
    assert len([key for key in manager.cache if key[0] == "uid-good"]) >= 2

    started = threading.Event()
    release = threading.Event()
    original_decode = workers.decode_image
    ready_events: list[tuple[str, int]] = []
    manager.thumbnail_ready.connect(lambda uid, rev, _pixmap: ready_events.append((uid, rev)))

    def blocking_decode(src, opts):
        if Path(src) == pending_path:
            started.set()
            release.wait(timeout=10)
        return original_decode(src, opts)

    monkeypatch.setattr(workers, "decode_image", blocking_decode)
    pending_key = ThumbnailManager.source_key("uid-pending", dpr)
    try:
        window.image_model.append_items([items[2]])
        qtbot.waitUntil(started.is_set, timeout=_TIMEOUT_MS)
        assert pending_key in manager.pending_keys
        window.grid.set_running_uids({"uid-good", "uid-failed", "uid-pending"})

        _select_rows(window, 0, 1)
        assert window.remove_selected() == 2
        assert [item.uid for item in window.image_model.items()] == ["uid-pending"]
        assert window.notice_bar.message_label.text() == strings.get("remove.done", n=2)
        assert window.grid.running_uids == {"uid-pending"}
        assert all(key[0] != "uid-good" for key in manager.cache)
        assert all(key[0] != "uid-failed" for key in manager.failed_keys)
        assert pending_key in manager.pending_keys
        assert window.thumb_pool.activeThreadCount() >= 1

        assert window.clear_list() == 1
        assert window.is_list_empty()
        assert window.notice_bar.message_label.text() == strings.STRINGS["clear.done"]
        assert window.grid.running_uids == set()
        assert pending_key not in manager.pending_keys
        assert manager.pending_keys == set()
        assert all(key[0] != "uid-pending" for key in manager.cache)
        assert all(key[0] != "uid-pending" for key in manager.failed_keys)
        assert window.thumb_pool.activeThreadCount() >= 1
    finally:
        release.set()

    qtbot.waitUntil(lambda: window.thumb_pool.activeThreadCount() == 0, timeout=_TIMEOUT_MS)
    _wait_thumbnails_idle(qtbot, window)
    assert manager.cache_count() == 0
    assert manager.pending_count() == 0
    assert manager.failed_keys == set()
    assert not any(uid == "uid-pending" for uid, _rev in ready_events)
    assert not any(uid == "uid-good" for uid, _rev in ready_events)
    assert QApplication.activeModalWidget() is None


# --- background process tasks during removal / clear ------------------------


def test_remove_during_background_process_discards_inflight_result_and_keeps_task_running(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    first = _write_image(sources, "first.png", color=(210, 50, 40))
    second = _write_image(sources, "second.png", color=(30, 120, 220))
    provider = FakeDialogProvider()
    window = make_window(provider)
    window.image_model.append_items([_item("u-first", first), _item("u-second", second)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    before = _snapshot_tree(sources)

    started = threading.Event()
    release = threading.Event()
    calls: list[tuple[int, Path]] = []
    original_prepare = workers.prepare_page

    def blocking_prepare(src, opts):
        calls.append((threading.get_ident(), Path(src)))
        if len(calls) == 1:
            started.set()
            release.wait(timeout=10)
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", blocking_prepare)
    window._start_process(ProcessParams(bw=True))
    try:
        qtbot.waitUntil(started.is_set, timeout=_TIMEOUT_MS)
        assert window._process_running is True
        assert len(window._active_process_tasks) == 1
        task = window._active_process_tasks[0]
        assert window.grid.running_uids == {"u-first", "u-second"}

        _select_rows(window, 0)
        assert window.remove_selected() == 1
        assert [item.uid for item in window.image_model.items()] == ["u-second"]
        assert window.grid.running_uids == {"u-second"}
        assert window._process_running is True
        assert len(window._active_process_tasks) == 1
        assert task.cancelled is False
        assert window.batch_pool.activeThreadCount() >= 1
        assert window.notice_bar.level == "info"
        assert window.notice_bar.message_label.text() == strings.get("remove.done", n=1)
    finally:
        release.set()

    _wait_process_done(qtbot, window)

    assert [item.uid for item in window.image_model.items()] == ["u-second"]
    remaining = window.image_model.items()[0]
    assert remaining.status is ItemStatus.PROCESSED
    assert remaining.params == ProcessParams(bw=True)
    assert remaining.state_rev == 1
    assert len(window._process_results) == 1
    assert window._process_results[0].uid == "u-second"
    assert window._process_discarded is False
    assert window.grid.running_uids == set()
    assert task.cancelled is False
    assert [path for _ident, path in calls] == [first, second]
    assert all(ident != threading.get_ident() for ident, _path in calls)
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == format_process_summary(1, 0, 0)
    assert window.process_dialog.is_running is False
    assert _snapshot_tree(sources) == before
    assert QApplication.activeModalWidget() is None


def test_clear_during_background_process_discards_all_results_and_keeps_notice(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    path = _write_image(sources, "only.png", color=(70, 180, 80))
    provider = FakeDialogProvider()
    window = make_window(provider)
    window.image_model.append_items([_item("u-only", path)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    before = _snapshot_tree(sources)

    started = threading.Event()
    release = threading.Event()
    calls: list[Path] = []
    original_prepare = workers.prepare_page

    def blocking_prepare(src, opts):
        calls.append(Path(src))
        started.set()
        release.wait(timeout=10)
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", blocking_prepare)
    window._start_process(ProcessParams(grayscale=True))
    try:
        qtbot.waitUntil(started.is_set, timeout=_TIMEOUT_MS)
        assert window._process_running is True
        assert len(window._active_process_tasks) == 1
        task = window._active_process_tasks[0]
        assert window.grid.running_uids == {"u-only"}

        assert window.clear_list() == 1
        assert window.is_list_empty()
        assert window.grid.running_uids == set()
        assert not window.grid.empty_state.isHidden()
        assert window._process_running is True
        assert len(window._active_process_tasks) == 1
        assert task.cancelled is False
        assert window.batch_pool.activeThreadCount() >= 1
        notice = window.notice_bar
        assert notice.level == "info"
        assert not notice.isHidden()
        assert notice.message_label.text() == strings.STRINGS["clear.done"]
    finally:
        release.set()

    _wait_process_done(qtbot, window)

    assert window.image_model.rowCount() == 0
    assert window._process_results == []
    assert window._process_discarded is False
    assert window.process_dialog.is_running is False
    assert task.cancelled is False
    notice = window.notice_bar
    assert notice.level == "info"
    assert notice.message_label.text() == strings.STRINGS["clear.done"]
    assert notice.auto_hide_timer.isActive()
    assert not window.grid.empty_state.isHidden()
    assert calls == [path]
    assert _snapshot_tree(sources) == before
    assert QApplication.activeModalWidget() is None
