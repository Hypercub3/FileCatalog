"""Move Reviews & Chained Undo dialog with background historical matching and bulk actions."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from filecatalog.config import CatalogConfig
from filecatalog.db.connection import connect
from filecatalog.moves.transactions import (
    BatchOutcome,
    bulk_approve_links,
    bulk_keep_separate,
    bulk_link_reviews,
    bulk_undo_links,
    list_journal_links,
    list_pending_reviews,
)
from filecatalog.ui.workers import HistoricalMatchWorker


class MovesDialog(QDialog):
    """Review pending move suggestions, search historical matches, approve, and undo links."""

    def __init__(
        self,
        catalog_dir: Path,
        cfg: CatalogConfig,
        *,
        auto_search_orig_ids: Optional[Sequence[str]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.catalog_dir = catalog_dir
        self.cfg = cfg
        self.changed = False
        self._hist_worker: Optional[HistoricalMatchWorker] = None

        self.setWindowTitle("Move Reviews & History")
        self.resize(860, 560)

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        layout.addWidget(self.tabs, 1)

        # ---- Tab 1: Pending Move Reviews ----
        tab_pending = QWidget(self)
        p_layout = QVBoxLayout(tab_pending)

        hist_bar = QHBoxLayout()
        self.find_hist_btn = QPushButton("Find Historical Matches", tab_pending)
        self.find_hist_btn.clicked.connect(lambda _checked=False: self._start_historical_search())
        self.cancel_hist_btn = QPushButton("Cancel Search", tab_pending)
        self.cancel_hist_btn.setEnabled(False)
        self.cancel_hist_btn.clicked.connect(self._cancel_historical_search)
        self.hist_progress = QProgressBar(tab_pending)
        self.hist_progress.setVisible(False)
        self.hist_status = QLabel("Pending move candidates require review before linking.", tab_pending)
        hist_bar.addWidget(self.find_hist_btn)
        hist_bar.addWidget(self.cancel_hist_btn)
        hist_bar.addWidget(self.hist_progress)
        hist_bar.addWidget(self.hist_status, 1)
        p_layout.addLayout(hist_bar)

        self.pending_table = QTableWidget(0, 5, tab_pending)
        self.pending_table.setHorizontalHeaderLabels(
            ["Kind", "Original (Absent)", "Destination (Present)", "Match Detail", "Review ID"]
        )
        self.pending_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.pending_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.pending_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.pending_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        p_layout.addWidget(self.pending_table, 1)

        p_btns = QHBoxLayout()
        self.link_sel_btn = QPushButton("Link Selected", tab_pending)
        self.link_sel_btn.clicked.connect(lambda: self._do_link(all_rows=False))
        self.link_all_btn = QPushButton("Link All", tab_pending)
        self.link_all_btn.clicked.connect(lambda: self._do_link(all_rows=True))
        self.sep_sel_btn = QPushButton("Keep Separate Selected", tab_pending)
        self.sep_sel_btn.clicked.connect(lambda: self._do_keep_separate(all_rows=False))
        self.sep_all_btn = QPushButton("Keep Separate All", tab_pending)
        self.sep_all_btn.clicked.connect(lambda: self._do_keep_separate(all_rows=True))
        for b in (self.link_sel_btn, self.link_all_btn, self.sep_sel_btn, self.sep_all_btn):
            p_btns.addWidget(b)
        p_layout.addLayout(p_btns)
        self.tabs.addTab(tab_pending, "Pending Reviews")

        # ---- Tab 2: Linked Moves & Chained Undo ----
        tab_journal = QWidget(self)
        j_layout = QVBoxLayout(tab_journal)

        j_top = QHBoxLayout()
        self.show_approved_cb = QCheckBox("Show Approved Links", tab_journal)
        self.show_approved_cb.toggled.connect(self._refresh_tables)
        j_top.addWidget(self.show_approved_cb)
        j_top.addStretch(1)
        j_layout.addLayout(j_top)

        self.journal_table = QTableWidget(0, 6, tab_journal)
        self.journal_table.setHorizontalHeaderLabels(
            ["Link ID", "Linked UTC", "Kind", "Original Path", "Current Path", "Approved"]
        )
        self.journal_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.journal_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.journal_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.journal_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        j_layout.addWidget(self.journal_table, 1)

        j_btns = QHBoxLayout()
        self.approve_sel_btn = QPushButton("Approve Selected", tab_journal)
        self.approve_sel_btn.clicked.connect(lambda: self._do_approve(all_rows=False))
        self.approve_all_btn = QPushButton("Approve All", tab_journal)
        self.approve_all_btn.clicked.connect(lambda: self._do_approve(all_rows=True))
        self.undo_sel_btn = QPushButton("Undo Selected", tab_journal)
        self.undo_sel_btn.clicked.connect(lambda: self._do_undo(all_rows=False))
        self.undo_all_btn = QPushButton("Undo All", tab_journal)
        self.undo_all_btn.clicked.connect(lambda: self._do_undo(all_rows=True))
        for b in (self.approve_sel_btn, self.approve_all_btn, self.undo_sel_btn, self.undo_all_btn):
            j_btns.addWidget(b)
        j_layout.addLayout(j_btns)
        self.tabs.addTab(tab_journal, "Linked Moves / Undo")

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_box.rejected.connect(self.accept)
        layout.addWidget(close_box)

        self._refresh_tables()
        if auto_search_orig_ids:
            self._start_historical_search(orig_entry_ids=list(auto_search_orig_ids))

    def _refresh_tables(self) -> None:
        conn = connect(self.catalog_dir)
        try:
            pending = list_pending_reviews(conn)
            links = list_journal_links(conn, include_approved=self.show_approved_cb.isChecked())
        finally:
            conn.close()

        self.pending_table.setRowCount(len(pending))
        for row, item in enumerate(pending):
            kind_lbl = (
                "Possible move or restored older version (historical)"
                if item["kind"] == "historical"
                else item["kind"]
            )
            vals = [
                kind_lbl,
                item["orig_path"],
                item["dest_path"],
                (item["matched_sha256"] or "")[:12],
                str(item["review_id"]),
            ]
            for col, text in enumerate(vals):
                tw = QTableWidgetItem(text)
                if col == 0:
                    tw.setData(Qt.ItemDataRole.UserRole, int(item["review_id"]))
                self.pending_table.setItem(row, col, tw)

        self.journal_table.setRowCount(len(links))
        for row, item in enumerate(links):
            vals = [
                str(item["link_id"]),
                str(item["linked_utc"]),
                str(item["kind"]),
                str(item.get("orig_path") or ""),
                str(item.get("current_path") or "(deleted)"),
                "Yes" if item["approved"] else "No",
            ]
            for col, text in enumerate(vals):
                tw = QTableWidgetItem(text)
                if col == 0:
                    tw.setData(Qt.ItemDataRole.UserRole, int(item["link_id"]))
                self.journal_table.setItem(row, col, tw)

        self.tabs.setTabText(0, f"Pending Reviews ({len(pending)})")
        self.tabs.setTabText(1, f"Linked Moves / Undo ({len(links)})")

    def _selected_ids(self, table: QTableWidget, *, all_rows: bool) -> list[int]:
        if all_rows:
            rows = list(range(table.rowCount()))
        else:
            rows = sorted({idx.row() for idx in table.selectionModel().selectedRows()})
        ids: list[int] = []
        for r in rows:
            it = table.item(r, 0)
            if it is not None:
                val = it.data(Qt.ItemDataRole.UserRole)
                if val is not None:
                    ids.append(int(val))
        return ids

    def _report_batch(self, title: str, batch: BatchOutcome) -> None:
        if batch.succeeded > 0:
            self.changed = True
        self._refresh_tables()
        if auto_search_orig_ids:
            self._start_historical_search(orig_entry_ids=list(auto_search_orig_ids))
        if batch.failed > 0:
            details = "\n".join(
                f"• #{r.item_id}: {r.message}" for r in batch.results if not r.ok
            )
            QMessageBox.warning(
                self,
                title,
                f"Succeeded: {batch.succeeded}, Failed: {batch.failed}\n\n{details}",
            )

    def _do_link(self, *, all_rows: bool) -> None:
        ids = self._selected_ids(self.pending_table, all_rows=all_rows)
        if not ids:
            return
        conn = connect(self.catalog_dir)
        try:
            batch = bulk_link_reviews(conn, ids, self.catalog_dir, self.cfg)
        finally:
            conn.close()
        self._report_batch("Link Moves", batch)

    def _do_keep_separate(self, *, all_rows: bool) -> None:
        ids = self._selected_ids(self.pending_table, all_rows=all_rows)
        if not ids:
            return
        conn = connect(self.catalog_dir)
        try:
            batch = bulk_keep_separate(conn, ids)
        finally:
            conn.close()
        self._report_batch("Keep Separate", batch)

    def _do_approve(self, *, all_rows: bool) -> None:
        ids = self._selected_ids(self.journal_table, all_rows=all_rows)
        if not ids:
            return
        conn = connect(self.catalog_dir)
        try:
            batch = bulk_approve_links(conn, ids)
        finally:
            conn.close()
        self._report_batch("Approve Links", batch)

    def _do_undo(self, *, all_rows: bool) -> None:
        ids = self._selected_ids(self.journal_table, all_rows=all_rows)
        if not ids:
            return
        conn = connect(self.catalog_dir)
        try:
            batch = bulk_undo_links(conn, ids, self.catalog_dir, self.cfg)
        finally:
            conn.close()
        self._report_batch("Undo Moves", batch)

    def _start_historical_search(
        self, *, orig_entry_ids: Optional[Sequence[str]] = None
    ) -> None:
        if self._hist_worker is not None and self._hist_worker.isRunning():
            return
        self.find_hist_btn.setEnabled(False)
        self.cancel_hist_btn.setEnabled(True)
        self.hist_progress.setVisible(True)
        self.hist_progress.setRange(0, 0)
        if orig_entry_ids:
            self.hist_status.setText(
                f"Searching historical revision hashes for {len(orig_entry_ids)} selected missing file(s)…"
            )
        else:
            self.hist_status.setText("Searching historical revision hashes…")

        worker = HistoricalMatchWorker(
            self.catalog_dir,
            orig_entry_ids=orig_entry_ids,
            parent=self,
        )
        worker.progress.connect(self._on_hist_progress)
        worker.completed.connect(self._on_hist_done)
        worker.cancelled_sig.connect(self._on_hist_cancelled)
        worker.failed.connect(self._on_hist_failed)
        self._hist_worker = worker
        worker.start()

    def _cancel_historical_search(self) -> None:
        if self._hist_worker is not None:
            self._hist_worker.cancel()

    def _on_hist_progress(self, current: int, total: int) -> None:
        self.hist_progress.setRange(0, max(1, total))
        self.hist_progress.setValue(current)

    def _on_hist_done(self, matches: list) -> None:
        self.find_hist_btn.setEnabled(True)
        self.cancel_hist_btn.setEnabled(False)
        self.hist_progress.setVisible(False)
        self.hist_status.setText(f"Found {len(matches)} historical match candidate(s).")
        self._refresh_tables()
        if auto_search_orig_ids:
            self._start_historical_search(orig_entry_ids=list(auto_search_orig_ids))

    def _on_hist_cancelled(self) -> None:
        self.find_hist_btn.setEnabled(True)
        self.cancel_hist_btn.setEnabled(False)
        self.hist_progress.setVisible(False)
        self.hist_status.setText("Historical match search cancelled.")

    def _on_hist_failed(self, err: str) -> None:
        self.find_hist_btn.setEnabled(True)
        self.cancel_hist_btn.setEnabled(False)
        self.hist_progress.setVisible(False)
        self.hist_status.setText(f"Historical match error: {err}")

    def closeEvent(self, event) -> None:
        if self._hist_worker is not None and self._hist_worker.isRunning():
            self._hist_worker.cancel()
            self._hist_worker.wait(1000)
        super().closeEvent(event)
