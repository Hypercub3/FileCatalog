"""Formatting and export helpers for selected catalog entries (clipboard, CSV, JSON, HTML)."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from filecatalog.config import provider_display_name
from filecatalog.db.repository import EntryRecord, utc_now_iso
from filecatalog.export.html_builder import build_html_catalog
from filecatalog.ui.models import format_mtime, format_size


def _format_provenance(entry: EntryRecord) -> str:
    if entry.description_source in ("ai", "reused"):
        prov = provider_display_name(entry.ai_provider) if entry.ai_provider else None
        parts = [p for p in (prov, entry.ai_model) if p]
        tag = " / ".join(parts) if parts else "AI"
        return f"{tag} (reused)" if entry.description_source == "reused" else tag
    return "Metadata only"


def _clean_cell_markdown(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ").replace("|", "\\|").strip()


def _clean_cell_tsv(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").replace("\n", " ").strip()


def format_entries_markdown(
    entries: Sequence[EntryRecord],
    source_labels: Optional[Mapping[str, str]] = None,
) -> str:
    """Format selected entries as a Markdown table."""
    multi_src = bool(source_labels and len(source_labels) > 1)
    headers = ["Path", "Type", "Size", "Status", "Description", "Note"]
    if multi_src:
        headers.insert(0, "Source")

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for e in entries:
        row = [
            _clean_cell_markdown(e.rel_path_display),
            _clean_cell_markdown(e.extension),
            format_size(e.size_bytes),
            _clean_cell_markdown(e.status),
            _clean_cell_markdown(e.description),
            _clean_cell_markdown(e.note),
        ]
        if multi_src and source_labels is not None:
            row.insert(0, _clean_cell_markdown(source_labels.get(e.source_id, e.source_id[:6])))
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def format_entries_tsv(
    entries: Sequence[EntryRecord],
    source_labels: Optional[Mapping[str, str]] = None,
) -> str:
    """Format selected entries as tab-separated values for spreadsheet pasting."""
    multi_src = bool(source_labels and len(source_labels) > 1)
    headers = ["Path", "Type", "Size", "Modified", "Status", "SHA-256", "Description", "Note"]
    if multi_src:
        headers.insert(0, "Source")

    lines = ["\t".join(headers)]
    for e in entries:
        row = [
            _clean_cell_tsv(e.rel_path_display),
            _clean_cell_tsv(e.extension),
            format_size(e.size_bytes),
            format_mtime(e.mtime_ns),
            _clean_cell_tsv(e.status),
            _clean_cell_tsv(e.sha256 or ""),
            _clean_cell_tsv(e.description),
            _clean_cell_tsv(e.note),
        ]
        if multi_src and source_labels is not None:
            row.insert(0, _clean_cell_tsv(source_labels.get(e.source_id, e.source_id[:6])))
        lines.append("\t".join(row))
    return "\n".join(lines)


def _entry_export_dict(
    e: EntryRecord,
    source_labels: Mapping[str, str],
    resolved_paths: Mapping[str, Optional[Path]],
) -> dict[str, Any]:
    full_path = resolved_paths.get(e.entry_id)
    return {
        "entry_id": e.entry_id,
        "source_id": e.source_id,
        "source_label": source_labels.get(e.source_id, e.source_id[:6]),
        "rel_path_display": e.rel_path_display,
        "full_path": str(full_path) if full_path is not None else "",
        "extension": e.extension,
        "status": e.status,
        "size_bytes": e.size_bytes,
        "mtime_utc": format_mtime(e.mtime_ns),
        "first_seen_utc": e.first_seen_utc,
        "last_seen_utc": e.last_seen_utc,
        "sha256": e.sha256 or "",
        "provenance": _format_provenance(e),
        "description": e.description,
        "note": e.note,
    }


def export_entries_csv(
    out_path: str | Path,
    entries: Sequence[EntryRecord],
    source_labels: Mapping[str, str],
    resolved_paths: Mapping[str, Optional[Path]],
) -> Path:
    """Write selected entries to a UTF-8 CSV file (excluding raw extracted samples)."""
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "entry_id",
        "source_label",
        "rel_path_display",
        "full_path",
        "extension",
        "status",
        "size_bytes",
        "mtime_utc",
        "first_seen_utc",
        "last_seen_utc",
        "sha256",
        "provenance",
        "description",
        "note",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for e in entries:
        writer.writerow(_entry_export_dict(e, source_labels, resolved_paths))
    dest.write_text(buf.getvalue(), encoding="utf-8-sig", newline="")
    return dest


def export_entries_json(
    out_path: str | Path,
    entries: Sequence[EntryRecord],
    source_labels: Mapping[str, str],
    resolved_paths: Mapping[str, Optional[Path]],
    catalog_title: str = "",
) -> Path:
    """Write selected entries to a UTF-8 JSON file (excluding raw extracted samples)."""
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "catalog_title": catalog_title,
        "exported_utc": utc_now_iso(),
        "entry_count": len(entries),
        "entries": [_entry_export_dict(e, source_labels, resolved_paths) for e in entries],
    }
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dest


def export_entries_html(
    catalog_dir: str | Path,
    out_path: str | Path,
    entry_ids: Sequence[str],
    *,
    catalog_title: str = "",
) -> Path:
    """Export a standalone XSS-hardened offline HTML report for the selected entries."""
    suffix = f" ({len(entry_ids)} selected)"
    title_override = f"{catalog_title}{suffix}" if catalog_title else None
    return build_html_catalog(
        catalog_dir,
        entry_ids=list(entry_ids),
        output_path=Path(out_path),
        title_override=title_override,
    )
