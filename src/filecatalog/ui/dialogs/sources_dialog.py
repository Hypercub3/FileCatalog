"""Sources management dialog: add, reorder, retain-history/purge remove, and watcher launcher."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from filecatalog.cli import create_watcher_launcher
from filecatalog.config import CatalogConfig, ConfigError, make_source_config, save_config
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository
from filecatalog.paths import paths_equal


class SourcesDialog(QDialog):
    """Manage ordered multi-source roots with Retain History / Purge removal options."""

    def __init__(self, catalog_dir: Path, cfg: CatalogConfig, parent=None) -> None:
        super().__init__(parent)
        self.catalog_dir = catalog_dir
        self.cfg = cfg
        self.setWindowTitle("Manage Catalog Sources")
        self.resize(620, 400)

        layout = QVBoxLayout(self)
        info = QLabel(
            "Sources are scanned and displayed in the order listed below. "
            "At least one active source is required; overlapping roots are disallowed.",
            self,
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self.list_widget = QListWidget(self)
        layout.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        self.add_btn = QPushButton("Add Source…", self)
        self.add_btn.clicked.connect(self._add_source)
        self.up_btn = QPushButton("Move Up", self)
        self.up_btn.clicked.connect(lambda: self._move(-1))
        self.down_btn = QPushButton("Move Down", self)
        self.down_btn.clicked.connect(lambda: self._move(1))
        self.remove_btn = QPushButton("Remove Source", self)
        self.remove_btn.clicked.connect(self._remove_source)
        self.launcher_btn = QPushButton("Create Watcher Launcher", self)
        self.launcher_btn.clicked.connect(self._create_launcher)

        for b in (self.add_btn, self.up_btn, self.down_btn, self.remove_btn, self.launcher_btn):
            btn_row.addWidget(b)
        layout.addLayout(btn_row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.accept)
        layout.addWidget(buttons)

        self._refresh_list()

    def _refresh_list(self) -> None:
        self.list_widget.clear()
        for src in self.cfg.sources:
            tag = "" if src.active else " [REMOVED - HISTORY RETAINED]"
            item = QListWidgetItem(f"{src.label} — {src.confirmed_abs}{tag}")
            item.setData(Qt.ItemDataRole.UserRole, src.source_id)
            self.list_widget.addItem(item)

    def _selected_index(self) -> int:
        return self.list_widget.currentRow()

    def _add_source(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose Source Folder")
        if not chosen:
            return
        # Check if re-adding a previously retained-history removed source -> reactivate its source_id!
        for src in self.cfg.sources:
            if not src.active and paths_equal(src.confirmed_abs, chosen):
                src.active = True
                try:
                    save_config(self.catalog_dir, self.cfg)
                except ConfigError as exc:
                    src.active = False
                    QMessageBox.warning(self, "Cannot Reactivate Source", str(exc))
                    return
                self._refresh_list()
                return

        try:
            new_src = make_source_config(chosen, self.catalog_dir)
            self.cfg.sources.append(new_src)
            save_config(self.catalog_dir, self.cfg)
        except ConfigError as exc:
            if self.cfg.sources and self.cfg.sources[-1].confirmed_abs == str(Path(chosen).resolve()):
                self.cfg.sources.pop()
            QMessageBox.warning(self, "Invalid Source", str(exc))
            return
        self._refresh_list()

    def _move(self, delta: int) -> None:
        idx = self._selected_index()
        target = idx + delta
        if not (0 <= idx < len(self.cfg.sources)) or not (0 <= target < len(self.cfg.sources)):
            return
        self.cfg.sources[idx], self.cfg.sources[target] = (
            self.cfg.sources[target],
            self.cfg.sources[idx],
        )
        save_config(self.catalog_dir, self.cfg)
        self._refresh_list()
        self.list_widget.setCurrentRow(target)

    def _remove_source(self) -> None:
        idx = self._selected_index()
        if not (0 <= idx < len(self.cfg.sources)):
            return
        src = self.cfg.sources[idx]
        if src.active and len(self.cfg.active_sources()) <= 1:
            QMessageBox.warning(
                self, "Cannot Remove", "Catalog must retain at least one active source."
            )
            return

        box = QMessageBox(self)
        box.setWindowTitle("Remove Source")
        box.setText(f"How should '{src.label}' be removed from this catalog?")
        btn_retain = box.addButton("Retain History", QMessageBox.ButtonRole.AcceptRole)
        btn_purge = box.addButton("Purge", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()

        clicked = box.clickedButton()
        if clicked == btn_retain:
            src.active = False
            save_config(self.catalog_dir, self.cfg)
            conn = connect(self.catalog_dir)
            try:
                repo = CatalogRepository(conn)
                with immediate_transaction(conn):
                    repo.mark_source_removed(src.source_id)
            finally:
                conn.close()
            self._refresh_list()
        elif clicked == btn_purge:
            self.cfg.sources.pop(idx)
            save_config(self.catalog_dir, self.cfg)
            conn = connect(self.catalog_dir)
            try:
                repo = CatalogRepository(conn)
                with immediate_transaction(conn):
                    repo.purge_source(src.source_id)
            finally:
                conn.close()
            self._refresh_list()

    def _create_launcher(self) -> None:
        path = create_watcher_launcher(self.catalog_dir, create_lnk=False)
        QMessageBox.information(
            self,
            "Watcher Launcher Created",
            f"Created lightweight launcher:\n{path}\n\nDouble-click it to start the tray watcher.",
        )
