"""Self-contained offline HTML catalog builder with strict XSS hardening."""

from __future__ import annotations

import html
import json
import os
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Optional
from urllib.parse import quote

from filecatalog.config import load_config, provider_display_name
from filecatalog.db.connection import connect
from filecatalog.db.repository import CatalogRepository, EntryRecord, utc_now_iso
from filecatalog.paths import atomic_replace, normalize_abs_path
from filecatalog.scanner.relocation import resolve_all_sources

_TEMPLATE_PATH = Path(__file__).with_name("template.html")


def safe_embed_json(data: Any) -> str:
    """Serialize JSON safely for embedding inside a <script type='application/json'> block.

    Escapes <, >, &, </script>, U+2028, and U+2029 so untrusted file names/notes/descriptions
    can never break out of the script tag or execute HTML/JS.
    """
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_provenance(entry: EntryRecord) -> str:
    if entry.description_source in ("ai", "reused"):
        prov = provider_display_name(entry.ai_provider) if entry.ai_provider else None
        parts = [p for p in (prov, entry.ai_model) if p]
        tag = " / ".join(parts) if parts else "AI"
        return f"{tag} (reused)" if entry.description_source == "reused" else tag
    return "Metadata only"


def _mtime_ns_to_iso(mtime_ns: Optional[int]) -> Optional[str]:
    if mtime_ns is None:
        return None
    try:
        return datetime.fromtimestamp(mtime_ns / 1e9, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _compute_file_href(catalog_dir: Path, target_abs: Path) -> str:
    """Prefer relative URL when on the same volume, falling back to file:/// URI."""
    try:
        rel = os.path.relpath(str(target_abs), str(catalog_dir)).replace("\\", "/")
        return "/".join(quote(seg) for seg in rel.split("/"))
    except ValueError:
        return target_abs.as_uri()


def build_html_catalog(
    catalog_dir: str | Path,
    *,
    entry_ids: Optional[Collection[str]] = None,
    output_path: Optional[str | Path] = None,
    title_override: Optional[str] = None,
) -> Path:
    """Rebuild <catalog_dir>/catalog.html (or a filtered report at output_path) atomically."""
    cat_abs = normalize_abs_path(catalog_dir)
    cfg = load_config(cat_abs)
    resolved_map = resolve_all_sources(cat_abs, cfg)
    out_path = normalize_abs_path(output_path) if output_path is not None else (cat_abs / "catalog.html")
    href_base_dir = out_path.parent
    id_filter: Optional[set[str]] = set(entry_ids) if entry_ids is not None else None
    page_title = (title_override or cfg.title).strip() or cfg.title

    conn = connect(cat_abs)
    try:
        repo = CatalogRepository(conn)
        entries = repo.list_entries()
        if id_filter is not None:
            entries = [e for e in entries if e.entry_id in id_filter]

        sources_payload: list[dict[str, Any]] = []
        source_roots: dict[str, Optional[Path]] = {}
        for src in cfg.sources:
            res = resolved_map.get(src.source_id)
            healthy = bool(src.active and res is not None and res.is_healthy and res.resolved_path is not None)
            source_roots[src.source_id] = res.resolved_path if healthy and res else None
            sources_payload.append(
                {
                    "source_id": src.source_id,
                    "label": src.label,
                    "active": src.active,
                    "healthy": healthy,
                }
            )

        related_by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
        seen_rel_pairs: set[tuple[str, str]] = set()
        entries_payload: list[dict[str, Any]] = []

        for e in entries:
            revs = repo.get_revisions(e.entry_id)
            rev_payload = [
                {
                    "rev_id": r.rev_id,
                    "observed_utc": r.observed_utc,
                    "event_type": r.event_type,
                    "observed_rel_path": r.observed_rel_path,
                    "status": r.status,
                    "move_from_path": r.move_from_path,
                    "move_to_path": r.move_to_path,
                    "returned_to_utc": r.returned_to_utc,
                    "ai_changes_excerpt": r.ai_changes_excerpt,
                }
                for r in revs
            ]

            history_search = " ".join(
                p
                for r in revs
                for p in (r.observed_rel_path, r.move_from_path or "", r.move_to_path or "", r.event_type)
                if p
            )

            root_p = source_roots.get(e.source_id)
            local_path: Optional[str] = None
            href: Optional[str] = None
            if root_p is not None and e.status == "present":
                full_p = root_p / Path(*e.rel_path_display.split("/"))
                local_path = str(full_p)
                href = _compute_file_href(href_base_dir, full_p)

            # Deduplicated related content by sha256
            if e.sha256:
                pair = (e.sha256, e.entry_id)
                if pair not in seen_rel_pairs:
                    seen_rel_pairs.add(pair)
                    related_by_hash[e.sha256].append(
                        {
                            "entry_id": e.entry_id,
                            "source_id": e.source_id,
                            "rel_path_display": e.rel_path_display,
                            "status": e.status,
                        }
                    )

            # NOTE: raw current_sample / prior_sample are deliberately excluded!
            entries_payload.append(
                {
                    "entry_id": e.entry_id,
                    "source_id": e.source_id,
                    "rel_path_display": e.rel_path_display,
                    "extension": e.extension,
                    "status": e.status,
                    "sha256": e.sha256,
                    "size_bytes": e.size_bytes,
                    "mtime_ns": e.mtime_ns,
                    "mtime_utc": _mtime_ns_to_iso(e.mtime_ns),
                    "first_seen_utc": e.first_seen_utc,
                    "last_seen_utc": e.last_seen_utc,
                    "note": e.note,
                    "description": e.description,
                    "description_source": e.description_source,
                    "provenance": _format_provenance(e),
                    "local_path": local_path,
                    "href": href,
                    "history_search": history_search,
                    "revisions": rev_payload,
                }
            )
    finally:
        conn.close()

    # Keep only hashes with >=2 distinct entries to keep HTML compact
    dedup_related = {h: items for h, items in related_by_hash.items() if len(items) > 1}

    payload = {
        "schema_version": 1,
        "title": page_title,
        "generated_utc": utc_now_iso(),
        "sources": sources_payload,
        "entries": entries_payload,
        "related": dedup_related,
    }

    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    page_html = template.replace("__PAGE_TITLE__", html.escape(page_title, quote=True)).replace(
        "__CATALOG_JSON__", safe_embed_json(payload)
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_html_", suffix=".html", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(page_html)
            fh.flush()
            os.fsync(fh.fileno())
        atomic_replace(tmp_name, str(out_path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return out_path
