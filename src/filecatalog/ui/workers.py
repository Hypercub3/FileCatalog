"""QThread background workers with cooperative cancellation for non-blocking UI."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional, Sequence

from PySide6.QtCore import QThread, Signal

from filecatalog.ai.discovery import ModelDiscoveryResult, fetch_and_cache_models
from filecatalog.config import load_config
from filecatalog.db.connection import connect
from filecatalog.export.html_builder import build_html_catalog
from filecatalog.moves.historical import find_historical_matches
from filecatalog.scanner.engine import ScanEngine, ScanSummary
from filecatalog.scanner.walker import ScanCancelled


class ScanWorker(QThread):
    """Runs full scan, update_selected, or regenerate_ai off the UI thread."""

    progress = Signal(str)
    catalog_updated = Signal()
    finished_summary = Signal(object)  # ScanSummary
    failed = Signal(str)

    def __init__(
        self,
        catalog_dir: str | Path,
        *,
        mode: str = "scan",  # 'scan', 'update_selected', 'regenerate_ai'
        deep: bool = False,
        no_ai: bool = False,
        entry_ids: Optional[Sequence[str]] = None,
        source_ids: Optional[Sequence[str]] = None,
        session_api_key: Optional[str] = None,
        export_html: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.catalog_dir = Path(catalog_dir)
        self.mode = mode
        self.deep = deep
        self.no_ai = no_ai
        self.entry_ids = list(entry_ids) if entry_ids is not None else None
        self.source_ids = list(source_ids) if source_ids is not None else None
        self.session_api_key = session_api_key
        self.export_html = export_html
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        engine = ScanEngine(self.catalog_dir)
        try:
            if self.mode == "update_selected":
                summary = engine.update_selected(
                    self.entry_ids or [],
                    deep=self.deep,
                    no_ai=self.no_ai,
                    session_api_key=self.session_api_key,
                    cancel_event=self.cancel_event,
                    progress_cb=self.progress.emit,
                    on_commit_cb=self.catalog_updated.emit,
                    export_html=self.export_html,
                )
            elif self.mode == "regenerate_ai":
                summary = engine.regenerate_ai(
                    self.entry_ids,
                    session_api_key=self.session_api_key,
                    cancel_event=self.cancel_event,
                    progress_cb=self.progress.emit,
                    on_commit_cb=self.catalog_updated.emit,
                    export_html=self.export_html,
                )
            else:
                summary = engine.run_scan(
                    deep=self.deep,
                    no_ai=self.no_ai,
                    source_ids=self.source_ids,
                    session_api_key=self.session_api_key,
                    cancel_event=self.cancel_event,
                    progress_cb=self.progress.emit,
                    on_commit_cb=self.catalog_updated.emit,
                    export_html=self.export_html,
                )
            self.finished_summary.emit(summary)
        except Exception as exc:
            self.failed.emit(str(exc))


class ModelDiscoveryWorker(QThread):
    """Fetches provider /models asynchronously with request_id to discard stale responses."""

    discovered = Signal(int, object)  # (request_id, ModelDiscoveryResult)
    failed = Signal(int, str)  # (request_id, error_message)

    def __init__(
        self,
        request_id: int,
        provider: str,
        api_key: Optional[str],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.request_id = request_id
        self.provider = provider
        self.api_key = api_key
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            res: ModelDiscoveryResult = fetch_and_cache_models(
                self.provider, self.api_key, cancel_event=self.cancel_event
            )
            if not self.cancel_event.is_set():
                self.discovered.emit(self.request_id, res)
        except ScanCancelled:
            pass
        except Exception as exc:
            if not self.cancel_event.is_set():
                self.failed.emit(self.request_id, str(exc))


class HistoricalMatchWorker(QThread):
    """Background worker for on-demand historical revision hash matching."""

    progress = Signal(int, int)
    completed = Signal(list)  # list[HistoricalMatch]
    cancelled_sig = Signal()
    failed = Signal(str)

    def __init__(
        self,
        catalog_dir: str | Path,
        *,
        orig_entry_ids: Optional[Sequence[str]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.catalog_dir = Path(catalog_dir)
        self.orig_entry_ids = list(orig_entry_ids) if orig_entry_ids is not None else None
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        conn = None
        try:
            cfg = load_config(self.catalog_dir)
            conn = connect(self.catalog_dir)
            matches = find_historical_matches(
                conn,
                cfg,
                orig_entry_ids=self.orig_entry_ids,
                cancel_event=self.cancel_event,
                progress_cb=self.progress.emit,
            )
            self.completed.emit(matches)
        except ScanCancelled:
            self.cancelled_sig.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if conn is not None:
                conn.close()


class HtmlExportWorker(QThread):
    """Background worker for debounced catalog.html regeneration."""

    exported = Signal(str)
    failed = Signal(str)

    def __init__(self, catalog_dir: str | Path, parent=None) -> None:
        super().__init__(parent)
        self.catalog_dir = Path(catalog_dir)

    def run(self) -> None:
        try:
            out = build_html_catalog(self.catalog_dir)
            self.exported.emit(str(out))
        except Exception as exc:
            self.failed.emit(str(exc))
