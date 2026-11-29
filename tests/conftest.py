"""Shared pytest fixtures for FileCatalog tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from filecatalog.config import CatalogConfig, make_source_config, save_config


@pytest.fixture
def make_catalog(tmp_path: Path):
    """Factory creating a source folder and initialized catalog directory."""

    def _create(
        name: str = "src",
        *,
        catalog_inside_source: bool = False,
        extensions: list[str] | None = None,
        excluded_dirs: list[str] | None = None,
        excluded_globs: list[str] | None = None,
        recursive: bool = True,
        move_mode: str = "auto",
        move_min_bytes: int = 1,
        match_across_sources: bool = True,
    ) -> tuple[Path, Path, CatalogConfig]:
        source_dir = tmp_path / name
        source_dir.mkdir(parents=True, exist_ok=True)
        catalog_dir = (source_dir / "_catalog") if catalog_inside_source else (tmp_path / f"{name}_catalog")
        catalog_dir.mkdir(parents=True, exist_ok=True)

        src_cfg = make_source_config(source_dir, catalog_dir, label=name)
        cfg = CatalogConfig(
            title=f"{name} — File catalog",
            sources=[src_cfg],
            extensions=extensions if extensions is not None else ["*"],
            excluded_dirs=excluded_dirs if excluded_dirs is not None else [".git", ".venv", "node_modules", "__pycache__"],
            excluded_globs=excluded_globs if excluded_globs is not None else [],
            recursive=recursive,
            move_mode=move_mode,
            move_min_bytes=move_min_bytes,
            match_across_sources=match_across_sources,
        )
        save_config(catalog_dir, cfg)
        return source_dir, catalog_dir, cfg

    return _create
