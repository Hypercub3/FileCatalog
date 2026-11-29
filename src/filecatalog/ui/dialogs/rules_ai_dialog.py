"""Rules & AI settings dialog with extension history, async model discovery, and DPAPI key controls."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from PySide6.QtCore import (
    QModelIndex,
    QRect,
    QSortFilterProxyModel,
    QStringListModel,
    Qt,
    QTimer,
)
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from filecatalog.ai.discovery import ModelDiscoveryResult, load_cached_models
from filecatalog.ai.secrets import (
    app_data_dir,
    delete_dpapi_key,
    describe_key_source,
    resolve_api_key,
    save_dpapi_key,
)
from filecatalog.config import (
    SUPPORTED_MOVE_MODES,
    SUPPORTED_PROVIDERS,
    CatalogConfig,
    ConfigError,
    atomic_write_json,
    provider_display_name,
    save_config,
)
from filecatalog.scanner.rules import format_extension_list, split_extension_input
from filecatalog.ui.dialogs.prompt_editor_dialog import PromptEditorDialog
from filecatalog.ui.workers import ModelDiscoveryWorker

EXTENSION_CATEGORIES: dict[str, list[str]] = {
    "Documents": [".pdf", ".docx", ".doc", ".odt", ".rtf", ".txt", ".md"],
    "Code": [".py", ".js", ".ts", ".jsx", ".tsx", ".c", ".cpp", ".h", ".cs", ".java", ".go", ".rs", ".ps1", ".sh", ".ipynb"],
    "Data": [".json", ".yaml", ".yml", ".toml", ".xml", ".csv", ".xlsx", ".ods", ".sql"],
    "Images": [".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"],
    "Presentations": [".pptx", ".odp"],
}

MAX_EXTENSION_HISTORY = 20


def extension_history_path() -> Path:
    return app_data_dir() / "extension-history.json"


def load_extension_history() -> list[str]:
    p = extension_history_path()
    if not p.is_file():
        return ["*"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            items = [str(x).strip() for x in data if str(x).strip()]
            return items[:MAX_EXTENSION_HISTORY] or ["*"]
    except (OSError, json.JSONDecodeError):
        pass
    return ["*"]


def record_extension_history(exts: list[str]) -> list[str]:
    formatted = format_extension_list(exts)
    hist = [h for h in load_extension_history() if h != formatted]
    hist.insert(0, formatted)
    hist = hist[:MAX_EXTENSION_HISTORY]
    atomic_write_json(extension_history_path(), hist)
    return hist


class MultiTermFilterProxyModel(QSortFilterProxyModel):
    """Case-insensitive space-separated AND filter over string items."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._terms: list[str] = []

    def set_filter_text(self, text: str) -> None:
        new_terms = [t.lower() for t in text.split() if t.strip()]
        if new_terms == self._terms:
            return
        if hasattr(self, "beginFilterChange") and hasattr(self, "endFilterChange"):
            self.beginFilterChange()
            self._terms = new_terms
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self._terms = new_terms
            self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        if not self._terms:
            return True
        model = self.sourceModel()
        if model is None:
            return True
        idx = model.index(source_row, 0, source_parent)
        val = str(model.data(idx, Qt.ItemDataRole.DisplayRole) or "").lower()
        return all(term in val for term in self._terms)


class SearchableModelComboBox(QComboBox):
    """Editable combobox with live space-separated AND filtering on its dropdown list."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._source_model = QStringListModel(self)
        self._proxy_model = MultiTermFilterProxyModel(self)
        self._proxy_model.setSourceModel(self._source_model)
        self._is_exact_selection = True

        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.setMinimumContentsLength(40)
        self.setModel(self._proxy_model)

        comp = QCompleter(self._proxy_model, self)
        comp.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
        comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        comp.activated[str].connect(self._on_completer_activated)
        self._completer = comp
        self.setCompleter(comp)

        line_edit = self.lineEdit()
        if line_edit is not None:
            line_edit.setPlaceholderText("Select or filter models (space = AND)…")
            line_edit.textEdited.connect(self._on_text_edited)

        self.activated[int].connect(self._on_combo_activated)

    def _apply_filter_preserving_text(self, text: str) -> None:
        line_edit = self.lineEdit()
        pos = line_edit.cursorPosition() if line_edit is not None else len(text)
        self.blockSignals(True)
        self._proxy_model.set_filter_text(text)
        self.setCurrentIndex(-1)
        if line_edit is not None:
            line_edit.setText(text)
            line_edit.setCursorPosition(min(pos, len(text)))
        else:
            self.setEditText(text)
        self.blockSignals(False)

    def _on_text_edited(self, text: str) -> None:
        self._is_exact_selection = False
        self._apply_filter_preserving_text(text)
        if text.strip() and self._proxy_model.rowCount() > 0:
            self._completer.complete()
        else:
            self._completer.popup().hide()

    def _on_completer_activated(self, text: str) -> None:
        self._is_exact_selection = True
        line_edit = self.lineEdit()
        if line_edit is not None:
            line_edit.setText(text)

    def _on_combo_activated(self, _index: int) -> None:
        self._is_exact_selection = True

    def set_models(self, models: list[str]) -> None:
        current_text = self.currentText()
        line_edit = self.lineEdit()
        pos = line_edit.cursorPosition() if line_edit is not None else len(current_text)
        self.blockSignals(True)
        self._source_model.setStringList(list(models))
        if self._is_exact_selection:
            self._proxy_model.set_filter_text("")
            idx = self.findText(current_text)
            self.setCurrentIndex(idx)
            if idx < 0:
                self.setEditText(current_text)
        else:
            self._proxy_model.set_filter_text(current_text)
            self.setCurrentIndex(-1)
            self.setEditText(current_text)
        if line_edit is not None:
            line_edit.setCursorPosition(min(pos, len(current_text)))
        self.blockSignals(False)

    def set_model_text(self, text: str) -> None:
        self._is_exact_selection = True
        self.blockSignals(True)
        self._proxy_model.set_filter_text("")
        idx = self.findText(text)
        self.setCurrentIndex(idx)
        if idx < 0:
            self.setEditText(text)
        self.blockSignals(False)

    def showPopup(self) -> None:
        current_text = self.currentText()
        if self._is_exact_selection:
            self.blockSignals(True)
            self._proxy_model.set_filter_text("")
            idx = self.findText(current_text)
            self.setCurrentIndex(idx)
            if idx < 0:
                self.setEditText(current_text)
            self.blockSignals(False)
        else:
            self._apply_filter_preserving_text(current_text)
        super().showPopup()


class RulesAIDialog(QDialog):
    """Configure scan rules, AI provider/model/DPAPI keys, prompt snapshot, move mode, and watcher."""

    def __init__(
        self,
        catalog_dir: Path,
        cfg: CatalogConfig,
        *,
        session_keys: Optional[dict[str, str]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.catalog_dir = catalog_dir
        self.cfg = cfg
        self.session_keys = session_keys if session_keys is not None else {}
        self._instructions = cfg.instructions
        self._prompt_title = cfg.prompt_title
        self._provider_models = dict(cfg.provider_models)
        self._all_discovered_models: list[str] = []
        self._disc_req_id = 0
        self._disc_worker: Optional[ModelDiscoveryWorker] = None

        self.setWindowTitle("Rules & AI Settings")
        self._initial_size_applied = False

        outer = QVBoxLayout(self)
        self._outer_layout = outer
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll = scroll
        body = QWidget()
        self._body = body
        layout = QVBoxLayout(body)

        # --- General & Scan Rules ---
        rules_box = QGroupBox("Catalog & Scan Rules", body)
        rf = QFormLayout(rules_box)
        rf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.title_edit = QLineEdit(cfg.title, rules_box)
        rf.addRow("Catalog title:", self.title_edit)

        self.ext_combo = QComboBox(rules_box)
        self.ext_combo.setEditable(True)
        self.ext_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.ext_combo.setMinimumContentsLength(24)
        for h in load_extension_history():
            self.ext_combo.addItem(h)
        self.ext_combo.setCurrentText(format_extension_list(cfg.extensions))
        rf.addRow("Extensions:", self.ext_combo)

        cat_row = QHBoxLayout()
        self._cat_checks: dict[str, QCheckBox] = {}
        self.all_ext_cb = QCheckBox("All (*)", rules_box)
        self.all_ext_cb.setChecked("*" in cfg.extensions)
        self.all_ext_cb.toggled.connect(self._on_category_toggled)
        cat_row.addWidget(self.all_ext_cb)
        for cat_name in EXTENSION_CATEGORIES:
            cb = QCheckBox(cat_name, rules_box)
            cb.toggled.connect(self._on_category_toggled)
            self._cat_checks[cat_name] = cb
            cat_row.addWidget(cb)
        rf.addRow("Quick sets:", cat_row)

        self.excluded_dirs_edit = QLineEdit(", ".join(cfg.excluded_dirs), rules_box)
        rf.addRow("Excluded dirs:", self.excluded_dirs_edit)

        self.excluded_globs_edit = QLineEdit(", ".join(cfg.excluded_globs), rules_box)
        rf.addRow("Excluded globs:", self.excluded_globs_edit)

        self.recursive_cb = QCheckBox("Scan subdirectories recursively", rules_box)
        self.recursive_cb.setChecked(cfg.recursive)
        rf.addRow("", self.recursive_cb)
        layout.addWidget(rules_box)

        # --- AI Provider & Model ---
        ai_box = QGroupBox("AI Enrichment & Credentials", body)
        af = QFormLayout(ai_box)
        af.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.provider_combo = QComboBox(ai_box)
        for p in sorted(SUPPORTED_PROVIDERS, key=lambda pid: provider_display_name(pid).lower()):
            self.provider_combo.addItem(provider_display_name(p), p)
        prov_idx = self.provider_combo.findData(cfg.provider)
        if prov_idx >= 0:
            self.provider_combo.setCurrentIndex(prov_idx)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        af.addRow("Provider:", self.provider_combo)

        # Combined searchable model combobox (space = AND) + Refresh button
        model_col = QVBoxLayout()
        model_row = QHBoxLayout()
        self.model_combo = SearchableModelComboBox(ai_box)
        self.model_combo.set_model_text(cfg.model)
        model_row.addWidget(self.model_combo, 1)

        self.refresh_models_btn = QPushButton("Refresh Models", ai_box)
        self.refresh_models_btn.clicked.connect(self._trigger_model_discovery)
        model_row.addWidget(self.refresh_models_btn)
        model_col.addLayout(model_row)

        self.model_status_lbl = QLabel("Enter a model ID or pick from discovered models.", ai_box)
        model_col.addWidget(self.model_status_lbl)
        af.addRow("Model ID:", model_col)

        # Masked DPAPI key controls
        key_col = QVBoxLayout()
        key_row = QHBoxLayout()
        self.key_edit = QLineEdit(ai_box)
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        placeholder = "Enter API key (never saved to catalog.json)…"
        self.key_edit.setPlaceholderText(placeholder)
        self.key_edit.setMinimumWidth(
            self.key_edit.fontMetrics().horizontalAdvance(placeholder) + 24
        )
        self.key_edit.textChanged.connect(self._on_key_input_changed)
        key_row.addWidget(self.key_edit, 1)

        self.show_key_cb = QCheckBox("Show", ai_box)
        self.show_key_cb.toggled.connect(
            lambda on: self.key_edit.setEchoMode(
                QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password
            )
        )
        key_row.addWidget(self.show_key_cb)

        self.save_key_btn = QPushButton("Save Encrypted (DPAPI)", ai_box)
        self.save_key_btn.clicked.connect(self._save_dpapi_key)
        key_row.addWidget(self.save_key_btn)

        self.clear_key_btn = QPushButton("Clear Saved", ai_box)
        self.clear_key_btn.clicked.connect(self._clear_dpapi_key)
        key_row.addWidget(self.clear_key_btn)
        key_col.addLayout(key_row)

        self.key_source_lbl = QLabel(ai_box)
        key_col.addWidget(self.key_source_lbl)
        af.addRow("API Key:", key_col)

        prompt_row = QHBoxLayout()
        self.prompt_summary_lbl = QLabel(ai_box)
        self.prompt_btn = QPushButton("Edit Prompt / Library…", ai_box)
        self.prompt_btn.clicked.connect(self._open_prompt_editor)
        prompt_row.addWidget(self.prompt_summary_lbl, 1)
        prompt_row.addWidget(self.prompt_btn)
        af.addRow("Prompt:", prompt_row)

        self.sample_chars_spin = QSpinBox(ai_box)
        self.sample_chars_spin.setRange(500, 50000)
        self.sample_chars_spin.setSingleStep(500)
        self.sample_chars_spin.setValue(cfg.sample_chars)
        af.addRow("Sample chars:", self.sample_chars_spin)

        self.ai_limit_spin = QSpinBox(ai_box)
        self.ai_limit_spin.setRange(0, 10000)
        self.ai_limit_spin.setSpecialValueText("0 (Unlimited)")
        self.ai_limit_spin.setValue(cfg.ai_limit)
        af.addRow("AI budget per scan:", self.ai_limit_spin)

        self.image_analysis_cb = QCheckBox("Send downscaled JPEG preview for images", ai_box)
        self.image_analysis_cb.setChecked(cfg.image_analysis)
        af.addRow("", self.image_analysis_cb)

        self.reuse_cb = QCheckBox("Reuse AI descriptions for identical SHA-256 & settings", ai_box)
        self.reuse_cb.setChecked(cfg.reuse_descriptions)
        af.addRow("", self.reuse_cb)
        layout.addWidget(ai_box)

        # --- Moves & Watcher ---
        mv_box = QGroupBox("Move Detection & Watcher", body)
        mf = QFormLayout(mv_box)
        mf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.move_mode_combo = QComboBox(mv_box)
        for m in SUPPORTED_MOVE_MODES:
            self.move_mode_combo.addItem(m)
        self.move_mode_combo.setCurrentText(cfg.move_mode)
        mf.addRow("Move mode:", self.move_mode_combo)

        self.move_min_spin = QSpinBox(mv_box)
        self.move_min_spin.setRange(0, 10_000_000)
        self.move_min_spin.setValue(cfg.move_min_bytes)
        mf.addRow("Min bytes for auto-move:", self.move_min_spin)

        self.match_across_cb = QCheckBox("Match moves across different sources", mv_box)
        self.match_across_cb.setChecked(cfg.match_across_sources)
        mf.addRow("", self.match_across_cb)

        self.watch_spin = QSpinBox(mv_box)
        self.watch_spin.setRange(10, 86400)
        self.watch_spin.setValue(cfg.watch_seconds)
        self.watch_spin.setSuffix(" s")
        mf.addRow("Watcher interval:", self.watch_spin)
        layout.addWidget(mv_box)

        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        self._buttons = buttons
        outer.addWidget(buttons)

        # Debounce timer for key/provider changes
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(450)
        self._debounce.timeout.connect(self._trigger_model_discovery)

        self._current_provider = cfg.provider
        self._update_prompt_summary()
        self._update_key_status()
        self._load_cached_models_into_combo()
        self._fit_to_content_and_screen()

        # Async refresh on open (non-blocking)
        QTimer.singleShot(50, self._trigger_model_discovery)

    def _active_screen_geometry(self) -> Optional[QRect]:
        parent = self.parentWidget()
        screen = (
            (parent.screen() if parent is not None else None)
            or self.screen()
            or QGuiApplication.primaryScreen()
        )
        return screen.availableGeometry() if screen is not None else None

    def _fit_to_content_and_screen(self, *, available_geometry: Optional[QRect] = None) -> None:
        """Resize dialog to fit all controls without horizontal clipping, scaled to screen bounds."""
        if self._body.layout() is not None:
            self._body.layout().activate()
        self._outer_layout.activate()

        content_hint = self._body.sizeHint()
        margins = self._outer_layout.contentsMargins()
        spacing = max(0, self._outer_layout.spacing())
        frame = self._scroll.frameWidth() * 2
        btn_h = self._buttons.sizeHint().height()

        avail = available_geometry if available_geometry is not None else self._active_screen_geometry()
        ideal_h = content_hint.height() + btn_h + margins.top() + margins.bottom() + spacing + frame + 4

        max_w = int(avail.width() * 0.92) if avail is not None and avail.isValid() else None
        max_h = int(avail.height() * 0.90) if avail is not None and avail.isValid() else None

        needs_vscroll = max_h is not None and ideal_h > max_h
        vbar_w = (
            self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent) + 4
            if needs_vscroll
            else 0
        )
        extra_w = self.fontMetrics().averageCharWidth() * 6
        ideal_w = content_hint.width() + margins.left() + margins.right() + frame + vbar_w + extra_w

        target_w = min(ideal_w, max_w) if max_w is not None else ideal_w
        target_h = min(ideal_h, max_h) if max_h is not None else ideal_h
        self.resize(max(1, target_w), max(1, target_h))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._initial_size_applied:
            self._initial_size_applied = True
            self._fit_to_content_and_screen()
            avail = self._active_screen_geometry()
            if avail is not None and avail.isValid():
                geo = self.frameGeometry()
                if geo.right() > avail.right() or geo.bottom() > avail.bottom() or geo.left() < avail.left() or geo.top() < avail.top():
                    x = max(avail.left(), min(geo.left(), avail.right() - geo.width()))
                    y = max(avail.top(), min(geo.top(), avail.bottom() - geo.height()))
                    self.move(x, y)

    def _on_category_toggled(self) -> None:
        if self.all_ext_cb.isChecked():
            self.ext_combo.setCurrentText("*")
            return
        collected: list[str] = []
        for name, cb in self._cat_checks.items():
            if cb.isChecked():
                collected.extend(EXTENSION_CATEGORIES[name])
        if collected:
            self.ext_combo.setCurrentText(format_extension_list(collected))

    def _update_prompt_summary(self) -> None:
        if self._instructions.strip():
            lbl = self._prompt_title.strip() or "Custom snapshot"
            self.prompt_summary_lbl.setText(f"Active: {lbl} ({len(self._instructions)} chars)")
        else:
            self.prompt_summary_lbl.setText("Active: Built-in hardened prompt")

    def _open_prompt_editor(self) -> None:
        dlg = PromptEditorDialog(
            instructions=self._instructions,
            prompt_title=self._prompt_title,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._instructions, self._prompt_title = dlg.result_values()
            self._update_prompt_summary()

    def _selected_provider(self) -> str:
        data = self.provider_combo.currentData()
        if data:
            return str(data)
        return self.provider_combo.currentText().strip().lower()

    def _active_key_for_provider(self, provider: str) -> Optional[str]:
        typed = self.key_edit.text().strip()
        if typed:
            return typed
        return resolve_api_key(provider, session_key=self.session_keys.get(provider))

    def _update_key_status(self) -> None:
        prov = self._selected_provider()
        typed = self.key_edit.text().strip()
        src_txt = describe_key_source(prov, session_key=typed or self.session_keys.get(prov))
        self.key_source_lbl.setText(f"Key status: {src_txt}")

    def _on_provider_changed(self, _index: int = -1) -> None:
        new_provider = self._selected_provider()
        # Remember model for previous provider
        prev_model = self.model_combo.currentText().strip()
        if prev_model:
            self._provider_models[self._current_provider] = prev_model
        self._current_provider = new_provider
        self.key_edit.blockSignals(True)
        self.key_edit.setText(self.session_keys.get(new_provider, ""))
        self.key_edit.blockSignals(False)
        self.model_combo.set_model_text(self._provider_models.get(new_provider, ""))
        self._update_key_status()
        self._load_cached_models_into_combo()
        self._debounce.start()

    def _on_key_input_changed(self, text: str) -> None:
        prov = self._selected_provider()
        if text.strip():
            self.session_keys[prov] = text.strip()
        else:
            self.session_keys.pop(prov, None)
        self._update_key_status()
        self._debounce.start()

    def _save_dpapi_key(self) -> None:
        prov = self._selected_provider()
        val = self.key_edit.text().strip()
        if not val:
            QMessageBox.warning(self, "Empty Key", "Enter an API key first before saving.")
            return
        try:
            save_dpapi_key(prov, val)
        except Exception as exc:
            QMessageBox.warning(self, "DPAPI Error", str(exc))
            return
        self.session_keys.pop(prov, None)
        self.key_edit.clear()
        self._update_key_status()
        self._trigger_model_discovery()

    def _clear_dpapi_key(self) -> None:
        prov = self._selected_provider()
        delete_dpapi_key(prov)
        self.session_keys.pop(prov, None)
        self.key_edit.clear()
        self._update_key_status()

    def _load_cached_models_into_combo(self) -> None:
        prov = self._selected_provider()
        key = self._active_key_for_provider(prov)
        cached = load_cached_models(prov, key)
        if cached:
            self._all_discovered_models = list(cached.models)
            self.model_combo.set_models(self._all_discovered_models)
            self.model_status_lbl.setText(
                f"Cached {len(cached.models)} model(s) from {cached.fetched_utc}"
            )
        else:
            self._all_discovered_models = []
            self.model_combo.set_models([])

    def _trigger_model_discovery(self) -> None:
        prov = self._selected_provider()
        prov_label = provider_display_name(prov)
        key = self._active_key_for_provider(prov)
        if prov != "openrouter" and not key:
            self.model_status_lbl.setText(
                f"Enter an API key for '{prov_label}' to fetch models, or type a model ID manually."
            )
            return

        if self._disc_worker is not None and self._disc_worker.isRunning():
            self._disc_worker.cancel()

        self._disc_req_id += 1
        req_id = self._disc_req_id
        self.model_status_lbl.setText(f"Fetching models from {prov_label}…")
        worker = ModelDiscoveryWorker(req_id, prov, key, parent=self)
        worker.discovered.connect(self._on_models_discovered)
        worker.failed.connect(self._on_models_failed)
        self._disc_worker = worker
        worker.start()

    def _on_models_discovered(self, req_id: int, res: ModelDiscoveryResult) -> None:
        # Discard stale responses if user switched providers or triggered a newer fetch
        if req_id != self._disc_req_id or res.provider != self._selected_provider():
            return
        self._all_discovered_models = list(res.models)
        self.model_combo.set_models(self._all_discovered_models)
        self.model_status_lbl.setText(
            f"Loaded {len(res.models)} model(s) from {provider_display_name(res.provider)} ({res.fetched_utc})"
        )

    def _on_models_failed(self, req_id: int, err: str) -> None:
        if req_id != self._disc_req_id:
            return
        self.model_status_lbl.setText(f"Model fetch failed: {err}")

    def _save(self) -> None:
        prov = self._selected_provider()
        model_id = self.model_combo.currentText().strip()
        if model_id:
            self._provider_models[prov] = model_id

        exts = split_extension_input(self.ext_combo.currentText())
        exc_dirs = [d.strip() for d in self.excluded_dirs_edit.text().split(",") if d.strip()]
        exc_globs = [g.strip() for g in self.excluded_globs_edit.text().split(",") if g.strip()]

        self.cfg.title = self.title_edit.text().strip()
        self.cfg.extensions = exts
        self.cfg.excluded_dirs = exc_dirs
        self.cfg.excluded_globs = exc_globs
        self.cfg.recursive = self.recursive_cb.isChecked()
        self.cfg.provider = prov
        self.cfg.model = model_id
        self.cfg.provider_models = self._provider_models
        self.cfg.instructions = self._instructions
        self.cfg.prompt_title = self._prompt_title
        self.cfg.sample_chars = int(self.sample_chars_spin.value())
        self.cfg.ai_limit = int(self.ai_limit_spin.value())
        self.cfg.image_analysis = self.image_analysis_cb.isChecked()
        self.cfg.reuse_descriptions = self.reuse_cb.isChecked()
        self.cfg.move_mode = self.move_mode_combo.currentText()
        self.cfg.move_min_bytes = int(self.move_min_spin.value())
        self.cfg.match_across_sources = self.match_across_cb.isChecked()
        self.cfg.watch_seconds = int(self.watch_spin.value())

        try:
            save_config(self.catalog_dir, self.cfg)
        except ConfigError as exc:
            QMessageBox.warning(self, "Invalid Settings", str(exc))
            return

        record_extension_history(exts)
        self.accept()

    def closeEvent(self, event) -> None:
        if self._disc_worker is not None and self._disc_worker.isRunning():
            self._disc_worker.cancel()
            self._disc_worker.wait(1000)
        super().closeEvent(event)
