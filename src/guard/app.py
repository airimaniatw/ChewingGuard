"""ChewingGuard V1.0 啟動入口：QSettings、視窗幾何還原與越界夾取。"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QByteArray, QSettings
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QApplication

APP_ORG = "ChewingGuard"
APP_NAME = "ChewingGuard"
WINDOW_GEOMETRY_KEY = "ui/window_geometry"
WINDOW_STATE_KEY = "ui/window_state"

_GUARD_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(_GUARD_DIR, "assets")


def settings() -> QSettings:
    return QSettings(APP_ORG, APP_NAME)


def clamp_to_screen(window) -> bool:
    """若視窗與所有螢幕可用區交集皆不足，夾回主螢幕安全區；回傳是否發生夾取。"""
    screens = QGuiApplication.screens()
    if not screens:
        return False
    frame = window.frameGeometry()
    for screen in screens:
        inter = screen.availableGeometry().intersected(frame)
        if inter.width() >= 120 and inter.height() >= 60:
            return False
    avail = (QGuiApplication.primaryScreen() or screens[0]).availableGeometry()
    width = min(window.width(), avail.width())
    height = min(window.height(), avail.height())
    x = max(avail.left(), min(window.x(), avail.right() - width + 1))
    y = max(avail.top(), min(window.y(), avail.bottom() - height + 1))
    window.setGeometry(x, y, width, height)
    return True


def restore_window(window) -> None:
    cfg = settings()
    geometry = cfg.value(WINDOW_GEOMETRY_KEY)
    state = cfg.value(WINDOW_STATE_KEY)
    if isinstance(geometry, QByteArray) and not geometry.isEmpty():
        window.restoreGeometry(geometry)
    if isinstance(state, QByteArray) and not state.isEmpty():
        window.restoreState(state)
    clamp_to_screen(window)


def save_window(window) -> None:
    cfg = settings()
    cfg.setValue(WINDOW_GEOMETRY_KEY, window.saveGeometry())
    cfg.setValue(WINDOW_STATE_KEY, window.saveState())
    cfg.sync()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setOrganizationName(APP_ORG)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName("ChewingGuard V1.0")
    icon_path = os.path.join(ASSETS_DIR, "chewing_guard.ico")
    if os.path.isfile(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    from guard.ui.main_window import MainWindow

    win = MainWindow()
    restore_window(win)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
