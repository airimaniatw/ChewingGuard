"""ChewingGuard V1.0 主題：深色（預設）／淺色切換。

統一按鈕高度、內距、捲軸與分隔線色票，切換時由主視窗整份重套。
"""

from __future__ import annotations

from dataclasses import dataclass

FONT_MIN = 10
FONT_MAX = 18
FONT_DEFAULT = 12

BTN_HEIGHT = 30
BTN_PADDING = "5px 10px"
BTN_FONT_PX = 12

DARK = "dark"
LIGHT = "light"


@dataclass(frozen=True)
class Palette:
    bg_app: str
    bg_panel: str
    bg_elev: str
    bg_input: str
    border: str
    border_soft: str
    text: str
    text_dim: str
    text_muted: str
    accent: str
    accent_dim: str
    hover: str
    pressed: str
    alt_row: str
    sel_bg: str
    scroll_handle: str
    scroll_handle_hover: str
    glow_bg: str
    glow_border: str
    glow_text: str


PALETTES = {
    DARK: Palette(
        bg_app="#0C0F14", bg_panel="#141922", bg_elev="#1B2230",
        bg_input="#0F141C", border="#242C3A", border_soft="#1C2431",
        text="#E6EAF2", text_dim="#93A0B4", text_muted="#6B7788",
        accent="#4C8DFF", accent_dim="#2E5FA8",
        hover="#222B3B", pressed="#17202E", alt_row="#161C27",
        sel_bg="#1E2C44", scroll_handle="#2A3446", scroll_handle_hover="#3A4761",
        glow_bg="#2E5FA8", glow_border="#6FA8FF", glow_text="#F4F8FF",
    ),
    LIGHT: Palette(
        bg_app="#F4F6FA", bg_panel="#FFFFFF", bg_elev="#EAEEF5",
        bg_input="#FFFFFF", border="#CBD4E1", border_soft="#DEE4ED",
        text="#1B2230", text_dim="#5A6678", text_muted="#8A94A4",
        accent="#2F6FE0", accent_dim="#BFD4F5",
        hover="#E3EAF6", pressed="#D5DEEC", alt_row="#F8FAFD",
        sel_bg="#DCE8FA", scroll_handle="#BFC9D8", scroll_handle_hover="#9FAEC4",
        glow_bg="#BFD4F5", glow_border="#2F6FE0", glow_text="#12305C",
    ),
}


def clamp_font_px(px: int) -> int:
    try:
        px = int(px)
    except (TypeError, ValueError):
        px = FONT_DEFAULT
    return max(FONT_MIN, min(FONT_MAX, px))


def normalize_theme(name: str | None) -> str:
    return LIGHT if str(name or "").strip().lower() == LIGHT else DARK


def build_qss(font_px: int = FONT_DEFAULT, theme: str = DARK) -> str:
    px = clamp_font_px(font_px)
    p = PALETTES[normalize_theme(theme)]
    return f"""
QWidget {{
    background: {p.bg_app};
    color: {p.text};
    font-family: "Microsoft JhengHei UI", "Segoe UI", "Noto Sans TC", sans-serif;
    font-size: {px}px;
}}

QMainWindow, QDialog {{
    background: {p.bg_app};
}}

QFrame#topbar, QFrame#sidebar, QFrame#drawerCard {{
    background: {p.bg_panel};
    border: 1px solid {p.border};
    border-radius: 6px;
}}

QScrollArea#sideScroll {{
    background: transparent;
    border: none;
}}

QScrollArea#sideScroll > QWidget > QWidget {{
    background: transparent;
}}

QLabel {{
    background: transparent;
    color: {p.text};
}}

QLabel#title {{
    font-size: {px + 1}px;
    font-weight: 600;
    color: {p.text};
}}

QLabel#subtle {{
    color: {p.text_dim};
    font-size: {max(9, px - 1)}px;
}}

QLabel#statValue {{
    color: {p.text};
    font-size: {px}px;
}}

QLineEdit, QComboBox, QSpinBox {{
    background: {p.bg_input};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 5px;
    padding: 4px 8px;
    min-height: {BTN_HEIGHT - 10}px;
    selection-background-color: {p.accent_dim};
    selection-color: {p.text};
}}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{
    border: 1px solid {p.accent};
}}

QComboBox::drop-down {{
    border: none;
    width: 16px;
}}

QComboBox QAbstractItemView {{
    background: {p.bg_panel};
    color: {p.text};
    border: 1px solid {p.border};
    selection-background-color: {p.accent_dim};
}}

QPushButton {{
    background: {p.bg_elev};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 5px;
    padding: {BTN_PADDING};
    min-height: {BTN_HEIGHT - 10}px;
}}

QPushButton:hover {{
    background: {p.hover};
    border-color: {p.accent};
}}

QPushButton:pressed {{
    background: {p.pressed};
}}

QPushButton:disabled {{
    color: {p.text_muted};
    border-color: {p.border_soft};
    background: {p.bg_panel};
}}

QPushButton#primary {{
    background: {p.accent_dim};
    border: 1px solid {p.accent};
    color: {p.glow_text};
    font-weight: 600;
}}

QPushButton#primary:hover {{
    border-color: {p.glow_border};
}}

QPushButton#primary:disabled {{
    background: {p.bg_panel};
    border: 1px solid {p.border_soft};
    color: {p.text_muted};
    font-weight: 400;
}}

QPushButton#guide_glow {{
    background: {p.glow_bg};
    border: 1px solid {p.glow_border};
    color: {p.glow_text};
    font-weight: 600;
}}

QPushButton#guide_normal {{
    background: {p.bg_elev};
    border: 1px solid {p.border};
    color: {p.text};
    font-weight: 400;
}}

QCheckBox {{
    background: transparent;
    color: {p.text_dim};
    spacing: 6px;
}}

QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {p.border};
    border-radius: 3px;
    background: {p.bg_input};
}}

QCheckBox::indicator:checked {{
    background: {p.accent_dim};
    border-color: {p.accent};
}}

QTableView {{
    background: {p.bg_panel};
    alternate-background-color: {p.alt_row};
    color: {p.text};
    gridline-color: {p.border_soft};
    border: 1px solid {p.border};
    border-radius: 6px;
    selection-background-color: {p.sel_bg};
    selection-color: {p.text};
    outline: 0;
}}

QTableView::item {{
    padding: 1px 8px;
    border: 0;
}}

QHeaderView::section {{
    background: {p.bg_elev};
    color: {p.text_dim};
    border: 0;
    border-right: 1px solid {p.border_soft};
    border-bottom: 1px solid {p.border};
    padding: 5px 8px;
    font-weight: 600;
}}

QHeaderView::section:hover {{
    color: {p.text};
    background: {p.hover};
}}

QTableCornerButton::section {{
    background: {p.bg_elev};
    border: 0;
}}

QAbstractScrollArea {{
    background: {p.bg_panel};
    border: none;
}}

QAbstractScrollArea::corner {{
    background: {p.bg_panel};
}}

QScrollBar:vertical {{
    background: {p.bg_panel};
    width: 12px;
    margin: 0;
    border: none;
}}

QScrollBar::handle:vertical {{
    background: {p.scroll_handle};
    border-radius: 5px;
    min-height: 28px;
}}

QScrollBar::handle:vertical:hover {{
    background: {p.scroll_handle_hover};
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}

QScrollBar:horizontal {{
    background: {p.bg_panel};
    height: 12px;
    margin: 0;
    border: none;
}}

QScrollBar::handle:horizontal {{
    background: {p.scroll_handle};
    border-radius: 5px;
    min-width: 28px;
}}

QScrollBar::handle:horizontal:hover {{
    background: {p.scroll_handle_hover};
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
}}

QStatusBar {{
    background: {p.bg_panel};
    color: {p.text_dim};
    border-top: 1px solid {p.border_soft};
}}

QStatusBar::item {{
    border: 0;
}}

QSplitter::handle {{
    background: {p.border};
    border-radius: 3px;
}}

QSplitter::handle:horizontal {{
    width: 6px;
}}

QMenu {{
    background: {p.bg_panel};
    color: {p.text};
    border: 1px solid {p.border};
    padding: 4px;
}}

QMenu::item {{
    padding: 6px 22px 6px 14px;
    border-radius: 4px;
}}

QMenu::item:selected {{
    background: {p.accent_dim};
}}

QToolTip {{
    background: {p.bg_panel};
    color: {p.text};
    border: 1px solid {p.border};
    padding: 4px 6px;
}}

QProgressBar {{
    background: {p.bg_input};
    border: 1px solid {p.border};
    border-radius: 4px;
    text-align: center;
    color: {p.text_dim};
    max-height: 8px;
}}

QProgressBar::chunk {{
    background: {p.accent};
    border-radius: 3px;
}}
"""


def default_qss(font_px: int = FONT_DEFAULT) -> str:
    return build_qss(font_px, DARK)