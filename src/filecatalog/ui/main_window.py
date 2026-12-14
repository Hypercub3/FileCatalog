"""3-Pane PySide6 Desktop Manager for FileCatalog."""

from __future__ import annotations

import difflib
import html
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence

from PySide6.QtCore import QItemSelection, QItemSelectionModel, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStatusBar,
    QTableView,
    QTextBrowser,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from filecatalog import __app_name__, __version__
from filecatalog.ai.secrets import app_data_dir
from filecatalog.cli import create_watcher_launcher
from filecatalog.config import (
    CatalogConfig,
    ConfigError,
    atomic_write_json,
    load_config,
    make_source_config,
    proposed_title,
    provider_display_name,
    save_config,
)
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository, EntryRecord, RevisionRecord
from filecatalog.export.selection_export import (
    export_entries_csv,
    export_entries_html,
    export_entries_json,
    format_entries_markdown,
    format_entries_tsv,
)
from filecatalog.paths import natural_path_sort_key, normalize_abs_path
from filecatalog.scanner.engine import ScanSummary, format_metadata_placeholder
from filecatalog.scanner.relocation import (
    ResolvedSource,
    persist_auto_rebound_sources,
    resolve_all_sources,
)
from filecatalog.scanner.rules import ScanRules, escape_glob_literal
from filecatalog.search import (
    SEARCH_PLACEHOLDER,
    SEARCH_TOOLTIP,
    SearchDocument,
    evaluate_documents,
    highlight_html_text,
    highlight_path_html,
    parse_query,
)
from filecatalog.ui.dialogs.batch_notes_dialog import BatchNotesDialog
from filecatalog.ui.dialogs.moves_dialog import MovesDialog
from filecatalog.ui.dialogs.preflight_dialog import PreflightRegenerateDialog
from filecatalog.ui.dialogs.reconnect_dialog import ReconnectSourcesDialog
from filecatalog.ui.dialogs.rules_ai_dialog import RulesAIDialog
from filecatalog.ui.dialogs.sources_dialog import SourcesDialog
from filecatalog.ui.models import (
    RELEVANCE_COLUMN,
    CatalogTableModel,
    _entry_dir,
    format_mtime,
    format_size,
)
from filecatalog.ui.theme import apply_system_theme
from filecatalog.ui.workers import HtmlExportWorker, ScanWorker


def _format_provenance(entry: EntryRecord) -> str:
    if entry.description_source in ("ai", "reused"):
        prov = provider_display_name(entry.ai_provider) if entry.ai_provider else None
        parts = [p for p in (prov, entry.ai_model) if p]
        tag = " / ".join(parts) if parts else "AI"
        return f"{tag} (reused from {entry.reused_from_path})" if entry.description_source == "reused" and entry.reused_from_path else tag
    return "Metadata only"


MAX_RECENT_CATALOGS = 15


def recent_catalogs_path() -> Path:
    return app_data_dir() / "recent-catalogs.json"


def load_recent_catalogs() -> list[dict[str, str]]:
    p = recent_catalogs_path()
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data:
        if isinstance(item, str):
            raw_path, raw_title = item.strip(), ""
        elif isinstance(item, dict):
            raw_path = str(item.get("path", "")).strip()
            raw_title = str(item.get("title", "")).strip()
        else:
            continue
        if not raw_path:
            continue
        norm_key = os.path.normcase(raw_path)
        if norm_key in seen:
            continue
        seen.add(norm_key)
        out.append({"path": raw_path, "title": raw_title})
        if len(out) >= MAX_RECENT_CATALOGS:
            break
    return out


def record_recent_catalog(catalog_dir: str | Path, title: str = "") -> list[dict[str, str]]:
    norm_path = str(normalize_abs_path(catalog_dir))
    norm_key = os.path.normcase(norm_path)
    items = [
        item for item in load_recent_catalogs() if os.path.normcase(item["path"]) != norm_key
    ]
    items.insert(0, {"path": norm_path, "title": (title or "").strip()})
    items = items[:MAX_RECENT_CATALOGS]
    atomic_write_json(recent_catalogs_path(), items)
    return items


def remove_recent_catalog(catalog_dir: str | Path) -> list[dict[str, str]]:
    norm_key = os.path.normcase(str(normalize_abs_path(catalog_dir)))
    items = [
        item for item in load_recent_catalogs() if os.path.normcase(item["path"]) != norm_key
    ]
    atomic_write_json(recent_catalogs_path(), items)
    return items


def clear_recent_catalogs() -> None:
    atomic_write_json(recent_catalogs_path(), [])


class MainWindow(QMainWindow):
    """Three-pane FileCatalog Desktop Manager."""

    OPEN_FILES_CONFIRM_THRESHOLD = 5
    MAX_EXPLORER_FOLDERS = 5
    REGENERATE_PREFLIGHT_THRESHOLD = 5
    MAX_EXCLUDE_EXTENSIONS = 3

    def __init__(self, catalog_dir: Optional[str | Path] = None, parent=None) -> None:
        super().__init__(parent)
        self.catalog_dir: Optional[Path] = None
        self.cfg: Optional[CatalogConfig] = None
        self.resolved_sources: dict[str, ResolvedSource] = {}
        self.session_keys: dict[str, str] = {}

        self._scan_worker: Optional[ScanWorker] = None
        self._html_worker: Optional[HtmlExportWorker] = None
        self._current_entry_id: Optional[str] = None
        self._active_extension_filter: Optional[set[str]] = None
        self._search_docs: Optional[list[SearchDocument]] = None
        self._last_sort_col: int = 0
        self._full_history_expanded = False
        self._related_expanded = False

        self.setWindowTitle(f"{__app_name__} {__version__}")
        self.resize(1360, 820)

        # Debounced HTML export timer (avoids rebuilding HTML on every rapid note edit)
        self._html_debounce = QTimer(self)
        self._html_debounce.setSingleShot(True)
        self._html_debounce.setInterval(800)
        self._html_debounce.timeout.connect(self._run_debounced_html_export)

        # Debounced live reload timer for incremental commits during background scans
        self._live_reload_debounce = QTimer(self)
        self._live_reload_debounce.setSingleShot(True)
        self._live_reload_debounce.setInterval(250)
        self._live_reload_debounce.timeout.connect(self._on_live_reload_timeout)

        self._build_menus_and_toolbar()
        self._build_central_ui()
        status_bar = QStatusBar(self)
        self.setStatusBar(status_bar)

        # Persistent right-side status bar indicator for active background jobs
        self.job_status_widget = QWidget(status_bar)
        job_layout = QHBoxLayout(self.job_status_widget)
        job_layout.setContentsMargins(6, 0, 4, 0)
        job_layout.setSpacing(6)
        self.job_progress_bar = QProgressBar(self.job_status_widget)
        self.job_progress_bar.setRange(0, 0)  # indeterminate activity bar
        self.job_progress_bar.setTextVisible(False)
        self.job_progress_bar.setFixedSize(90, 14)
        self.job_status_label = QLabel("", self.job_status_widget)
        job_layout.addWidget(self.job_progress_bar)
        job_layout.addWidget(self.job_status_label)
        self.job_status_widget.setVisible(False)
        status_bar.addPermanentWidget(self.job_status_widget)

        # Ctrl+S saves note immediately
        save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        save_shortcut.activated.connect(self.save_current_note)

        if catalog_dir is not None:
            self.open_catalog(Path(catalog_dir))

    # --- UI Construction ---

    def _build_menus_and_toolbar(self) -> None:
        mb = self.menuBar()

        m_file = mb.addMenu("&Catalog")
        self.act_new = QAction("&New Catalog…", self)
        self.act_new.triggered.connect(self.create_new_catalog_interactive)
        self.act_open = QAction("&Open Catalog…", self)
        self.act_open.triggered.connect(self.open_catalog_interactive)
        self.act_sources = QAction("Manage &Sources…", self)
        self.act_sources.triggered.connect(self.open_sources_dialog)
        self.act_reconnect = QAction("&Reconnect Sources…", self)
        self.act_reconnect.triggered.connect(self.open_reconnect_dialog)
        self.act_export = QAction("&Export HTML Now", self)
        self.act_export.triggered.connect(self.export_html_now)
        self.act_open_html = QAction("Open &HTML Catalog", self)
        self.act_open_html.triggered.connect(self.open_html_catalog)
        self.act_launcher = QAction("Create &Watcher Launcher (.cmd)", self)
        self.act_launcher.triggered.connect(self.create_launcher_action)

        self.recent_menu = QMenu("Recent Catalogs", self)

        m_file.addAction(self.act_new)
        m_file.addAction(self.act_open)
        m_file.addMenu(self.recent_menu)
        m_file.addSeparator()
        for a in (
            self.act_sources,
            self.act_reconnect,
            self.act_export,
            self.act_open_html,
            self.act_launcher,
        ):
            m_file.addAction(a)

        m_scan = mb.addMenu("&Scan && AI")
        self.act_scan = QAction("&Scan Now", self)
        self.act_scan.triggered.connect(lambda: self.start_scan(deep=False))
        self.act_deep = QAction("&Verify All Hashes (Deep Scan)", self)
        self.act_deep.triggered.connect(lambda: self.start_scan(deep=True))
        self.act_update_sel = QAction("&Update Selected", self)
        self.act_update_sel.triggered.connect(self.start_update_selected)
        self.act_regen_sel = QAction("Regenerate AI (&Selected)", self)
        self.act_regen_sel.triggered.connect(self.start_regenerate_selected)
        self.act_regen_all = QAction("Regenerate AI (&All)…", self)
        self.act_regen_all.triggered.connect(self.start_regenerate_all)
        self.act_cancel = QAction("&Cancel Running Job", self)
        self.act_cancel.setEnabled(False)
        self.act_cancel.triggered.connect(self.cancel_running_job)
        self.act_rules_ai = QAction("&Rules && AI Settings…", self)
        self.act_rules_ai.triggered.connect(self.open_rules_ai_dialog)
        self.act_moves = QAction("&Move Reviews && Undo…", self)
        self.act_moves.triggered.connect(self.open_moves_dialog)

        for a in (
            self.act_scan,
            self.act_deep,
            self.act_update_sel,
            self.act_regen_sel,
            self.act_regen_all,
            self.act_cancel,
            self.act_rules_ai,
            self.act_moves,
        ):
            m_scan.addAction(a)

        tb = QToolBar("Main Toolbar", self)
        tb.setMovable(False)
        self.addToolBar(tb)
        tb.addAction(self.act_new)
        tb.addAction(self.act_open)

        self.recent_btn = QToolButton(tb)
        self.recent_btn.setText("Recent Catalogs")
        self.recent_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.recent_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.recent_btn.setMenu(self.recent_menu)
        tb.addWidget(self.recent_btn)

        for a in (
            self.act_scan,
            self.act_cancel,
            self.act_sources,
            self.act_rules_ai,
            self.act_moves,
            self.act_open_html,
        ):
            tb.addAction(a)

        self._rebuild_recent_catalogs_menu()

    def _build_central_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(6, 6, 6, 6)

        # Unresolved sources banner (hidden when all sources healthy)
        self.unresolved_banner = QWidget(central)
        b_layout = QHBoxLayout(self.unresolved_banner)
        b_layout.setContentsMargins(8, 4, 8, 4)
        self.unresolved_label = QLabel(self.unresolved_banner)
        self.unresolved_btn = QPushButton("Reconnect Sources…", self.unresolved_banner)
        self.unresolved_btn.clicked.connect(self.open_reconnect_dialog)
        b_layout.addWidget(self.unresolved_label, 1)
        b_layout.addWidget(self.unresolved_btn)
        self.unresolved_banner.setVisible(False)
        outer.addWidget(self.unresolved_banner)

        # Search & filter strip
        top_bar = QHBoxLayout()
        self.search_edit = QLineEdit(central)
        self.search_edit.setPlaceholderText(SEARCH_PLACEHOLDER)
        self.search_edit.setToolTip(SEARCH_TOOLTIP)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_filters_changed)
        top_bar.addWidget(self.search_edit, 1)

        top_bar.addWidget(QLabel("Status:", central))
        self.status_combo = QComboBox(central)
        self.status_combo.addItem("Present", "present")
        self.status_combo.addItem("All", "all")
        self.status_combo.addItem("Missing", "missing")
        self.status_combo.addItem("Excluded", "excluded")
        self.status_combo.addItem("Source Removed", "source_removed")
        self.status_combo.currentIndexChanged.connect(self._on_filters_changed)
        top_bar.addWidget(self.status_combo)

        self.subfolders_cb = QCheckBox("Include Subfolders", central)
        self.subfolders_cb.setChecked(True)
        self.subfolders_cb.toggled.connect(self._on_filters_changed)
        top_bar.addWidget(self.subfolders_cb)

        self.ext_filter_btn = QPushButton("", central)
        self.ext_filter_btn.setToolTip("Click to clear active extension filter")
        self.ext_filter_btn.setVisible(False)
        self.ext_filter_btn.clicked.connect(self.clear_extension_filter)
        top_bar.addWidget(self.ext_filter_btn)
        outer.addLayout(top_bar)

        # 3-Pane Splitter
        self.splitter = QSplitter(Qt.Orientation.Horizontal, central)

        # --- Left Pane: Source & Folder Tree ---
        self.folder_tree = QTreeWidget(self.splitter)
        self.folder_tree.setHeaderLabel("Sources & Folders")
        self.folder_tree.currentItemChanged.connect(self._on_tree_selection_changed)
        self.folder_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.folder_tree.customContextMenuRequested.connect(self._on_folder_tree_context_menu)
        self.splitter.addWidget(self.folder_tree)

        # --- Center Pane: Virtualized TableView ---
        self.table_model = CatalogTableModel(self)
        self.table_view = QTableView(self.splitter)
        self.table_view.setModel(self.table_model)
        self.table_view.setSortingEnabled(True)
        self.table_view.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table_view.setAlternatingRowColors(True)
        self.table_view.verticalHeader().setVisible(False)
        self.table_view.horizontalHeader().setStretchLastSection(False)
        self.table_view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table_view.horizontalHeader().sectionHandleDoubleClicked.connect(
            self.table_view.resizeColumnToContents
        )
        self.table_view.horizontalHeader().sortIndicatorChanged.connect(
            self._on_sort_indicator_changed
        )
        self.table_view.selectionModel().selectionChanged.connect(self._on_table_selection_changed)
        self.table_view.doubleClicked.connect(self._on_table_double_clicked)
        self.table_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table_view.customContextMenuRequested.connect(self._on_table_context_menu)
        self.splitter.addWidget(self.table_view)

        # --- Right Pane: Inspector ---
        inspector_scroll = QScrollArea(self.splitter)
        inspector_scroll.setWidgetResizable(True)
        inspector = QWidget()
        insp_layout = QVBoxLayout(inspector)

        self.insp_title = QLabel("No file selected", inspector)
        self.insp_title.setWordWrap(True)
        self.insp_title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        insp_layout.addWidget(self.insp_title)

        self.insp_provenance = QLabel("", inspector)
        self.insp_provenance.setWordWrap(True)
        insp_layout.addWidget(self.insp_provenance)

        insp_layout.addWidget(QLabel("<b>Description</b>", inspector))
        self.insp_desc = QTextBrowser(inspector)
        self.insp_desc.setOpenExternalLinks(False)
        self.insp_desc.setMinimumHeight(110)
        insp_layout.addWidget(self.insp_desc)

        note_hdr = QHBoxLayout()
        note_hdr.addWidget(QLabel("<b>Catalog Note</b> (Ctrl+S to save)", inspector))
        note_hdr.addStretch(1)
        self.save_note_btn = QPushButton("Save Note", inspector)
        self.save_note_btn.setEnabled(False)
        self.save_note_btn.clicked.connect(self.save_current_note)
        note_hdr.addWidget(self.save_note_btn)
        insp_layout.addLayout(note_hdr)

        self.note_edit = QPlainTextEdit(inspector)
        self.note_edit.setPlaceholderText("Write catalog notes here (never modifies source files)…")
        self.note_edit.setMinimumHeight(80)
        self.note_edit.setMaximumHeight(140)
        insp_layout.addWidget(self.note_edit)

        insp_layout.addWidget(QLabel("<b>Metadata</b>", inspector))
        self.insp_meta = QTextBrowser(inspector)
        self.insp_meta.setMinimumHeight(100)
        self.insp_meta.setMaximumHeight(170)
        insp_layout.addWidget(self.insp_meta)

        # Observed History (compact & expandable with local diffs)
        hist_hdr = QHBoxLayout()
        self.hist_hdr_lbl = QLabel("<b>Observed History</b>", inspector)
        self.toggle_hist_btn = QPushButton("Expand Full History & Diffs", inspector)
        self.toggle_hist_btn.clicked.connect(self._toggle_history_view)
        hist_hdr.addWidget(self.hist_hdr_lbl)
        hist_hdr.addStretch(1)
        hist_hdr.addWidget(self.toggle_hist_btn)
        insp_layout.addLayout(hist_hdr)

        self.insp_history = QTextBrowser(inspector)
        self.insp_history.setMinimumHeight(100)
        insp_layout.addWidget(self.insp_history)

        # Related Content (expandable)
        rel_hdr = QHBoxLayout()
        self.rel_hdr_lbl = QLabel("<b>Related Content</b>", inspector)
        self.toggle_rel_btn = QPushButton("Show All", inspector)
        self.toggle_rel_btn.clicked.connect(self._toggle_related_view)
        rel_hdr.addWidget(self.rel_hdr_lbl)
        rel_hdr.addStretch(1)
        rel_hdr.addWidget(self.toggle_rel_btn)
        insp_layout.addLayout(rel_hdr)

        self.insp_related = QTextBrowser(inspector)
        self.insp_related.setMinimumHeight(70)
        self.insp_related.setMaximumHeight(150)
        insp_layout.addWidget(self.insp_related)

        insp_layout.addStretch(1)
        inspector_scroll.setWidget(inspector)
        self.splitter.addWidget(inspector_scroll)
        self.splitter.setSizes([240, 640, 460])

        outer.addWidget(self.splitter, 1)
        self._set_catalog_actions_enabled(False)

    def _set_catalog_actions_enabled(self, enabled: bool) -> None:
        for a in (
            self.act_sources,
            self.act_reconnect,
            self.act_export,
            self.act_open_html,
            self.act_launcher,
            self.act_scan,
            self.act_deep,
            self.act_update_sel,
            self.act_regen_sel,
            self.act_regen_all,
            self.act_rules_ai,
            self.act_moves,
        ):
            a.setEnabled(enabled)

    # --- Catalog Lifecycle ---

    def create_new_catalog_interactive(self) -> None:
        src_dir = QFileDialog.getExistingDirectory(self, "Select Source Folder to Catalog")
        if not src_dir:
            return
        src_path = normalize_abs_path(src_dir)
        default_cat = src_path / "_catalog"
        cat_dir = QFileDialog.getExistingDirectory(
            self, "Select or Create Catalog Folder", str(src_path)
        )
        cat_path = normalize_abs_path(cat_dir) if cat_dir else default_cat
        if cat_path == src_path:
            cat_path = src_path / "_catalog"

        title, ok = QInputDialog.getText(
            self, "Catalog Title", "Catalog title:", text=proposed_title(src_path)
        )
        if not ok or not title.strip():
            return

        try:
            cat_path.mkdir(parents=True, exist_ok=True)
            s_cfg = make_source_config(src_path, cat_path)
            cfg = CatalogConfig(title=title.strip(), sources=[s_cfg])
            save_config(cat_path, cfg)
            conn = connect(cat_path)
            conn.close()
        except Exception as exc:
            QMessageBox.warning(self, "Could Not Create Catalog", str(exc))
            return

        self.open_catalog(cat_path)

    def open_catalog_interactive(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Open Catalog Folder")
        if chosen:
            self.open_catalog(Path(chosen))

    def open_catalog(self, catalog_dir: Path) -> bool:
        cat_abs = normalize_abs_path(catalog_dir)
        try:
            cfg = load_config(cat_abs)
        except ConfigError as exc:
            QMessageBox.warning(self, "Invalid Catalog", str(exc))
            return False

        self.catalog_dir = cat_abs
        self.cfg = cfg
        self._active_extension_filter = None
        self.ext_filter_btn.setVisible(False)
        self.resolved_sources = resolve_all_sources(cat_abs, cfg)

        conn = connect(cat_abs)
        try:
            persist_auto_rebound_sources(cat_abs, cfg, self.resolved_sources, conn=conn)
        finally:
            conn.close()

        self.setWindowTitle(f"{cfg.title} — {__app_name__} {__version__}")
        self._set_catalog_actions_enabled(True)
        self._update_unresolved_banner()
        self.reload_from_db()
        record_recent_catalog(cat_abs, cfg.title)
        self._rebuild_recent_catalogs_menu()
        self.statusBar().showMessage(f"Opened catalog: {cat_abs}")
        return True

    def _rebuild_recent_catalogs_menu(self) -> None:
        self.recent_menu.clear()
        items = load_recent_catalogs()
        if not items:
            empty_act = QAction("(No recent catalogs)", self.recent_menu)
            empty_act.setEnabled(False)
            self.recent_menu.addAction(empty_act)
            return

        active_key = (
            os.path.normcase(str(self.catalog_dir)) if self.catalog_dir is not None else ""
        )
        for item in items:
            p = item["path"]
            title = item.get("title", "").strip()
            label = f"{title} — {p}" if title else p
            act = QAction(label.replace("&", "&&"), self.recent_menu)
            act.setData(p)
            act.setToolTip(p)
            if active_key and os.path.normcase(p) == active_key:
                act.setCheckable(True)
                act.setChecked(True)
            act.triggered.connect(
                lambda _checked=False, path_str=p: self._open_recent_catalog(path_str)
            )
            self.recent_menu.addAction(act)

        self.recent_menu.addSeparator()
        clear_act = QAction("Clear Recent Catalogs", self.recent_menu)
        clear_act.triggered.connect(self._clear_recent_catalogs)
        self.recent_menu.addAction(clear_act)

    def _open_recent_catalog(self, path_str: str) -> bool:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            QMessageBox.information(
                self,
                "Job In Progress",
                "Wait for or cancel the current scan job before switching catalogs.",
            )
            return False
        cat_path = Path(path_str)
        if not cat_path.is_dir() or not (cat_path / "catalog.json").is_file():
            remove_recent_catalog(cat_path)
            self._rebuild_recent_catalogs_menu()
            QMessageBox.warning(
                self,
                "Catalog Not Found",
                f"The catalog at:\n{cat_path}\ncould not be found and was removed from Recent Catalogs.",
            )
            return False
        return self.open_catalog(cat_path)

    def _clear_recent_catalogs(self) -> None:
        clear_recent_catalogs()
        self._rebuild_recent_catalogs_menu()

    def _update_unresolved_banner(self) -> None:
        if not self.cfg:
            self.unresolved_banner.setVisible(False)
            return
        bad = [
            f"{res.source.label} ({res.state})"
            for res in self.resolved_sources.values()
            if not res.is_healthy
        ]
        if bad:
            self.unresolved_label.setText(
                "Unresolved sources (browsable; live open disabled): " + ", ".join(bad)
            )
            self.unresolved_banner.setVisible(True)
        else:
            self.unresolved_banner.setVisible(False)

    def reload_from_db(self, *, preserve_note_edit: bool = False) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            entries = repo.list_entries()
            source_labels = {s.source_id: s.label for s in self.cfg.sources}
            self._search_docs = repo.build_search_documents(
                entries=entries, source_labels=source_labels
            )
            self.table_model.set_entries(entries, source_labels)
            self._rebuild_folder_tree(entries)
            self._on_filters_changed()
        finally:
            conn.close()

        if self._current_entry_id and not (preserve_note_edit and self.note_edit.hasFocus()):
            self._load_inspector_for_entry(self._current_entry_id)

    def _on_scan_catalog_updated(self) -> None:
        if not self._live_reload_debounce.isActive():
            self._live_reload_debounce.start()

    def _on_live_reload_timeout(self) -> None:
        self.reload_from_db(preserve_note_edit=True)

    def _rebuild_folder_tree(self, entries: list[EntryRecord]) -> None:
        prev_scope = self._selected_tree_scope()
        self.folder_tree.blockSignals(True)
        self.folder_tree.clear()

        root_all = QTreeWidgetItem(["All Folders"])
        root_all.setData(0, Qt.ItemDataRole.UserRole, (None, ""))
        self.folder_tree.addTopLevelItem(root_all)

        if self.cfg is None:
            self.folder_tree.blockSignals(False)
            return

        dirs_by_source: dict[str, set[str]] = {s.source_id: set() for s in self.cfg.sources}
        for e in entries:
            dirs_by_source.setdefault(e.source_id, set())
            parts = e.rel_path_display.split("/")
            acc = ""
            for p in parts[:-1]:
                acc = f"{acc}/{p}" if acc else p
                dirs_by_source[e.source_id].add(acc)

        selected_item: Optional[QTreeWidgetItem] = root_all if prev_scope == (None, "") else None
        for src in self.cfg.sources:
            res = self.resolved_sources.get(src.source_id)
            suffix = ""
            if not src.active:
                suffix = " [removed]"
            elif res is not None and not res.is_healthy:
                suffix = f" [{res.state}]"

            src_item = QTreeWidgetItem([f"{src.label}{suffix}"])
            src_scope = (src.source_id, "")
            src_item.setData(0, Qt.ItemDataRole.UserRole, src_scope)
            root_all.addChild(src_item)
            if prev_scope == src_scope:
                selected_item = src_item

            node_map: dict[str, QTreeWidgetItem] = {"": src_item}
            for d in sorted(dirs_by_source.get(src.source_id, set()), key=natural_path_sort_key):
                parent_dir = d.rsplit("/", 1)[0] if "/" in d else ""
                leaf = d.rsplit("/", 1)[-1]
                parent_node = node_map.get(parent_dir, src_item)
                child = QTreeWidgetItem([leaf])
                child_scope = (src.source_id, d)
                child.setData(0, Qt.ItemDataRole.UserRole, child_scope)
                parent_node.addChild(child)
                node_map[d] = child
                if prev_scope == child_scope:
                    selected_item = child

        root_all.setExpanded(True)
        self.folder_tree.setCurrentItem(selected_item or root_all)
        self.folder_tree.blockSignals(False)

    # --- Filtering, Search & Selection ---

    def _selected_tree_scope(self) -> tuple[Optional[str], str]:
        cur = self.folder_tree.currentItem()
        if cur is None:
            return None, ""
        data = cur.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and len(data) == 2:
            return data[0], data[1]
        return None, ""

    def _on_tree_selection_changed(self, *_args) -> None:
        self._on_filters_changed()

    def _on_sort_indicator_changed(self, logical_index: int, order: Qt.SortOrder) -> None:
        prev = self._last_sort_col
        self._last_sort_col = logical_index
        # When clicking into the dynamic Relevance column for the first time, sort highest points first
        if (
            logical_index == RELEVANCE_COLUMN
            and prev != RELEVANCE_COLUMN
            and order == Qt.SortOrder.AscendingOrder
        ):
            self.table_view.sortByColumn(RELEVANCE_COLUMN, Qt.SortOrder.DescendingOrder)

    def _on_filters_changed(self, *_args) -> None:
        if self.catalog_dir is None:
            return
        src_id, folder = self._selected_tree_scope()
        status = self.status_combo.currentData() or "present"
        include_sub = self.subfolders_cb.isChecked()
        q = self.search_edit.text().strip()

        parsed = parse_query(q)
        search_scores = None
        if not parsed.is_empty:
            if self._search_docs is None:
                source_labels = {s.source_id: s.label for s in self.cfg.sources} if self.cfg else {}
                conn = connect(self.catalog_dir)
                try:
                    self._search_docs = CatalogRepository(conn).build_search_documents(
                        source_labels=source_labels
                    )
                finally:
                    conn.close()
            parsed, search_scores = evaluate_documents(self._search_docs, q)

        self.table_model.set_filters(
            source_id=src_id,
            folder=folder,
            status=status,
            include_subfolders=include_sub,
            search_scores=search_scores,
            search_active=not parsed.is_empty,
            status_override=parsed.has_status_qualifier,
            extensions=self._active_extension_filter,
        )

        # Keep header sort indicator synced if clearing search removed the Relevance column
        header = self.table_view.horizontalHeader()
        if header.sortIndicatorSection() != self.table_model.sort_column:
            header.blockSignals(True)
            header.setSortIndicator(self.table_model.sort_column, self.table_model.sort_order)
            header.blockSignals(False)
            self._last_sort_col = self.table_model.sort_column

        count = self.table_model.rowCount()
        if parsed.has_status_qualifier and status != "all":
            self.statusBar().showMessage(f"{count} file(s) shown (status overridden by query)")
        else:
            self.statusBar().showMessage(f"{count} file(s) shown")

        if self._current_entry_id:
            self._load_inspector_for_entry(self._current_entry_id)

    def set_extension_filter(self, extensions: Optional[set[str]]) -> None:
        cleaned = {e for e in (extensions or set()) if e}
        self._active_extension_filter = cleaned if cleaned else None
        if self._active_extension_filter:
            sorted_exts = sorted(self._active_extension_filter)
            preview = ", ".join(sorted_exts[:3])
            if len(sorted_exts) > 3:
                preview += f" +{len(sorted_exts) - 3}"
            self.ext_filter_btn.setText(f"Ext: {preview} ×")
            self.ext_filter_btn.setVisible(True)
        else:
            self.ext_filter_btn.setVisible(False)
        self._on_filters_changed()

    def clear_extension_filter(self) -> None:
        self.set_extension_filter(None)

    def _selected_entries(self) -> list[EntryRecord]:
        rows = sorted({idx.row() for idx in self.table_view.selectionModel().selectedRows()})
        entries: list[EntryRecord] = []
        for r in rows:
            e = self.table_model.entry_at(r)
            if e is not None:
                entries.append(e)
        return entries

    def _selected_entry_ids(self) -> list[str]:
        return [e.entry_id for e in self._selected_entries()]

    def _resolve_entry_path(self, entry: EntryRecord) -> Optional[Path]:
        res = self.resolved_sources.get(entry.source_id)
        if res is None or not res.is_healthy or res.resolved_path is None:
            return None
        return res.resolved_path / Path(*entry.rel_path_display.split("/"))

    def _is_scan_running(self) -> bool:
        return self._scan_worker is not None and self._scan_worker.isRunning()

    def _on_table_selection_changed(self, *_args) -> None:
        ids = self._selected_entry_ids()
        if ids:
            self._current_entry_id = ids[0]
            self._load_inspector_for_entry(ids[0])
        else:
            self._current_entry_id = None
            self._clear_inspector()

    def _clear_inspector(self) -> None:
        self.insp_title.setText("No file selected")
        self.insp_provenance.setText("")
        self.insp_desc.clear()
        self.note_edit.clear()
        self.save_note_btn.setEnabled(False)
        self.insp_meta.clear()
        self.hist_hdr_lbl.setText("<b>Observed History</b>")
        self.insp_history.clear()
        self.rel_hdr_lbl.setText("<b>Related Content</b>")
        self.insp_related.clear()

    def _open_local_path(self, target: Path) -> bool:
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))))

    def _reveal_in_explorer(self, paths: list[Path], *, select_single: bool) -> None:
        if not paths:
            return
        if select_single and len(paths) == 1:
            target = paths[0]
            if sys.platform == "win32":
                subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(str(target))])
            else:
                self._open_local_path(target.parent)
            return
        for folder in paths:
            self._open_local_path(folder)

    def _on_table_double_clicked(self, index) -> None:
        if not index.isValid() or self.catalog_dir is None or self.cfg is None:
            return
        entry = self.table_model.entry_at(index.row())
        if entry is None or entry.status != "present":
            return
        target = self._resolve_entry_path(entry)
        if target is None:
            QMessageBox.information(
                self, "Source Unresolved", "Reconnect this source before opening live files."
            )
            return
        if target.is_file():
            self._open_local_path(target)

    # --- File Table Context Menu (Single & Multi-Select) ---

    def _on_table_context_menu(self, pos) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        idx = self.table_view.indexAt(pos)
        if not idx.isValid():
            return
        sel_model = self.table_view.selectionModel()
        selected_rows = {i.row() for i in sel_model.selectedRows()}
        if idx.row() not in selected_rows:
            self.table_view.selectRow(idx.row())
        entries = self._selected_entries()
        if not entries:
            return
        menu = self.build_table_context_menu(entries)
        menu.exec(self.table_view.viewport().mapToGlobal(pos))

    def build_table_context_menu(self, entries: list[EntryRecord]) -> QMenu:
        """Build a context menu for 1 or more selected catalog entries (strictly read-only sources)."""
        menu = QMenu(self)
        menu.setToolTipsVisible(True)

        n = len(entries)
        is_multi = n > 1
        scan_busy = self._is_scan_running()

        present_entries = [e for e in entries if e.status == "present"]
        non_present_entries = [e for e in entries if e.status != "present"]
        missing_entries = [e for e in entries if e.status == "missing"]
        resolved_map: dict[str, Optional[Path]] = {
            e.entry_id: self._resolve_entry_path(e) for e in entries
        }
        openable_entries = [e for e in present_entries if resolved_map[e.entry_id] is not None]
        resolved_all_paths = [
            resolved_map[e.entry_id] for e in entries if resolved_map[e.entry_id] is not None
        ]
        ai_error_entries = [e for e in entries if e.ai_last_error]
        resettable_ai_entries = [
            e for e in entries if e.description_source != "metadata" or e.ai_last_error
        ]
        hashed_entries = [e for e in entries if e.sha256]

        # Header summary for multi-select
        if is_multi:
            known_sizes = [e.size_bytes for e in entries if e.size_bytes is not None]
            parts = [f"{n} files selected"]
            if known_sizes:
                parts.append(f"{format_size(sum(known_sizes))} total")
            distinct_statuses = {e.status for e in entries}
            if len(distinct_statuses) > 1:
                status_bits = []
                for st in ("present", "missing", "excluded", "source_removed"):
                    cnt = sum(1 for e in entries if e.status == st)
                    if cnt:
                        status_bits.append(f"{cnt} {st.replace('_', ' ')}")
                parts.append(", ".join(status_bits))
            header_act = QAction(" • ".join(parts), menu)
            header_act.setEnabled(False)
            hdr_font = QFont(header_act.font())
            hdr_font.setBold(True)
            header_act.setFont(hdr_font)
            menu.addAction(header_act)
            menu.addSeparator()

        # --- 1. Scan & AI ---
        upd_label = f"Update Selected ({n} files)" if is_multi else "Update Entry"
        act_upd = menu.addAction(upd_label)
        act_upd.setEnabled(not scan_busy)
        if scan_busy:
            act_upd.setToolTip("Wait for or cancel the running scan job first")
        act_upd.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in entries]: self.start_update_selected(
                deep=False, no_ai=False, entry_ids=ids
            )
        )

        ver_label = f"Verify Hashes for Selected ({n} files)" if is_multi else "Verify Hash"
        act_ver = menu.addAction(ver_label)
        act_ver.setEnabled(not scan_busy)
        if scan_busy:
            act_ver.setToolTip("Wait for or cancel the running scan job first")
        act_ver.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in entries]: self.start_update_selected(
                deep=True, no_ai=True, entry_ids=ids
            )
        )

        if is_multi:
            if len(present_entries) == n:
                regen_label = f"Regenerate AI Descriptions ({n} files)…"
            elif present_entries:
                regen_label = f"Regenerate AI Descriptions ({len(present_entries)} present)…"
            else:
                regen_label = "Regenerate AI Descriptions…"
        else:
            regen_label = "Regenerate AI Description"
        act_regen = menu.addAction(regen_label)
        act_regen.setEnabled(bool(present_entries) and not scan_busy)
        if scan_busy:
            act_regen.setToolTip("Wait for or cancel the running scan job first")
        elif not present_entries:
            act_regen.setToolTip("Only available for present files")
        act_regen.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in present_entries]: self.start_regenerate_selected(
                entry_ids=ids
            )
        )

        clr_err_label = (
            f"Clear AI Errors ({len(ai_error_entries)})"
            if is_multi and ai_error_entries
            else ("Clear AI Errors" if is_multi else "Clear AI Error")
        )
        act_clr_err = menu.addAction(clr_err_label)
        act_clr_err.setEnabled(bool(ai_error_entries))
        if not ai_error_entries:
            act_clr_err.setToolTip("No AI errors on selected entry/entries")
        act_clr_err.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in ai_error_entries]: self.clear_selected_ai_errors(ids)
        )

        reset_label = (
            f"Reset to Metadata Only ({len(resettable_ai_entries)})…"
            if is_multi and resettable_ai_entries
            else "Reset to Metadata Only…"
        )
        act_reset_ai = menu.addAction(reset_label)
        act_reset_ai.setEnabled(bool(resettable_ai_entries))
        if not resettable_ai_entries:
            act_reset_ai.setToolTip("Selected entry/entries are already metadata-only")
        act_reset_ai.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in resettable_ai_entries]: self.reset_selected_to_metadata(ids)
        )

        menu.addSeparator()

        # --- 2. Catalog Notes & Curation ---
        note_label = f"Edit Notes for Selected ({n} files)…" if is_multi else "Edit Catalog Note…"
        act_notes = menu.addAction(note_label)
        act_notes.triggered.connect(
            lambda _checked=False, es=list(entries): self.edit_notes_for_entries(es)
        )

        menu.addSeparator()

        # --- 3. Open & Reveal (Read-Only Shell Actions) ---
        if not is_multi:
            open_label = "Open File"
        elif len(openable_entries) == n:
            open_label = f"Open Selected Files ({n})"
        elif openable_entries:
            open_label = f"Open {len(openable_entries)} Present File(s)"
        else:
            open_label = "Open Selected Files"
        act_open = menu.addAction(open_label)
        act_open.setEnabled(bool(openable_entries))
        if not openable_entries:
            act_open.setToolTip(
                "Source unresolved — reconnect first"
                if present_entries
                else "No present files selected"
            )
        act_open.triggered.connect(
            lambda _checked=False, es=list(openable_entries): self.open_selected_files(es)
        )

        unique_folders: list[Path] = []
        seen_folder_keys: set[str] = set()
        for e in openable_entries:
            p = resolved_map[e.entry_id]
            if p is not None:
                folder = p.parent
                key = os.path.normcase(str(folder))
                if key not in seen_folder_keys:
                    seen_folder_keys.add(key)
                    unique_folders.append(folder)

        if not is_multi and len(openable_entries) == 1:
            act_reveal = menu.addAction("Show in File Explorer")
            target_p = resolved_map[openable_entries[0].entry_id]
            act_reveal.triggered.connect(
                lambda _checked=False, p=target_p: self._reveal_in_explorer([p], select_single=True)
            )
        elif len(unique_folders) == 1:
            act_reveal = menu.addAction("Show in File Explorer")
            act_reveal.triggered.connect(
                lambda _checked=False, fs=list(unique_folders): self._reveal_in_explorer(
                    fs, select_single=False
                )
            )
        elif 2 <= len(unique_folders) <= self.MAX_EXPLORER_FOLDERS:
            act_reveal = menu.addAction(f"Open {len(unique_folders)} Containing Folders in Explorer")
            act_reveal.triggered.connect(
                lambda _checked=False, fs=list(unique_folders): self._reveal_in_explorer(
                    fs, select_single=False
                )
            )
        elif len(unique_folders) > self.MAX_EXPLORER_FOLDERS:
            act_reveal = menu.addAction("Open Containing Folders in Explorer")
            act_reveal.setEnabled(False)
            act_reveal.setToolTip(
                f"Selection spans {len(unique_folders)} folders "
                f"(max {self.MAX_EXPLORER_FOLDERS} can be opened at once)"
            )
        else:
            act_reveal = menu.addAction("Show in File Explorer")
            act_reveal.setEnabled(False)
            act_reveal.setToolTip(
                "Source unresolved — reconnect first"
                if present_entries
                else "No present files selected"
            )

        menu.addSeparator()

        # --- 4. Copy & Export ---
        copy_menu = menu.addMenu("Copy")
        copy_menu.setToolTipsVisible(True)

        act_cp_full = copy_menu.addAction("Full Paths" if is_multi else "Full Path")
        act_cp_full.setEnabled(bool(resolved_all_paths))
        if not resolved_all_paths:
            act_cp_full.setToolTip("Source unresolved — reconnect first")
        act_cp_full.triggered.connect(
            lambda _checked=False, ps=list(resolved_all_paths): self._copy_to_clipboard(
                "\n".join(str(p) for p in ps),
                f"Copied {len(ps)} full path(s) to clipboard",
            )
        )

        act_cp_rel = copy_menu.addAction("Relative Paths" if is_multi else "Relative Path")
        act_cp_rel.triggered.connect(
            lambda _checked=False, es=list(entries): self._copy_to_clipboard(
                "\n".join(e.rel_path_display for e in es),
                f"Copied {len(es)} relative path(s) to clipboard",
            )
        )

        act_cp_names = copy_menu.addAction("File Names" if is_multi else "File Name")
        act_cp_names.triggered.connect(
            lambda _checked=False, es=list(entries): self._copy_to_clipboard(
                "\n".join(e.rel_path_display.rsplit("/", 1)[-1] for e in es),
                f"Copied {len(es)} file name(s) to clipboard",
            )
        )

        act_cp_sha = copy_menu.addAction("SHA-256 Checksums" if is_multi else "SHA-256 Hash")
        act_cp_sha.setEnabled(bool(hashed_entries))
        if not hashed_entries:
            act_cp_sha.setToolTip("No SHA-256 hash recorded for selected entry/entries")
        if is_multi:
            sha_text = "\n".join(f"{e.sha256}  {e.rel_path_display}" for e in hashed_entries)
        else:
            sha_text = hashed_entries[0].sha256 or "" if hashed_entries else ""
        act_cp_sha.triggered.connect(
            lambda _checked=False, txt=sha_text, cnt=len(hashed_entries): self._copy_to_clipboard(
                txt, f"Copied {cnt} SHA-256 hash(es) to clipboard"
            )
        )

        copy_menu.addSeparator()

        source_labels = {s.source_id: s.label for s in self.cfg.sources} if self.cfg else {}
        act_cp_md = copy_menu.addAction("Markdown Summary")
        act_cp_md.triggered.connect(
            lambda _checked=False, es=list(entries), sl=dict(source_labels): self._copy_to_clipboard(
                format_entries_markdown(es, sl),
                f"Copied Markdown summary for {len(es)} file(s)",
            )
        )

        act_cp_tsv = copy_menu.addAction("TSV Summary")
        act_cp_tsv.triggered.connect(
            lambda _checked=False, es=list(entries), sl=dict(source_labels): self._copy_to_clipboard(
                format_entries_tsv(es, sl),
                f"Copied TSV summary for {len(es)} file(s)",
            )
        )

        exp_label = f"Export Selected ({n} files)…" if is_multi else "Export Entry…"
        act_export_sel = menu.addAction(exp_label)
        act_export_sel.triggered.connect(
            lambda _checked=False, es=list(entries): self.export_selected_entries(es)
        )

        menu.addSeparator()

        # --- 5. Exclusion Rules & Catalog Maintenance (Catalog-Only) ---
        excl_menu = menu.addMenu("Exclude from Catalog")
        excl_menu.setToolTipsVisible(True)

        act_excl_paths = excl_menu.addAction(
            f"Add Selected Paths to Excluded Globs ({n})…"
            if is_multi
            else "Add Path to Excluded Globs…"
        )
        act_excl_paths.triggered.connect(
            lambda _checked=False, es=list(entries): self.exclude_selected_paths(es)
        )

        real_exts = sorted({e.extension for e in entries if e.extension and e.extension != "<none>"})
        if 1 <= len(real_exts) <= self.MAX_EXCLUDE_EXTENSIONS:
            ext_str = ", ".join(real_exts)
            act_excl_ext = excl_menu.addAction(
                f"Exclude Extension{'s' if len(real_exts) > 1 else ''} ({ext_str})…"
            )
            act_excl_ext.triggered.connect(
                lambda _checked=False, exts=list(real_exts): self.exclude_selected_extensions(exts)
            )
        elif not real_exts:
            act_excl_ext = excl_menu.addAction("Exclude Selected Extensions…")
            act_excl_ext.setEnabled(False)
            act_excl_ext.setToolTip("Selected file(s) have no file extension")
        else:
            act_excl_ext = excl_menu.addAction("Exclude Selected Extensions…")
            act_excl_ext.setEnabled(False)
            act_excl_ext.setToolTip(
                f"Too many distinct extensions selected ({len(real_exts)}; max {self.MAX_EXCLUDE_EXTENSIONS})"
            )

        rel_folders = sorted({_entry_dir(e.rel_path_display) for e in entries if _entry_dir(e.rel_path_display)})
        if rel_folders:
            safe_folder = rel_folders[0].replace("&", "&&")
            fld_label = (
                f"Exclude Containing Folder ({safe_folder})…"
                if len(rel_folders) == 1
                else f"Exclude {len(rel_folders)} Containing Folders…"
            )
            act_excl_fld = excl_menu.addAction(fld_label)
            act_excl_fld.triggered.connect(
                lambda _checked=False, flds=list(rel_folders): self.exclude_containing_folders(flds)
            )
        else:
            act_excl_fld = excl_menu.addAction("Exclude Containing Folder(s)…")
            act_excl_fld.setEnabled(False)
            act_excl_fld.setToolTip("Selected file(s) are directly inside the source root folder")

        hist_move_label = (
            f"Check for Historical Moves ({len(missing_entries)} missing)…"
            if is_multi and missing_entries
            else "Check for Historical Moves…"
        )
        act_hist_moves = menu.addAction(hist_move_label)
        act_hist_moves.setEnabled(bool(missing_entries))
        if not missing_entries:
            act_hist_moves.setToolTip(
                "Select one or more missing entries to search for historical moves"
            )
        act_hist_moves.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in missing_entries]: self.check_historical_moves_for_entries(
                ids
            )
        )

        if not non_present_entries:
            rm_label = "Remove from Catalog Database…"
        elif len(non_present_entries) == n and not is_multi:
            rm_label = "Remove from Catalog Database…"
        elif len(non_present_entries) == n:
            rm_label = f"Remove {n} Entries from Catalog Database…"
        else:
            rm_label = f"Remove {len(non_present_entries)} Non-Present Entries from Catalog Database…"
        act_remove = menu.addAction(rm_label)
        act_remove.setEnabled(bool(non_present_entries))
        if not non_present_entries:
            act_remove.setToolTip(
                "Only available for missing, excluded, or source-removed entries "
                "(source files are never deleted)"
            )
        act_remove.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in non_present_entries]: self.remove_entries_from_catalog(
                ids
            )
        )

        menu.addSeparator()

        # --- 6. Selection & View Helpers ---
        selected_hashes = {e.sha256 for e in hashed_entries if e.sha256}
        matching_dup_rows: list[int] = []
        if selected_hashes:
            for row in range(self.table_model.rowCount()):
                row_entry = self.table_model.entry_at(row)
                if row_entry is not None and row_entry.sha256 in selected_hashes:
                    matching_dup_rows.append(row)

        if len(matching_dup_rows) > 1:
            act_sel_dups = menu.addAction(
                f"Select Identical Content ({len(matching_dup_rows)} visible)"
            )
            act_sel_dups.triggered.connect(
                lambda _checked=False, hs=set(selected_hashes): self.select_identical_content(hs)
            )
        else:
            act_sel_dups = menu.addAction("Select Identical Content (No Duplicates Visible)")
            act_sel_dups.setEnabled(False)
            act_sel_dups.setToolTip(
                "No other visible rows share a SHA-256 hash with the selection"
                if selected_hashes
                else "Selected entry/entries have no SHA-256 hash"
            )

        selected_exts = sorted({e.extension for e in entries if e.extension})
        ext_preview = ", ".join(selected_exts[:3])
        if len(selected_exts) > 3:
            ext_preview += f" +{len(selected_exts) - 3}"
        act_filt_ext = menu.addAction(f"Filter to Selected Extension(s) ({ext_preview})")
        act_filt_ext.setEnabled(bool(selected_exts))
        act_filt_ext.triggered.connect(
            lambda _checked=False, exts=set(selected_exts): self.set_extension_filter(exts)
        )

        if self._active_extension_filter:
            act_clr_ext = menu.addAction("Clear Extension Filter")
            act_clr_ext.triggered.connect(lambda _checked=False: self.clear_extension_filter())

        unique_scopes = {(e.source_id, _entry_dir(e.rel_path_display)) for e in entries}
        act_filt_folder = menu.addAction("Filter to Containing Folder")
        if len(unique_scopes) == 1:
            scope_src_id, scope_folder = next(iter(unique_scopes))
            act_filt_folder.triggered.connect(
                lambda _checked=False, sid=scope_src_id, fld=scope_folder: self.filter_to_folder(
                    sid, fld
                )
            )
        else:
            act_filt_folder.setEnabled(False)
            act_filt_folder.setToolTip("Selected files are in different folders")

        return menu

    def _copy_to_clipboard(self, text: str, status_msg: str) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        self.statusBar().showMessage(status_msg, 3500)

    def open_selected_files(self, entries: Sequence[EntryRecord]) -> int:
        openable: list[Path] = []
        missing_on_disk = 0
        for e in entries:
            if e.status != "present":
                continue
            p = self._resolve_entry_path(e)
            if p is None:
                continue
            if p.is_file():
                openable.append(p)
            else:
                missing_on_disk += 1

        if not openable:
            if missing_on_disk:
                QMessageBox.information(
                    self,
                    "Files Not Found",
                    "None of the selected files exist on disk at their cataloged locations.",
                )
            return 0

        if len(openable) > self.OPEN_FILES_CONFIRM_THRESHOLD:
            reply = QMessageBox.question(
                self,
                "Open Multiple Files",
                f"Open {len(openable)} files in their default applications?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return 0

        opened = 0
        for p in openable:
            if self._open_local_path(p):
                opened += 1
        msg = f"Opened {opened} file(s)"
        if missing_on_disk:
            msg += f" ({missing_on_disk} missing on disk)"
        self.statusBar().showMessage(msg, 3500)
        return opened

    def edit_notes_for_entries(self, entries: Sequence[EntryRecord]) -> int:
        if self.catalog_dir is None or not entries:
            return 0
        existing_count = sum(1 for e in entries if (e.note or "").strip())
        initial_note = entries[0].note if len(entries) == 1 else ""
        dlg = BatchNotesDialog(
            target_count=len(entries),
            existing_note_count=existing_count,
            initial_note=initial_note,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return 0
        mode, text = dlg.result_values()
        return self.apply_batch_note_edit([e.entry_id for e in entries], mode=mode, text=text)

    def apply_batch_note_edit(
        self, entry_ids: Sequence[str], *, mode: str, text: str = ""
    ) -> int:
        if self.catalog_dir is None or not entry_ids:
            return 0
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                updated = repo.bulk_update_notes(entry_ids, mode, text)
        finally:
            conn.close()
        if updated:
            self.reload_from_db()
            self._html_debounce.start()
        self.statusBar().showMessage(f"Updated notes on {updated} file(s)", 3500)
        return updated

    def clear_selected_ai_errors(self, entry_ids: Sequence[str]) -> int:
        if self.catalog_dir is None or not entry_ids:
            return 0
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                cleared = repo.clear_ai_errors(entry_ids)
        finally:
            conn.close()
        if cleared:
            self.reload_from_db()
        self.statusBar().showMessage(f"Cleared AI error on {cleared} file(s)", 3500)
        return cleared

    def reset_selected_to_metadata(
        self, entry_ids: Sequence[str], *, confirm: bool = True
    ) -> int:
        if self.catalog_dir is None or not entry_ids:
            return 0
        if confirm:
            reply = QMessageBox.question(
                self,
                "Reset to Metadata Only",
                f"Reset {len(entry_ids)} selected entry/entries back to metadata-only descriptions "
                "and clear AI provenance/errors?\n\n"
                "Prior AI descriptions remain recorded in Observed History. Source files are never modified.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return 0
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                count = repo.reset_to_metadata(entry_ids, format_metadata_placeholder)
        finally:
            conn.close()
        if count:
            self.reload_from_db()
            self._html_debounce.start()
        self.statusBar().showMessage(f"Reset {count} file(s) to metadata-only", 3500)
        return count

    def export_selected_entries(self, entries: Sequence[EntryRecord]) -> Optional[Path]:
        if self.catalog_dir is None or self.cfg is None or not entries:
            return None
        default_dir = str(self.catalog_dir)
        out_str, selected_filter = QFileDialog.getSaveFileName(
            self,
            f"Export {len(entries)} Selected File(s)",
            str(Path(default_dir) / "selected_catalog.csv"),
            "CSV Files (*.csv);;JSON Files (*.json);;Offline HTML Report (*.html)",
        )
        if not out_str:
            return None
        return self.write_selected_export(entries, Path(out_str), selected_filter=selected_filter)

    def write_selected_export(
        self,
        entries: Sequence[EntryRecord],
        out_path: Path,
        *,
        selected_filter: str = "",
    ) -> Optional[Path]:
        if self.catalog_dir is None or self.cfg is None or not entries:
            return None
        ext = out_path.suffix.lower()
        if not ext:
            if "JSON" in selected_filter:
                out_path = out_path.with_suffix(".json")
                ext = ".json"
            elif "HTML" in selected_filter:
                out_path = out_path.with_suffix(".html")
                ext = ".html"
            else:
                out_path = out_path.with_suffix(".csv")
                ext = ".csv"

        source_labels = {s.source_id: s.label for s in self.cfg.sources}
        resolved_paths = {e.entry_id: self._resolve_entry_path(e) for e in entries}
        try:
            if ext == ".json":
                written = export_entries_json(
                    out_path, entries, source_labels, resolved_paths, catalog_title=self.cfg.title
                )
            elif ext in (".html", ".htm"):
                written = export_entries_html(
                    self.catalog_dir,
                    out_path,
                    [e.entry_id for e in entries],
                    catalog_title=self.cfg.title,
                )
            else:
                written = export_entries_csv(out_path, entries, source_labels, resolved_paths)
        except Exception as exc:
            QMessageBox.warning(self, "Export Failed", str(exc))
            return None

        self.statusBar().showMessage(f"Exported {len(entries)} file(s) to {written}", 4000)
        return written

    def _add_exclusion_globs(
        self, new_globs: Sequence[str], *, title: str, prompt_body: str, confirm: bool = True
    ) -> int:
        if self.catalog_dir is None or self.cfg is None or not new_globs:
            return 0
        existing_cf = {g.strip().replace("\\", "/").casefold() for g in self.cfg.excluded_globs}
        to_add: list[str] = []
        for g in new_globs:
            norm = g.strip().replace("\\", "/")
            if norm and norm.casefold() not in existing_cf:
                existing_cf.add(norm.casefold())
                to_add.append(norm)

        if not to_add:
            self.statusBar().showMessage("Selected exclusion pattern(s) are already configured.", 3000)
            return 0

        if confirm:
            preview = "\n".join(f"• {g}" for g in to_add[:10])
            if len(to_add) > 10:
                preview += f"\n… and {len(to_add) - 10} more"
            reply = QMessageBox.question(
                self,
                title,
                f"{prompt_body}\n\nPatterns to add to Excluded Globs:\n{preview}\n\n"
                "Matching catalog entries will be marked as excluded. Source files on disk are never modified.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return 0

        self.cfg.excluded_globs.extend(to_add)
        save_config(self.catalog_dir, self.cfg)
        rules = ScanRules.from_config(self.cfg)
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                marked = repo.mark_entries_excluded_by_rules(rules)
        finally:
            conn.close()

        self.reload_from_db()
        self._html_debounce.start()
        self.statusBar().showMessage(
            f"Added {len(to_add)} exclusion pattern(s); marked {marked} entry/entries excluded.",
            4000,
        )
        return marked

    def exclude_selected_paths(self, entries: Sequence[EntryRecord], *, confirm: bool = True) -> int:
        patterns = [escape_glob_literal(e.rel_path_display) for e in entries]
        return self._add_exclusion_globs(
            patterns,
            title="Exclude Selected Paths",
            prompt_body=f"Add {len(patterns)} selected path(s) to the catalog's exclusion rules?",
            confirm=confirm,
        )

    def exclude_selected_extensions(
        self, extensions: Sequence[str], *, confirm: bool = True
    ) -> int:
        patterns = [f"*{ext}" for ext in extensions if ext and ext != "<none>"]
        return self._add_exclusion_globs(
            patterns,
            title="Exclude Selected Extensions",
            prompt_body=f"Exclude all files matching extension(s): {', '.join(extensions)}?",
            confirm=confirm,
        )

    def exclude_containing_folders(
        self, rel_folders: Sequence[str], *, confirm: bool = True
    ) -> int:
        patterns = [escape_glob_literal(f) for f in rel_folders if f]
        return self._add_exclusion_globs(
            patterns,
            title="Exclude Containing Folder(s)",
            prompt_body=f"Exclude {len(patterns)} containing folder(s) from the catalog?",
            confirm=confirm,
        )

    def check_historical_moves_for_entries(self, missing_entry_ids: Sequence[str]) -> None:
        if self.catalog_dir is None or self.cfg is None or not missing_entry_ids:
            return
        dlg = MovesDialog(
            self.catalog_dir,
            self.cfg,
            auto_search_orig_ids=list(missing_entry_ids),
            parent=self,
        )
        dlg.exec()
        if dlg.changed:
            self.reload_from_db()
            self._html_debounce.start()

    def remove_entries_from_catalog(
        self, entry_ids: Sequence[str], *, confirm: bool = True
    ) -> int:
        if self.catalog_dir is None or not entry_ids:
            return 0
        if confirm:
            reply = QMessageBox.warning(
                self,
                "Remove from Catalog Database",
                f"Permanently remove {len(entry_ids)} non-present entry/entries and their revision "
                "history from the catalog database?\n\n"
                "Source files on disk are NEVER modified or deleted.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return 0
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                deleted = repo.purge_non_present_entries(entry_ids)
        finally:
            conn.close()
        if deleted:
            if self._current_entry_id in set(entry_ids):
                self._current_entry_id = None
                self._clear_inspector()
            self.reload_from_db()
            self._html_debounce.start()
        self.statusBar().showMessage(
            f"Removed {deleted} entry/entries from catalog database.", 3500
        )
        return deleted

    def select_identical_content(self, sha256_hashes: set[str]) -> int:
        if not sha256_hashes:
            return 0
        matching_rows: list[int] = []
        for row in range(self.table_model.rowCount()):
            e = self.table_model.entry_at(row)
            if e is not None and e.sha256 in sha256_hashes:
                matching_rows.append(row)
        if not matching_rows:
            return 0
        sel_model = self.table_view.selectionModel()
        selection = QItemSelection()
        last_col = max(0, self.table_model.columnCount() - 1)
        for row in matching_rows:
            top_left = self.table_model.index(row, 0)
            bottom_right = self.table_model.index(row, last_col)
            selection.select(top_left, bottom_right)
        sel_model.select(
            selection,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        self.table_view.scrollTo(self.table_model.index(matching_rows[0], 0))
        self.statusBar().showMessage(
            f"Selected {len(matching_rows)} file(s) sharing identical content.", 3500
        )
        return len(matching_rows)

    def filter_to_folder(self, source_id: str, rel_folder: str) -> bool:
        target_data = (source_id, rel_folder)

        def _find_item(item: QTreeWidgetItem) -> Optional[QTreeWidgetItem]:
            if item.data(0, Qt.ItemDataRole.UserRole) == target_data:
                return item
            for i in range(item.childCount()):
                found = _find_item(item.child(i))
                if found is not None:
                    return found
            return None

        for i in range(self.folder_tree.topLevelItemCount()):
            found = _find_item(self.folder_tree.topLevelItem(i))
            if found is not None:
                parent = found.parent()
                while parent is not None:
                    parent.setExpanded(True)
                    parent = parent.parent()
                self.folder_tree.setCurrentItem(found)
                self.folder_tree.scrollToItem(found)
                return True
        return False

    # --- Folder Tree Context Menu (All Folders / Source Root / Subfolder) ---

    def _resolve_folder_path(self, source_id: str, rel_folder: str) -> Optional[Path]:
        res = self.resolved_sources.get(source_id)
        if res is None or not res.is_healthy or res.resolved_path is None:
            return None
        if not rel_folder:
            return res.resolved_path
        return res.resolved_path / Path(*rel_folder.split("/"))

    def _entries_for_folder_scope(
        self,
        source_id: Optional[str],
        rel_folder: str,
        *,
        include_subfolders: bool = True,
    ) -> list[EntryRecord]:
        entries = self.table_model.all_entries()
        if source_id is None:
            return entries
        out: list[EntryRecord] = []
        prefix = rel_folder + "/" if rel_folder else ""
        for e in entries:
            if e.source_id != source_id:
                continue
            d = _entry_dir(e.rel_path_display)
            if rel_folder == "":
                if include_subfolders or d == "":
                    out.append(e)
            elif include_subfolders:
                if d == rel_folder or d.startswith(prefix):
                    out.append(e)
            else:
                if d == rel_folder:
                    out.append(e)
        return out

    def _set_subtree_expanded(self, item: QTreeWidgetItem, expanded: bool) -> None:
        item.setExpanded(expanded)
        for i in range(item.childCount()):
            self._set_subtree_expanded(item.child(i), expanded)

    def _collapse_all_folders_keeping_root(self) -> None:
        for i in range(self.folder_tree.topLevelItemCount()):
            top = self.folder_tree.topLevelItem(i)
            for j in range(top.childCount()):
                self._set_subtree_expanded(top.child(j), False)
            top.setExpanded(True)

    def reset_all_filters(self) -> None:
        self.search_edit.blockSignals(True)
        self.status_combo.blockSignals(True)
        self.subfolders_cb.blockSignals(True)
        try:
            self.search_edit.clear()
            present_idx = self.status_combo.findData("present")
            if present_idx >= 0:
                self.status_combo.setCurrentIndex(present_idx)
            self.subfolders_cb.setChecked(True)
            self._active_extension_filter = None
            self.ext_filter_btn.setVisible(False)
        finally:
            self.search_edit.blockSignals(False)
            self.status_combo.blockSignals(False)
            self.subfolders_cb.blockSignals(False)
        self._on_filters_changed()
        self.statusBar().showMessage("Reset all filters.", 3000)

    def rename_source_label(
        self, source_id: str, new_label: Optional[str] = None
    ) -> bool:
        if self.catalog_dir is None or self.cfg is None:
            return False
        src = self.cfg.get_source(source_id)
        if src is None:
            return False
        if new_label is None:
            entered, ok = QInputDialog.getText(
                self,
                "Rename Source Label",
                "Source label (catalog display name only; folder on disk is never renamed):",
                text=src.label,
            )
            if not ok:
                return False
            new_label = entered
        cleaned = (new_label or "").strip()
        if not cleaned or cleaned == src.label:
            return False
        src.label = cleaned
        save_config(self.catalog_dir, self.cfg)
        self.resolved_sources = resolve_all_sources(self.catalog_dir, self.cfg)
        self.reload_from_db()
        self._html_debounce.start()
        self.statusBar().showMessage(f"Renamed source label to '{cleaned}'.", 3500)
        return True

    def exclude_folder_name_globally(
        self, folder_name: str, *, confirm: bool = True
    ) -> int:
        if self.catalog_dir is None or self.cfg is None:
            return 0
        cleaned = (folder_name or "").strip()
        if not cleaned:
            return 0
        existing_cf = {d.strip().casefold() for d in self.cfg.excluded_dirs}
        if cleaned.casefold() in existing_cf:
            self.statusBar().showMessage(
                f"Folder name '{cleaned}' is already in Excluded Directories.", 3000
            )
            return 0
        if confirm:
            reply = QMessageBox.question(
                self,
                "Exclude Folder Name Globally",
                f"Add '{cleaned}' to Excluded Directories?\n\n"
                "Any folder named this anywhere in your catalog sources will be skipped on future "
                "scans, and matching catalog entries will be marked as excluded. Source files on "
                "disk are never modified.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return 0
        self.cfg.excluded_dirs.append(cleaned)
        save_config(self.catalog_dir, self.cfg)
        rules = ScanRules.from_config(self.cfg)
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                marked = repo.mark_entries_excluded_by_rules(rules)
        finally:
            conn.close()
        self.reload_from_db()
        self._html_debounce.start()
        self.statusBar().showMessage(
            f"Excluded folder name '{cleaned}' globally; marked {marked} entry/entries excluded.",
            4000,
        )
        return marked

    def _on_folder_tree_context_menu(self, pos) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        item = self.folder_tree.itemAt(pos)
        if item is None:
            return
        self.folder_tree.setCurrentItem(item)
        menu = self.build_folder_context_menu(item)
        menu.exec(self.folder_tree.viewport().mapToGlobal(pos))

    def _add_menu_header(self, menu: QMenu, text: str) -> QAction:
        header_act = QAction(text.replace("&", "&&"), menu)
        header_act.setEnabled(False)
        hdr_font = QFont(header_act.font())
        hdr_font.setBold(True)
        header_act.setFont(hdr_font)
        menu.addAction(header_act)
        menu.addSeparator()
        return header_act

    def _format_scope_header(
        self, title: str, entries: Sequence[EntryRecord], *, scope_note: str = ""
    ) -> str:
        n = len(entries)
        known_sizes = [e.size_bytes for e in entries if e.size_bytes is not None]
        detail_bits = [f"{n} file{'s' if n != 1 else ''}"]
        if known_sizes:
            detail_bits.append(f"{format_size(sum(known_sizes))} total")
        if scope_note:
            detail_bits.append(scope_note)
        return f"{title} — " + ", ".join(detail_bits)

    def build_folder_context_menu(self, item: QTreeWidgetItem) -> QMenu:
        """Build a context menu tailored to All Folders, a Source Root, or a Subfolder node."""
        menu = QMenu(self)
        menu.setToolTipsVisible(True)

        data = item.data(0, Qt.ItemDataRole.UserRole)
        source_id: Optional[str] = None
        rel_folder: str = ""
        if isinstance(data, tuple) and len(data) == 2:
            source_id, rel_folder = data[0], data[1]

        scan_busy = self._is_scan_running()
        include_sub = self.subfolders_cb.isChecked()
        scope_note = "incl. subfolders" if include_sub else "direct only"

        # --- Case 1: 'All Folders' Root Node ---
        if source_id is None:
            all_entries = self.table_model.all_entries()
            present_all = [e for e in all_entries if e.status == "present"]
            title = self.cfg.title if self.cfg else "All Folders"
            self._add_menu_header(menu, self._format_scope_header(title, all_entries))

            act_scan = menu.addAction("Scan Catalog Now")
            act_scan.setEnabled(not scan_busy)
            if scan_busy:
                act_scan.setToolTip("Wait for or cancel the running scan job first")
            act_scan.triggered.connect(lambda _checked=False: self.start_scan(deep=False))

            act_deep = menu.addAction("Verify All Hashes (Deep Scan)")
            act_deep.setEnabled(not scan_busy)
            if scan_busy:
                act_deep.setToolTip("Wait for or cancel the running scan job first")
            act_deep.triggered.connect(lambda _checked=False: self.start_scan(deep=True))

            act_regen_all = menu.addAction("Regenerate AI (All)…")
            act_regen_all.setEnabled(not scan_busy and bool(present_all))
            if scan_busy:
                act_regen_all.setToolTip("Wait for or cancel the running scan job first")
            elif not present_all:
                act_regen_all.setToolTip("No present files in catalog")
            act_regen_all.triggered.connect(lambda _checked=False: self.start_regenerate_all())

            menu.addSeparator()

            act_sources = menu.addAction("Manage Sources…")
            act_sources.triggered.connect(lambda _checked=False: self.open_sources_dialog())

            has_unresolved = any(not res.is_healthy for res in self.resolved_sources.values())
            act_reconn = menu.addAction("Reconnect Sources…")
            act_reconn.setEnabled(has_unresolved)
            if not has_unresolved:
                act_reconn.setToolTip("All active sources are currently connected")
            act_reconn.triggered.connect(lambda _checked=False: self.open_reconnect_dialog())

            act_rules = menu.addAction("Rules && AI Settings…")
            act_rules.triggered.connect(lambda _checked=False: self.open_rules_ai_dialog())

            act_moves = menu.addAction("Move Reviews && Undo…")
            act_moves.triggered.connect(lambda _checked=False: self.open_moves_dialog())

            menu.addSeparator()

            act_exp_html = menu.addAction("Export HTML Catalog Now")
            act_exp_html.triggered.connect(lambda _checked=False: self.export_html_now())

            act_open_html = menu.addAction("Open HTML Catalog")
            act_open_html.triggered.connect(lambda _checked=False: self.open_html_catalog())

            menu.addSeparator()

            act_exp_all = menu.addAction("Expand All")
            act_exp_all.triggered.connect(lambda _checked=False: self.folder_tree.expandAll())

            act_col_all = menu.addAction("Collapse All")
            act_col_all.triggered.connect(
                lambda _checked=False: self._collapse_all_folders_keeping_root()
            )

            act_reset_filt = menu.addAction("Reset All Filters")
            act_reset_filt.triggered.connect(lambda _checked=False: self.reset_all_filters())
            return menu

        # Shared calculations for Source Root and Subfolder nodes
        src = self.cfg.get_source(source_id) if self.cfg else None
        res = self.resolved_sources.get(source_id)
        is_source_root = rel_folder == ""
        scope_entries = self._entries_for_folder_scope(
            source_id, rel_folder, include_subfolders=include_sub
        )
        present_entries = [e for e in scope_entries if e.status == "present"]
        non_present_entries = [e for e in scope_entries if e.status != "present"]
        missing_entries = [e for e in scope_entries if e.status == "missing"]
        ai_error_entries = [e for e in scope_entries if e.ai_last_error]
        resettable_ai_entries = [
            e for e in scope_entries if e.description_source != "metadata" or e.ai_last_error
        ]
        resolved_folder = self._resolve_folder_path(source_id, rel_folder)
        source_labels = {s.source_id: s.label for s in self.cfg.sources} if self.cfg else {}

        # --- Case 2: Source Root Node ---
        if is_source_root:
            src_label = src.label if src is not None else source_id[:6]
            self._add_menu_header(
                menu,
                self._format_scope_header(src_label, scope_entries, scope_note=scope_note),
            )

            act_open_src = menu.addAction("Open Source Folder in File Explorer")
            can_open_src = bool(
                src is not None
                and src.active
                and resolved_folder is not None
                and resolved_folder.is_dir()
            )
            act_open_src.setEnabled(can_open_src)
            if not can_open_src:
                if src is not None and not src.active:
                    act_open_src.setToolTip("Source has been removed from this catalog")
                elif resolved_folder is None:
                    act_open_src.setToolTip("Source unresolved — reconnect first")
                else:
                    act_open_src.setToolTip("Source folder does not exist on disk")
            else:
                act_open_src.triggered.connect(
                    lambda _checked=False, p=resolved_folder: self._reveal_in_explorer(
                        [p], select_single=False
                    )
                )

            copy_menu = menu.addMenu("Copy")
            copy_menu.setToolTipsVisible(True)
            root_path_str = (
                str(resolved_folder)
                if resolved_folder is not None
                else (src.confirmed_abs if src is not None else "")
            )
            act_cp_root = copy_menu.addAction("Source Root Path")
            act_cp_root.setEnabled(bool(root_path_str))
            act_cp_root.triggered.connect(
                lambda _checked=False, txt=root_path_str: self._copy_to_clipboard(
                    txt, "Copied source root path to clipboard"
                )
            )
            act_cp_lbl = copy_menu.addAction("Source Label")
            act_cp_lbl.triggered.connect(
                lambda _checked=False, txt=src_label: self._copy_to_clipboard(
                    txt, "Copied source label to clipboard"
                )
            )
            copy_menu.addSeparator()
            act_cp_files = copy_menu.addAction("File List (Relative Paths)")
            act_cp_files.setEnabled(bool(scope_entries))
            if not scope_entries:
                act_cp_files.setToolTip("No cataloged files in this scope")
            act_cp_files.triggered.connect(
                lambda _checked=False, es=list(scope_entries): self._copy_to_clipboard(
                    "\n".join(e.rel_path_display for e in es),
                    f"Copied {len(es)} relative path(s) to clipboard",
                )
            )
            act_cp_md = copy_menu.addAction("Markdown Summary")
            act_cp_md.setEnabled(bool(scope_entries))
            if not scope_entries:
                act_cp_md.setToolTip("No cataloged files in this scope")
            act_cp_md.triggered.connect(
                lambda _checked=False, es=list(scope_entries), sl=dict(source_labels): self._copy_to_clipboard(
                    format_entries_markdown(es, sl),
                    f"Copied Markdown summary for {len(es)} file(s)",
                )
            )

            menu.addSeparator()

            n_scope = len(scope_entries)
            if include_sub:
                act_upd = menu.addAction(f"Update All Files in Source ({n_scope})")
                act_upd.setEnabled(not scan_busy and can_open_src)
                if scan_busy:
                    act_upd.setToolTip("Wait for or cancel the running scan job first")
                elif not can_open_src:
                    if src is not None and not src.active:
                        act_upd.setToolTip("Source has been removed from this catalog")
                    elif resolved_folder is None:
                        act_upd.setToolTip("Source unresolved — reconnect first")
                    else:
                        act_upd.setToolTip("Source folder does not exist on disk")
                act_upd.triggered.connect(
                    lambda _checked=False, sid=source_id: self.start_scan(
                        deep=False, no_ai=False, source_ids=[sid]
                    )
                )
            else:
                act_upd = menu.addAction(f"Update Direct Files in Source ({n_scope})")
                act_upd.setEnabled(not scan_busy and bool(scope_entries))
                if scan_busy:
                    act_upd.setToolTip("Wait for or cancel the running scan job first")
                elif not scope_entries:
                    act_upd.setToolTip("No cataloged files in this scope")
                act_upd.triggered.connect(
                    lambda _checked=False, ids=[e.entry_id for e in scope_entries]: self.start_update_selected(
                        deep=False, no_ai=False, entry_ids=ids
                    )
                )

            act_ver = menu.addAction(f"Verify Hashes in Source ({n_scope})")
            act_ver.setEnabled(not scan_busy and bool(scope_entries))
            if scan_busy:
                act_ver.setToolTip("Wait for or cancel the running scan job first")
            elif not scope_entries:
                act_ver.setToolTip("No cataloged files in this scope")
            act_ver.triggered.connect(
                lambda _checked=False, ids=[e.entry_id for e in scope_entries]: self.start_update_selected(
                    deep=True, no_ai=True, entry_ids=ids
                )
            )

            act_regen = menu.addAction(
                f"Regenerate AI Descriptions in Source ({len(present_entries)} present)…"
                if present_entries
                else "Regenerate AI Descriptions in Source…"
            )
            act_regen.setEnabled(not scan_busy and bool(present_entries))
            if scan_busy:
                act_regen.setToolTip("Wait for or cancel the running scan job first")
            elif not present_entries:
                act_regen.setToolTip("No present files in this scope")
            act_regen.triggered.connect(
                lambda _checked=False, ids=[e.entry_id for e in present_entries]: self.start_regenerate_selected(
                    entry_ids=ids
                )
            )

            act_clr_err = menu.addAction(
                f"Clear AI Errors in Source ({len(ai_error_entries)})"
                if ai_error_entries
                else "Clear AI Errors in Source"
            )
            act_clr_err.setEnabled(bool(ai_error_entries))
            if not ai_error_entries:
                act_clr_err.setToolTip("No AI errors in this source scope")
            act_clr_err.triggered.connect(
                lambda _checked=False, ids=[e.entry_id for e in ai_error_entries]: self.clear_selected_ai_errors(
                    ids
                )
            )

            act_reset_ai = menu.addAction(
                f"Reset Source to Metadata Only ({len(resettable_ai_entries)})…"
                if resettable_ai_entries
                else "Reset Source to Metadata Only…"
            )
            act_reset_ai.setEnabled(bool(resettable_ai_entries))
            if not resettable_ai_entries:
                act_reset_ai.setToolTip("All files in this scope are already metadata-only")
            act_reset_ai.triggered.connect(
                lambda _checked=False, ids=[e.entry_id for e in resettable_ai_entries]: self.reset_selected_to_metadata(
                    ids
                )
            )

            menu.addSeparator()

            act_notes = menu.addAction(f"Edit Notes for Source Files ({n_scope})…")
            act_notes.setEnabled(bool(scope_entries))
            if not scope_entries:
                act_notes.setToolTip("No cataloged files in this scope")
            act_notes.triggered.connect(
                lambda _checked=False, es=list(scope_entries): self.edit_notes_for_entries(es)
            )

            act_export = menu.addAction(f"Export Source Entries ({n_scope})…")
            act_export.setEnabled(bool(scope_entries))
            if not scope_entries:
                act_export.setToolTip("No cataloged files in this scope")
            act_export.triggered.connect(
                lambda _checked=False, es=list(scope_entries): self.export_selected_entries(es)
            )

            menu.addSeparator()

            act_reconn = menu.addAction("Reconnect Source…")
            is_active_src = bool(src is not None and src.active)
            act_reconn.setEnabled(is_active_src)
            if not is_active_src:
                act_reconn.setToolTip("Source has been removed from this catalog")
            act_reconn.triggered.connect(lambda _checked=False: self.open_reconnect_dialog())

            act_rename = menu.addAction("Rename Source Label…")
            act_rename.setEnabled(src is not None)
            act_rename.triggered.connect(
                lambda _checked=False, sid=source_id: self.rename_source_label(sid)
            )

            act_manage = menu.addAction("Manage Sources…")
            act_manage.triggered.connect(lambda _checked=False: self.open_sources_dialog())

            act_hist = menu.addAction(
                f"Check for Historical Moves ({len(missing_entries)} missing)…"
                if missing_entries
                else "Check for Historical Moves…"
            )
            act_hist.setEnabled(bool(missing_entries))
            if not missing_entries:
                act_hist.setToolTip("No missing entries in this source scope")
            act_hist.triggered.connect(
                lambda _checked=False, ids=[e.entry_id for e in missing_entries]: self.check_historical_moves_for_entries(
                    ids
                )
            )

            act_rm = menu.addAction(
                f"Remove Non-Present Entries in Source ({len(non_present_entries)})…"
                if non_present_entries
                else "Remove Non-Present Entries in Source…"
            )
            act_rm.setEnabled(bool(non_present_entries))
            if not non_present_entries:
                act_rm.setToolTip(
                    "No missing, excluded, or source-removed entries in this scope "
                    "(source files are never deleted)"
                )
            act_rm.triggered.connect(
                lambda _checked=False, ids=[e.entry_id for e in non_present_entries]: self.remove_entries_from_catalog(
                    ids
                )
            )

            menu.addSeparator()

            has_children = item.childCount() > 0
            act_exp = menu.addAction("Expand All Subfolders")
            act_exp.setEnabled(has_children)
            if not has_children:
                act_exp.setToolTip("This source has no cataloged subfolders")
            act_exp.triggered.connect(
                lambda _checked=False, it=item: self._set_subtree_expanded(it, True)
            )

            act_col = menu.addAction("Collapse All Subfolders")
            act_col.setEnabled(has_children)
            if not has_children:
                act_col.setToolTip("This source has no cataloged subfolders")
            act_col.triggered.connect(
                lambda _checked=False, it=item: self._set_subtree_expanded(it, False)
            )

            act_inc_sub = menu.addAction("Include Subfolders")
            act_inc_sub.setCheckable(True)
            act_inc_sub.setChecked(include_sub)
            act_inc_sub.toggled.connect(self.subfolders_cb.setChecked)
            return menu

        # --- Case 3: Subfolder Node ---
        folder_name = rel_folder.rsplit("/", 1)[-1]
        self._add_menu_header(
            menu,
            self._format_scope_header(folder_name, scope_entries, scope_note=scope_note),
        )

        act_open_fld = menu.addAction("Open in File Explorer")
        can_open_fld = bool(resolved_folder is not None and resolved_folder.is_dir())
        act_open_fld.setEnabled(can_open_fld)
        if not can_open_fld:
            act_open_fld.setToolTip(
                "Source unresolved — reconnect first"
                if resolved_folder is None
                else "Folder does not currently exist on disk"
            )
        else:
            act_open_fld.triggered.connect(
                lambda _checked=False, p=resolved_folder: self._reveal_in_explorer(
                    [p], select_single=False
                )
            )

        copy_menu = menu.addMenu("Copy")
        copy_menu.setToolTipsVisible(True)

        act_cp_full = copy_menu.addAction("Full Folder Path")
        act_cp_full.setEnabled(resolved_folder is not None)
        if resolved_folder is None:
            act_cp_full.setToolTip("Source unresolved — reconnect first")
        else:
            act_cp_full.triggered.connect(
                lambda _checked=False, txt=str(resolved_folder): self._copy_to_clipboard(
                    txt, "Copied full folder path to clipboard"
                )
            )

        act_cp_rel = copy_menu.addAction("Relative Folder Path")
        act_cp_rel.triggered.connect(
            lambda _checked=False, txt=rel_folder: self._copy_to_clipboard(
                txt, "Copied relative folder path to clipboard"
            )
        )

        act_cp_name = copy_menu.addAction("Folder Name")
        act_cp_name.triggered.connect(
            lambda _checked=False, txt=folder_name: self._copy_to_clipboard(
                txt, "Copied folder name to clipboard"
            )
        )

        copy_menu.addSeparator()

        act_cp_files = copy_menu.addAction("File List (Relative Paths)")
        act_cp_files.setEnabled(bool(scope_entries))
        if not scope_entries:
            act_cp_files.setToolTip("No cataloged files in this folder scope")
        act_cp_files.triggered.connect(
            lambda _checked=False, es=list(scope_entries): self._copy_to_clipboard(
                "\n".join(e.rel_path_display for e in es),
                f"Copied {len(es)} relative path(s) to clipboard",
            )
        )

        act_cp_md = copy_menu.addAction("Markdown Summary")
        act_cp_md.setEnabled(bool(scope_entries))
        if not scope_entries:
            act_cp_md.setToolTip("No cataloged files in this folder scope")
        act_cp_md.triggered.connect(
            lambda _checked=False, es=list(scope_entries), sl=dict(source_labels): self._copy_to_clipboard(
                format_entries_markdown(es, sl),
                f"Copied Markdown summary for {len(es)} file(s)",
            )
        )

        menu.addSeparator()

        # Scan & AI (Folder Scope)
        n_scope = len(scope_entries)
        act_upd = menu.addAction(f"Update Files in Folder ({n_scope})")
        act_upd.setEnabled(not scan_busy and bool(scope_entries))
        if scan_busy:
            act_upd.setToolTip("Wait for or cancel the running scan job first")
        elif not scope_entries:
            act_upd.setToolTip("No cataloged files in this folder scope")
        act_upd.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in scope_entries]: self.start_update_selected(
                deep=False, no_ai=False, entry_ids=ids
            )
        )

        act_ver = menu.addAction(f"Verify Hashes in Folder ({n_scope})")
        act_ver.setEnabled(not scan_busy and bool(scope_entries))
        if scan_busy:
            act_ver.setToolTip("Wait for or cancel the running scan job first")
        elif not scope_entries:
            act_ver.setToolTip("No cataloged files in this folder scope")
        act_ver.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in scope_entries]: self.start_update_selected(
                deep=True, no_ai=True, entry_ids=ids
            )
        )

        act_regen = menu.addAction(
            f"Regenerate AI Descriptions in Folder ({len(present_entries)} present)…"
            if present_entries
            else "Regenerate AI Descriptions in Folder…"
        )
        act_regen.setEnabled(not scan_busy and bool(present_entries))
        if scan_busy:
            act_regen.setToolTip("Wait for or cancel the running scan job first")
        elif not present_entries:
            act_regen.setToolTip("No present files in this folder scope")
        act_regen.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in present_entries]: self.start_regenerate_selected(
                entry_ids=ids
            )
        )

        act_clr_err = menu.addAction(
            f"Clear AI Errors in Folder ({len(ai_error_entries)})"
            if ai_error_entries
            else "Clear AI Errors in Folder"
        )
        act_clr_err.setEnabled(bool(ai_error_entries))
        if not ai_error_entries:
            act_clr_err.setToolTip("No AI errors in this folder scope")
        act_clr_err.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in ai_error_entries]: self.clear_selected_ai_errors(
                ids
            )
        )

        act_reset_ai = menu.addAction(
            f"Reset Folder to Metadata Only ({len(resettable_ai_entries)})…"
            if resettable_ai_entries
            else "Reset Folder to Metadata Only…"
        )
        act_reset_ai.setEnabled(bool(resettable_ai_entries))
        if not resettable_ai_entries:
            act_reset_ai.setToolTip("All files in this folder scope are already metadata-only")
        act_reset_ai.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in resettable_ai_entries]: self.reset_selected_to_metadata(
                ids
            )
        )

        menu.addSeparator()

        act_notes = menu.addAction(f"Edit Notes for Files in Folder ({n_scope})…")
        act_notes.setEnabled(bool(scope_entries))
        if not scope_entries:
            act_notes.setToolTip("No cataloged files in this folder scope")
        act_notes.triggered.connect(
            lambda _checked=False, es=list(scope_entries): self.edit_notes_for_entries(es)
        )

        act_export = menu.addAction(f"Export Folder Entries ({n_scope})…")
        act_export.setEnabled(bool(scope_entries))
        if not scope_entries:
            act_export.setToolTip("No cataloged files in this folder scope")
        act_export.triggered.connect(
            lambda _checked=False, es=list(scope_entries): self.export_selected_entries(es)
        )

        menu.addSeparator()

        # Catalog Maintenance (Catalog-Only)
        safe_rel = rel_folder.replace("&", "&&")
        safe_name = folder_name.replace("&", "&&")

        act_excl_rel = menu.addAction(f"Exclude Folder from Catalog ({safe_rel})…")
        act_excl_rel.triggered.connect(
            lambda _checked=False, rf=rel_folder: self.exclude_containing_folders([rf])
        )

        act_excl_global = menu.addAction(f"Exclude Folder Name Globally ({safe_name})…")
        act_excl_global.triggered.connect(
            lambda _checked=False, fn=folder_name: self.exclude_folder_name_globally(fn)
        )

        act_hist = menu.addAction(
            f"Check for Historical Moves ({len(missing_entries)} missing)…"
            if missing_entries
            else "Check for Historical Moves…"
        )
        act_hist.setEnabled(bool(missing_entries))
        if not missing_entries:
            act_hist.setToolTip("No missing entries in this folder scope")
        act_hist.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in missing_entries]: self.check_historical_moves_for_entries(
                ids
            )
        )

        act_rm = menu.addAction(
            f"Remove Non-Present Entries from Catalog Database ({len(non_present_entries)})…"
            if non_present_entries
            else "Remove Non-Present Entries from Catalog Database…"
        )
        act_rm.setEnabled(bool(non_present_entries))
        if not non_present_entries:
            act_rm.setToolTip(
                "No missing, excluded, or source-removed entries in this folder scope "
                "(source files are never deleted)"
            )
        act_rm.triggered.connect(
            lambda _checked=False, ids=[e.entry_id for e in non_present_entries]: self.remove_entries_from_catalog(
                ids
            )
        )

        menu.addSeparator()

        # Tree & View
        has_children = item.childCount() > 0
        act_exp = menu.addAction("Expand Subfolders")
        act_exp.setEnabled(has_children)
        if not has_children:
            act_exp.setToolTip("This folder has no cataloged subfolders")
        act_exp.triggered.connect(
            lambda _checked=False, it=item: self._set_subtree_expanded(it, True)
        )

        act_col = menu.addAction("Collapse Subfolders")
        act_col.setEnabled(has_children)
        if not has_children:
            act_col.setToolTip("This folder has no cataloged subfolders")
        act_col.triggered.connect(
            lambda _checked=False, it=item: self._set_subtree_expanded(it, False)
        )

        act_inc_sub = menu.addAction("Include Subfolders")
        act_inc_sub.setCheckable(True)
        act_inc_sub.setChecked(include_sub)
        act_inc_sub.toggled.connect(self.subfolders_cb.setChecked)

        act_direct = menu.addAction("Show Only Direct Files")
        act_direct.setEnabled(include_sub)
        if not include_sub:
            act_direct.setToolTip("Already showing only direct files in this folder")
        act_direct.triggered.connect(
            lambda _checked=False: self.subfolders_cb.setChecked(False)
        )

        return menu

    # --- Inspector & Non-Blocking Note Editing ---

    def _load_inspector_for_entry(self, entry_id: str) -> None:
        if self.catalog_dir is None:
            return
        q = self.search_edit.text().strip()
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            entry = repo.get_entry(entry_id)
            if entry is None:
                self._current_entry_id = None
                self._clear_inspector()
                return
            revs = repo.get_revisions(entry_id)
            related = (
                repo.find_related_by_hash(entry.sha256, exclude_entry_id=entry_id)
                if entry.sha256
                else {"current": [], "historical": []}
            )
        finally:
            conn.close()

        parsed_q = parse_query(q)
        self.insp_title.setText(f"<b>{highlight_path_html(entry.rel_path_display, parsed_q)}</b>")
        prov_html = highlight_html_text(_format_provenance(entry), parsed_q, fields=("prov",))
        status_html = highlight_html_text(entry.status, parsed_q, fields=("status",))
        self.insp_provenance.setText(f"Provenance: {prov_html}  •  Status: {status_html}")
        self.insp_desc.setHtml(highlight_html_text(entry.description, parsed_q, fields=("desc",)))

        # Populate editable note without losing focus unnecessarily
        if self.note_edit.toPlainText() != entry.note:
            self.note_edit.setPlainText(entry.note)
        self.save_note_btn.setEnabled(True)

        src_label = (
            next((s.label for s in self.cfg.sources if s.source_id == entry.source_id), entry.source_id)
            if self.cfg
            else entry.source_id
        )
        meta_html_lines = [
            f"Entry ID: {highlight_html_text(entry.entry_id, parsed_q, fields=())}",
            f"Source: {highlight_html_text(src_label, parsed_q, fields=('source',))}",
            f"Extension: {highlight_html_text(entry.extension, parsed_q, fields=('ext',))}",
            f"Size: {html.escape(format_size(entry.size_bytes))}",
            f"Modified: {html.escape(format_mtime(entry.mtime_ns))}",
            f"First Seen: {html.escape(entry.first_seen_utc)}",
            f"Last Seen: {html.escape(entry.last_seen_utc)}",
            f"SHA-256: {highlight_html_text(entry.sha256 or '—', parsed_q, fields=('hash',))}",
        ]
        if entry.last_warning:
            meta_html_lines.append(f"Warning: {html.escape(entry.last_warning)}")
        if entry.ai_last_error:
            meta_html_lines.append(f"AI Error: {html.escape(entry.ai_last_error)}")
        self.insp_meta.setHtml("<br>".join(meta_html_lines))

        # Observed History (compact vs expanded with local diffs, zero AI calls)
        self.hist_hdr_lbl.setText(f"<b>Observed History ({len(revs)})</b>")
        shown_revs = revs if self._full_history_expanded else revs[:5]
        hist_blocks: list[str] = []
        for idx, r in enumerate(shown_revs):
            ev_html = highlight_html_text(r.event_type, parsed_q, fields=("history",))
            line = f"<b>{html.escape(r.observed_utc)}</b> — {ev_html} ({html.escape(r.status)})"
            if r.move_from_path and r.move_to_path:
                line += (
                    f" • {highlight_html_text(r.move_from_path, parsed_q, fields=('history',))}"
                    f" → {highlight_html_text(r.move_to_path, parsed_q, fields=('history',))}"
                )
            if r.returned_to_utc:
                line += f" • Returned to version from {html.escape(r.returned_to_utc)}"
            if r.ai_changes_excerpt:
                line += "<br><i>Changes:</i> " + highlight_html_text(
                    r.ai_changes_excerpt, parsed_q, fields=("history",)
                )

            if self._full_history_expanded and idx + 1 < len(revs):
                prev_r = revs[idx + 1]
                diff_lines = list(
                    difflib.unified_diff(
                        (prev_r.description or "").splitlines(),
                        (r.description or "").splitlines(),
                        fromfile="prev",
                        tofile="curr",
                        n=1,
                        lineterm="",
                    )
                )
                if diff_lines:
                    diff_txt = "\n".join(diff_lines[:18])
                    line += f"<pre style='margin:4px 0;font-size:11px;'>{html.escape(diff_txt)}</pre>"
            hist_blocks.append(line)
        self.insp_history.setHtml("<hr>".join(hist_blocks) if hist_blocks else "<i>No revisions</i>")

        # Related Content
        cur_rel = related["current"]
        hist_rel = related["historical"]
        total_rel = len(cur_rel) + len(hist_rel)
        self.rel_hdr_lbl.setText(f"<b>Related Content ({total_rel})</b>")
        rel_lines: list[str] = []
        limit = None if self._related_expanded else 5
        for item in cur_rel[:limit]:
            rel_lines.append(f"[Current] {item['rel_path_display']} ({item['status']})")
        for item in hist_rel[:limit]:
            rel_lines.append(
                f"[Historical] {item['observed_rel_path']} (currently {item['rel_path_display']}, {item['status']})"
            )
        self.insp_related.setHtml(
            highlight_html_text("\n".join(rel_lines), parsed_q, fields=("path", "name", "status"))
            if rel_lines
            else "<i>No identical content found elsewhere in catalog.</i>"
        )

    def _toggle_history_view(self) -> None:
        self._full_history_expanded = not self._full_history_expanded
        self.toggle_hist_btn.setText(
            "Compact History" if self._full_history_expanded else "Expand Full History & Diffs"
        )
        if self._current_entry_id:
            self._load_inspector_for_entry(self._current_entry_id)

    def _toggle_related_view(self) -> None:
        self._related_expanded = not self._related_expanded
        self.toggle_rel_btn.setText("Collapse" if self._related_expanded else "Show All")
        if self._current_entry_id:
            self._load_inspector_for_entry(self._current_entry_id)

    def save_current_note(self) -> bool:
        """Non-blocking WAL note save (works even while a background scan is active)."""
        if self.catalog_dir is None or not self._current_entry_id:
            return False
        new_note = self.note_edit.toPlainText()
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                repo.update_note(self._current_entry_id, new_note)
        finally:
            conn.close()

        # Invalidate cached search docs so note edits are searchable immediately
        self._search_docs = None
        self.statusBar().showMessage("Note saved (refreshing HTML in background)…", 3000)
        # Debounce HTML rebuild so rapid note edits remain instant
        self._html_debounce.start()
        self._load_inspector_for_entry(self._current_entry_id)
        return True

    def _run_debounced_html_export(self) -> None:
        if self.catalog_dir is None:
            return
        if self._html_worker is not None and self._html_worker.isRunning():
            self._html_debounce.start()
            return
        worker = HtmlExportWorker(self.catalog_dir, parent=self)
        worker.exported.connect(lambda p: self.statusBar().showMessage(f"Updated {p}", 2500))
        worker.failed.connect(lambda e: self.statusBar().showMessage(f"HTML export error: {e}", 4000))
        self._html_worker = worker
        worker.start()

    # --- Background Scan & AI Jobs ---

    def _active_session_key(self) -> Optional[str]:
        if self.cfg is None:
            return None
        return self.session_keys.get(self.cfg.provider)

    def _set_active_job_status(self, text: Optional[str]) -> None:
        if text:
            self.job_status_label.setText(text)
            self.job_status_widget.setVisible(True)
        else:
            self.job_status_label.setText("")
            self.job_status_widget.setVisible(False)

    def _on_scan_progress(self, msg: str) -> None:
        self._set_active_job_status(msg)
        self.statusBar().showMessage(msg)

    def _launch_worker(self, worker: ScanWorker, label: str) -> None:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            QMessageBox.information(self, "Job In Progress", "Wait for or cancel the current scan job first.")
            return
        self._scan_worker = worker
        self.act_cancel.setEnabled(True)
        self._set_active_job_status(label)
        worker.progress.connect(self._on_scan_progress)
        worker.catalog_updated.connect(self._on_scan_catalog_updated)
        worker.finished_summary.connect(self._on_scan_finished)
        worker.failed.connect(self._on_scan_failed)
        self.statusBar().showMessage(label)
        worker.start()

    def start_scan(
        self,
        *,
        deep: bool = False,
        no_ai: bool = False,
        source_ids: Optional[Sequence[str]] = None,
    ) -> None:
        if self.catalog_dir is None:
            return
        worker = ScanWorker(
            self.catalog_dir,
            mode="scan",
            deep=deep,
            no_ai=no_ai,
            source_ids=source_ids,
            session_api_key=self._active_session_key(),
            parent=self,
        )
        if source_ids and self.cfg is not None and len(source_ids) == 1:
            src = self.cfg.get_source(source_ids[0])
            src_name = src.label if src is not None else source_ids[0]
            label = f"Scanning {src_name}…"
        else:
            label = "Running deep scan…" if deep else "Scanning catalog…"
        self._launch_worker(worker, label)

    def start_update_selected(
        self,
        *,
        deep: bool = False,
        no_ai: bool = False,
        entry_ids: Optional[Sequence[str]] = None,
    ) -> None:
        if self.catalog_dir is None:
            return
        ids = list(entry_ids) if entry_ids is not None else self._selected_entry_ids()
        if not ids:
            QMessageBox.information(self, "No Selection", "Select one or more rows first.")
            return
        worker = ScanWorker(
            self.catalog_dir,
            mode="update_selected",
            deep=deep,
            no_ai=no_ai,
            entry_ids=ids,
            session_api_key=self._active_session_key(),
            parent=self,
        )
        label = (
            f"Verifying hashes for {len(ids)} selected file(s)…"
            if deep and no_ai
            else f"Updating {len(ids)} selected file(s)…"
        )
        self._launch_worker(worker, label)

    def start_regenerate_selected(
        self,
        *,
        entry_ids: Optional[Sequence[str]] = None,
    ) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        raw_ids = list(entry_ids) if entry_ids is not None else self._selected_entry_ids()
        if not raw_ids:
            QMessageBox.information(self, "No Selection", "Select one or more rows first.")
            return
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            present = [
                e
                for eid in raw_ids
                if (e := repo.get_entry(eid)) is not None and e.status == "present"
            ]
        finally:
            conn.close()
        if not present:
            QMessageBox.information(
                self, "No Present Files", "None of the selected entries are currently present."
            )
            return
        if len(present) > self.REGENERATE_PREFLIGHT_THRESHOLD:
            est_chars = sum(min(e.size_bytes or 0, self.cfg.sample_chars) for e in present)
            dlg = PreflightRegenerateDialog(
                target_count=len(present),
                estimated_sample_chars=est_chars,
                provider=self.cfg.provider,
                model=self.cfg.model,
                window_title=f"Confirm Regenerate AI ({len(present)} Selected)",
                intro_text=(
                    f"Regenerating AI descriptions for {len(present)} selected present files "
                    "forces fresh AI requests, bypassing the per-scan AI budget and description reuse cache."
                ),
                confirm_text=f"Regenerate {len(present)} Selected",
                parent=self,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
        worker = ScanWorker(
            self.catalog_dir,
            mode="regenerate_ai",
            entry_ids=[e.entry_id for e in present],
            session_api_key=self._active_session_key(),
            parent=self,
        )
        self._launch_worker(worker, f"Regenerating AI descriptions for {len(present)} file(s)…")

    def start_regenerate_all(self) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        conn = connect(self.catalog_dir)
        try:
            present = CatalogRepository(conn).list_entries(status="present")
        finally:
            conn.close()
        est_chars = sum(min(e.size_bytes or 0, self.cfg.sample_chars) for e in present)
        dlg = PreflightRegenerateDialog(
            target_count=len(present),
            estimated_sample_chars=est_chars,
            provider=self.cfg.provider,
            model=self.cfg.model,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        worker = ScanWorker(
            self.catalog_dir,
            mode="regenerate_ai",
            entry_ids=None,
            session_api_key=self._active_session_key(),
            parent=self,
        )
        self._launch_worker(worker, f"Regenerating AI descriptions for all {len(present)} file(s)…")

    def cancel_running_job(self) -> None:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self._scan_worker.cancel()
            self._set_active_job_status("Cancelling background job…")
            self.statusBar().showMessage("Cancelling background job…")

    def _on_scan_finished(self, summary: ScanSummary) -> None:
        self._scan_worker = None
        self.act_cancel.setEnabled(False)
        self._set_active_job_status(None)
        if self.catalog_dir is not None:
            self.cfg = load_config(self.catalog_dir)
            self.resolved_sources = resolve_all_sources(self.catalog_dir, self.cfg)
            self._update_unresolved_banner()
            self.reload_from_db()

        if summary.fatal_error:
            QMessageBox.warning(self, "Scan Failed", summary.fatal_error)
            self.statusBar().showMessage(f"Scan failed: {summary.fatal_error}")
        elif summary.cancelled:
            saved_parts: list[str] = []
            if summary.added:
                saved_parts.append(f"+{summary.added} added")
            if summary.edited:
                saved_parts.append(f"~{summary.edited} edited")
            if summary.ai_updated:
                saved_parts.append(f"{summary.ai_updated} AI updated")
            if summary.ai_reused:
                saved_parts.append(f"{summary.ai_reused} AI reused")
            if saved_parts:
                self.statusBar().showMessage(f"Scan cancelled (saved: {', '.join(saved_parts)}).")
            else:
                self.statusBar().showMessage("Scan cancelled.")
        else:
            msg = (
                f"Done: +{summary.added} added, ~{summary.edited} edited, -{summary.missing} missing, "
                f"{summary.moves_auto_linked} auto-moved, {summary.moves_queued_review} reviews queued, "
                f"{summary.ai_updated} AI updated"
            )
            if summary.warnings:
                msg += f", {len(summary.warnings)} warning(s)"
            self.statusBar().showMessage(msg)

    def _on_scan_failed(self, err: str) -> None:
        self._scan_worker = None
        self.act_cancel.setEnabled(False)
        self._set_active_job_status(None)
        QMessageBox.warning(self, "Background Job Error", err)
        self.statusBar().showMessage(f"Job error: {err}")

    # --- Dialog Launchers & Actions ---

    def open_sources_dialog(self) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        dlg = SourcesDialog(self.catalog_dir, self.cfg, parent=self)
        dlg.exec()
        self.cfg = load_config(self.catalog_dir)
        self.resolved_sources = resolve_all_sources(self.catalog_dir, self.cfg)
        self._update_unresolved_banner()
        self.reload_from_db()
        self._html_debounce.start()

    def open_reconnect_dialog(self) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        dlg = ReconnectSourcesDialog(self.catalog_dir, self.cfg, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.cfg = load_config(self.catalog_dir)
            self.resolved_sources = resolve_all_sources(self.catalog_dir, self.cfg)
            self._update_unresolved_banner()
            self.reload_from_db()
            self._html_debounce.start()

    def open_rules_ai_dialog(self) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        dlg = RulesAIDialog(
            self.catalog_dir, self.cfg, session_keys=self.session_keys, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.cfg = load_config(self.catalog_dir)
            self.setWindowTitle(f"{self.cfg.title} — {__app_name__} {__version__}")
            record_recent_catalog(self.catalog_dir, self.cfg.title)
            self._rebuild_recent_catalogs_menu()

    def open_moves_dialog(self) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        dlg = MovesDialog(self.catalog_dir, self.cfg, parent=self)
        dlg.exec()
        if dlg.changed:
            self.reload_from_db()
            self._html_debounce.start()

    def export_html_now(self) -> None:
        if self.catalog_dir is None:
            return
        self._run_debounced_html_export()

    def open_html_catalog(self) -> None:
        if self.catalog_dir is None:
            return
        html_path = self.catalog_dir / "catalog.html"
        if not html_path.is_file():
            from filecatalog.export.html_builder import build_html_catalog

            build_html_catalog(self.catalog_dir)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(html_path)))

    def create_launcher_action(self) -> None:
        if self.catalog_dir is None:
            return
        p = create_watcher_launcher(self.catalog_dir, create_lnk=False)
        QMessageBox.information(
            self, "Watcher Launcher Created", f"Created launcher script:\n{p}"
        )

    def closeEvent(self, event) -> None:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self._scan_worker.cancel()
            self._scan_worker.wait(3000)
        if self._html_worker is not None and self._html_worker.isRunning():
            self._html_worker.wait(3000)
        super().closeEvent(event)


def run_desktop_app(catalog_dir: Optional[str | Path] = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    apply_system_theme(app)
    win = MainWindow(catalog_dir=catalog_dir)
    win.show()
    return app.exec()
