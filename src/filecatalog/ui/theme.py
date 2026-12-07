"""Windows light/dark palette detection and Qt 6 automatic theme following."""

from __future__ import annotations

import sys
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPalette
from PySide6.QtWidgets import QApplication


def get_app_icon() -> QIcon:
    """Load the bundled FileCatalog application icon (supports source and PyInstaller builds)."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass = Path(sys._MEIPASS) / "filecatalog" / "ui" / "assets"
        candidates.extend([meipass / "filecatalog.ico", meipass / "filecatalog.png"])
    local_assets = Path(__file__).resolve().parent / "assets"
    candidates.extend([local_assets / "filecatalog.ico", local_assets / "filecatalog.png"])
    for path in candidates:
        if path.is_file():
            icon = QIcon(str(path))
            if not icon.isNull():
                return icon
    return QIcon()


def is_dark_mode(app: QApplication | None = None) -> bool:
    """Detect current Windows/Qt system dark mode preference."""
    inst = app or QGuiApplication.instance()
    if inst is not None:
        hints = inst.styleHints()
        if hasattr(hints, "colorScheme"):
            scheme = hints.colorScheme()
            if scheme == Qt.ColorScheme.Dark:
                return True
            if scheme == Qt.ColorScheme.Light:
                return False

    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return int(val) == 0
        except OSError:
            pass
    return False


def _build_dark_palette() -> QPalette:
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(26, 31, 39))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(230, 234, 240))
    pal.setColor(QPalette.ColorRole.Base, QColor(18, 21, 26))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(28, 34, 43))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(34, 41, 52))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(235, 238, 245))
    pal.setColor(QPalette.ColorRole.Text, QColor(230, 234, 240))
    pal.setColor(QPalette.ColorRole.Button, QColor(36, 43, 54))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(230, 234, 240))
    pal.setColor(QPalette.ColorRole.BrightText, QColor(255, 255, 255))
    pal.setColor(QPalette.ColorRole.Link, QColor(110, 168, 254))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(45, 96, 178))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(125, 134, 148))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(125, 134, 148))
    return pal


def _build_light_palette() -> QPalette:
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(246, 247, 249))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(28, 32, 38))
    pal.setColor(QPalette.ColorRole.Base, QColor(255, 255, 255))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(244, 246, 250))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(255, 255, 255))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(28, 32, 38))
    pal.setColor(QPalette.ColorRole.Text, QColor(28, 32, 38))
    pal.setColor(QPalette.ColorRole.Button, QColor(238, 240, 244))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(28, 32, 38))
    pal.setColor(QPalette.ColorRole.BrightText, QColor(255, 255, 255))
    pal.setColor(QPalette.ColorRole.Link, QColor(29, 95, 214))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(29, 95, 214))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    return pal


def apply_system_theme(app: QApplication) -> None:
    """Apply Fusion style and system light/dark palette, and follow live OS theme changes."""
    app.setStyle("Fusion")
    icon = get_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    def _sync(*_args) -> None:
        dark = is_dark_mode(app)
        app.setPalette(_build_dark_palette() if dark else _build_light_palette())

    _sync()
    hints = app.styleHints()
    if hasattr(hints, "colorSchemeChanged"):
        try:
            hints.colorSchemeChanged.connect(_sync)
        except Exception:
            pass
