"""Three-phase non-blocking scan engine: Inspect -> Up-Front Commit -> Incremental AI Enrichment."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from filecatalog.config import CatalogConfig, SourceConfig, atomic_write_json, load_config
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import (
    CatalogRepository,
    EntryRecord,
    RevisionRecord,
    root_fingerprint,
    utc_now_iso,
)
from filecatalog.paths import (
    extract_extension,
    fold_rel_path_key,
    normalize_abs_path,
    to_fs_path,
)
from filecatalog.scanner.lock import ScanLock, ScanLockError
from filecatalog.scanner.rules import ScanRules
from filecatalog.scanner.walker import (
    ObservedFile,
    ScanCancelled,
    WalkResult,
    inspect_single_file,
    walk_source,
)


def format_metadata_placeholder(
    rel_path_display: str,
    extension: str,
    size_bytes: Optional[int],
    mtime_ns: Optional[int],
    note_hint: Optional[str] = None,
) -> str:
    """Create a clear metadata-only placeholder description."""
    size_str = f"{size_bytes:,} bytes" if size_bytes is not None else "unknown size"
    if mtime_ns is not None:
        dt = datetime.fromtimestamp(mtime_ns / 1e9, tz=timezone.utc)
        mtime_str = dt.strftime("%Y-%m-%d %H:%M UTC")
    else:
        mtime_str = "unknown modified time"
    ext_label = extension if extension != "<none>" else "no extension"
    base = f"Metadata placeholder for {rel_path_display} ({ext_label}, {size_str}, modified {mtime_str})."
    if note_hint:
        return f"{base} {note_hint}"
    return base


@dataclass
class ScanSummary:
    catalog_dir: str
    mode: str = "scan"
    started_utc: str = ""
    finished_utc: str = ""
    deep: bool = False
    no_ai: bool = False
    cancelled: bool = False
    fatal_error: Optional[str] = None
    added: int = 0
    edited: int = 0
    restored: int = 0
    renamed_case: int = 0
    missing: int = 0
    excluded: int = 0
    unchanged: int = 0
    locked_skipped: int = 0
    unstable_skipped: int = 0
    moves_auto_linked: int = 0
    moves_queued_review: int = 0
    ai_updated: int = 0
    ai_reused: int = 0
    ai_errors: int = 0
    warnings: list[str] = field(default_factory=list)
    exit_code: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog_dir": self.catalog_dir,
            "mode": self.mode,
            "started_utc": self.started_utc,
            "finished_utc": self.finished_utc,
            "deep": self.deep,
            "no_ai": self.no_ai,
            "cancelled": self.cancelled,
            "fatal_error": self.fatal_error,
            "added": self.added,
            "edited": self.edited,
            "restored": self.restored,
            "renamed_case": self.renamed_case,
            "missing": self.missing,
            "excluded": self.excluded,
            "unchanged": self.unchanged,
            "locked_skipped": self.locked_skipped,
            "unstable_skipped": self.unstable_skipped,
            "moves_auto_linked": self.moves_auto_linked,
            "moves_queued_review": self.moves_queued_review,
            "ai_updated": self.ai_updated,
            "ai_reused": self.ai_reused,
            "ai_errors": self.ai_errors,
            "warnings": self.warnings,
            "exit_code": self.exit_code,
        }


@dataclass
class PendingAIResult:
    description: str
    description_source: str  # 'ai', 'reused', or 'metadata'
    ai_provider: Optional[str] = None
    ai_model: Optional[str] = None
    ai_described_sha256: Optional[str] = None
    ai_settings_fp: Optional[str] = None
    ai_last_error: Optional[str] = None
    reused_from_entry_id: Optional[str] = None
    reused_from_rev_id: Optional[int] = None
    reused_from_path: Optional[str] = None
    reused_from_utc: Optional[str] = None
    ai_changes_excerpt: Optional[str] = None


@dataclass
class PreparedChange:
    """In-memory inspection result for one file before commit and incremental AI enrichment."""

    source_id: str
    observed: ObservedFile
    existing: Optional[EntryRecord]
    change_kind: str  # 'added', 'edited', 'restored', 'renamed_case', 'unchanged', 'locked', 'unstable'
    needs_ai: bool = False
    extracted_sample: Optional[str] = None
    image_jpeg_bytes: Optional[bytes] = None
    extraction_note: Optional[str] = None
    prior_sample: Optional[str] = None
    ai_result: Optional[PendingAIResult] = None
    committed_entry_id: Optional[str] = None


def _default_resolve_sources(
    catalog_dir: Path, cfg: CatalogConfig, conn=None
) -> dict[str, Optional[Path]]:
    """Resolve active source roots and persist auto-rebound relocations."""
    try:
        from filecatalog.scanner.relocation import (
            persist_auto_rebound_sources,
            resolve_all_sources,
        )

        resolved = resolve_all_sources(catalog_dir, cfg)
        persist_auto_rebound_sources(catalog_dir, cfg, resolved, conn=conn)
        out: dict[str, Optional[Path]] = {}
        for sid, res in resolved.items():
            out[sid] = res.resolved_path if res.is_healthy else None
        return out
    except ImportError:
        out = {}
        for src in cfg.active_sources():
            p = normalize_abs_path(src.confirmed_abs)
            out[src.source_id] = p if p.is_dir() else None
        return out


def _try_extract_evidence(
    abs_path: Path,
    rel_path_display: str,
    sample_chars: int,
    image_analysis: bool,
) -> tuple[Optional[str], Optional[bytes], Optional[str]]:
    """Invoke bounded evidence extraction when the AI extractor module is available."""
    try:
        from filecatalog.ai.extractor import extract_evidence

        ev = extract_evidence(
            abs_path,
            rel_path_display,
            sample_chars=sample_chars,
            image_analysis=image_analysis,
        )
        return ev.text_sample, ev.image_jpeg_bytes, ev.limitation_note
    except ImportError:
        return None, None, None


def _try_run_ai_enrichment(
    cfg: CatalogConfig,
    repo: CatalogRepository,
    prepared_items: list[PreparedChange],
    *,
    session_api_key: Optional[str] = None,
    force_regenerate: bool = False,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    on_item_done: Optional[Callable[[PreparedChange], None]] = None,
    summary: ScanSummary,
) -> None:
    """Run AI enrichment (or description reuse) lock-free, invoking on_item_done after each item."""
    targets = [p for p in prepared_items if p.needs_ai]
    if not targets:
        return

    try:
        from filecatalog.ai.fingerprint import compute_settings_fingerprint
        from filecatalog.ai.prompts import (
            extract_changes_section,
            get_effective_instructions,
            strip_changes_section,
        )
        from filecatalog.ai.providers.base import (
            AIRequest,
            AITerminalError,
            get_provider,
        )
        from filecatalog.ai.secrets import resolve_api_key
    except ImportError:
        return

    if not cfg.model.strip():
        summary.warnings.append(
            "AI skipped: No model selected. Open Rules & AI to choose or enter a model ID."
        )
        return

    api_key = resolve_api_key(cfg.provider, session_key=session_api_key)
    effective_instructions = get_effective_instructions(cfg.instructions)
    settings_fp = compute_settings_fingerprint(
        provider=cfg.provider,
        model=cfg.model.strip(),
        effective_instructions=effective_instructions,
        sample_chars=cfg.sample_chars,
        image_analysis=cfg.image_analysis,
    )

    provider_client = None
    if api_key:
        provider_client = get_provider(cfg.provider, api_key)

    budget = 0 if force_regenerate else cfg.ai_limit  # 0 == unlimited
    used_calls = 0
    stop_api_calls = False
    missing_key_warned = False

    for item in targets:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled("Scan cancelled during AI enrichment.")

        obs = item.observed

        # 1. Check description reuse first (if enabled and not explicit regeneration)
        if cfg.reuse_descriptions and not force_regenerate and obs.sha256:
            exclude_id = item.committed_entry_id or (item.existing.entry_id if item.existing else None)
            reused = repo.find_reusable_description(
                obs.sha256,
                settings_fp,
                exclude_entry_id=exclude_id,
            )
            if reused is not None:
                clean_desc = strip_changes_section(reused["description"])
                item.ai_result = PendingAIResult(
                    description=clean_desc,
                    description_source="reused",
                    ai_provider=reused.get("ai_provider") or cfg.provider,
                    ai_model=reused.get("ai_model") or cfg.model.strip(),
                    ai_described_sha256=obs.sha256,
                    ai_settings_fp=settings_fp,
                    ai_last_error=None,
                    reused_from_entry_id=reused["entry_id"],
                    reused_from_rev_id=reused["rev_id"],
                    reused_from_path=reused["path"],
                    reused_from_utc=reused["observed_utc"],
                )
                summary.ai_reused += 1
                if on_item_done is not None:
                    on_item_done(item)
                continue

        if stop_api_calls:
            continue

        if not api_key or provider_client is None:
            if not missing_key_warned:
                summary.warnings.append(
                    f"AI skipped: No API key configured for provider '{cfg.provider}'."
                )
                missing_key_warned = True
            stop_api_calls = True
            continue

        if budget > 0 and used_calls >= budget:
            summary.warnings.append(
                f"AI budget limit ({budget}) reached; remaining files keep metadata or previous descriptions."
            )
            stop_api_calls = True
            continue

        if progress_cb is not None:
            progress_cb(f"AI describing {obs.rel_path_display}...")

        req = AIRequest(
            model=cfg.model.strip(),
            rel_path_display=obs.rel_path_display,
            extension=obs.extension,
            size_bytes=obs.size_bytes,
            mtime_ns=obs.mtime_ns,
            text_sample=item.extracted_sample,
            prior_sample=item.prior_sample,
            image_jpeg_bytes=item.image_jpeg_bytes if cfg.image_analysis else None,
            limitation_note=item.extraction_note,
            effective_instructions=effective_instructions,
        )

        try:
            text_out = provider_client.generate_description(req, cancel_event=cancel_event)
            used_calls += 1
            changes_excerpt = extract_changes_section(text_out) if item.prior_sample else None
            item.ai_result = PendingAIResult(
                description=text_out,
                description_source="ai",
                ai_provider=cfg.provider,
                ai_model=cfg.model.strip(),
                ai_described_sha256=obs.sha256,
                ai_settings_fp=settings_fp,
                ai_last_error=None,
                ai_changes_excerpt=changes_excerpt,
            )
            summary.ai_updated += 1
            if on_item_done is not None:
                on_item_done(item)
        except ScanCancelled:
            raise
        except AITerminalError as exc:
            err_msg = str(exc)
            summary.ai_errors += 1
            summary.warnings.append(f"AI error on {obs.rel_path_display}: {err_msg}")
            item.ai_result = PendingAIResult(
                description="",  # signals: preserve prior AI description or fallback to metadata
                description_source="metadata",
                ai_last_error=err_msg,
            )
            if on_item_done is not None:
                on_item_done(item)
            stop_api_calls = True
        except Exception as exc:
            err_msg = f"Unexpected AI error: {type(exc).__name__}"
            summary.ai_errors += 1
            summary.warnings.append(f"AI error on {obs.rel_path_display}: {err_msg}")
            item.ai_result = PendingAIResult(
                description="",
                description_source="metadata",
                ai_last_error=err_msg,
            )
            if on_item_done is not None:
                on_item_done(item)
            stop_api_calls = True


def _try_export_html(catalog_dir: Path) -> None:
    try:
        from filecatalog.export.html_builder import build_html_catalog

        build_html_catalog(catalog_dir)
    except ImportError:
        pass


def _write_last_run(catalog_dir: Path, summary: ScanSummary) -> None:
    try:
        atomic_write_json(Path(catalog_dir) / "last-run.json", summary.to_dict())
    except OSError:
        pass


class ScanEngine:
    """Executes full scans, Update Selected, and Regenerate AI jobs."""

    def __init__(self, catalog_dir: str | Path) -> None:
        self.catalog_dir = normalize_abs_path(catalog_dir)

    def run_scan(
        self,
        *,
        deep: bool = False,
        no_ai: bool = False,
        source_ids: Optional[Sequence[str]] = None,
        session_api_key: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        on_commit_cb: Optional[Callable[[], None]] = None,
        lock_timeout: float = 0.0,
        export_html: bool = True,
    ) -> ScanSummary:
        summary = ScanSummary(
            catalog_dir=str(self.catalog_dir),
            mode="scan",
            started_utc=utc_now_iso(),
            deep=deep,
            no_ai=no_ai,
        )

        try:
            cfg = load_config(self.catalog_dir)
        except Exception as exc:
            summary.fatal_error = str(exc)
            summary.finished_utc = utc_now_iso()
            summary.exit_code = 1
            _write_last_run(self.catalog_dir, summary)
            return summary

        try:
            lock = ScanLock(self.catalog_dir, timeout_seconds=lock_timeout)
            lock.acquire()
        except ScanLockError as exc:
            summary.fatal_error = str(exc)
            summary.finished_utc = utc_now_iso()
            summary.exit_code = 1
            _write_last_run(self.catalog_dir, summary)
            return summary

        conn = None
        committed_any = False
        try:
            conn = connect(self.catalog_dir)
            repo = CatalogRepository(conn)
            rules = ScanRules.from_config(cfg)

            # Resolve active sources (optionally filtered to specific source_ids)
            resolved_roots = _default_resolve_sources(self.catalog_dir, cfg, conn=conn)
            source_id_filter = set(source_ids) if source_ids is not None else None
            target_sources = [
                src
                for src in cfg.active_sources()
                if source_id_filter is None or src.source_id in source_id_filter
            ]

            # ---- PHASE 1: Inspect & Hash (Lock-Free) ----
            walk_results: dict[str, WalkResult] = {}
            existing_snapshots: dict[str, dict[str, EntryRecord]] = {}
            prepared_by_source: dict[str, list[PreparedChange]] = {}
            all_prepared: list[PreparedChange] = []

            for src in target_sources:
                if cancel_event is not None and cancel_event.is_set():
                    raise ScanCancelled("Scan cancelled before source traversal.")

                resolved = resolved_roots.get(src.source_id)
                if resolved is None:
                    summary.warnings.append(
                        f"Source '{src.label}' is unresolved or unavailable; skipped."
                    )
                    continue

                if progress_cb is not None:
                    progress_cb(f"Scanning {src.label}...")

                existing_map = repo.list_entries_by_source(src.source_id)
                existing_snapshots[src.source_id] = existing_map

                wres = walk_source(
                    source_id=src.source_id,
                    root_path=resolved,
                    catalog_dir=self.catalog_dir,
                    rules=rules,
                    existing_by_key=existing_map,
                    deep=deep,
                    cancel_event=cancel_event,
                    progress_cb=(
                        (lambda rel, cnt, lbl=src.label: progress_cb(f"[{lbl}] {rel} ({cnt})"))
                        if progress_cb
                        else None
                    ),
                )
                walk_results[src.source_id] = wres
                summary.warnings.extend(wres.warnings)

                if wres.cancelled:
                    raise ScanCancelled("Scan cancelled during traversal.")

                src_prepared: list[PreparedChange] = []
                for rel_key, obs in wres.observed.items():
                    if cancel_event is not None and cancel_event.is_set():
                        raise ScanCancelled("Scan cancelled during evidence extraction.")

                    existing = existing_map.get(rel_key)
                    if obs.locked:
                        src_prepared.append(
                            PreparedChange(
                                source_id=src.source_id,
                                observed=obs,
                                existing=existing,
                                change_kind="locked",
                                needs_ai=False,
                            )
                        )
                        continue
                    if obs.unstable:
                        src_prepared.append(
                            PreparedChange(
                                source_id=src.source_id,
                                observed=obs,
                                existing=existing,
                                change_kind="unstable",
                                needs_ai=False,
                            )
                        )
                        continue

                    if existing is None:
                        change_kind = "added"
                    elif existing.status != "present":
                        change_kind = "restored"
                    elif obs.sha256 != existing.sha256:
                        change_kind = "edited"
                    elif obs.rel_path_display != existing.rel_path_display:
                        change_kind = "renamed_case"
                    else:
                        change_kind = "unchanged"

                    # Determine whether AI enrichment & evidence extraction is needed
                    needs_ai = False
                    if not no_ai:
                        if change_kind in ("added", "edited"):
                            needs_ai = True
                        elif change_kind == "restored" and (
                            existing is None
                            or existing.description_source == "metadata"
                            or obs.sha256 != existing.ai_described_sha256
                        ):
                            needs_ai = True
                        elif (
                            change_kind in ("unchanged", "renamed_case")
                            and existing is not None
                            and existing.description_source == "metadata"
                        ):
                            needs_ai = True

                    extracted_sample: Optional[str] = None
                    image_bytes: Optional[bytes] = None
                    extraction_note: Optional[str] = None
                    prior_sample: Optional[str] = None

                    if needs_ai or change_kind in ("added", "edited"):
                        extracted_sample, image_bytes, extraction_note = _try_extract_evidence(
                            obs.abs_path,
                            obs.rel_path_display,
                            cfg.sample_chars,
                            cfg.image_analysis,
                        )
                        if change_kind == "edited" and existing is not None:
                            prior_sample = existing.current_sample

                    pc = PreparedChange(
                        source_id=src.source_id,
                        observed=obs,
                        existing=existing,
                        change_kind=change_kind,
                        needs_ai=needs_ai,
                        extracted_sample=extracted_sample,
                        image_jpeg_bytes=image_bytes,
                        extraction_note=extraction_note,
                        prior_sample=prior_sample,
                    )
                    src_prepared.append(pc)
                    all_prepared.append(pc)

                prepared_by_source[src.source_id] = src_prepared

            if cancel_event is not None and cancel_event.is_set():
                raise ScanCancelled("Scan cancelled before commit.")

            # ---- PHASE 2: Up-Front Commit of Discovered Files & Structural Changes ----
            commit_utc = utc_now_iso()
            touched_entry_ids: set[str] = set()

            with immediate_transaction(conn):
                # 2a. Move detection before inserting brand-new additions
                auto_linked_new_keys: set[tuple[str, str]] = set()
                auto_linked_orig_ids: set[str] = set()
                pending_review_pairs: list[dict[str, Any]] = []

                try:
                    from filecatalog.moves.detector import detect_moves_for_commit

                    move_outcome = detect_moves_for_commit(
                        conn=conn,
                        repo=repo,
                        cfg=cfg,
                        walk_results=walk_results,
                        prepared_by_source=prepared_by_source,
                        existing_snapshots=existing_snapshots,
                        rules=rules,
                        commit_utc=commit_utc,
                    )
                    auto_linked_new_keys = move_outcome.auto_linked_new_keys
                    auto_linked_orig_ids = move_outcome.auto_linked_orig_ids
                    pending_review_pairs = move_outcome.deferred_review_pairs
                    touched_entry_ids.update(move_outcome.touched_entry_ids)
                    summary.moves_auto_linked += move_outcome.auto_linked_count
                    summary.moves_queued_review += move_outcome.queued_review_count
                except ImportError:
                    pass

                # 2b. Apply observed files (metadata/placeholders committed immediately)
                newly_created_entry_ids: dict[tuple[str, str], str] = {}

                for src_id, items in prepared_by_source.items():
                    for pc in items:
                        obs = pc.observed
                        if (src_id, obs.rel_path_key) in auto_linked_new_keys:
                            moved_entry = repo.get_entry_by_path(src_id, obs.rel_path_display)
                            if moved_entry is not None:
                                pc.committed_entry_id = moved_entry.entry_id
                                if not no_ai and (
                                    moved_entry.description_source == "metadata"
                                    or (obs.sha256 and obs.sha256 != moved_entry.ai_described_sha256)
                                ):
                                    pc.needs_ai = True
                                    if (
                                        obs.sha256
                                        and moved_entry.ai_described_sha256
                                        and obs.sha256 != moved_entry.ai_described_sha256
                                    ):
                                        pc.prior_sample = moved_entry.prior_sample
                                else:
                                    pc.needs_ai = False
                            else:
                                pc.needs_ai = False
                            continue

                        if pc.change_kind == "locked":
                            summary.locked_skipped += 1
                            if pc.existing is not None:
                                conn.execute(
                                    "UPDATE entries SET last_warning = ? WHERE entry_id = ?",
                                    (obs.warning, pc.existing.entry_id),
                                )
                                touched_entry_ids.add(pc.existing.entry_id)
                            continue

                        if pc.change_kind == "unstable":
                            summary.unstable_skipped += 1
                            if pc.existing is not None:
                                conn.execute(
                                    "UPDATE entries SET last_warning = ? WHERE entry_id = ?",
                                    (obs.warning, pc.existing.entry_id),
                                )
                                touched_entry_ids.add(pc.existing.entry_id)
                            continue

                        if pc.change_kind == "added":
                            entry = self._build_new_entry(pc, commit_utc)
                            repo.upsert_entry(entry)
                            repo.add_revision(
                                RevisionRecord(
                                    rev_id=None,
                                    entry_id=entry.entry_id,
                                    observed_utc=commit_utc,
                                    event_type="added",
                                    observed_source_id=entry.source_id,
                                    observed_rel_path=entry.rel_path_display,
                                    status="present",
                                    sha256=entry.sha256,
                                    size_bytes=entry.size_bytes,
                                    mtime_ns=entry.mtime_ns,
                                    note=entry.note,
                                    description=entry.description,
                                    description_source=entry.description_source,
                                    ai_provider=entry.ai_provider,
                                    ai_model=entry.ai_model,
                                    ai_settings_fp=entry.ai_settings_fp,
                                    reused_from_path=entry.reused_from_path,
                                    reused_from_utc=None,
                                )
                            )
                            pc.committed_entry_id = entry.entry_id
                            newly_created_entry_ids[(src_id, obs.rel_path_key)] = entry.entry_id
                            touched_entry_ids.add(entry.entry_id)
                            summary.added += 1

                        elif pc.existing is not None:
                            # Refresh live row in case user edited note during Phase 1!
                            live = repo.get_entry(pc.existing.entry_id)
                            if live is None:
                                pc.needs_ai = False
                                continue
                            pc.committed_entry_id = live.entry_id

                            if pc.change_kind == "unchanged":
                                live.last_seen_utc = commit_utc
                                live.last_warning = None
                                if obs.ntfs_volume_serial is not None:
                                    live.ntfs_volume_serial = obs.ntfs_volume_serial
                                    live.ntfs_file_id = obs.ntfs_file_id
                                repo.upsert_entry(live)
                                summary.unchanged += 1

                            elif pc.change_kind == "renamed_case":
                                live.rel_path_display = obs.rel_path_display
                                live.extension = obs.extension
                                live.last_seen_utc = commit_utc
                                live.last_warning = None
                                repo.upsert_entry(live)
                                repo.add_revision(
                                    self._make_revision(live, commit_utc, "renamed_case", pc)
                                )
                                touched_entry_ids.add(live.entry_id)
                                summary.renamed_case += 1

                            elif pc.change_kind == "edited":
                                returned_to_utc = (
                                    repo.find_earliest_matching_revision_utc(live.entry_id, obs.sha256)
                                    if obs.sha256
                                    else None
                                )
                                live.prior_sample = live.current_sample
                                if pc.extracted_sample is not None:
                                    live.current_sample = pc.extracted_sample
                                live.rel_path_display = obs.rel_path_display
                                live.extension = obs.extension
                                live.status = "present"
                                live.sha256 = obs.sha256
                                live.size_bytes = obs.size_bytes
                                live.mtime_ns = obs.mtime_ns
                                live.ntfs_volume_serial = obs.ntfs_volume_serial
                                live.ntfs_file_id = obs.ntfs_file_id
                                live.last_seen_utc = commit_utc
                                live.last_warning = None
                                repo.upsert_entry(live)
                                rev = self._make_revision(live, commit_utc, "edited", pc)
                                rev.returned_to_utc = returned_to_utc
                                repo.add_revision(rev)
                                touched_entry_ids.add(live.entry_id)
                                summary.edited += 1

                            elif pc.change_kind == "restored":
                                live.rel_path_display = obs.rel_path_display
                                live.extension = obs.extension
                                live.status = "present"
                                if obs.sha256 != live.sha256:
                                    live.prior_sample = live.current_sample
                                    if pc.extracted_sample is not None:
                                        live.current_sample = pc.extracted_sample
                                live.sha256 = obs.sha256
                                live.size_bytes = obs.size_bytes
                                live.mtime_ns = obs.mtime_ns
                                live.ntfs_volume_serial = obs.ntfs_volume_serial
                                live.ntfs_file_id = obs.ntfs_file_id
                                live.last_seen_utc = commit_utc
                                live.last_warning = None
                                repo.upsert_entry(live)
                                repo.add_revision(
                                    self._make_revision(live, commit_utc, "restored", pc)
                                )
                                touched_entry_ids.add(live.entry_id)
                                summary.restored += 1

                # 2c. Mark unvisited records missing/excluded ONLY for cleanly traversed sources
                for src in target_sources:
                    wres = walk_results.get(src.source_id)
                    if wres is None:
                        continue
                    root_fp = root_fingerprint(str(wres.root_path))
                    if not wres.completed_cleanly:
                        repo.upsert_scan_source(
                            src.source_id,
                            last_full_scan_utc=commit_utc,
                            completed_cleanly=False,
                            root_fp=root_fp,
                        )
                        continue

                    existing_map = existing_snapshots.get(src.source_id, {})
                    for rel_key, old_entry in existing_map.items():
                        if rel_key in wres.visited_keys:
                            continue
                        if old_entry.entry_id in auto_linked_orig_ids:
                            continue
                        live = repo.get_entry(old_entry.entry_id)
                        if live is None:
                            continue

                        if not rules.is_file_included(live.rel_path_display):
                            target_status = "excluded"
                            event_type = "excluded"
                        else:
                            target_status = "missing"
                            event_type = "missing"

                        if live.status != target_status:
                            live.status = target_status
                            repo.upsert_entry(live)
                            repo.add_revision(
                                RevisionRecord(
                                    rev_id=None,
                                    entry_id=live.entry_id,
                                    observed_utc=commit_utc,
                                    event_type=event_type,
                                    observed_source_id=live.source_id,
                                    observed_rel_path=live.rel_path_display,
                                    status=target_status,
                                    sha256=live.sha256,
                                    size_bytes=live.size_bytes,
                                    mtime_ns=live.mtime_ns,
                                    note=live.note,
                                    description=live.description,
                                    description_source=live.description_source,
                                    ai_provider=live.ai_provider,
                                    ai_model=live.ai_model,
                                    ai_settings_fp=live.ai_settings_fp,
                                )
                            )
                            touched_entry_ids.add(live.entry_id)
                            if target_status == "missing":
                                summary.missing += 1
                            else:
                                summary.excluded += 1

                    repo.upsert_scan_source(
                        src.source_id,
                        last_full_scan_utc=commit_utc,
                        completed_cleanly=True,
                        root_fp=root_fp,
                    )

                # 2d. Insert any deferred move review rows now that new entries exist in DB
                if pending_review_pairs:
                    try:
                        from filecatalog.moves.detector import insert_deferred_reviews

                        inserted = insert_deferred_reviews(
                            conn=conn,
                            deferred_pairs=pending_review_pairs,
                            newly_created_entry_ids=newly_created_entry_ids,
                            commit_utc=commit_utc,
                        )
                        summary.moves_queued_review += inserted
                    except ImportError:
                        pass

                # 2e. Sync FTS5 for all modified entries
                for eid in touched_entry_ids:
                    repo.sync_fts_entry(eid)

            if touched_entry_ids:
                committed_any = True
                if on_commit_cb is not None:
                    on_commit_cb()

            # ---- PHASE 3: Incremental AI Enrichment (Lock-Free HTTP + Per-Item Commit) ----
            if not no_ai:
                def _on_ai_item(item: PreparedChange) -> None:
                    nonlocal committed_any
                    if self._commit_ai_item(conn, repo, item):
                        committed_any = True
                        if on_commit_cb is not None:
                            on_commit_cb()

                _try_run_ai_enrichment(
                    cfg,
                    repo,
                    all_prepared,
                    session_api_key=session_api_key,
                    force_regenerate=False,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                    on_item_done=_on_ai_item,
                    summary=summary,
                )

            if export_html:
                _try_export_html(self.catalog_dir)

            summary.finished_utc = utc_now_iso()
            summary.exit_code = 2 if summary.warnings else 0
            _write_last_run(self.catalog_dir, summary)
            return summary

        except ScanCancelled:
            if export_html and committed_any:
                _try_export_html(self.catalog_dir)
            summary.cancelled = True
            summary.finished_utc = utc_now_iso()
            summary.exit_code = 130
            _write_last_run(self.catalog_dir, summary)
            return summary
        except Exception as exc:
            summary.fatal_error = str(exc)
            summary.finished_utc = utc_now_iso()
            summary.exit_code = 1
            _write_last_run(self.catalog_dir, summary)
            return summary
        finally:
            if conn is not None:
                conn.close()
            lock.release()

    def update_selected(
        self,
        entry_ids: Sequence[str],
        *,
        deep: bool = False,
        no_ai: bool = False,
        session_api_key: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        on_commit_cb: Optional[Callable[[], None]] = None,
        export_html: bool = True,
    ) -> ScanSummary:
        """Recheck only the captured entry_ids against disk; never alter scan_sources."""
        summary = ScanSummary(
            catalog_dir=str(self.catalog_dir),
            mode="update_selected",
            started_utc=utc_now_iso(),
            deep=deep,
            no_ai=no_ai,
        )
        cfg = load_config(self.catalog_dir)
        rules = ScanRules.from_config(cfg)
        resolved_roots = _default_resolve_sources(self.catalog_dir, cfg)

        with ScanLock(self.catalog_dir, timeout_seconds=2.0):
            conn = connect(self.catalog_dir)
            committed_any = False
            try:
                repo = CatalogRepository(conn)
                prepared: list[PreparedChange] = []
                missing_ids: list[str] = []
                excluded_ids: list[str] = []

                for eid in entry_ids:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ScanCancelled("Cancelled.")
                    entry = repo.get_entry(eid)
                    if entry is None:
                        continue
                    root = resolved_roots.get(entry.source_id)
                    if root is None:
                        summary.warnings.append(
                            f"Source unavailable for {entry.rel_path_display}; skipped."
                        )
                        continue
                    abs_path = root / Path(*entry.rel_path_display.split("/"))
                    if not Path(to_fs_path(abs_path)).exists():
                        if not rules.is_file_included(entry.rel_path_display):
                            excluded_ids.append(eid)
                        else:
                            missing_ids.append(eid)
                        continue
                    if not rules.is_file_included(entry.rel_path_display):
                        excluded_ids.append(eid)
                        continue

                    obs = inspect_single_file(
                        source_id=entry.source_id,
                        root_path=root,
                        abs_path=abs_path,
                        rel_path_display=entry.rel_path_display,
                        existing=entry,
                        deep=deep,
                        cancel_event=cancel_event,
                    )
                    if obs.warning:
                        summary.warnings.append(f"{entry.rel_path_display}: {obs.warning}")

                    if obs.locked:
                        change_kind = "locked"
                        needs_ai = False
                    elif obs.unstable:
                        change_kind = "unstable"
                        needs_ai = False
                    elif entry.status != "present":
                        change_kind = "restored"
                        needs_ai = not no_ai and (
                            entry.description_source == "metadata"
                            or obs.sha256 != entry.ai_described_sha256
                        )
                    elif obs.sha256 != entry.sha256:
                        change_kind = "edited"
                        needs_ai = not no_ai
                    else:
                        change_kind = "unchanged"
                        needs_ai = not no_ai and entry.description_source == "metadata"

                    sample, img, note = (None, None, None)
                    prior = None
                    if needs_ai or change_kind == "edited":
                        sample, img, note = _try_extract_evidence(
                            abs_path, entry.rel_path_display, cfg.sample_chars, cfg.image_analysis
                        )
                        if change_kind == "edited":
                            prior = entry.current_sample

                    prepared.append(
                        PreparedChange(
                            source_id=entry.source_id,
                            observed=obs,
                            existing=entry,
                            change_kind=change_kind,
                            needs_ai=needs_ai,
                            extracted_sample=sample,
                            image_jpeg_bytes=img,
                            extraction_note=note,
                            prior_sample=prior,
                            committed_entry_id=entry.entry_id,
                        )
                    )

                if cancel_event is not None and cancel_event.is_set():
                    raise ScanCancelled("Cancelled before commit.")

                # Commit observed filesystem metadata/status changes up front
                commit_utc = utc_now_iso()
                touched: set[str] = set()
                with immediate_transaction(conn):
                    for pc in prepared:
                        if pc.existing is None:
                            continue
                        live = repo.get_entry(pc.existing.entry_id)
                        if live is None:
                            pc.needs_ai = False
                            continue
                        pc.committed_entry_id = live.entry_id
                        obs = pc.observed
                        if pc.change_kind in ("locked", "unstable"):
                            conn.execute(
                                "UPDATE entries SET last_warning = ? WHERE entry_id = ?",
                                (obs.warning, live.entry_id),
                            )
                            touched.add(live.entry_id)
                            if pc.change_kind == "locked":
                                summary.locked_skipped += 1
                            else:
                                summary.unstable_skipped += 1
                            continue
                        if pc.change_kind == "edited":
                            returned_to_utc = (
                                repo.find_earliest_matching_revision_utc(live.entry_id, obs.sha256)
                                if obs.sha256
                                else None
                            )
                            live.prior_sample = live.current_sample
                            if pc.extracted_sample is not None:
                                live.current_sample = pc.extracted_sample
                            live.status = "present"
                            live.sha256 = obs.sha256
                            live.size_bytes = obs.size_bytes
                            live.mtime_ns = obs.mtime_ns
                            live.last_seen_utc = commit_utc
                            live.last_warning = None
                            repo.upsert_entry(live)
                            rev = self._make_revision(live, commit_utc, "edited", pc)
                            rev.returned_to_utc = returned_to_utc
                            repo.add_revision(rev)
                            touched.add(live.entry_id)
                            summary.edited += 1
                        elif pc.change_kind == "restored":
                            live.status = "present"
                            live.sha256 = obs.sha256
                            live.size_bytes = obs.size_bytes
                            live.mtime_ns = obs.mtime_ns
                            live.last_seen_utc = commit_utc
                            live.last_warning = None
                            repo.upsert_entry(live)
                            repo.add_revision(self._make_revision(live, commit_utc, "restored", pc))
                            touched.add(live.entry_id)
                            summary.restored += 1
                        else:
                            live.last_seen_utc = commit_utc
                            live.last_warning = None
                            repo.upsert_entry(live)
                            summary.unchanged += 1

                    for eid, target_status in (
                        [(i, "missing") for i in missing_ids]
                        + [(i, "excluded") for i in excluded_ids]
                    ):
                        live = repo.get_entry(eid)
                        if live and live.status != target_status:
                            live.status = target_status
                            repo.upsert_entry(live)
                            repo.add_revision(
                                RevisionRecord(
                                    rev_id=None,
                                    entry_id=live.entry_id,
                                    observed_utc=commit_utc,
                                    event_type=target_status,
                                    observed_source_id=live.source_id,
                                    observed_rel_path=live.rel_path_display,
                                    status=target_status,
                                    sha256=live.sha256,
                                    size_bytes=live.size_bytes,
                                    mtime_ns=live.mtime_ns,
                                    note=live.note,
                                    description=live.description,
                                    description_source=live.description_source,
                                    ai_provider=live.ai_provider,
                                    ai_model=live.ai_model,
                                    ai_settings_fp=live.ai_settings_fp,
                                )
                            )
                            touched.add(live.entry_id)
                            if target_status == "missing":
                                summary.missing += 1
                            else:
                                summary.excluded += 1

                    for eid in touched:
                        repo.sync_fts_entry(eid)

                if touched:
                    committed_any = True
                    if on_commit_cb is not None:
                        on_commit_cb()

                if not no_ai:
                    def _on_ai_item(item: PreparedChange) -> None:
                        nonlocal committed_any
                        if self._commit_ai_item(conn, repo, item):
                            committed_any = True
                            if on_commit_cb is not None:
                                on_commit_cb()

                    _try_run_ai_enrichment(
                        cfg,
                        repo,
                        prepared,
                        session_api_key=session_api_key,
                        force_regenerate=False,
                        cancel_event=cancel_event,
                        progress_cb=progress_cb,
                        on_item_done=_on_ai_item,
                        summary=summary,
                    )

                if export_html:
                    _try_export_html(self.catalog_dir)

                summary.finished_utc = utc_now_iso()
                summary.exit_code = 2 if summary.warnings else 0
                return summary
            except ScanCancelled:
                if export_html and committed_any:
                    _try_export_html(self.catalog_dir)
                summary.cancelled = True
                summary.finished_utc = utc_now_iso()
                summary.exit_code = 130
                return summary
            finally:
                conn.close()

    def regenerate_ai(
        self,
        entry_ids: Optional[Sequence[str]] = None,
        *,
        session_api_key: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        on_commit_cb: Optional[Callable[[], None]] = None,
        export_html: bool = True,
    ) -> ScanSummary:
        """Force fresh AI calls for eligible present entries, bypassing ai_limit and reuse."""
        summary = ScanSummary(
            catalog_dir=str(self.catalog_dir),
            mode="regenerate_ai",
            started_utc=utc_now_iso(),
        )
        cfg = load_config(self.catalog_dir)
        resolved_roots = _default_resolve_sources(self.catalog_dir, cfg)

        with ScanLock(self.catalog_dir, timeout_seconds=2.0):
            conn = connect(self.catalog_dir)
            committed_any = False
            try:
                repo = CatalogRepository(conn)
                if entry_ids is None:
                    entries = repo.list_entries(status="present")
                else:
                    entries = [
                        e
                        for eid in entry_ids
                        if (e := repo.get_entry(eid)) is not None and e.status == "present"
                    ]

                prepared: list[PreparedChange] = []
                for entry in entries:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ScanCancelled("Cancelled.")
                    root = resolved_roots.get(entry.source_id)
                    if root is None:
                        continue
                    abs_path = root / Path(*entry.rel_path_display.split("/"))
                    if not Path(to_fs_path(abs_path)).is_file():
                        continue
                    sample, img, note = _try_extract_evidence(
                        abs_path, entry.rel_path_display, cfg.sample_chars, cfg.image_analysis
                    )
                    obs = ObservedFile(
                        source_id=entry.source_id,
                        abs_path=abs_path,
                        rel_path_display=entry.rel_path_display,
                        rel_path_key=entry.rel_path_key,
                        extension=entry.extension,
                        size_bytes=entry.size_bytes or 0,
                        mtime_ns=entry.mtime_ns or 0,
                        ntfs_volume_serial=entry.ntfs_volume_serial,
                        ntfs_file_id=entry.ntfs_file_id,
                        sha256=entry.sha256,
                    )
                    prepared.append(
                        PreparedChange(
                            source_id=entry.source_id,
                            observed=obs,
                            existing=entry,
                            change_kind="unchanged",
                            needs_ai=True,
                            extracted_sample=sample,
                            image_jpeg_bytes=img,
                            extraction_note=note,
                            prior_sample=None,
                            committed_entry_id=entry.entry_id,
                        )
                    )

                def _on_ai_item(item: PreparedChange) -> None:
                    nonlocal committed_any
                    if self._commit_ai_item(conn, repo, item, update_sample=True):
                        committed_any = True
                        if on_commit_cb is not None:
                            on_commit_cb()

                _try_run_ai_enrichment(
                    cfg,
                    repo,
                    prepared,
                    session_api_key=session_api_key,
                    force_regenerate=True,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                    on_item_done=_on_ai_item,
                    summary=summary,
                )

                if export_html:
                    _try_export_html(self.catalog_dir)

                summary.finished_utc = utc_now_iso()
                summary.exit_code = 2 if summary.warnings else 0
                return summary
            except ScanCancelled:
                if export_html and committed_any:
                    _try_export_html(self.catalog_dir)
                summary.cancelled = True
                summary.finished_utc = utc_now_iso()
                summary.exit_code = 130
                return summary
            finally:
                conn.close()

    def _commit_ai_item(
        self,
        conn,
        repo: CatalogRepository,
        pc: PreparedChange,
        *,
        update_sample: bool = False,
    ) -> bool:
        """Persist one completed AI result (or AI error) in a short SQLite transaction."""
        entry_id = pc.committed_entry_id or (pc.existing.entry_id if pc.existing else None)
        if not entry_id or pc.ai_result is None:
            return False

        ai_utc = utc_now_iso()
        with immediate_transaction(conn):
            live = repo.get_entry(entry_id)
            if live is None:
                return False
            if update_sample and pc.extracted_sample is not None:
                live.current_sample = pc.extracted_sample
            ai_changed = self._apply_ai_result(live, pc)
            repo.upsert_entry(live)
            if ai_changed:
                repo.add_revision(self._make_revision(live, ai_utc, "ai_updated", pc))
            repo.sync_fts_entry(live.entry_id)
        return True

    def _build_new_entry(self, pc: PreparedChange, commit_utc: str) -> EntryRecord:
        obs = pc.observed
        placeholder = format_metadata_placeholder(
            obs.rel_path_display, obs.extension, obs.size_bytes, obs.mtime_ns, pc.extraction_note
        )
        entry = EntryRecord(
            entry_id=uuid.uuid4().hex,
            source_id=pc.source_id,
            rel_path_key=obs.rel_path_key,
            rel_path_display=obs.rel_path_display,
            extension=obs.extension,
            status="present",
            sha256=obs.sha256,
            size_bytes=obs.size_bytes,
            mtime_ns=obs.mtime_ns,
            ntfs_volume_serial=obs.ntfs_volume_serial,
            ntfs_file_id=obs.ntfs_file_id,
            first_seen_utc=commit_utc,
            last_seen_utc=commit_utc,
            note="",
            description=placeholder,
            description_source="metadata",
            current_sample=pc.extracted_sample,
        )
        self._apply_ai_result(entry, pc)
        return entry

    def _apply_ai_result(self, entry: EntryRecord, pc: PreparedChange) -> bool:
        """Apply PendingAIResult to entry; preserves prior AI description on error."""
        res = pc.ai_result
        if res is None:
            return False
        if res.ai_last_error:
            entry.ai_last_error = res.ai_last_error
            if not entry.description:
                entry.description = format_metadata_placeholder(
                    entry.rel_path_display,
                    entry.extension,
                    entry.size_bytes,
                    entry.mtime_ns,
                    pc.extraction_note,
                )
                entry.description_source = "metadata"
            return False

        if res.description:
            entry.description = res.description
            entry.description_source = res.description_source
            entry.ai_provider = res.ai_provider
            entry.ai_model = res.ai_model
            entry.ai_described_sha256 = res.ai_described_sha256
            entry.ai_settings_fp = res.ai_settings_fp
            entry.ai_last_error = None
            entry.reused_from_entry_id = res.reused_from_entry_id
            entry.reused_from_rev_id = res.reused_from_rev_id
            entry.reused_from_path = res.reused_from_path
            return True
        return False

    def _make_revision(
        self, entry: EntryRecord, observed_utc: str, event_type: str, pc: PreparedChange
    ) -> RevisionRecord:
        ai_matches_hash = bool(entry.sha256 and entry.ai_described_sha256 == entry.sha256)
        return RevisionRecord(
            rev_id=None,
            entry_id=entry.entry_id,
            observed_utc=observed_utc,
            event_type=event_type,
            observed_source_id=entry.source_id,
            observed_rel_path=entry.rel_path_display,
            status=entry.status,
            sha256=entry.sha256,
            size_bytes=entry.size_bytes,
            mtime_ns=entry.mtime_ns,
            note=entry.note,
            description=entry.description,
            description_source=entry.description_source,
            ai_provider=entry.ai_provider,
            ai_model=entry.ai_model,
            ai_settings_fp=entry.ai_settings_fp if ai_matches_hash else None,
            reused_from_path=entry.reused_from_path,
            reused_from_utc=pc.ai_result.reused_from_utc if pc.ai_result else None,
            ai_changes_excerpt=pc.ai_result.ai_changes_excerpt if pc.ai_result else None,
        )
