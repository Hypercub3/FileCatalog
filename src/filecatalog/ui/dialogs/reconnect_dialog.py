"""Reconnect Sources dialog for repairing relocated/ambiguous/unavailable source roots."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from filecatalog.config import CatalogConfig, ConfigError
from filecatalog.db.connection import connect
from filecatalog.scanner.relocation import (
    ResolvedSource,
    apply_source_repairs,
    resolve_all_sources,
)


class ReconnectSourcesDialog(QDialog):
    """Stages repairs (Use Original / Use Relative / Browse...) and validates all together."""

    def __init__(self, catalog_dir: Path, cfg: CatalogConfig, parent=None) -> None:
        super().__init__(parent)
        self.catalog_dir = catalog_dir
        self.cfg = cfg
        self.resolved_map: dict[str, ResolvedSource] = resolve_all_sources(catalog_dir, cfg)
        self._edits: dict[str, QLineEdit] = {}

        self.setWindowTitle("Reconnect Sources")
        self.resize(680, 420)

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Choose a valid folder for any ambiguous or unavailable source. "
            "All staged paths are validated together before saving.",
            self,
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        container = QWidget()
        form_layout = QVBoxLayout(container)

        for src in cfg.active_sources():
            res = self.resolved_map[src.source_id]
            box = QGroupBox(f"{src.label}  [{res.state.upper()}]", container)
            vbox = QVBoxLayout(box)

            if res.reason:
                reason_lbl = QLabel(res.reason, box)
                reason_lbl.setWordWrap(True)
                vbox.addWidget(reason_lbl)

            edit = QLineEdit(str(res.resolved_path or res.original_candidate), box)
            self._edits[src.source_id] = edit
            vbox.addWidget(edit)

            btn_row = QHBoxLayout()
            btn_orig = QPushButton("Use Original", box)
            btn_orig.clicked.connect(
                lambda _=False, e=edit, p=res.original_candidate: e.setText(str(p))
            )
            btn_row.addWidget(btn_orig)

            btn_rel = QPushButton("Use Relative", box)
            btn_rel.setEnabled(res.relative_candidate is not None)
            if res.relative_candidate is not None:
                btn_rel.clicked.connect(
                    lambda _=False, e=edit, p=res.relative_candidate: e.setText(str(p))
                )
            btn_row.addWidget(btn_rel)

            btn_browse = QPushButton("Browse…", box)
            btn_browse.clicked.connect(lambda _=False, e=edit: self._browse(e))
            btn_row.addWidget(btn_browse)
            btn_row.addStretch(1)
            vbox.addLayout(btn_row)

            form_layout.addWidget(box)

        form_layout.addStretch(1)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self._apply_repairs)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self, edit: QLineEdit) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select Source Directory", edit.text())
        if chosen:
            edit.setText(chosen)

    def _apply_repairs(self) -> None:
        staged = {sid: Path(edit.text().strip()) for sid, edit in self._edits.items()}
        conn = connect(self.catalog_dir)
        try:
            apply_source_repairs(self.catalog_dir, self.cfg, conn, staged)
        except ConfigError as exc:
            QMessageBox.warning(self, "Invalid Source Paths", str(exc))
            return
        finally:
            conn.close()
        self.accept()
