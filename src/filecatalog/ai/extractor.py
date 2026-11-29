"""Bounded evidence extraction for text/code/ipynb, Office/ODF, PDF, and images."""

from __future__ import annotations

import io
import json
import os
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps
from pypdf import PdfReader

from filecatalog.paths import extract_extension, to_fs_path

OFFICE_ODF_EXTENSIONS = frozenset({".docx", ".pptx", ".xlsx", ".odt", ".ods", ".odp"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"})

MAX_OFFICE_MEMBERS = 40
MAX_OFFICE_MEMBER_BYTES = 2_000_000
MAX_PDF_BYTES = 20_000_000
MAX_PDF_PAGES = 12
IMAGE_MAX_DIM = 768


@dataclass
class ExtractedEvidence:
    text_sample: Optional[str] = None
    image_jpeg_bytes: Optional[bytes] = None
    limitation_note: Optional[str] = None


def _cap_text(text: str, sample_chars: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= sample_chars:
        return cleaned
    return cleaned[:sample_chars]


def _extract_ipynb(raw_bytes: bytes, sample_chars: int) -> ExtractedEvidence:
    try:
        text = raw_bytes.decode("utf-8-sig")
        nb = json.loads(text)
    except Exception as exc:
        return ExtractedEvidence(limitation_note=f"Notebook JSON parse failed: {type(exc).__name__}")

    cells = nb.get("cells")
    if not isinstance(cells, list):
        return ExtractedEvidence(limitation_note="Notebook contained no cell list.")

    parts: list[str] = []
    total = 0
    for idx, cell in enumerate(cells):
        if not isinstance(cell, dict):
            continue
        ctype = str(cell.get("cell_type", "cell"))
        src = cell.get("source", "")
        if isinstance(src, list):
            src_text = "".join(str(x) for x in src)
        else:
            src_text = str(src)
        if not src_text.strip():
            continue
        block = f"[{ctype} cell {idx + 1}]\n{src_text.strip()}\n"
        parts.append(block)
        total += len(block)
        if total >= sample_chars:
            break

    joined = _cap_text("\n".join(parts), sample_chars)
    if not joined:
        return ExtractedEvidence(limitation_note="Notebook cells were empty.")
    return ExtractedEvidence(text_sample=joined)


def _extract_text_or_code(abs_path: Path, ext: str, sample_chars: int) -> ExtractedEvidence:
    fs_p = to_fs_path(abs_path)
    max_bytes = sample_chars * 4
    try:
        if ext == ".ipynb":
            # Read larger cap for notebook JSON wrapper (up to 4 MB) so cells aren't cut mid-JSON
            with open(fs_p, "rb") as fh:
                raw = fh.read(min(max(max_bytes * 4, 256_000), 4_000_000))
            return _extract_ipynb(raw, sample_chars)

        with open(fs_p, "rb") as fh:
            raw = fh.read(max_bytes)
    except OSError as exc:
        return ExtractedEvidence(limitation_note=f"Could not read file: {type(exc).__name__}")

    if not raw:
        return ExtractedEvidence(limitation_note="File is empty (0 bytes).")

    # Check BOM-marked UTF-16 first
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            decoded = raw.decode("utf-16")
            return ExtractedEvidence(text_sample=_cap_text(decoded, sample_chars))
        except UnicodeDecodeError:
            return ExtractedEvidence(limitation_note="Invalid UTF-16 byte sequence; treated as binary.")

    # Non-UTF-16 with NUL bytes -> binary
    if b"\x00" in raw:
        return ExtractedEvidence(limitation_note="Binary content detected (NUL bytes); metadata-only.")

    # Try UTF-8 (with optional BOM)
    try:
        decoded = raw.decode("utf-8-sig")
        return ExtractedEvidence(text_sample=_cap_text(decoded, sample_chars))
    except UnicodeDecodeError:
        pass

    # Fallback cleanly to cp1252 (Windows-1252) when free of NUL bytes
    try:
        decoded = raw.decode("cp1252", errors="replace")
        return ExtractedEvidence(
            text_sample=_cap_text(decoded, sample_chars),
            limitation_note="Decoded using Windows-1252 (cp1252) fallback.",
        )
    except Exception:
        return ExtractedEvidence(limitation_note="Unreadable text encoding; metadata-only.")


def _extract_office_or_odf(abs_path: Path, sample_chars: int) -> ExtractedEvidence:
    fs_p = to_fs_path(abs_path)
    try:
        with zipfile.ZipFile(fs_p, "r") as zf:
            xml_infos = [
                info
                for info in zf.infolist()
                if not info.is_dir() and info.filename.lower().endswith(".xml")
            ]
            # Prioritize main content files deterministically
            def _priority(info: zipfile.ZipInfo) -> tuple[int, str]:
                fn = info.filename.lower()
                if fn in ("word/document.xml", "content.xml", "xl/sharedstrings.xml"):
                    return (0, fn)
                if fn.startswith(("ppt/slides/", "xl/worksheets/", "word/")):
                    return (1, fn)
                return (2, fn)

            xml_infos.sort(key=_priority)

            chunks: list[str] = []
            total_chars = 0
            inspected = 0
            skipped_large = 0

            for info in xml_infos:
                if inspected >= MAX_OFFICE_MEMBERS or total_chars >= sample_chars:
                    break
                inspected += 1
                if info.file_size > MAX_OFFICE_MEMBER_BYTES:
                    skipped_large += 1
                    continue
                try:
                    data = zf.read(info)
                    root = ET.fromstring(data)
                except Exception:
                    continue

                texts = [t.strip() for t in root.itertext() if t and t.strip()]
                if not texts:
                    continue
                joined = " ".join(texts)
                chunks.append(joined)
                total_chars += len(joined) + 1

            combined = _cap_text("\n".join(chunks), sample_chars)
            note = None
            if skipped_large:
                note = f"Skipped {skipped_large} oversized XML member(s) (>2 MB)."
            if not combined:
                return ExtractedEvidence(
                    limitation_note=note or "No extractable text found in Office/ODF archive."
                )
            return ExtractedEvidence(text_sample=combined, limitation_note=note)
    except (zipfile.BadZipFile, OSError) as exc:
        return ExtractedEvidence(
            limitation_note=f"Office/ODF archive unreadable ({type(exc).__name__}); metadata-only."
        )


def _extract_pdf(abs_path: Path, sample_chars: int) -> ExtractedEvidence:
    fs_p = to_fs_path(abs_path)
    try:
        size = os.path.getsize(fs_p)
    except OSError as exc:
        return ExtractedEvidence(limitation_note=f"PDF stat failed: {type(exc).__name__}")

    if size > MAX_PDF_BYTES:
        return ExtractedEvidence(
            limitation_note=f"PDF exceeds 20 MB limit ({size:,} bytes); skipped text extraction."
        )

    try:
        with open(fs_p, "rb") as fh:
            reader = PdfReader(fh)
            num_pages = len(reader.pages)
            chunks: list[str] = []
            total = 0
            for idx in range(min(num_pages, MAX_PDF_PAGES)):
                page_txt = reader.pages[idx].extract_text() or ""
                if page_txt.strip():
                    chunks.append(page_txt.strip())
                    total += len(page_txt)
                    if total >= sample_chars:
                        break
            combined = _cap_text("\n\n".join(chunks), sample_chars)
            if not combined:
                return ExtractedEvidence(
                    limitation_note=f"PDF ({num_pages} page(s)) has no selectable text."
                )
            note = (
                f"Extracted from first {MAX_PDF_PAGES} of {num_pages} pages."
                if num_pages > MAX_PDF_PAGES
                else None
            )
            return ExtractedEvidence(text_sample=combined, limitation_note=note)
    except Exception as exc:
        return ExtractedEvidence(
            limitation_note=f"PDF extraction failed ({type(exc).__name__}); metadata-only."
        )


def _extract_image(abs_path: Path, image_analysis: bool) -> ExtractedEvidence:
    fs_p = to_fs_path(abs_path)
    try:
        with Image.open(fs_p) as img:
            fmt = img.format or "UNKNOWN"
            w, h = img.size
            mode = img.mode
            meta_line = f"Image metadata: format={fmt}, dimensions={w}x{h}, mode={mode}."

            if not image_analysis:
                return ExtractedEvidence(
                    text_sample=meta_line,
                    limitation_note="Image visual analysis disabled; metadata-only.",
                )

            transposed = ImageOps.exif_transpose(img)
            if transposed.mode != "RGB":
                if transposed.mode in ("RGBA", "LA") or (
                    transposed.mode == "P" and "transparency" in transposed.info
                ):
                    rgba = transposed.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    rgb = bg
                else:
                    rgb = transposed.convert("RGB")
            else:
                rgb = transposed.copy()

            rgb.thumbnail((IMAGE_MAX_DIM, IMAGE_MAX_DIM), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=82, optimize=True)
            return ExtractedEvidence(
                text_sample=meta_line,
                image_jpeg_bytes=buf.getvalue(),
            )
    except Exception as exc:
        return ExtractedEvidence(
            limitation_note=f"Image decode failed ({type(exc).__name__}); metadata-only."
        )


def extract_evidence(
    abs_path: Path,
    rel_path_display: str,
    *,
    sample_chars: int = 12000,
    image_analysis: bool = True,
) -> ExtractedEvidence:
    """Extract bounded evidence for AI cataloging without ever exposing local absolute paths."""
    ext = extract_extension(rel_path_display)
    if ext in IMAGE_EXTENSIONS:
        return _extract_image(abs_path, image_analysis=image_analysis)
    if ext == ".pdf":
        return _extract_pdf(abs_path, sample_chars=sample_chars)
    if ext in OFFICE_ODF_EXTENSIONS:
        return _extract_office_or_odf(abs_path, sample_chars=sample_chars)
    return _extract_text_or_code(abs_path, ext, sample_chars=sample_chars)
