# -*- coding: utf-8 -*-
"""明暗主题：设计令牌（色板/字阶/间距/圆角）+ 全局 QSS。

视觉基调（回到早期版本的柔和圆润风）：大图标、大字号、圆角气泡与圆角
按钮，侧栏为纯色深墨底，行动色保持电光蓝但不做渐变。令牌约定：所有 key
同时被 QSS 与各页面 Python 代码引用，新增/重命名需全局同步。气泡现为
QFrame#Bubble*（QSS 实色/圆角，可含 rgba），bubble_ai/bubble_user 仍保留
#rrggbb 实色以便代码层取色。
"""
from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

# ---- 非颜色令牌（两套主题共用，供代码层布局/字号引用）------------------
SPACING = {"xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 22,
           "2xl": 26, "3xl": 34}
FONT_PX = {"caption": 12, "secondary": 13, "body": 14,
           "emphasis": 16, "title": 20, "display": 24}
RADIUS = {"sm": 8, "md": 12, "lg": 16, "xl": 20, "pill": 999}

_LIGHT = {
    "bg": "#f5f6f8", "surface": "#ffffff", "surface2": "#eef0f4",
    "surface3": "#e4e9f1",
    "text": "#1f2329", "subtext": "#646a73", "faint": "#8b93a3",
    "primary": "#2f6bff", "primary_hover": "#1f57e0",
    "primary_pressed": "#1746bd",
    "primary_soft": "rgba(47,107,255,0.12)",
    "border": "#d8dce3", "border_strong": "#c9d0dc",
    "ok": "#1a9d57", "warn": "#d98310", "error": "#e5484d",
    "ok_soft": "rgba(26,157,87,0.12)", "warn_soft": "rgba(217,131,16,0.14)",
    "error_soft": "rgba(229,72,77,0.12)",
    "bubble_ai": "#ffffff", "bubble_user": "#e4edff",
    "sidebar": "#1e2530", "sidebar_2": "#242c39",
    "sidebar_text": "#c7cdd9", "sidebar_hover": "rgba(255,255,255,0.08)",
    "sidebar_active": "rgba(77,130,255,0.24)",
    "shadow": "rgba(16,24,40,0.10)",
}
_DARK = {
    "bg": "#16181d", "surface": "#1f2229", "surface2": "#262a32",
    "surface3": "#2b303b",
    "text": "#e6e8ee", "subtext": "#9aa1ae", "faint": "#6e7686",
    "primary": "#4d82ff", "primary_hover": "#6b96ff",
    "primary_pressed": "#3b6fe6",
    "primary_soft": "rgba(77,130,255,0.18)",
    "border": "#333844", "border_strong": "#404757",
    "ok": "#3ec47f", "warn": "#e5a23c", "error": "#ff6166",
    "ok_soft": "rgba(62,196,127,0.14)", "warn_soft": "rgba(229,162,60,0.16)",
    "error_soft": "rgba(255,97,102,0.14)",
    "bubble_ai": "#262a32", "bubble_user": "#2c3f6e",
    "sidebar": "#121419", "sidebar_2": "#181c24",
    "sidebar_text": "#aab2c0", "sidebar_hover": "rgba(255,255,255,0.07)",
    "sidebar_active": "rgba(77,130,255,0.26)",
    "shadow": "rgba(0,0,0,0.40)",
}


def colors(theme: str) -> dict[str, str]:
    return dict(_DARK if theme == "dark" else _LIGHT)


def apply_theme(app: QApplication, theme: str) -> dict[str, str]:
    c = colors(theme)
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(c["bg"]))
    palette.setColor(QPalette.ColorRole.Base, QColor(c["surface"]))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(c["surface2"]))
    palette.setColor(QPalette.ColorRole.Text, QColor(c["text"]))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(c["text"]))
    palette.setColor(QPalette.ColorRole.Button, QColor(c["surface"]))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(c["text"]))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(c["primary"]))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(c["faint"]))
    app.setPalette(palette)

    qss = f"""
    * {{ font-family: "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC",
         "Noto Sans CJK SC", sans-serif;
         font-size: {FONT_PX['body']}px; color: {c['text']}; }}
    QWidget#background {{ background: {c['bg']}; }}

    /* ---- 字阶层级（页面代码用 objectName 引用，不要内联 font-size）---- */
    QLabel#PageTitle {{ font-size: {FONT_PX['display']}px; font-weight: 700;
        color: {c['text']}; }}
    QLabel#SectionTitle {{ font-size: {FONT_PX['title']}px; font-weight: 700;
        color: {c['text']}; }}
    QLabel#Caption {{ font-size: {FONT_PX['caption']}px; color: {c['subtext']}; }}
    QLabel#StatNumber {{ font-size: 24px; font-weight: 700; }}

    /* ---- 状态胶囊（对话页后端状态等）---- */
    QLabel#StatusOk {{ color: {c['ok']}; background: {c['ok_soft']};
        border-radius: 12px; padding: 4px 12px; font-size: {FONT_PX['caption']}px; }}
    QLabel#StatusWarn {{ color: {c['warn']}; background: {c['warn_soft']};
        border-radius: 12px; padding: 4px 12px; font-size: {FONT_PX['caption']}px; }}
    QLabel#StatusError {{ color: {c['error']}; background: {c['error_soft']};
        border-radius: 12px; padding: 4px 12px; font-size: {FONT_PX['caption']}px; }}

    /* ---- 容器：16px 大圆角卡片 ---- */
    QFrame#Card, QGroupBox {{ background: {c['surface']};
        border: 1px solid {c['border']}; border-radius: 16px; }}
    QGroupBox {{ margin-top: 12px; padding: 14px; font-weight: 600; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; }}

    /* ---- 按钮：12px 圆角实色，悬停加深 ---- */
    QPushButton {{ background: {c['surface']}; border: 1px solid {c['border']};
        border-radius: 12px; padding: 9px 18px; color: {c['text']}; }}
    QPushButton:hover {{ border-color: {c['primary']}; color: {c['primary']}; }}
    QPushButton:pressed {{ background: {c['surface2']}; }}
    QPushButton:disabled {{ color: {c['faint']}; border-color: {c['border']}; }}
    QPushButton#primary {{
        background: {c['primary']}; border: none; color: white;
        font-weight: 600; padding: 10px 20px; }}
    QPushButton#primary:hover {{ background: {c['primary_hover']}; color: white; }}
    QPushButton#primary:pressed {{ background: {c['primary_pressed']}; }}
    QPushButton#primary:disabled {{ background: {c['surface2']}; color: {c['faint']}; }}
    QPushButton#danger {{ color: {c['error']}; border: 1px solid {c['error']};
        background: transparent; }}
    QPushButton#danger:hover {{ background: {c['error_soft']}; color: {c['error']}; }}

    /* ---- 输入 ---- */
    QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
        background: {c['surface']}; border: 1px solid {c['border']};
        border-radius: 12px; padding: 9px 12px;
        selection-background-color: {c['primary']};
        selection-color: white; }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus,
    QSpinBox:focus, QDoubleSpinBox:focus {{
        border: 1px solid {c['primary']}; }}
    QComboBox::drop-down {{ border: none; width: 24px; }}
    QComboBox QAbstractItemView {{ background: {c['surface']};
        border: 1px solid {c['border']}; border-radius: 12px;
        selection-background-color: {c['primary_soft']};
        selection-color: {c['text']}; outline: none; }}

    /* ---- 列表/表格/树 ---- */
    QListWidget, QTableWidget, QTreeWidget {{
        background: {c['surface']}; border: 1px solid {c['border']};
        border-radius: 14px; alternate-background-color: {c['surface2']};
        gridline-color: {c['border']}; }}
    QListWidget::item {{ padding: 10px 12px; border-radius: 10px; }}
    QListWidget::item:hover {{ background: {c['surface2']}; }}
    QListWidget::item:selected {{ background: {c['primary']}; color: white; }}
    QHeaderView::section {{ background: {c['surface2']}; border: none;
        border-right: 1px solid {c['border']}; border-bottom: 1px solid {c['border']};
        padding: 9px; font-weight: 600; }}
    QTableCornerButton::section {{ background: {c['surface2']}; border: none; }}

    QProgressBar {{ border: none; border-radius: 6px;
        text-align: center; height: 12px; background: {c['surface2']}; }}
    QProgressBar::chunk {{ border-radius: 6px; background: {c['primary']}; }}

    QCheckBox {{ spacing: 8px; }}
    QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 6px;
        border: 1px solid {c['border']}; background: {c['surface']}; }}
    QCheckBox::indicator:hover {{ border-color: {c['primary']}; }}
    QCheckBox::indicator:checked {{ background: {c['primary']};
        border: 1px solid {c['primary']}; }}

    QTabBar::tab {{ padding: 9px 20px; border-radius: 12px; margin-right: 4px; }}
    QTabBar::tab:selected {{ background: {c['primary']}; color: white; }}

    /* ---- 滚动条：10px 粗轨，圆头手柄 ---- */
    QScrollBar:vertical {{ width: 10px; background: transparent; margin: 2px; }}
    QScrollBar::handle:vertical {{ background: {c['border_strong']};
        border-radius: 5px; min-height: 32px; }}
    QScrollBar::handle:vertical:hover {{ background: {c['faint']}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar:horizontal {{ height: 10px; background: transparent; margin: 2px; }}
    QScrollBar::handle:horizontal {{ background: {c['border_strong']};
        border-radius: 5px; min-width: 32px; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}

    QToolTip {{ background: {c['surface2']}; color: {c['text']};
        border: 1px solid {c['border']}; border-radius: 8px;
        padding: 6px 10px; }}
    QTextBrowser {{ background: transparent; border: none; }}

    /* ---- 对话页：消息流滚动区 + 圆角气泡（18px，内层 QLabel 全透明，
          圆角由最外层 QFrame 承担，避免方角底色盖出尖角）---- */
    QScrollArea#ChatScroll {{ background: {c['bg']};
        border: 1px solid {c['border']}; border-radius: 14px; }}
    QScrollArea#ChatScroll QWidget {{ background: transparent; }}
    QScrollArea#ChatScroll QFrame#BubbleAI {{
        background: {c['bubble_ai']}; border: 1px solid {c['border']};
        border-radius: 18px; }}
    QScrollArea#ChatScroll QFrame#BubbleUser {{
        background: {c['bubble_user']}; border: none;
        border-radius: 18px; }}
    QScrollArea#ChatScroll QFrame#BubbleBlocked {{
        background: {c['error_soft']}; border: 1px solid {c['error']};
        border-radius: 18px; }}
    QScrollArea#ChatScroll QFrame#BubbleAI QLabel,
    QScrollArea#ChatScroll QFrame#BubbleUser QLabel {{
        background: transparent; color: {c['text']};
        selection-background-color: {c['primary']};
        selection-color: white; }}
    QScrollArea#ChatScroll QFrame#BubbleBlocked QLabel {{
        background: transparent; color: {c['error']}; }}

    QMenu {{ background: {c['surface']}; border: 1px solid {c['border']};
        border-radius: 12px; padding: 5px; }}
    QMenu::item {{ padding: 8px 18px; border-radius: 8px; }}
    QMenu::item:selected {{ background: {c['primary_soft']}; }}

    /* ---- 侧边栏：纯色深墨底，导航图标与字号收小一档 ---- */
    QWidget#Sidebar {{ background: {c['sidebar']}; }}
    QLabel#AppTitle {{ color: white; font-size: 18px; font-weight: 700; }}
    QLabel#SidebarFooter {{ color: {c['sidebar_text']}; font-size: 12px; }}
    QFrame#NavIndicator {{ background: {c['sidebar_active']};
        border-left: 3px solid {c['primary']}; border-radius: 12px; }}
    QPushButton#NavButton {{ text-align: left; padding: 9px 15px;
        margin: 0 10px; border: none; border-radius: 12px;
        color: {c['sidebar_text']}; background: transparent;
        font-size: 15px; }}
    QPushButton#NavButton:hover {{ background: {c['sidebar_hover']}; color: white; }}
    QPushButton#NavButton:checked {{ background: transparent; color: white;
        font-weight: 600; }}
    """
    app.setStyleSheet(qss)
    return c
