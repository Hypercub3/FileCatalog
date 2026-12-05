"""3-Pane PySide6 Desktop Manager for FileCatalog."""

from __future__ import annotations

import difflib
import html
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QShortcut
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
from filecatalog.paths import natural_path_sort_key, normalize_abs_path
from filecatalog.scanner.engine import ScanSummary
from filecatalog.scanner.relocation import (
    ResolvedSource,
    persist_auto_rebound_sources,
    resolve_all_sources,
)
from filecatalog.ui.dialogs.moves_dialog import MovesDialog
from filecatalog.ui.dialogs.preflight_dialog import PreflightRegenerateDialog
from filecatalog.ui.dialogs.reconnect_dialog import ReconnectSourcesDialog
from filecatalog.ui.dialogs.rules_ai_dialog import RulesAIDialog
from filecatalog.ui.dialogs.sources_dialog import SourcesDialog
from filecatalog.ui.models import CatalogTableModel, format_mtime, format_size
from filecatalog.ui.theme import apply_system_theme
from filecatalog.ui.workers import HtmlExportWorker, ScanWorker


def highlight_html_text(text: str, query: str) -> str:
    """Safely HTML-escape text and highlight literal case-insensitive query matches in #fff2ad."""
    raw = text or ""
    q = (query or "").strip()
    if not q:
        return html.escape(raw).replace("\n", "<br>")
    pattern = re.compile(re.escape(q), re.IGNORECASE)
    parts: list[str] = []
    last = 0
    for m in pattern.finditer(raw):
        if m.start() > last:
            parts.append(html.escape(raw[last : m.start()]))
        parts.append(
            f'<span style="background-color:#fff2ad;color:#111111;">'
            f"{html.escape(m.group(0))}</span>"
        )
        last = m.end()
    if last < len(raw):
        parts.append(html.escape(raw[last:]))
    return "".join(parts).replace("\n", "<br>")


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

    def __init__(self, catalog_dir: Optional[str | Path] = None, parent=None) -> None:
        super().__init__(parent)
        self.catalog_dir: Optional[Path] = None
        self.cfg: Optional[CatalogConfig] = None
        self.resolved_sources: dict[str, ResolvedSource] = {}
        self.session_keys: dict[str, str] = {}

        self._scan_worker: Optional[ScanWorker] = None
        self._html_worker: Optional[HtmlExportWorker] = None
        self._current_entry_id: Optional[str] = None
        self._full_history_expanded = False
        self._related_expanded = False

        self.setWindowTitle(f"{__app_name__} {__version__}")
        self.resize(1360, 820)

        # Debounced HTML export timer (avoids rebuilding HTML on every rapid note edit)
        self._html_debounce = QTimer(self)
        self._html_debounce.setSingleShot(True)
        self._html_debounce.setInterval(800)
        self._html_debounce.timeout.connect(self._run_debounced_html_export)

        self._build_menus_and_toolbar()
        self._build_central_ui()
        self.setStatusBar(QStatusBar(self))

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
        self.search_edit.setPlaceholderText(
            "Instant search (FTS5 + literal): paths, descriptions, notes, provenance, hashes…"
        )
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
        outer.addLayout(top_bar)

        # 3-Pane Splitter
        self.splitter = QSplitter(Qt.Orientation.Horizontal, central)

        # --- Left Pane: Source & Folder Tree ---
        self.folder_tree = QTreeWidget(self.splitter)
        self.folder_tree.setHeaderLabel("Sources & Folders")
        self.folder_tree.currentItemChanged.connect(self._on_tree_selection_changed)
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
        self.table_view.selectionModel().selectionChanged.connect(self._on_table_selection_changed)
        self.table_view.doubleClicked.connect(self._on_table_double_clicked)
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

    def reload_from_db(self) -> None:
        if self.catalog_dir is None or self.cfg is None:
            return
        conn = connect(self.catalog_dir)
        try:
            repo = CatalogRepository(conn)
            entries = repo.list_entries()
            source_labels = {s.source_id: s.label for s in self.cfg.sources}
            self.table_model.set_entries(entries, source_labels)
            self._rebuild_folder_tree(entries)
            self._on_filters_changed()
        finally:
            conn.close()

        if self._current_entry_id:
            self._load_inspector_for_entry(self._current_entry_id)

    def _rebuild_folder_tree(self, entries: list[EntryRecord]) -> None:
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

        for src in self.cfg.sources:
            res = self.resolved_sources.get(src.source_id)
            suffix = ""
            if not src.active:
                suffix = " [removed]"
            elif res is not None and not res.is_healthy:
                suffix = f" [{res.state}]"

            src_item = QTreeWidgetItem([f"{src.label}{suffix}"])
            src_item.setData(0, Qt.ItemDataRole.UserRole, (src.source_id, ""))
            root_all.addChild(src_item)

            node_map: dict[str, QTreeWidgetItem] = {"": src_item}
            for d in sorted(dirs_by_source.get(src.source_id, set()), key=natural_path_sort_key):
                parent_dir = d.rsplit("/", 1)[0] if "/" in d else ""
                leaf = d.rsplit("/", 1)[-1]
                parent_node = node_map.get(parent_dir, src_item)
                child = QTreeWidgetItem([leaf])
                child.setData(0, Qt.ItemDataRole.UserRole, (src.source_id, d))
                parent_node.addChild(child)
                node_map[d] = child

        root_all.setExpanded(True)
        self.folder_tree.setCurrentItem(root_all)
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

    def _on_filters_changed(self, *_args) -> None:
        if self.catalog_dir is None:
            return
        src_id, folder = self._selected_tree_scope()
        status = self.status_combo.currentData() or "present"
        include_sub = self.subfolders_cb.isChecked()
        q = self.search_edit.text().strip()

        search_ids: Optional[set[str]] = None
        if q:
            conn = connect(self.catalog_dir)
            try:
                search_ids = CatalogRepository(conn).search_entry_ids(q)
            finally:
                conn.close()

        self.table_model.set_filters(
            source_id=src_id,
            folder=folder,
            status=status,
            include_subfolders=include_sub,
            search_ids=search_ids,
        )
        self.statusBar().showMessage(f"{self.table_model.rowCount()} file(s) shown")

        if self._current_entry_id:
            self._load_inspector_for_entry(self._current_entry_id)

    def _selected_entry_ids(self) -> list[str]:
        rows = sorted({idx.row() for idx in self.table_view.selectionModel().selectedRows()})
        ids: list[str] = []
        for r in rows:
            e = self.table_model.entry_at(r)
            if e is not None:
                ids.append(e.entry_id)
        return ids

    def _on_table_selection_changed(self, *_args) -> None:
        ids = self._selected_entry_ids()
        if ids:
            self._current_entry_id = ids[0]
            self._load_inspector_for_entry(ids[0])
        else:
            self._current_entry_id = None
            self.save_note_btn.setEnabled(False)

    def _on_table_double_clicked(self, index) -> None:
        if not index.isValid() or self.catalog_dir is None or self.cfg is None:
            return
        entry = self.table_model.entry_at(index.row())
        if entry is None or entry.status != "present":
            return
        res = self.resolved_sources.get(entry.source_id)
        if res is None or not res.is_healthy or res.resolved_path is None:
            QMessageBox.information(
                self, "Source Unresolved", "Reconnect this source before opening live files."
            )
            return
        target = res.resolved_path / Path(*entry.rel_path_display.split("/"))
        if target.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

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
                return
            revs = repo.get_revisions(entry_id)
            related = (
                repo.find_related_by_hash(entry.sha256, exclude_entry_id=entry_id)
                if entry.sha256
                else {"current": [], "historical": []}
            )
        finally:
            conn.close()

        self.insp_title.setText(f"<b>{highlight_html_text(entry.rel_path_display, q)}</b>")
        prov_text = f"Provenance: {_format_provenance(entry)}  •  Status: {entry.status}"
        self.insp_provenance.setText(highlight_html_text(prov_text, q))
        self.insp_desc.setHtml(highlight_html_text(entry.description, q))

        # Populate editable note without losing focus unnecessarily
        if self.note_edit.toPlainText() != entry.note:
            self.note_edit.setPlainText(entry.note)
        self.save_note_btn.setEnabled(True)

        meta_lines = [
            f"Entry ID: {entry.entry_id}",
            f"Extension: {entry.extension}",
            f"Size: {format_size(entry.size_bytes)}",
            f"Modified: {format_mtime(entry.mtime_ns)}",
            f"First Seen: {entry.first_seen_utc}",
            f"Last Seen: {entry.last_seen_utc}",
            f"SHA-256: {entry.sha256 or '—'}",
        ]
        if entry.last_warning:
            meta_lines.append(f"Warning: {entry.last_warning}")
        if entry.ai_last_error:
            meta_lines.append(f"AI Error: {entry.ai_last_error}")
        self.insp_meta.setHtml(highlight_html_text("\n".join(meta_lines), q))

        # Observed History (compact vs expanded with local diffs, zero AI calls)
        self.hist_hdr_lbl.setText(f"<b>Observed History ({len(revs)})</b>")
        shown_revs = revs if self._full_history_expanded else revs[:5]
        hist_blocks: list[str] = []
        for idx, r in enumerate(shown_revs):
            line = f"<b>{html.escape(r.observed_utc)}</b> — {html.escape(r.event_type)} ({html.escape(r.status)})"
            if r.move_from_path and r.move_to_path:
                line += f" • {highlight_html_text(r.move_from_path, q)} → {highlight_html_text(r.move_to_path, q)}"
            if r.returned_to_utc:
                line += f" • Returned to version from {html.escape(r.returned_to_utc)}"
            if r.ai_changes_excerpt:
                line += "<br><i>Changes:</i> " + highlight_html_text(r.ai_changes_excerpt, q)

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
            highlight_html_text("\n".join(rel_lines), q)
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

    def _launch_worker(self, worker: ScanWorker, label: str) -> None:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            QMessageBox.information(self, "Job In Progress", "Wait for or cancel the current scan job first.")
            return
        self._scan_worker = worker
        self.act_cancel.setEnabled(True)
        worker.progress.connect(lambda msg: self.statusBar().showMessage(msg))
        worker.finished_summary.connect(self._on_scan_finished)
        worker.failed.connect(self._on_scan_failed)
        self.statusBar().showMessage(label)
        worker.start()

    def start_scan(self, *, deep: bool = False, no_ai: bool = False) -> None:
        if self.catalog_dir is None:
            return
        worker = ScanWorker(
            self.catalog_dir,
            mode="scan",
            deep=deep,
            no_ai=no_ai,
            session_api_key=self._active_session_key(),
            parent=self,
        )
        self._launch_worker(worker, "Running deep scan…" if deep else "Scanning catalog…")

    def start_update_selected(self) -> None:
        if self.catalog_dir is None:
            return
        ids = self._selected_entry_ids()
        if not ids:
            QMessageBox.information(self, "No Selection", "Select one or more rows first.")
            return
        worker = ScanWorker(
            self.catalog_dir,
            mode="update_selected",
            entry_ids=ids,
            session_api_key=self._active_session_key(),
            parent=self,
        )
        self._launch_worker(worker, f"Updating {len(ids)} selected file(s)…")

    def start_regenerate_selected(self) -> None:
        if self.catalog_dir is None:
            return
        ids = self._selected_entry_ids()
        if not ids:
            QMessageBox.information(self, "No Selection", "Select one or more rows first.")
            return
        worker = ScanWorker(
            self.catalog_dir,
            mode="regenerate_ai",
            entry_ids=ids,
            session_api_key=self._active_session_key(),
            parent=self,
        )
        self._launch_worker(worker, f"Regenerating AI descriptions for {len(ids)} file(s)…")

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
            self.statusBar().showMessage("Cancelling background job…")

    def _on_scan_finished(self, summary: ScanSummary) -> None:
        self._scan_worker = None
        self.act_cancel.setEnabled(False)
        if self.catalog_dir is not None:
            self.cfg = load_config(self.catalog_dir)
            self.resolved_sources = resolve_all_sources(self.catalog_dir, self.cfg)
            self._update_unresolved_banner()
            self.reload_from_db()

        if summary.fatal_error:
            QMessageBox.warning(self, "Scan Failed", summary.fatal_error)
            self.statusBar().showMessage(f"Scan failed: {summary.fatal_error}")
        elif summary.cancelled:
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
