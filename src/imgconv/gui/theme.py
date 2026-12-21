"""Design tokens for the ImageConv desktop GUI (ADR-37, UI-Spec v1.2 §2).

This module is the single source of truth for colours, typography, spacing,
radii, sizes, shadows and motion durations.  QSS strings, custom painting and
widget sizing in every other ``imgconv.gui`` module read their values from
here; no colour literal or magic UI size may be duplicated elsewhere
(ARCHITECTURE.md section 11.1 / ADR-37).

The module is pure Python data plus :func:`parse_color` (no Qt import), so
token tests can import it without creating a ``QApplication``.
"""

from __future__ import annotations

import re

# --- colours: accent ---------------------------------------------------------
ACCENT = "#007AFF"
ACCENT_HOVER = "#0A6CE0"
ACCENT_PRESSED = "#0060DF"
ACCENT_TINT = "rgba(0,122,255,0.12)"
ACCENT_TINT_STRONG = "rgba(0,122,255,0.20)"
ACCENT_GRADIENT_START = "#4DA3FF"
ACCENT_GRADIENT_END = "#007AFF"
ACCENT_GRADIENT = "linear-gradient(180deg, #4DA3FF 0%, #007AFF 100%)"
ACCENT_OUTLINE = "rgba(0,122,255,0.35)"
FOCUS_RING = ACCENT_OUTLINE
PROGRESS_GLOW = "rgba(0,122,255,0.18)"

# --- colours: semantic -------------------------------------------------------
GREEN = "#34C759"
GREEN_TEXT = "#248A3D"
ORANGE = "#FF9500"
ORANGE_TEXT = "#B25000"
RED = "#FF3B30"
RED_TEXT = "#D70015"
ERROR_RING = "rgba(255,59,48,0.15)"

# --- colours: text -----------------------------------------------------------
LABEL = "#1D1D1F"
LABEL_2 = "#6E6E73"
LABEL_3 = "#86868B"
LABEL_DISABLED = "#AEAEB2"
LABEL_ON_ACCENT = "#FFFFFF"

# --- colours: separators and fills ------------------------------------------
SEP = "rgba(60,60,67,0.14)"
SEP_STRONG = "rgba(60,60,67,0.26)"
FILL = "rgba(120,120,128,0.12)"
FILL_STRONG = "rgba(120,120,128,0.20)"

# --- colours: surfaces and materials ----------------------------------------
CANVAS = "#F5F5F7"
SURFACE = "#FFFFFF"
SURFACE_TRANSLUCENT = "rgba(255,255,255,0.78)"
MENU_MATERIAL = "rgba(255,255,255,0.82)"
TOOLBAR_BUTTON_HOVER = "rgba(118,118,128,0.10)"
CELL_HOVER_BORDER = "rgba(0,0,0,0.10)"
NOTICE_TINT_INFO = "rgba(0,122,255,0.08)"
NOTICE_TINT_SUCCESS = "rgba(52,199,89,0.10)"
NOTICE_TINT_WARNING = "rgba(255,149,0,0.10)"
NOTICE_TINT_ERROR = "rgba(255,59,48,0.10)"
OVERLAY = "rgba(0,0,0,0.22)"
SCROLLBAR = "rgba(0,0,0,0.22)"
ABOUT_BUTTON_BG = "rgba(255,255,255,0.62)"

# --- colours: state badges (UI-Spec v1.2 §2.1 / §4.4) ----------------------
BADGE_ORIGINAL_TEXT = "#6E6E73"
BADGE_ORIGINAL_BG = "rgba(120,120,128,0.14)"
BADGE_PROCESSED_TEXT = "#FFFFFF"
BADGE_PROCESSED_BG = "#007AFF"
BADGE_DEGRADED_TEXT = "#FFFFFF"
BADGE_DEGRADED_BG = "#FF9500"
BADGE_FAILED_TEXT = "#FFFFFF"
BADGE_FAILED_BG = "#FF3B30"
BADGE_RUNNING_TEXT = "#6E6E73"
BADGE_RUNNING_BG = "rgba(120,120,128,0.14)"

# --- colours: empty-state illustration (UI-Spec §3.1 / §11.5) ---------------
EMPTY_ICON_FILL = "rgba(0,122,255,0.10)"
EMPTY_ICON_LINE = "#8FB0DB"
EMPTY_ICON_PAPER = "#FFFFFF"

# --- spacing (six-step scale only) ------------------------------------------
SPACE_1 = 4
SPACE_2 = 8
SPACE_3 = 12
SPACE_4 = 16
SPACE_5 = 20
SPACE_6 = 24

# --- radii -------------------------------------------------------------------
RADIUS_XS = 5
RADIUS_SM = 7
RADIUS_MD = 10
RADIUS_LG = 12
RADIUS_XL = 14
RADIUS_DIALOG = 18
RADIUS_PILL = 999

# --- sizes: main window / toolbar / status bar ------------------------------
WINDOW_DEFAULT = (1280, 800)
WINDOW_MIN = (960, 600)
TOOLBAR_HEIGHT = 64
STATUSBAR_HEIGHT = 32
TOOLBAR_PADDING_H = SPACE_5
MENU_ITEM_HEIGHT = 30
MENU_MIN_WIDTH = 180
MENU_PADDING = 5
MENU_RADIUS = RADIUS_LG
MENU_ITEM_RADIUS = RADIUS_SM
MENU_ITEM_PADDING_H = SPACE_3
MENU_SEPARATOR_MARGIN_V = SPACE_1
MENU_SEPARATOR_MARGIN_H = SPACE_2
BIGBUTTON_HEIGHT = 44
BIGBUTTON_ICON_SIZE = 28
BIGBUTTON_ICON_RADIUS = 8
BIGBUTTON_SPACING = 6
TOOLBAR_BUTTON_RADIUS = RADIUS_LG
TOOLBAR_BUTTON_PADDING_H = SPACE_3
TOOLBAR_BUTTON_PADDING_V = SPACE_1
STATUSBAR_PADDING_H = SPACE_5
STATUS_FIELD_SPACING = SPACE_3

# --- sizes: grid / cells -----------------------------------------------------
CELL_MIN = 80
CELL_MAX = 400
CELL_DEFAULT = 160
CELL_GAP = 16
GRID_PADDING = 20
CELL_TEXT_BAND = 36
CELL_RADIUS = RADIUS_XL
THUMB_RADIUS = RADIUS_MD
INDICATOR_WIDTH = 3
EMPTY_ICON_SIZE = 96
EMPTY_STATE_SPACING = SPACE_2
SCROLLBAR_WIDTH = 10

# --- sizes: thumbnail card / badge details (UI-Spec §4.3/§4.4; T-GUI-03) ----
# Added as derived tokens for the Delegate so no magic sizes live in
# ``grid_view.py`` (ARCHITECTURE.md §11.1).
CELL_THUMB_PADDING = 6
CELL_BORDER_WIDTH = 0.5
CELL_HOVER_LIFT = 2
CELL_SELECTED_BORDER_WIDTH = 2
CELL_SELECTED_RING_WIDTH = 3
BADGE_HEIGHT = 20
BADGE_PADDING_H = SPACE_2
BADGE_RING_SIZE = 16
BADGE_RING_WIDTH = 2
INDEX_BADGE_HEIGHT = 18
INDEX_BADGE_PADDING_H = SPACE_2
CARD_SHADOW_1_COLOR = "rgba(0,0,0,0.06)"

# --- drag / drop indicator (UI-Spec v1.2 §4.3/§4.8; T-GUI-05) ---------------
# Derived tokens so the Delegate/Viewport painter never duplicates a literal
# or magic size (ARCHITECTURE.md §11.1; FR-26).
DRAG_SOURCE_OPACITY = 0.45
DRAG_INDICATOR_COLOR = ACCENT
DRAG_INDICATOR_GLOW_COLOR = PROGRESS_GLOW
DRAG_INDICATOR_OFFSET = 3
DRAG_INDICATOR_GLOW_WIDTH = 3
DRAG_INDICATOR_RADIUS = RADIUS_PILL

# --- sizes: process panel controls (UI-Spec v1.2 §3.2/§4.5/§4.6; T-GUI-06) --
# Derived tokens so dialogs.py never duplicates a literal or magic size
# (ARCHITECTURE.md §11.1 / ADR-37).
CONTROL_BORDER_WIDTH = 1
CONTROL_FOCUS_RING_WIDTH = 3
CONTROL_GLOW_BLUR = 3
CONTROL_DISABLED_OPACITY = 0.45
CHECKBOX_SIZE = 16
CHECKBOX_RADIUS = RADIUS_XS
CHECKBOX_BORDER_WIDTH = 1.5
CHECKBOX_CHECK_WIDTH = 2
RADIO_DOT_SIZE = 6
CHIP_HEIGHT = 24
CHIP_PADDING_H = 10
PROCESS_INPUT_WIDTH = 72
PROCESS_DETAIL_MAX_LINES = 10
DIALOG_PROCESS_SHADOW_MARGIN = SPACE_2
DIALOG_PROCESS_SHADOW_BLUR = 32
DIALOG_PROCESS_SHADOW_OFFSET_Y = 10
DIALOG_PROCESS_SHADOW_COLOR = "rgba(0,0,0,0.20)"
BUTTON_PRIMARY_SHADOW_COLOR = "rgba(0,122,255,0.35)"
BUTTON_PRIMARY_SHADOW_BLUR = 2
BUTTON_PRIMARY_SHADOW_OFFSET_Y = 1

# --- sizes: controls / dialogs / progress -----------------------------------
CONTROL_HEIGHT = 28
BUTTON_HEIGHT = 32
BUTTON_RADIUS = 9
DIALOG_PROCESS_WIDTH = 380
DIALOG_PROCESS_RADIUS = 16
DIALOG_PROCESS_OFFSET_RIGHT = SPACE_6
DIALOG_PROCESS_OFFSET_TOP = SPACE_3
DIALOG_ABOUT_WIDTH = 400
DIALOG_ABOUT_RADIUS = RADIUS_DIALOG
DIALOG_ABOUT_ICON = 96
DIALOG_ABOUT_ICON_RADIUS = 22
DIALOG_ABOUT_PADDING = (28, 28, 22)
DIALOG_OUTPUT_WIDTH = 440
PROGRESS_BAR_WIDTH = 180
PROGRESS_BAR_HEIGHT = 12
PROGRESS_PANEL_HEIGHT = 8
ABOUT_BUTTON_HEIGHT = 30
ABOUT_BUTTON_PADDING_H = 12
ABOUT_BUTTON_PADDING_V = 10
ABOUT_ICON_SIZE = 14

# --- sizes: NoticeBar (UI-Spec §4.7 / ARCHITECTURE §11.6) -------------------
NOTICE_MARGIN_H = SPACE_5
NOTICE_MARGIN_BOTTOM = SPACE_3
NOTICE_RADIUS = RADIUS_XL
NOTICE_ICON_SIZE = 20
NOTICE_CLOSE_SIZE = 24
NOTICE_PADDING_H = SPACE_3
NOTICE_PADDING_V = SPACE_2
NOTICE_SPACING = SPACE_2
NOTICE_AUTO_HIDE_MS = 6000

# --- typography (UI-Spec v1.2 §2.2; QFont.setPixelSize, never absolute pt) --
FONT_FAMILY_STACK = (
    "-apple-system, BlinkMacSystemFont, SF Pro Text, SF Pro Display, "
    "Helvetica Neue, PingFang SC, Hiragino Sans GB, "
    "Microsoft YaHei UI, Segoe UI, sans-serif"
)
FONT_FAMILY_LIST = (
    "SF Pro Text",
    "PingFang SC",
    "Hiragino Sans GB",
    "Microsoft YaHei UI",
    "Segoe UI",
    "Helvetica Neue",
    "Arial",
)
FONT_CAPTION_SIZE = 11
FONT_CAPTION_WEIGHT = 600
FONT_CAPTION_LETTER_SPACING = 0.2
FONT_FOOTNOTE_SIZE = 12
FONT_FOOTNOTE_WEIGHT = 400
FONT_FILENAME_WEIGHT = 500
FONT_BODY_SIZE = 13
FONT_BODY_WEIGHT = 400
FONT_HEADLINE_SIZE = 13
FONT_HEADLINE_WEIGHT = 600
FONT_TITLE_SIZE = 15
FONT_TITLE_WEIGHT = 600
FONT_LARGE_SIZE = 17
FONT_LARGE_WEIGHT = 600
FONT_ABOUT_NAME_SIZE = 20
FONT_ABOUT_NAME_WEIGHT = 700
LINE_HEIGHT_BODY = 1.45
LINE_HEIGHT_NOTICE = 1.5
LINE_HEIGHT_ABOUT_DESC = 1.6

# --- shadows (Qt approximates with QGraphicsDropShadowEffect / painting) -----
SHADOW_1 = "0 1px 2px rgba(0,0,0,0.06), 0 0 0 0.5px rgba(0,0,0,0.04)"
SHADOW_2 = "0 6px 18px rgba(0,0,0,0.10)"
SHADOW_MENU = (
    "0 10px 36px rgba(0,0,0,0.18), 0 2px 8px rgba(0,0,0,0.08), 0 0 0 0.5px rgba(0,0,0,0.12)"
)
SHADOW_3 = "0 16px 48px rgba(0,0,0,0.20), 0 0 0 0.5px rgba(0,0,0,0.08)"

# --- motion (best effort, never blocks clicks; tests do not assert timing) --
MOTION_MENU_MS = 140
MOTION_BUTTON_HOVER_MS = 120
MOTION_CELL_HOVER_MS = 150
MOTION_ABOUT_OVERLAY_MS = 160
MOTION_ABOUT_CARD_MS = 180

# --- self-drawn icons (UI-Spec §5.2 / ARCHITECTURE §11.1) --------------------
ICON_SIZE_SM = 16
ICON_SIZE_MD = 20
ICON_STROKE = 1.7

_HEX_RE = re.compile(r"#([0-9A-Fa-f]{6})")
_RGBA_RE = re.compile(
    r"rgba\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*([0-9]*\.?[0-9]+)\s*\)"
)


def parse_color(value: str) -> tuple[int, int, int, int]:
    """Parse a theme colour token into ``(r, g, b, a)`` with 0-255 channels.

    Supports the two literal forms used by the token tables: ``#RRGGBB`` and
    ``rgba(r,g,b,alpha)`` where *alpha* is a 0..1 float.
    """
    hex_match = _HEX_RE.fullmatch(value.strip())
    if hex_match is not None:
        digits = hex_match.group(1)
        return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16), 255)
    rgba_match = _RGBA_RE.fullmatch(value.strip())
    if rgba_match is not None:
        red, green, blue = (int(rgba_match.group(i)) for i in (1, 2, 3))
        alpha = round(float(rgba_match.group(4)) * 255)
        return red, green, blue, max(0, min(255, alpha))
    raise ValueError(f"unsupported theme colour token: {value!r}")
