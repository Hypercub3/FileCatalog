"""Catalog configuration (catalog.json) schema, defaults, validation, and atomic save."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from filecatalog.paths import (
    atomic_replace,
    catalog_contains_or_equals_source,
    compute_relative_root,
    normalize_abs_path,
    paths_overlap,
)

SCHEMA_VERSION = 1

SUPPORTED_PROVIDERS = ("anthropic", "google", "openai", "openrouter")
PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "anthropic": "Anthropic",
    "google": "Google",
    "openai": "OpenAI",
    "openrouter": "OpenRouter",
}
SUPPORTED_MOVE_MODES = ("auto", "review", "separate")


def provider_display_name(provider: str) -> str:
    """Return the proper-cased display name for a provider ID."""
    return PROVIDER_DISPLAY_NAMES.get(provider.strip().lower(), provider)

DEFAULT_EXCLUDED_DIRS = [".git", ".venv", "node_modules", "__pycache__"]
DEFAULT_EXTENSIONS = ["*"]


class ConfigError(ValueError):
    """Raised when catalog.json is invalid or violates configuration invariants."""


@dataclass
class SourceConfig:
    source_id: str
    label: str
    root_rel: Optional[str]
    confirmed_abs: str
    confirmed_catalog_dir: str
    active: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "label": self.label,
            "root_rel": self.root_rel,
            "confirmed_abs": self.confirmed_abs,
            "confirmed_catalog_dir": self.confirmed_catalog_dir,
            "active": self.active,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceConfig":
        if not isinstance(data, dict):
            raise ConfigError("Source entry must be an object.")
        source_id = str(data.get("source_id", "")).strip()
        if not source_id:
            raise ConfigError("Source is missing source_id.")
        confirmed_abs = str(data.get("confirmed_abs", "")).strip()
        if not confirmed_abs:
            raise ConfigError(f"Source {source_id} is missing confirmed_abs.")
        label = str(data.get("label", "")).strip() or Path(confirmed_abs).name or confirmed_abs
        root_rel_raw = data.get("root_rel")
        root_rel = str(root_rel_raw) if root_rel_raw is not None and str(root_rel_raw).strip() != "" else None
        confirmed_catalog_dir = str(data.get("confirmed_catalog_dir", "")).strip()
        active = bool(data.get("active", True))
        return cls(
            source_id=source_id,
            label=label,
            root_rel=root_rel,
            confirmed_abs=confirmed_abs,
            confirmed_catalog_dir=confirmed_catalog_dir,
            active=active,
        )


def make_source_config(
    source_root: str | Path,
    catalog_dir: str | Path,
    *,
    label: Optional[str] = None,
    source_id: Optional[str] = None,
    active: bool = True,
) -> SourceConfig:
    src_abs = normalize_abs_path(source_root)
    cat_abs = normalize_abs_path(catalog_dir)
    if catalog_contains_or_equals_source(cat_abs, src_abs):
        raise ConfigError(
            f"Catalog directory ({cat_abs}) cannot equal or contain a source root ({src_abs})."
        )
    lbl = (label or "").strip() or src_abs.name or str(src_abs)
    return SourceConfig(
        source_id=source_id or uuid.uuid4().hex,
        label=lbl,
        root_rel=compute_relative_root(src_abs, cat_abs),
        confirmed_abs=str(src_abs),
        confirmed_catalog_dir=str(cat_abs),
        active=active,
    )


def normalize_extension_token(ext: str) -> str:
    token = ext.strip().lower()
    if not token:
        return ""
    if token in ("*", "<none>"):
        return token
    if not token.startswith("."):
        token = "." + token
    return token


def normalize_extensions(exts: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in exts:
        tok = normalize_extension_token(str(raw))
        if not tok or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
    if "*" in seen:
        return ["*"]
    return out or ["*"]


@dataclass
class CatalogConfig:
    schema_version: int = SCHEMA_VERSION
    title: str = "File catalog"
    sources: list[SourceConfig] = field(default_factory=list)
    extensions: list[str] = field(default_factory=lambda: list(DEFAULT_EXTENSIONS))
    excluded_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDED_DIRS))
    excluded_globs: list[str] = field(default_factory=list)
    recursive: bool = True
    provider: str = "openrouter"
    model: str = ""
    provider_models: dict[str, str] = field(default_factory=dict)
    instructions: str = ""
    prompt_title: str = ""
    sample_chars: int = 12000
    ai_limit: int = 50
    image_analysis: bool = True
    reuse_descriptions: bool = False
    move_mode: str = "auto"
    move_min_bytes: int = 1
    match_across_sources: bool = True
    watch_seconds: int = 60

    def validate(self, catalog_dir: Optional[str | Path] = None) -> None:
        if not isinstance(self.schema_version, int) or self.schema_version != SCHEMA_VERSION:
            raise ConfigError(
                f"Unsupported schema_version: {self.schema_version!r} (expected {SCHEMA_VERSION})."
            )
        if not isinstance(self.title, str) or not self.title.strip():
            raise ConfigError("Catalog title must be non-blank.")
        if self.provider not in SUPPORTED_PROVIDERS:
            raise ConfigError(
                f"Unsupported provider {self.provider!r}; expected one of {SUPPORTED_PROVIDERS}."
            )
        if not isinstance(self.sample_chars, int) or not (500 <= self.sample_chars <= 50000):
            raise ConfigError("sample_chars must be an integer between 500 and 50000.")
        if not isinstance(self.ai_limit, int) or not (0 <= self.ai_limit <= 10000):
            raise ConfigError("ai_limit must be an integer between 0 and 10000.")
        if self.move_mode not in SUPPORTED_MOVE_MODES:
            raise ConfigError(
                f"Unsupported move_mode {self.move_mode!r}; expected one of {SUPPORTED_MOVE_MODES}."
            )
        if not isinstance(self.move_min_bytes, int) or self.move_min_bytes < 0:
            raise ConfigError("move_min_bytes must be a non-negative integer.")
        if not isinstance(self.watch_seconds, int) or not (10 <= self.watch_seconds <= 86400):
            raise ConfigError("watch_seconds must be an integer between 10 and 86400.")

        seen_ids: set[str] = set()
        active_sources: list[SourceConfig] = []
        for src in self.sources:
            if src.source_id in seen_ids:
                raise ConfigError(f"Duplicate source_id: {src.source_id}")
            seen_ids.add(src.source_id)
            if src.active:
                active_sources.append(src)

        if not active_sources:
            raise ConfigError("Catalog must have at least one active source.")

        # Check overlapping active roots & catalog dir containment
        for i, src_a in enumerate(active_sources):
            if catalog_dir is not None and catalog_contains_or_equals_source(
                catalog_dir, src_a.confirmed_abs
            ):
                raise ConfigError(
                    f"Catalog directory cannot equal or contain active source root: {src_a.confirmed_abs}"
                )
            for src_b in active_sources[i + 1 :]:
                if paths_overlap(src_a.confirmed_abs, src_b.confirmed_abs):
                    raise ConfigError(
                        f"Active source roots overlap: {src_a.confirmed_abs} and {src_b.confirmed_abs}"
                    )

    def active_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.active]

    def get_source(self, source_id: str) -> Optional[SourceConfig]:
        for s in self.sources:
            if s.source_id == source_id:
                return s
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "title": self.title.strip(),
            "sources": [s.to_dict() for s in self.sources],
            "extensions": normalize_extensions(self.extensions),
            "excluded_dirs": [str(d).strip() for d in self.excluded_dirs if str(d).strip()],
            "excluded_globs": [str(g).strip() for g in self.excluded_globs if str(g).strip()],
            "recursive": bool(self.recursive),
            "provider": self.provider,
            "model": self.model.strip(),
            "provider_models": {
                str(k): str(v).strip()
                for k, v in self.provider_models.items()
                if str(k) in SUPPORTED_PROVIDERS and str(v).strip()
            },
            "instructions": self.instructions,
            "prompt_title": self.prompt_title,
            "sample_chars": int(self.sample_chars),
            "ai_limit": int(self.ai_limit),
            "image_analysis": bool(self.image_analysis),
            "reuse_descriptions": bool(self.reuse_descriptions),
            "move_mode": self.move_mode,
            "move_min_bytes": int(self.move_min_bytes),
            "match_across_sources": bool(self.match_across_sources),
            "watch_seconds": int(self.watch_seconds),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CatalogConfig":
        if not isinstance(data, dict):
            raise ConfigError("catalog.json root must be a JSON object.")
        sources_raw = data.get("sources")
        if not isinstance(sources_raw, list):
            raise ConfigError("catalog.json 'sources' must be a list.")
        sources = [SourceConfig.from_dict(item) for item in sources_raw]
        provider_models_raw = data.get("provider_models") or {}
        if not isinstance(provider_models_raw, dict):
            raise ConfigError("'provider_models' must be a JSON object.")

        return cls(
            schema_version=data.get("schema_version", SCHEMA_VERSION),
            title=str(data.get("title", "File catalog")),
            sources=sources,
            extensions=normalize_extensions(list(data.get("extensions", DEFAULT_EXTENSIONS))),
            excluded_dirs=[str(d) for d in data.get("excluded_dirs", DEFAULT_EXCLUDED_DIRS)],
            excluded_globs=[str(g) for g in data.get("excluded_globs", [])],
            recursive=bool(data.get("recursive", True)),
            provider=str(data.get("provider", "openrouter")),
            model=str(data.get("model", "")),
            provider_models={str(k): str(v) for k, v in provider_models_raw.items()},
            instructions=str(data.get("instructions", "")),
            prompt_title=str(data.get("prompt_title", "")),
            sample_chars=data.get("sample_chars", 12000),
            ai_limit=data.get("ai_limit", 50),
            image_analysis=bool(data.get("image_analysis", True)),
            reuse_descriptions=bool(data.get("reuse_descriptions", False)),
            move_mode=str(data.get("move_mode", "auto")),
            move_min_bytes=data.get("move_min_bytes", 1),
            match_across_sources=bool(data.get("match_across_sources", True)),
            watch_seconds=data.get("watch_seconds", 60),
        )


def config_path(catalog_dir: str | Path) -> Path:
    return Path(catalog_dir) / "catalog.json"


def atomic_write_json(target_path: str | Path, payload: Any) -> None:
    """Atomically write JSON UTF-8 to target_path using a temp file in the same directory."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        atomic_replace(tmp_name, str(target))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_config(catalog_dir: str | Path) -> CatalogConfig:
    path = config_path(catalog_dir)
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Malformed JSON in {path}: {exc}") from exc
    cfg = CatalogConfig.from_dict(raw)
    cfg.validate(catalog_dir=catalog_dir)
    return cfg


def save_config(catalog_dir: str | Path, cfg: CatalogConfig) -> None:
    cfg.validate(catalog_dir=catalog_dir)
    atomic_write_json(config_path(catalog_dir), cfg.to_dict())


def proposed_title(first_source_path: str | Path) -> str:
    name = normalize_abs_path(first_source_path).name
    return f"{name} — File catalog" if name else "File catalog"
