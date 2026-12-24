"""T-GUI-01 tests: GUI shell, menus, empty state, status/notice, tokens.

All widget tests run under the offscreen Qt platform (set in conftest and
ci_local); no test sleeps for the real 6 s NoticeBar timeout.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QApplication, QWidget

from imgconv.gui import dialogs, icons, models, strings, theme, thumbnails, workers
from imgconv.gui.main_window import MainWindow

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ci_local  # noqa: E402


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    src = str(ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src if not existing else src + os.pathsep + existing
    return env


def _window(qtbot, **kwargs) -> MainWindow:
    window = MainWindow(**kwargs)
    qtbot.addWidget(window)
    return window


class FakeDialogProvider:
    def __init__(self, model_dir: Path | None = None) -> None:
        self.model_dir = model_dir
        self.calls: list[str] = []

    def pick_files(self, parent: QWidget | None = None) -> list[Path]:
        self.calls.append("files")
        return []

    def pick_directory(self, parent: QWidget | None = None) -> Path | None:
        self.calls.append("directory")
        return None

    def pick_output_directory(self, parent: QWidget | None = None) -> Path | None:
        self.calls.append("output_directory")
        return None

    def pick_model_directory(self, parent: QWidget | None = None) -> Path | None:
        self.calls.append("model_directory")
        return self.model_dir


def test_pyproject_registers_imgconv_gui_entry_point():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'imgconv = "imgconv.cli.main:main"' in text
    assert 'imgconv-gui = "imgconv.gui.app:main"' in text
    assert "PySide6" in text


def test_smoke_test_subprocess_exits_zero():
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "imgconv.gui.app", "--smoke-test"],
        cwd=ROOT,
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_high_dpi_policy_is_set_before_qapplication():
    code = (
        "from imgconv.gui import app as app_module\n"
        "from PySide6.QtGui import QGuiApplication\n"
        "captured = {}\n"
        "Base = app_module.QApplication\n"
        "class RecordingApplication(Base):\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        captured['policy'] = "
        "QGuiApplication.highDpiScaleFactorRoundingPolicy().name\n"
        "        super().__init__(*args, **kwargs)\n"
        "app_module.QApplication = RecordingApplication\n"
        "rc = app_module.main(['--smoke-test'])\n"
        "print(rc, captured.get('policy'))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        cwd=ROOT,
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "0 PassThrough" in completed.stdout


def test_main_window_title_dimensions_and_native_frame(qtbot):
    window = _window(qtbot)
    assert "冰宁扫描助手" in window.windowTitle()
    assert window.size() == QSize(1280, 800)
    assert window.minimumSize() == QSize(960, 600)
    assert not (window.windowFlags() & Qt.WindowType.FramelessWindowHint)
    assert window.toolbar.height() == 64
    assert window.status_bar.height() == 32
    assert window.notice_bar.isHidden()


def _button_texts(menu) -> list[str]:
    return [action.text() for action in menu.actions() if not action.isSeparator()]


def test_toolbar_buttons_text_height_and_instant_popup(qtbot):
    window = _window(qtbot)
    expected = [
        ("import", "导入图片"),
        ("convert", "格式转换"),
        ("ocr_pdf", "双层PDF"),
        ("process", "图像处理"),
        ("restore", "恢复原图"),
    ]
    assert [button.text() for button in window.tool_buttons] == [text for _, text in expected]
    for key, text in expected:
        button = window.buttons[key]
        assert button is getattr(window, f"{key}_button")
        assert button.text() == text
        assert button.isEnabled()
        assert button.height() == 44
        assert button.iconSize() == QSize(28, 28)
        assert not button.icon().isNull()
        assert button.popupMode() == button.ToolButtonPopupMode.InstantPopup
        assert button.menu() is not None
        assert window.menus[key] is button.menu()
    assert len(window.tool_buttons) == 5


@pytest.mark.parametrize("key", ["import", "convert", "ocr_pdf", "process", "restore"])
def test_each_toolbar_button_opens_a_non_empty_menu(qtbot, key):
    from PySide6.QtCore import QTimer

    window = _window(qtbot)
    window.show()
    button = window.buttons[key]
    menu = button.menu()
    shown: list[bool] = []
    menu.aboutToShow.connect(lambda: shown.append(True))
    QTimer.singleShot(0, menu.hide)
    button.showMenu()
    qtbot.waitUntil(lambda: bool(shown), timeout=1000)
    assert _button_texts(menu)


def test_import_menu_actions_and_empty_list_state(qtbot):
    window = _window(qtbot)
    menu = window.menus["import"]
    assert _button_texts(menu) == ["导入文件…", "导入目录…"]
    assert all(action.isEnabled() for action in _actions(menu))
    assert window.is_list_empty()
    assert window.image_model.rowCount() == 0


def _actions(menu):
    return [action for action in menu.actions() if not action.isSeparator()]


def test_convert_menu_order_submenu_and_disabled_empty_state(qtbot):
    window = _window(qtbot)
    menu = window.menus["convert"]
    assert _button_texts(menu) == [
        "BMP…",
        "PNG…",
        "JPG…",
        "WEBP…",
        "TIFF…",
        "GIF…",
        "SVG…",
        "PDF",
    ]
    format_actions = _actions(menu)[:7]
    assert all(not action.isEnabled() for action in format_actions)
    pdf_action = window.actions["menu.convert.pdf"]
    assert pdf_action.text() == "PDF"
    assert pdf_action.menu() is window.pdf_menu
    assert pdf_action.isEnabled()  # parent remains expandable; children are disabled
    assert _button_texts(window.pdf_menu) == ["每张图片单独 PDF…", "合并为单个 PDF…"]
    assert all(not action.isEnabled() for action in _actions(window.pdf_menu))


def test_ocr_menu_order_radio_group_and_empty_state(qtbot):
    window = _window(qtbot)
    menu = window.menus["ocr_pdf"]
    action_list = menu.actions()
    assert [action.text() for action in action_list] == [
        "合并为单个 PDF…",
        "每张图片单独 PDF…",
        "导出为可编辑 Word…",
        "",
        "OCR 语种:中文(ch)",
        "OCR 语种:English(en)",
        "指定模型目录…",
        "恢复默认模型缓存",
    ]
    assert action_list[3].isSeparator()
    assert not window.actions["menu.ocr.merge"].isEnabled()
    assert not window.actions["menu.ocr.single"].isEnabled()
    assert window.actions["menu.ocr.word"].isEnabled()
    assert not window.actions["menu.ocr.word_merge"].isEnabled()
    assert not window.actions["menu.ocr.word_single"].isEnabled()
    assert [action.text() for action in window.word_menu.actions()] == [
        "合并为单个 Word 文档…",
        "每张图片单独 Word…",
    ]
    ch = window.actions["menu.ocr.lang.ch"]
    en = window.actions["menu.ocr.lang.en"]
    assert ch.isCheckable() and en.isCheckable()
    assert ch.isChecked() and not en.isChecked()
    assert ch.actionGroup() is window.ocr_lang_group
    assert en.actionGroup() is window.ocr_lang_group
    assert not window.ocr_lang_group.isExclusive()
    assert window.ocr_langs == ("ch",)
    assert ch.isEnabled() and en.isEnabled()
    assert window.actions["menu.ocr.model_dir"].isEnabled()
    assert not window.actions["menu.ocr.model_reset"].isEnabled()


def test_process_and_restore_menus_disabled_when_list_empty(qtbot):
    window = _window(qtbot)
    assert _button_texts(window.menus["process"]) == ["打开处理面板…"]
    assert _button_texts(window.menus["restore"]) == [
        "恢复选中图片原图",
        "恢复全部图片原图",
    ]
    for key in (
        "menu.process.settings",
        "menu.restore.selected",
        "menu.restore.all",
    ):
        assert not window.actions[key].isEnabled()


def test_ocr_language_toggle_updates_status_and_multi_select(qtbot):
    window = _window(qtbot)
    ch = window.actions["menu.ocr.lang.ch"]
    en = window.actions["menu.ocr.lang.en"]
    assert window.ocr_lang == "ch"
    assert window.ocr_langs == ("ch",)
    assert window.status_bar.ocr_lang_label.text() == "OCR: 中文(ch)"

    en.trigger()
    assert window.ocr_langs == ("ch", "en")
    assert window.ocr_lang == "ch"  # mixed Chinese/English uses the ch model
    assert ch.isChecked() and en.isChecked()
    assert window.status_bar.ocr_lang_label.text() == "OCR: 中文(ch) + English(en)"

    en.trigger()
    assert window.ocr_langs == ("ch",)
    assert window.ocr_lang == "ch"
    assert ch.isChecked() and not en.isChecked()
    assert window.status_bar.ocr_lang_label.text() == "OCR: 中文(ch)"

    en.trigger()
    ch.trigger()
    assert window.ocr_langs == ("en",)
    assert window.ocr_lang == "en"
    assert not ch.isChecked() and en.isChecked()
    assert window.status_bar.ocr_lang_label.text() == "OCR: English(en)"

    # The last selected OCR language cannot be unchecked.
    en.trigger()
    assert window.ocr_langs == ("en",)
    assert window.ocr_lang == "en"
    assert en.isChecked()
    assert window.status_bar.ocr_lang_label.text() == "OCR: English(en)"

    with pytest.raises(ValueError):
        window._set_ocr_lang("fr")
    with pytest.raises(ValueError):
        window._set_ocr_lang(())
    with pytest.raises(ValueError):
        window.status_bar.set_ocr_lang("fr")
    with pytest.raises(ValueError):
        window.status_bar.set_ocr_lang(())


def test_model_directory_actions_with_fake_provider(qtbot, tmp_path):
    provider = FakeDialogProvider(model_dir=tmp_path / "models")
    window = _window(qtbot, dialog_provider=provider)
    reset = window.actions["menu.ocr.model_reset"]
    model_dir = window.actions["menu.ocr.model_dir"]
    assert window.status_bar.model_label.text() == "模型: 默认缓存"
    assert not reset.isEnabled()
    assert model_dir.isEnabled()

    model_dir.trigger()
    assert provider.calls == ["model_directory"]
    assert window.ocr_model_dir == tmp_path / "models"
    assert window.status_bar.model_label.text() == "模型: 自定义目录"
    assert reset.isEnabled()
    assert model_dir.isEnabled()

    reset.trigger()
    assert window.ocr_model_dir is None
    assert window.status_bar.model_label.text() == "模型: 默认缓存"
    assert not reset.isEnabled()


def test_model_directory_cancel_keeps_state(qtbot):
    provider = FakeDialogProvider(model_dir=None)
    window = _window(qtbot, dialog_provider=provider)
    window.actions["menu.ocr.model_dir"].trigger()
    assert provider.calls == ["model_directory"]
    assert window.ocr_model_dir is None
    assert window.status_bar.model_label.text() == "模型: 默认缓存"
    assert not window.actions["menu.ocr.model_reset"].isEnabled()


def test_grid_empty_state_text_icon_layout_and_toggle(qtbot):
    window = _window(qtbot)
    grid = window.grid
    assert grid.objectName() == "gridView"
    assert theme.CANVAS in grid.styleSheet()
    margins = grid._layout.contentsMargins()
    assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (20, 20, 20, 20)
    assert grid._layout.spacing() == theme.CELL_GAP == 16
    assert grid.empty_title_label.text() == "列表为空"
    assert grid.empty_hint_label.text() == "点击左上角『导入图片』开始整理扫描件"
    pixmap = grid.empty_icon_label.pixmap()
    assert not pixmap.isNull()
    assert pixmap.deviceIndependentSize().toSize() == QSize(96, 96)
    assert grid.cell_width == 160
    assert grid.item_count() == 0
    assert not grid.empty_state.isHidden()

    grid.set_items_count(3)
    assert grid.item_count() == 3
    assert grid.empty_state.isHidden()
    grid.set_items_count(-2)
    assert grid.item_count() == 0
    assert not grid.empty_state.isHidden()


def test_grid_cell_width_clamps_to_limits(qtbot):
    window = _window(qtbot)
    grid = window.grid
    grid.set_cell_width(10)
    assert grid.cell_width == 80
    grid.set_cell_width(9999)
    assert grid.cell_width == 400
    grid.set_cell_width(200)
    assert grid.cell_width == 200


def test_status_bar_initial_fields_and_separators(qtbot):
    window = _window(qtbot)
    status = window.status_bar
    assert status.height() == 32
    assert status.total_label.text() == "共 0 张"
    assert status.selected_label.text() == "选中 0"
    assert status.zoom_label.text() == "缩略图 160 px"
    assert status.ocr_lang_label.text() == "OCR: 中文(ch)"
    assert status.model_label.text() == "模型: 默认缓存"
    separators = status.findChildren(QWidget, "statusSeparator")
    assert len(separators) == 4
    assert all(sep.width() == 1 for sep in separators)
    assert status.progress_container.isHidden()


def test_status_bar_update_methods(qtbot):
    window = _window(qtbot)
    status = window.status_bar
    status.set_total(12)
    status.set_selected(3)
    status.set_zoom(240)
    status.set_ocr_lang("en")
    status.set_model_source("custom")
    assert status.total_label.text() == "共 12 张"
    assert status.selected_label.text() == "选中 3"
    assert status.zoom_label.text() == "缩略图 240 px"
    assert status.ocr_lang_label.text() == "OCR: English(en)"
    assert status.model_label.text() == "模型: 自定义目录"
    status.set_ocr_lang(("ch", "en"))
    assert status.ocr_lang_label.text() == "OCR: 中文(ch) + English(en)"
    status.set_model_source("env")
    assert status.model_label.text() == "模型: 环境变量"
    with pytest.raises(ValueError):
        status.set_model_source("unknown")
    with pytest.raises(ValueError):
        status.set_ocr_lang("unknown")


def test_status_bar_progress_show_update_and_clear(qtbot):
    window = _window(qtbot)
    status = window.status_bar
    status.set_progress("import", 2, 5)
    assert not status.progress_container.isHidden()
    assert status.progress_label.text() == "正在导入 2/5…"
    assert status.progress_bar.minimum() == 0
    assert status.progress_bar.maximum() == 5
    assert status.progress_bar.value() == 2
    status.set_progress("ocr_pdf", 99, 3)
    assert status.progress_label.text() == "正在生成双层 PDF 99/3…"
    assert status.progress_bar.value() == 3
    status.set_progress("export", -1, 0)
    assert status.progress_bar.maximum() == 1
    assert status.progress_bar.value() == 0
    status.clear_progress()
    assert status.progress_container.isHidden()


def test_notice_bar_show_replace_levels_and_timer(qtbot):
    bar = dialogs.NoticeBar()
    qtbot.addWidget(bar)
    assert bar.isHidden()
    assert bar.level == "info"
    assert bar.auto_hide_timer.isSingleShot()
    bar.show_notice("正在导入 1/3…", "info")
    assert not bar.isHidden()
    assert bar.level == "info"
    assert bar.message_label.text() == "正在导入 1/3…"
    assert bar.icon_label.text() == "i"
    assert bar.message_label.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
    assert bar.auto_hide_timer.isActive()
    assert bar.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS == 6000

    bar.show_notice("导入完成", "success")
    assert bar.level == "success"
    assert bar.icon_label.text() == "✓"
    assert bar.message_label.text() == "导入完成"
    assert bar.auto_hide_timer.isActive()

    bar.show_notice("部分图片失败", "warning")
    assert bar.level == "warning"
    assert bar.icon_label.text() == "!"
    assert not bar.auto_hide_timer.isActive()
    assert not bar.isHidden()

    bar.show_notice("导出失败", "error")
    assert bar.level == "error"
    assert bar.icon_label.text() == "✕"
    assert not bar.auto_hide_timer.isActive()
    assert not bar.isHidden()

    with pytest.raises(ValueError):
        bar.show_notice("bad", "critical")


def test_notice_bar_close_button_and_auto_hide_injection(qtbot):
    bar = dialogs.NoticeBar(auto_hide_ms=25)
    qtbot.addWidget(bar)
    bar.show()
    bar.show_notice("提示", "info")
    assert bar.auto_hide_timer.interval() == 25
    assert not bar.isHidden()
    qtbot.waitUntil(bar.isHidden, timeout=1000)
    assert not bar.auto_hide_timer.isActive()

    bar.show_notice("持久错误", "error")
    assert not bar.isHidden()
    bar.close_button.click()
    assert bar.isHidden()
    assert not bar.auto_hide_timer.isActive()
    assert bar.close_button.toolTip() == "关闭"
    assert bar.close_button.accessibleName() == "关闭"


def test_notice_bar_zero_auto_hide_does_not_start_timer(qtbot):
    bar = dialogs.NoticeBar(auto_hide_ms=0)
    qtbot.addWidget(bar)
    bar.show_notice("提示", "success")
    assert not bar.auto_hide_timer.isActive()
    assert not bar.isHidden()
    bar.dismiss()
    assert bar.isHidden()


def test_notice_bar_sits_above_status_bar_and_restores_grid_space(qtbot):
    window = _window(qtbot, notice_auto_hide_ms=0)
    window.show()
    qtbot.wait(20)
    hidden_grid_height = window.grid.height()
    assert window.notice_bar.isHidden()

    window.notice_bar.show_notice("有 1 张图片处理失败", "warning")
    qtbot.wait(20)
    assert window.notice_bar.height() > 0
    assert window.notice_bar.geometry().bottom() < window.status_bar.geometry().top() + 1
    assert window.grid.height() < hidden_grid_height
    assert not window.notice_bar.message_label.isHidden()

    window.notice_bar.dismiss()
    qtbot.wait(20)
    assert window.notice_bar.isHidden()
    assert window.grid.height() == hidden_grid_height


def test_theme_tokens_match_ui_spec():
    assert theme.ACCENT == "#007AFF"
    assert theme.LABEL == "#1D1D1F"
    assert theme.CANVAS == "#F5F5F7"
    assert (theme.SPACE_1, theme.SPACE_2, theme.SPACE_3) == (4, 8, 12)
    assert (theme.SPACE_4, theme.SPACE_5, theme.SPACE_6) == (16, 20, 24)
    assert theme.WINDOW_DEFAULT == (1280, 800)
    assert theme.WINDOW_MIN == (960, 600)
    assert theme.TOOLBAR_HEIGHT == 64
    assert theme.STATUSBAR_HEIGHT == 32
    assert theme.BIGBUTTON_HEIGHT == 44
    assert theme.BIGBUTTON_ICON_SIZE == 28
    assert theme.TOOLBAR_PADDING_H == 20
    assert theme.GRID_PADDING == 20
    assert theme.CELL_GAP == 16
    assert (theme.CELL_MIN, theme.CELL_DEFAULT, theme.CELL_MAX) == (80, 160, 400)
    assert theme.EMPTY_ICON_SIZE == 96
    assert theme.PROGRESS_BAR_WIDTH == 180
    assert theme.PROGRESS_BAR_HEIGHT == 12
    assert theme.NOTICE_AUTO_HIDE_MS == 6000
    assert theme.FONT_FAMILY_LIST
    for family in (
        "SF Pro Text",
        "PingFang SC",
        "Hiragino Sans GB",
        "Microsoft YaHei UI",
        "Segoe UI",
        "Helvetica Neue",
    ):
        assert family in theme.FONT_FAMILY_STACK
        assert family in theme.FONT_FAMILY_LIST
    assert theme.FONT_BODY_SIZE == 13
    assert theme.FONT_HEADLINE_WEIGHT == 600


def test_theme_parse_color_and_all_colour_tokens():
    assert theme.parse_color("#007AFF") == (0, 122, 255, 255)
    assert theme.parse_color(" #ff3b30 ") == (255, 59, 48, 255)
    assert theme.parse_color("rgba(0,122,255,0.12)") == (0, 122, 255, 31)
    assert theme.parse_color("rgba(255, 59, 48, 0.5)") == (255, 59, 48, 128)
    for bad in ("007AFF", "#12345", "rgb(1,2,3)", "rgba(1,2,3)", ""):
        with pytest.raises(ValueError):
            theme.parse_color(bad)
    colour_tokens = {
        name: value
        for name, value in vars(theme).items()
        if isinstance(value, str) and (value.startswith("#") or value.startswith("rgba("))
    }
    assert len(colour_tokens) >= 20
    for name, value in colour_tokens.items():
        assert theme.parse_color(value) is not None, name


def test_no_colour_literals_outside_theme_module():
    gui_dir = ROOT / "src" / "imgconv" / "gui"
    literal = re.compile(r"#[0-9A-Fa-f]{6}\b|rgba?\(\s*\d")
    offenders = []
    for path in sorted(gui_dir.glob("*.py")):
        if path.name == "theme.py":
            continue
        text = path.read_text(encoding="utf-8")
        if literal.search(text):
            offenders.append(path.name)
    assert offenders == []


def test_gui_modules_do_not_use_qtsvg_or_icon_packages():
    gui_dir = ROOT / "src" / "imgconv" / "gui"
    banned = ("qrc:", "fontawesome", "material-icons", "iconify")
    offenders = []
    for path in sorted(gui_dir.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if path.name != "theme.py" and re.search(r"#[0-9A-Fa-f]{6}", text):
            offenders.append((path.name, "colour"))
        for token in banned:
            if token.lower() in text.lower():
                offenders.append((path.name, token))
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            if any("QtSvg" in name for name in names):
                offenders.append((path.name, "QtSvg"))
    assert offenders == []


def test_strings_ruled_values_and_helpers():
    assert strings.STRINGS["window.title"] == "冰宁扫描助手"
    assert strings.STRINGS["toolbar.about"] == "关于"
    assert strings.STRINGS["toolbar.about.tooltip"] == "关于冰宁扫描助手"
    assert strings.STRINGS["menu.process.settings"] == "打开处理面板…"
    assert strings.STRINGS["grid.empty.title"] == "列表为空"
    assert strings.STRINGS["grid.empty.hint"] == "点击左上角『导入图片』开始整理扫描件"
    assert strings.STRINGS["grid.badge.original"] == "原图"
    assert strings.STRINGS["grid.badge.running"] == "处理中"
    assert strings.STRINGS["dialog.process.close"] == "取消"
    assert strings.STRINGS["dialog.process.scope.selected"].format(n=2) == "作用于:选中的 2 张图片"
    assert strings.STRINGS["dialog.process.scope.all"].format(n=5) == "作用于:全部 5 张图片"
    assert strings.STRINGS["status.ocr.lang"] == "OCR: {lang}"
    assert strings.STRINGS["status.ocr.lang.ch"] == "中文(ch)"
    assert strings.STRINGS["status.ocr.lang.en"] == "English(en)"
    assert strings.STRINGS["status.ocr.lang.joiner"] == " + "
    assert "status.unselected" not in strings.STRINGS
    assert strings.STRINGS["status.total"].format(total=4) == "共 4 张"
    assert strings.STRINGS["status.selected"].format(selected=1) == "选中 1"
    assert strings.STRINGS["status.zoom"].format(width=160) == "缩略图 160 px"
    assert strings.STRINGS["status.ocr.cache"] == "模型: 默认缓存"
    assert strings.STRINGS["status.ocr.custom"] == "模型: 自定义目录"
    assert strings.STRINGS["status.ocr.env"] == "模型: 环境变量"
    assert strings.get("grid.index", index=7) == "#7"
    assert strings.get("app.name") == "冰宁扫描助手"
    assert strings.ocr_lang_status("ch") == "OCR: 中文(ch)"
    assert strings.ocr_lang_status("en") == "OCR: English(en)"
    assert strings.ocr_lang_status(("ch", "en")) == "OCR: 中文(ch) + English(en)"
    assert strings.ocr_lang_status(["en", "ch"]) == "OCR: English(en) + 中文(ch)"
    with pytest.raises(KeyError):
        strings.ocr_lang_status("fr")
    with pytest.raises(KeyError):
        strings.ocr_lang_status(("ch", "fr"))


def test_strings_required_keys_and_dialog_filter():
    required = {
        "app.name",
        "window.title",
        "toolbar.import",
        "toolbar.convert",
        "toolbar.ocr_pdf",
        "toolbar.process",
        "toolbar.restore",
        "toolbar.about",
        "menu.import.file",
        "menu.import.dir",
        "menu.convert.bmp",
        "menu.convert.png",
        "menu.convert.jpg",
        "menu.convert.webp",
        "menu.convert.tiff",
        "menu.convert.gif",
        "menu.convert.svg",
        "menu.convert.pdf",
        "menu.convert.pdf_single",
        "menu.convert.pdf_merge",
        "menu.ocr.merge",
        "menu.ocr.single",
        "menu.ocr.word",
        "menu.ocr.word_merge",
        "menu.ocr.word_single",
        "menu.ocr.lang.ch",
        "menu.ocr.lang.en",
        "status.ocr.lang.joiner",
        "menu.ocr.model_dir",
        "menu.ocr.model_reset",
        "menu.process.settings",
        "menu.restore.selected",
        "menu.restore.all",
        "menu.context.remove_selected",
        "menu.context.clear_list",
        "dialog.file.title",
        "dialog.dir.title",
        "dialog.output.title",
        "dialog.model_dir.title",
        "notice.close",
        "import.done",
        "import.none",
        "import.empty_dir",
        "export.done",
        "export.pdf_merge_done",
        "export.ocr_single_done",
        "export.ocr_merge_done",
        "export.word_single_done",
        "export.word_merge_done",
        "word.table_fallback",
        "restore.selected_done",
        "restore.all_done",
        "restore.none",
        "remove.done",
        "clear.done",
        "dialog.about.title",
        "dialog.about.version",
        "dialog.about.desc",
        "dialog.about.copyright_title",
        "dialog.about.close",
        "dialog.process.title",
        "dialog.process.execute",
        "dialog.process.executing",
        "dialog.process.no_op_hint",
        "dialog.process.error.dpi",
        "dialog.process.error.brightness",
        "dialog.process.error.contrast",
    }
    assert required <= set(strings.STRINGS)
    dialog_filter = strings.STRINGS["dialog.file.filter"]
    for ext in ("bmp", "png", "jpg", "jpeg", "webp", "tif", "tiff", "gif", "heic", "heif", "svg"):
        assert f"*.{ext}" in dialog_filter
    assert "所有文件 (*)" in dialog_filter


def test_qt_dialog_provider_calls_qfiledialog_with_strings(qtbot, monkeypatch, tmp_path):
    window = _window(qtbot)
    other_parent = QWidget()
    qtbot.addWidget(other_parent)
    calls = []
    choose_dir = {"value": str(tmp_path)}

    def fake_open(parent, title, directory, filter_):
        calls.append(("open", parent, title, directory, filter_))
        return ([str(tmp_path / "a.png"), str(tmp_path / "b.jpg")], "PNG")

    def fake_dir(parent, title):
        calls.append(("dir", parent, title))
        return choose_dir["value"]

    monkeypatch.setattr(dialogs.QFileDialog, "getOpenFileNames", staticmethod(fake_open))
    monkeypatch.setattr(dialogs.QFileDialog, "getExistingDirectory", staticmethod(fake_dir))
    provider = dialogs.QtDialogProvider(window)

    assert provider.pick_files() == [tmp_path / "a.png", tmp_path / "b.jpg"]
    assert calls[-1] == (
        "open",
        window,
        strings.STRINGS["dialog.file.title"],
        "",
        strings.STRINGS["dialog.file.filter"],
    )
    provider.pick_files(other_parent)
    assert calls[-1][1] is other_parent

    assert provider.pick_directory() == tmp_path
    assert calls[-1] == ("dir", window, strings.STRINGS["dialog.dir.title"])
    assert provider.pick_output_directory() == tmp_path
    assert calls[-1] == ("dir", window, strings.STRINGS["dialog.output.title"])
    assert provider.pick_model_directory() == tmp_path
    assert calls[-1] == ("dir", window, strings.STRINGS["dialog.model_dir.title"])
    choose_dir["value"] = ""
    assert provider.pick_directory() is None
    assert provider.pick_output_directory() is None
    assert provider.pick_model_directory() is None


def test_ci_local_run_command_injects_offscreen_only_for_pytest(monkeypatch):
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setenv("IMGCONV_PROBE", "1")
    captured = []

    class Completed:
        returncode = 0
        stdout = "out"
        stderr = "err"

    def fake_run(command, **kwargs):
        captured.append((command, kwargs))
        return Completed()

    monkeypatch.setattr(ci_local.subprocess, "run", fake_run)
    ruff_command = next(cmd for name, cmd in ci_local.COMMANDS.items() if "ruff" in name)
    ok, _ = ci_local.run_command(ruff_command)
    assert ok
    _, kwargs = captured[-1]
    assert kwargs["cwd"] == ci_local.REPO_ROOT
    assert kwargs["env"]["IMGCONV_PROBE"] == "1"
    assert "QT_QPA_PLATFORM" not in kwargs["env"]
    assert "QT_QPA_PLATFORM" not in os.environ
    assert kwargs["env"] is not os.environ

    pytest_command = next(cmd for name, cmd in ci_local.COMMANDS.items() if "pytest" in name)
    ok, _ = ci_local.run_command(pytest_command)
    assert ok
    _, kwargs = captured[-1]
    assert kwargs["env"]["QT_QPA_PLATFORM"] == "offscreen"
    assert kwargs["env"]["IMGCONV_PROBE"] == "1"
    assert "QT_QPA_PLATFORM" not in os.environ


def test_ci_local_run_command_overrides_existing_qt_platform_for_pytest(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    seen = {}

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):
        seen["env"] = kwargs["env"]
        return Completed()

    monkeypatch.setattr(ci_local.subprocess, "run", fake_run)
    pytest_command = next(cmd for name, cmd in ci_local.COMMANDS.items() if "pytest" in name)
    ci_local.run_command(pytest_command)
    assert seen["env"]["QT_QPA_PLATFORM"] == "offscreen"
    assert os.environ["QT_QPA_PLATFORM"] == "xcb"


def test_models_dataclasses_enums_and_list_model():
    assert [status.value for status in models.ItemStatus] == [
        "original",
        "processed",
        "degraded",
        "failed",
    ]
    params = models.ProcessParams()
    assert params.perspective is False
    assert params.orient is None
    assert params.deskew is False
    assert params.trim is False
    assert params.brightness is None
    assert params.contrast is None
    assert params.grayscale is False
    assert params.bw is False
    assert params.dpi is None
    item = models.ImageItem(
        uid="uid-1",
        source_path=Path("scan.png"),
        source_key="key-1",
        display_name="scan.png",
    )
    assert item.status is models.ItemStatus.ORIGINAL
    assert item.params is None
    assert item.degraded_steps == []
    assert item.error is None
    assert item.state_rev == 0

    model = models.ImageListModel()
    assert model.rowCount() == 0
    assert model.items() == ()
    assert model.data(model.index(0, 0)) is None
    assert model.rowCount(model.index(0, 0)) == 0
    model._items.append(item)
    assert model.rowCount() == 1
    index = model.index(0, 0)
    assert model.data(index) == "scan.png"
    assert model.data(index, Qt.ItemDataRole.DisplayRole) == "scan.png"
    assert model.data(index, Qt.ItemDataRole.ToolTipRole) == "scan.png"
    assert model.data(index, Qt.ItemDataRole.UserRole) is item
    assert model.data(index, Qt.ItemDataRole.DecorationRole) is None
    assert model.data(model.index(5, 0)) is None
    assert model.items() == (item,)


def test_workers_and_thumbnails_skeletons():
    assert workers.BATCH_POOL_MAX_THREADS == 1
    assert workers.THUMB_POOL_MAX_THREADS == 2
    signals = workers.TaskSignals()
    events = []
    signals.progress.connect(lambda *args: events.append(("progress", args)))
    signals.item_done.connect(lambda *args: events.append(("item_done", args)))
    signals.finished.connect(lambda *args: events.append(("finished", args)))
    signals.failed.connect(lambda *args: events.append(("failed", args)))
    signals.progress.emit(1, 2, "step")
    signals.item_done.emit("uid", 3, {"ok": True})
    signals.finished.emit({"done": 2})
    signals.failed.emit("boom")
    assert events[0] == ("progress", (1, 2, "step"))
    assert events[1] == ("item_done", ("uid", 3, {"ok": True}))
    assert events[2] == ("finished", ({"done": 2},))
    assert events[3] == ("failed", ("boom",))
    for name in ("ImportTask", "ProcessTask", "ExportTask", "ThumbTask"):
        assert isinstance(getattr(workers, name)(), getattr(workers, name))

    assert thumbnails.THUMBNAIL_MAX_EDGE == 400
    assert thumbnails.THUMBNAIL_CACHE_MAX_ITEMS == 256
    assert thumbnails.THUMBNAIL_CACHE_MAX_BYTES == 64 * 1024 * 1024
    assert isinstance(thumbnails.ThumbnailManager(), thumbnails.ThumbnailManager)


def test_icons_render_all_toolbar_glyphs_and_reject_unknown():
    for name in ("import", "convert", "ocr_pdf", "process", "restore"):
        icon = icons.big_button_icon(name)
        assert not icon.isNull()
    pixmap = icons.empty_state_pixmap()
    assert not pixmap.isNull()
    assert pixmap.deviceIndependentSize().toSize() == QSize(96, 96)
    with pytest.raises(ValueError):
        icons.big_button_icon("unknown")


def test_app_main_reuses_existing_qapplication(qtbot):
    from imgconv.gui import app as app_module

    assert QApplication.instance() is not None
    assert app_module.main(["--smoke-test"]) == 0
