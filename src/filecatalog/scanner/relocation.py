"""Multi-source root resolution, catalog relocation recovery, ambiguity detection, and repair."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from filecatalog.config import CatalogConfig, ConfigError, SourceConfig, save_config
from filecatalog.db.connection import immediate_transaction
from filecatalog.db.repository import CatalogRepository, root_fingerprint
from filecatalog.paths import (
    catalog_contains_or_equals_source,
    compute_relative_root,
    normalize_abs_path,
    paths_equal,
    paths_overlap,
    to_fs_path,
)


@dataclass
class ResolvedSource:
    source: SourceConfig
    state: str  # 'healthy', 'ambiguous', 'unavailable'
    resolved_path: Optional[Path]
    original_candidate: Path
    relative_candidate: Optional[Path]
    auto_rebound: bool = False
    reason: str = ""

    @property
    def is_healthy(self) -> bool:
        return self.state == "healthy" and self.resolved_path is not None


def _dir_exists(p: Optional[Path]) -> bool:
    if p is None:
        return False
    try:
        return os.path.isdir(to_fs_path(p))
    except OSError:
        return False


def resolve_source(catalog_dir: str | Path, src: SourceConfig) -> ResolvedSource:
    """Resolve one source against current catalog_dir following relocation rules."""
    cat_abs = normalize_abs_path(catalog_dir)
    orig_abs = normalize_abs_path(src.confirmed_abs)
    rel_cand: Optional[Path] = None
    if src.root_rel:
        rel_cand = normalize_abs_path(cat_abs / Path(*src.root_rel.split("/")))

    catalog_moved = bool(src.confirmed_catalog_dir) and not paths_equal(
        cat_abs, src.confirmed_catalog_dir
    )

    orig_exists = _dir_exists(orig_abs)
    rel_exists = _dir_exists(rel_cand)

    if not catalog_moved:
        if orig_exists:
            return ResolvedSource(
                source=src,
                state="healthy",
                resolved_path=orig_abs,
                original_candidate=orig_abs,
                relative_candidate=rel_cand,
                auto_rebound=False,
            )
        if rel_exists and rel_cand is not None:
            return ResolvedSource(
                source=src,
                state="healthy",
                resolved_path=rel_cand,
                original_candidate=orig_abs,
                relative_candidate=rel_cand,
                auto_rebound=True,
                reason="Original path missing; auto-bound to relative path.",
            )
        return ResolvedSource(
            source=src,
            state="unavailable",
            resolved_path=None,
            original_candidate=orig_abs,
            relative_candidate=rel_cand,
            reason="Configured source directory does not exist.",
        )

    # Catalog moved: compare relative resolution with confirmed_abs
    if orig_exists and rel_exists and rel_cand is not None:
        if paths_equal(orig_abs, rel_cand):
            return ResolvedSource(
                source=src,
                state="healthy",
                resolved_path=orig_abs,
                original_candidate=orig_abs,
                relative_candidate=rel_cand,
                auto_rebound=True,
                reason="Relative and original paths resolve to the same directory.",
            )
        return ResolvedSource(
            source=src,
            state="ambiguous",
            resolved_path=None,
            original_candidate=orig_abs,
            relative_candidate=rel_cand,
            reason=(
                f"Catalog moved and both original ({orig_abs}) and relative ({rel_cand}) "
                "directories exist."
            ),
        )

    if orig_exists:
        return ResolvedSource(
            source=src,
            state="healthy",
            resolved_path=orig_abs,
            original_candidate=orig_abs,
            relative_candidate=rel_cand,
            auto_rebound=True,
            reason="Catalog moved; auto-bound to existing original path.",
        )

    if rel_exists and rel_cand is not None:
        return ResolvedSource(
            source=src,
            state="healthy",
            resolved_path=rel_cand,
            original_candidate=orig_abs,
            relative_candidate=rel_cand,
            auto_rebound=True,
            reason="Catalog moved; auto-bound to existing relative path.",
        )

    return ResolvedSource(
        source=src,
        state="unavailable",
        resolved_path=None,
        original_candidate=orig_abs,
        relative_candidate=rel_cand,
        reason="Catalog moved and neither original nor relative directory exists.",
    )


def resolve_all_sources(
    catalog_dir: str | Path, cfg: CatalogConfig
) -> dict[str, ResolvedSource]:
    return {src.source_id: resolve_source(catalog_dir, src) for src in cfg.active_sources()}


def persist_auto_rebound_sources(
    catalog_dir: str | Path,
    cfg: CatalogConfig,
    resolved: dict[str, ResolvedSource],
    conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Persist auto-rebound source bindings into catalog.json and update scan_sources if root changed."""
    cat_abs = normalize_abs_path(catalog_dir)
    changed = False
    root_changed_ids: list[tuple[str, str]] = []

    for src in cfg.active_sources():
        res = resolved.get(src.source_id)
        if res is None or not res.is_healthy or not res.auto_rebound or res.resolved_path is None:
            continue
        new_abs = str(res.resolved_path)
        if not paths_equal(src.confirmed_abs, new_abs):
            root_changed_ids.append((src.source_id, new_abs))
        src.confirmed_abs = new_abs
        src.root_rel = compute_relative_root(res.resolved_path, cat_abs)
        src.confirmed_catalog_dir = str(cat_abs)
        changed = True

    if changed:
        save_config(cat_abs, cfg)
        if conn is not None and root_changed_ids:
            repo = CatalogRepository(conn)
            with immediate_transaction(conn):
                for sid, new_abs in root_changed_ids:
                    repo.invalidate_scan_source(sid, root_fingerprint(new_abs))
    return changed


def apply_source_repairs(
    catalog_dir: str | Path,
    cfg: CatalogConfig,
    conn: sqlite3.Connection,
    staged_paths: dict[str, str | Path],
) -> CatalogConfig:
    """Validate all staged source repairs together, persist catalog.json, and invalidate changed scan_sources."""
    cat_abs = normalize_abs_path(catalog_dir)

    # Build proposed mapping of all active source roots
    proposed: dict[str, Path] = {}
    for src in cfg.active_sources():
        if src.source_id in staged_paths:
            cand = normalize_abs_path(staged_paths[src.source_id])
            if not _dir_exists(cand):
                raise ConfigError(f"Repaired directory does not exist for '{src.label}': {cand}")
            proposed[src.source_id] = cand
        else:
            proposed[src.source_id] = normalize_abs_path(src.confirmed_abs)

    # Validate catalog containment and non-overlap across ALL active sources together
    items = list(proposed.items())
    for i, (sid_a, path_a) in enumerate(items):
        if catalog_contains_or_equals_source(cat_abs, path_a):
            raise ConfigError(
                f"Catalog directory ({cat_abs}) cannot equal or contain source root ({path_a})."
            )
        for sid_b, path_b in items[i + 1 :]:
            if paths_overlap(path_a, path_b):
                raise ConfigError(f"Repaired source roots overlap: {path_a} and {path_b}")

    # Apply changes & track which roots actually changed
    changed_roots: list[tuple[str, str]] = []
    for src in cfg.active_sources():
        if src.source_id not in staged_paths:
            continue
        new_path = proposed[src.source_id]
        old_abs = src.confirmed_abs
        src.confirmed_abs = str(new_path)
        src.root_rel = compute_relative_root(new_path, cat_abs)
        src.confirmed_catalog_dir = str(cat_abs)
        if not paths_equal(old_abs, new_path):
            changed_roots.append((src.source_id, str(new_path)))

    save_config(cat_abs, cfg)

    if changed_roots:
        repo = CatalogRepository(conn)
        with immediate_transaction(conn):
            for sid, new_abs in changed_roots:
                repo.invalidate_scan_source(sid, root_fingerprint(new_abs))

    return cfg
