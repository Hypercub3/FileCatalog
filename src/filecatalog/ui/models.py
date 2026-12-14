"""Virtualized QAbstractTableModel for fast sorting and filtering of catalog entries."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

from filecatalog.db.repository import EntryRecord
from filecatalog.paths import natural_path_sort_key
from filecatalog.search import RelevanceResult

COLUMNS = ("Path", "Type", "Size", "Modified", "Status")
RELEVANCE_COLUMN = 5


def format_size(size_bytes: Optional[int]) -> str:
    if size_bytes is None:
        return "—"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def format_mtime(mtime_ns: Optional[int]) -> str:
    if mtime_ns is None:
        return "—"
    try:
        dt = datetime.fromtimestamp(mtime_ns / 1e9, tz=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except (OSError, OverflowError, ValueError):
        return "—"


def _entry_dir(rel_path: str) -> str:
    idx = rel_path.rfind("/")
    return "" if idx == -1 else rel_path[:idx]


class CatalogTableModel(QAbstractTableModel):
    """Virtual table model supporting folder, status, subfolder, search filtering and sorting."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._all_entries: list[EntryRecord] = []
        self._filtered: list[EntryRecord] = []
        self._source_labels: dict[str, str] = {}
        self._multi_source: bool = False

        self._filter_source_id: Optional[str] = None
        self._filter_folder: str = ""
        self._filter_status: str = "present"
        self._status_override: bool = False
        self._include_subfolders: bool = True
        self._search_ids: Optional[set[str]] = None
        self._search_active: bool = False
        self._search_scores: dict[str, RelevanceResult] = {}
        self._filter_extensions: Optional[set[str]] = None

        self._sort_col: int = 0
        self._sort_order: Qt.SortOrder = Qt.SortOrder.AscendingOrder

    def set_entries(
        self, entries: list[EntryRecord], source_labels: dict[str, str]
    ) -> None:
        self._all_entries = list(entries)
        self._source_labels = dict(source_labels)
        self._multi_source = len(source_labels) > 1
        self._rebuild()

    def set_filters(
        self,
        *,
        source_id: Optional[str] = None,
        folder: str = "",
        status: str = "present",
        include_subfolders: bool = True,
        search_ids: Optional[set[str]] = None,
        search_scores: Optional[dict[str, RelevanceResult]] = None,
        search_active: bool = False,
        status_override: bool = False,
        extensions: Optional[set[str]] = None,
    ) -> None:
        self._filter_source_id = source_id
        self._filter_folder = folder
        self._filter_status = status
        self._status_override = bool(status_override)
        self._include_subfolders = include_subfolders
        self._search_active = bool(search_active)
        self._search_scores = dict(search_scores) if search_scores else {}
        if search_ids is not None:
            self._search_ids = search_ids
        elif search_active and search_scores is not None:
            self._search_ids = set(search_scores.keys())
        else:
            self._search_ids = None
        self._filter_extensions = set(extensions) if extensions else None
        if not self._search_active and self._sort_col == RELEVANCE_COLUMN:
            self._sort_col = 0
            self._sort_order = Qt.SortOrder.AscendingOrder
        self._rebuild()

    @property
    def search_active(self) -> bool:
        return self._search_active

    @property
    def sort_column(self) -> int:
        return self._sort_col

    @property
    def sort_order(self) -> Qt.SortOrder:
        return self._sort_order

    def relevance_for(self, entry_id: str) -> Optional[RelevanceResult]:
        return self._search_scores.get(entry_id)

    def entry_at(self, row: int) -> Optional[EntryRecord]:
        if 0 <= row < len(self._filtered):
            return self._filtered[row]
        return None

    def row_for_entry_id(self, entry_id: str) -> int:
        for idx, e in enumerate(self._filtered):
            if e.entry_id == entry_id:
                return idx
        return -1

    def visible_entries(self) -> list[EntryRecord]:
        return list(self._filtered)

    def all_entries(self) -> list[EntryRecord]:
        return list(self._all_entries)

    def _rebuild(self) -> None:
        self.beginResetModel()
        out: list[EntryRecord] = []
        for e in self._all_entries:
            if not self._status_override and self._filter_status != "all" and e.status != self._filter_status:
                continue
            if self._search_ids is not None and e.entry_id not in self._search_ids:
                continue
            if self._filter_extensions is not None and e.extension not in self._filter_extensions:
                continue
            if self._filter_source_id is not None:
                if e.source_id != self._filter_source_id:
                    continue
                d = _entry_dir(e.rel_path_display)
                if self._filter_folder == "":
                    if not self._include_subfolders and d != "":
                        continue
                elif self._include_subfolders:
                    if d != self._filter_folder and not d.startswith(self._filter_folder + "/"):
                        continue
                else:
                    if d != self._filter_folder:
                        continue
            out.append(e)
        self._filtered = out
        self._apply_sort_inplace()
        self.endResetModel()

    def _apply_sort_inplace(self) -> None:
        reverse = self._sort_order == Qt.SortOrder.DescendingOrder
        col = self._sort_col
        if col == RELEVANCE_COLUMN and not self._search_active:
            col = 0

        if col == RELEVANCE_COLUMN:
            def _rel_key(e: EntryRecord) -> Any:
                rel = self._search_scores.get(e.entry_id)
                sc = rel.score if rel is not None else 0
                path_key = natural_path_sort_key(e.rel_path_key)
                return (-sc, path_key) if reverse else (sc, path_key)

            self._filtered.sort(key=_rel_key)
            return

        def _key(e: EntryRecord) -> Any:
            path_key = natural_path_sort_key(e.rel_path_key)
            if col == 0:
                return (path_key, e.source_id)
            if col == 1:
                return (e.extension, path_key)
            if col == 2:
                return (e.size_bytes if e.size_bytes is not None else -1, path_key)
            if col == 3:
                return (e.mtime_ns if e.mtime_ns is not None else -1, path_key)
            if col == 4:
                return (e.status, path_key)
            return path_key

        self._filtered.sort(key=_key, reverse=reverse)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._filtered)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(COLUMNS) + (1 if self._search_active else 0)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(COLUMNS):
                return COLUMNS[section]
            if self._search_active and section == RELEVANCE_COLUMN:
                return "Relevance"
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        col = index.column()
        if not (0 <= row < len(self._filtered)):
            return None
        e = self._filtered[row]

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                if self._multi_source and self._filter_source_id is None:
                    lbl = self._source_labels.get(e.source_id, e.source_id[:6])
                    return f"[{lbl}] {e.rel_path_display}"
                return e.rel_path_display
            if col == 1:
                return e.extension
            if col == 2:
                return format_size(e.size_bytes)
            if col == 3:
                return format_mtime(e.mtime_ns)
            if col == 4:
                return e.status
            if col == RELEVANCE_COLUMN and self._search_active:
                rel = self._search_scores.get(e.entry_id)
                return str(rel.score) if rel is not None else "0"
        elif role == Qt.ItemDataRole.TextAlignmentRole:
            if col == 2 or (col == RELEVANCE_COLUMN and self._search_active):
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        elif role == Qt.ItemDataRole.UserRole:
            return e.entry_id
        elif role == Qt.ItemDataRole.ToolTipRole:
            if col == RELEVANCE_COLUMN and self._search_active:
                rel = self._search_scores.get(e.entry_id)
                return rel.tooltip if rel is not None else ""
            if e.last_warning:
                return f"{e.rel_path_display}\nWarning: {e.last_warning}"
            return e.rel_path_display
        return None

    def sort(
        self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder
    ) -> None:
        self._sort_col = column
        self._sort_order = order
        self.layoutAboutToBeChanged.emit()
        self._apply_sort_inplace()
        self.layoutChanged.emit()
