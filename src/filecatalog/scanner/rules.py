"""Catalog scanning rules: extensions (including compound suffixes), excluded dirs, globs, recursion."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from typing import Iterable

from filecatalog.config import CatalogConfig, normalize_extensions
from filecatalog.paths import extract_extension


@dataclass(frozen=True)
class ScanRules:
    extensions: tuple[str, ...]
    excluded_dirs_cf: frozenset[str]
    excluded_globs_cf: tuple[str, ...]
    recursive: bool

    @classmethod
    def from_config(cls, cfg: CatalogConfig) -> "ScanRules":
        exts = tuple(normalize_extensions(cfg.extensions))
        exc_dirs = frozenset(d.strip().casefold() for d in cfg.excluded_dirs if d.strip())
        exc_globs = tuple(g.strip().replace("\\", "/").casefold() for g in cfg.excluded_globs if g.strip())
        return cls(
            extensions=exts,
            excluded_dirs_cf=exc_dirs,
            excluded_globs_cf=exc_globs,
            recursive=bool(cfg.recursive),
        )

    def is_dir_excluded(self, dir_name: str, rel_dir_path: str) -> bool:
        """Return True if a directory should be skipped."""
        name_cf = dir_name.casefold()
        if name_cf in self.excluded_dirs_cf:
            return True
        rel_cf = rel_dir_path.replace("\\", "/").casefold()
        for pat in self.excluded_globs_cf:
            if fnmatch.fnmatchcase(name_cf, pat) or fnmatch.fnmatchcase(rel_cf, pat):
                return True
        return False

    def is_file_included(self, rel_path_display: str) -> bool:
        """Return True if a file matches recursion, excluded_dirs, excluded_globs, and extensions."""
        rel_norm = rel_path_display.replace("\\", "/")
        parts = rel_norm.split("/")
        if not self.recursive and len(parts) > 1:
            return False

        # Check ancestor directory exclusions (useful when re-evaluating existing entries)
        for idx, dir_part in enumerate(parts[:-1]):
            sub_rel = "/".join(parts[: idx + 1])
            if self.is_dir_excluded(dir_part, sub_rel):
                return False

        basename = parts[-1]
        base_cf = basename.casefold()
        rel_cf = rel_norm.casefold()
        for pat in self.excluded_globs_cf:
            if fnmatch.fnmatchcase(base_cf, pat) or fnmatch.fnmatchcase(rel_cf, pat):
                return False

        return self.matches_extension(basename)

    def matches_extension(self, filename: str) -> bool:
        if "*" in self.extensions:
            return True
        simple_ext = extract_extension(filename)
        base_cf = filename.casefold()
        for ext in self.extensions:
            if ext == "<none>":
                if simple_ext == "<none>":
                    return True
            elif ext.count(".") > 1:
                # Compound suffix like '.tar.gz'
                if base_cf.endswith(ext) and len(base_cf) > len(ext):
                    return True
            else:
                if simple_ext == ext:
                    return True
        return False


def split_extension_input(raw: str) -> list[str]:
    """Parse user-entered comma/space/semicolon separated extensions."""
    tokens: list[str] = []
    for chunk in raw.replace(";", ",").replace(" ", ",").split(","):
        tok = chunk.strip()
        if tok:
            tokens.append(tok)
    return normalize_extensions(tokens)


def format_extension_list(exts: Iterable[str]) -> str:
    return ", ".join(normalize_extensions(list(exts)))


def escape_glob_literal(path_str: str) -> str:
    """Escape fnmatch wildcards (*, ?, [) so a relative file/folder path matches literally."""
    norm = path_str.replace("\\", "/")
    out: list[str] = []
    for ch in norm:
        if ch in ("*", "?", "["):
            out.append(f"[{ch}]")
        else:
            out.append(ch)
    return "".join(out)
