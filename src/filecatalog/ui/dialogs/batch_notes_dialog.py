"""Batch catalog note editing dialog (Append / Prepend / Replace / Clear)."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QRadioButton,
    QVBoxLayout,
)


class BatchNotesDialog(QDialog):
    """Edit catalog notes for one or more selected entries without touching source files."""

    def __init__(
        self,
        *,
        target_count: int,
        existing_note_count: int,
        initial_note: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.target_count = target_count
        self.existing_note_count = existing_note_count

        if target_count == 1:
            self.setWindowTitle("Edit Catalog Note")
        else:
            self.setWindowTitle(f"Edit Catalog Notes ({target_count} Selected)")
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)

        if target_count == 1:
            summary_txt = "Edit the catalog note for the selected file (source files are never modified)."
        else:
            summary_txt = (
                f"Editing catalog notes for <b>{target_count}</b> selected file(s) "
                f"({existing_note_count} currently have a note). Source files are never modified."
            )
        self.summary_label = QLabel(summary_txt, self)
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        mode_box = QGroupBox("Operation", self)
        mode_layout = QVBoxLayout(mode_box)
        self.mode_group = QButtonGroup(self)

        self.rb_append = QRadioButton("Append text (adds a new line after any existing note)", mode_box)
        self.rb_prepend = QRadioButton("Prepend text (adds a new line before any existing note)", mode_box)
        self.rb_replace = QRadioButton("Replace existing notes", mode_box)
        self.rb_clear = QRadioButton("Clear notes", mode_box)

        for rb in (self.rb_append, self.rb_prepend, self.rb_replace, self.rb_clear):
            self.mode_group.addButton(rb)
            mode_layout.addWidget(rb)
            rb.toggled.connect(self._sync_ui_state)

        layout.addWidget(mode_box)

        self.note_label = QLabel("Note text:", self)
        layout.addWidget(self.note_label)

        self.text_edit = QPlainTextEdit(self)
        self.text_edit.setPlaceholderText("Enter note text to apply to selected catalog entries…")
        self.text_edit.setMinimumHeight(110)
        self.text_edit.textChanged.connect(self._sync_ui_state)
        layout.addWidget(self.text_edit)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Apply")
        self.buttons.accepted.connect(self._on_accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        if target_count == 1:
            self.rb_replace.setChecked(True)
            self.text_edit.setPlainText(initial_note)
        else:
            self.rb_append.setChecked(True)
        self._sync_ui_state()

    def selected_mode(self) -> str:
        if self.rb_prepend.isChecked():
            return "prepend"
        if self.rb_replace.isChecked():
            return "replace"
        if self.rb_clear.isChecked():
            return "clear"
        return "append"

    def result_values(self) -> tuple[str, str]:
        mode = self.selected_mode()
        if mode == "clear":
            return ("clear", "")
        return (mode, self.text_edit.toPlainText())

    def _sync_ui_state(self) -> None:
        mode = self.selected_mode()
        is_clear = mode == "clear"
        self.text_edit.setEnabled(not is_clear)
        self.note_label.setEnabled(not is_clear)

        ok_btn = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        if mode in ("append", "prepend"):
            ok_btn.setEnabled(bool(self.text_edit.toPlainText().strip()))
        else:
            ok_btn.setEnabled(True)

    def _on_accept(self) -> None:
        mode = self.selected_mode()
        if mode == "clear" and self.existing_note_count > 0:
            reply = QMessageBox.question(
                self,
                "Confirm Clear Notes",
                f"Clear catalog notes on {self.existing_note_count} file(s) that currently have notes?\n\n"
                "Prior notes remain recorded in Observed History.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        elif mode == "replace" and self.target_count > 1 and self.existing_note_count > 0:
            reply = QMessageBox.question(
                self,
                "Confirm Replace Notes",
                f"Replace existing catalog notes on {self.existing_note_count} of {self.target_count} selected file(s)?\n\n"
                "Prior notes remain recorded in Observed History.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self.accept()
