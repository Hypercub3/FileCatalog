"""Windowed and QSystemTrayIcon periodic watcher with watcher-state.json persistence."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QStyle,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from filecatalog.config import atomic_write_json, load_config
from filecatalog.scanner.engine import ScanSummary
from filecatalog.ui.theme import apply_system_theme, get_app_icon
from filecatalog.ui.workers import ScanWorker


def watcher_state_path(catalog_dir: str | Path) -> Path:
    return Path(catalog_dir) / "watcher-state.json"


def load_watcher_paused(catalog_dir: str | Path) -> bool:
    p = watcher_state_path(catalog_dir)
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return bool(data.get("paused", False))
    except (OSError, json.JSONDecodeError):
        return False


def save_watcher_paused(catalog_dir: str | Path, paused: bool) -> None:
    atomic_write_json(watcher_state_path(catalog_dir), {"paused": bool(paused)})


class WatcherWindow(QMainWindow):
    """Compact monitor window + QSystemTrayIcon for periodic FileCatalog updates."""

    def __init__(
        self,
        catalog_dir: str | Path,
        *,
        start_in_tray: bool = False,
        enable_tray: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.catalog_dir = Path(catalog_dir)
        self.start_in_tray = start_in_tray
        self.paused = load_watcher_paused(self.catalog_dir)
        self._worker: Optional[ScanWorker] = None
        self._quitting = False

        cfg = load_config(self.catalog_dir)
        self._interval_ms = max(10, cfg.watch_seconds) * 1000
        self.setWindowTitle(f"FileCatalog Watcher — {cfg.title}")
        self.resize(520, 340)

        root = QWidget(self)
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        self.status_label = QLabel("Idle", self)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        self.update_btn = QPushButton("Update Now", self)
        self.update_btn.clicked.connect(lambda: self.trigger_scan(manual=True))
        self.pause_btn = QPushButton(self)
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.html_btn = QPushButton("Open HTML", self)
        self.html_btn.clicked.connect(self.open_html)
        btn_row.addWidget(self.update_btn)
        btn_row.addWidget(self.pause_btn)
        btn_row.addWidget(self.html_btn)
        layout.addLayout(btn_row)

        self.log_view = QTextEdit(self)
        self.log_view.setReadOnly(True)
        layout.addWidget(self.log_view, 1)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_timer_tick)
        self._timer.start(self._interval_ms)

        self.tray_icon: Optional[QSystemTrayIcon] = None
        self._tray_pause_action: Optional[QAction] = None
        if enable_tray and QSystemTrayIcon.isSystemTrayAvailable():
            self._setup_tray()

        self._refresh_pause_ui()
        self._append_log(
            f"Watching {self.catalog_dir} every {self._interval_ms // 1000}s "
            f"(paused={self.paused})."
        )

    def _setup_tray(self) -> None:
        icon = get_app_icon()
        if icon.isNull():
            icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self.tray_icon = QSystemTrayIcon(icon, self)
        menu = QMenu()

        act_open = menu.addAction("Open Window")
        act_open.triggered.connect(self._show_window)

        act_update = menu.addAction("Update Now")
        act_update.triggered.connect(lambda: self.trigger_scan(manual=True))

        self._tray_pause_action = menu.addAction("Pause Automatic Updates")
        self._tray_pause_action.triggered.connect(self.toggle_pause)

        act_html = menu.addAction("Open HTML")
        act_html.triggered.connect(self.open_html)

        menu.addSeparator()
        act_quit = menu.addAction("Quit")
        act_quit.triggered.connect(self.quit_watcher)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._show_window()

    def _show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _refresh_pause_ui(self) -> None:
        label = "Resume Automatic Updates" if self.paused else "Pause Automatic Updates"
        self.pause_btn.setText(label)
        if self._tray_pause_action is not None:
            self._tray_pause_action.setText(label)
        state = "Paused" if self.paused else "Watching"
        if self._worker is not None and self._worker.isRunning():
            state = "Scanning…"
        self.status_label.setText(f"Status: {state} ({self.catalog_dir})")
        if self.tray_icon is not None:
            self.tray_icon.setToolTip(f"FileCatalog Watcher — {state}")

    def _append_log(self, msg: str) -> None:
        self.log_view.append(msg)

    def toggle_pause(self) -> None:
        self.paused = not self.paused
        save_watcher_paused(self.catalog_dir, self.paused)
        self._append_log(
            "Automatic updates paused (in-flight scan will finish; Update Now stays enabled)."
            if self.paused
            else "Automatic updates resumed."
        )
        self._refresh_pause_ui()

    def _on_timer_tick(self) -> None:
        if self.paused:
            return
        self.trigger_scan(manual=False)

    def trigger_scan(self, *, manual: bool = False) -> bool:
        if self._worker is not None and self._worker.isRunning():
            if manual:
                self._append_log("A scan is already running.")
            return False
        try:
            cfg = load_config(self.catalog_dir)
            new_ms = max(10, cfg.watch_seconds) * 1000
            if new_ms != self._interval_ms:
                self._interval_ms = new_ms
                self._timer.setInterval(new_ms)
        except Exception as exc:
            self._append_log(f"Config reload error: {exc}")
            return False

        self._worker = ScanWorker(self.catalog_dir, mode="scan", parent=self)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_summary.connect(self._on_scan_finished)
        self._worker.failed.connect(self._on_scan_failed)
        self._append_log("Starting manual scan…" if manual else "Starting scheduled scan…")
        self._worker.start()
        self._refresh_pause_ui()
        return True

    def _on_progress(self, msg: str) -> None:
        self.status_label.setText(msg)

    def _on_scan_finished(self, summary: ScanSummary) -> None:
        if summary.fatal_error:
            self._append_log(f"ERROR: {summary.fatal_error}")
        else:
            self._append_log(
                f"Done (code {summary.exit_code}): +{summary.added} added, ~{summary.edited} edited, "
                f"-{summary.missing} missing, {summary.moves_auto_linked} moved, "
                f"{summary.ai_updated} AI, {len(summary.warnings)} warnings."
            )
        self._worker = None
        self._refresh_pause_ui()

    def _on_scan_failed(self, err: str) -> None:
        self._append_log(f"Scan error: {err}")
        self._worker = None
        self._refresh_pause_ui()

    def open_html(self) -> None:
        html_path = self.catalog_dir / "catalog.html"
        if html_path.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(html_path)))
        else:
            self._append_log("catalog.html does not exist yet.")

    def closeEvent(self, event) -> None:
        if self.tray_icon is not None and self.tray_icon.isVisible() and not self._quitting:
            self.hide()
            event.ignore()
            return
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(3000)
        if self.tray_icon is not None:
            self.tray_icon.hide()
        event.accept()

    def quit_watcher(self) -> None:
        self._quitting = True
        self._timer.stop()
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(3000)
        if self.tray_icon is not None:
            self.tray_icon.hide()
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()


def run_watcher_app(catalog_dir: str | Path, *, start_in_tray: bool = False) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    apply_system_theme(app)
    app.setQuitOnLastWindowClosed(not start_in_tray)

    win = WatcherWindow(catalog_dir, start_in_tray=start_in_tray)
    if not start_in_tray or win.tray_icon is None:
        win.show()
    if not win.paused:
        QTimer.singleShot(250, lambda: win.trigger_scan(manual=False))
    return app.exec()
