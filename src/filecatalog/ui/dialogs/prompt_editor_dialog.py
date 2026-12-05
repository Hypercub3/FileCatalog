"""Prompt editor dialog with per-user prompt library (%LOCALAPPDATA%\\FileCatalog\\prompts.json)."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from filecatalog.ai.prompts import (
    BUILTIN_INSTRUCTIONS,
    delete_prompt_preset,
    load_prompt_library,
    upsert_prompt_preset,
)


class PromptEditorDialog(QDialog):
    """Edit the catalog's prompt snapshot and manage reusable per-user prompt presets."""

    def __init__(
        self,
        *,
        instructions: str,
        prompt_title: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("AI Prompt Editor")
        self.resize(620, 480)

        layout = QVBoxLayout(self)

        # Library preset bar
        lib_row = QHBoxLayout()
        lib_row.addWidget(QLabel("Library preset:", self))
        self.preset_combo = QComboBox(self)
        self.preset_combo.setMinimumWidth(200)
        lib_row.addWidget(self.preset_combo, 1)

        self.apply_preset_btn = QPushButton("Load Preset", self)
        self.apply_preset_btn.clicked.connect(self._load_selected_preset)
        lib_row.addWidget(self.apply_preset_btn)

        self.save_preset_btn = QPushButton("Save to Library", self)
        self.save_preset_btn.clicked.connect(self._save_preset)
        lib_row.addWidget(self.save_preset_btn)

        self.del_preset_btn = QPushButton("Delete Preset", self)
        self.del_preset_btn.clicked.connect(self._delete_preset)
        lib_row.addWidget(self.del_preset_btn)
        layout.addLayout(lib_row)

        title_row = QHBoxLayout()
        title_row.addWidget(QLabel("Prompt title:", self))
        self.title_edit = QLineEdit(prompt_title, self)
        self.title_edit.setPlaceholderText("Optional label for this catalog's active prompt")
        title_row.addWidget(self.title_edit, 1)

        self.reset_btn = QPushButton("Reset to Built-In", self)
        self.reset_btn.clicked.connect(self._reset_builtin)
        title_row.addWidget(self.reset_btn)
        layout.addLayout(title_row)

        hint = QLabel(
            "Leave empty to use FileCatalog's built-in prompt. Loading a preset copies a snapshot "
            "into this catalog so later library edits do not alter existing catalogs.",
            self,
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.text_edit = QPlainTextEdit(self)
        self.text_edit.setPlaceholderText(BUILTIN_INSTRUCTIONS)
        self.text_edit.setPlainText(instructions if instructions.strip() else BUILTIN_INSTRUCTIONS)
        layout.addWidget(self.text_edit, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._reload_presets()

    def _reload_presets(self) -> None:
        self._presets = load_prompt_library()
        self.preset_combo.clear()
        for p in self._presets:
            self.preset_combo.addItem(p.title)

    def _load_selected_preset(self) -> None:
        idx = self.preset_combo.currentIndex()
        if 0 <= idx < len(self._presets):
            p = self._presets[idx]
            self.title_edit.setText(p.title)
            self.text_edit.setPlainText(p.instructions)

    def _save_preset(self) -> None:
        title = self.title_edit.text().strip()
        instr = self.text_edit.toPlainText().strip()
        if not title or not instr:
            QMessageBox.warning(
                self, "Missing Fields", "Enter both a Prompt title and prompt text to save a preset."
            )
            return
        upsert_prompt_preset(title, instr)
        self._reload_presets()
        idx = self.preset_combo.findText(title)
        if idx >= 0:
            self.preset_combo.setCurrentIndex(idx)

    def _delete_preset(self) -> None:
        idx = self.preset_combo.currentIndex()
        if 0 <= idx < len(self._presets):
            delete_prompt_preset(self._presets[idx].title)
            self._reload_presets()

    def _reset_builtin(self) -> None:
        self.title_edit.clear()
        self.text_edit.setPlainText(BUILTIN_INSTRUCTIONS)

    def result_values(self) -> tuple[str, str]:
        text = self.text_edit.toPlainText().strip()
        title = self.title_edit.text().strip()
        if not text or (text == BUILTIN_INSTRUCTIONS.strip() and not title):
            return "", ""
        return text, title
