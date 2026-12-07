"""Pre-flight confirmation dialog required before Regenerate All AI Descriptions."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
)

from filecatalog.config import provider_display_name


class PreflightRegenerateDialog(QDialog):
    """Displays target file count, estimated sample chars, and active provider/model."""

    def __init__(
        self,
        *,
        target_count: int,
        estimated_sample_chars: int,
        provider: str,
        model: str,
        window_title: str = "Confirm Regenerate All AI Descriptions",
        intro_text: str = (
            "Regenerating all AI descriptions forces fresh AI requests for every eligible "
            "present file, bypassing the per-scan AI budget and description reuse cache."
        ),
        confirm_text: str = "Regenerate All",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(window_title)
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        intro = QLabel(intro_text, self)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.count_label = QLabel(f"{target_count:,} file(s)", self)
        self.chars_label = QLabel(f"~{estimated_sample_chars:,} characters", self)
        self.provider_label = QLabel(provider_display_name(provider), self)
        self.model_label = QLabel(model or "(none selected)", self)

        form.addRow("Target files:", self.count_label)
        form.addRow("Estimated sample size:", self.chars_label)
        form.addRow("Active provider:", self.provider_label)
        form.addRow("Active model:", self.model_label)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(confirm_text)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
