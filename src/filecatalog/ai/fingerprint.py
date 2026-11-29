"""Settings fingerprint for deterministic AI description reuse."""

from __future__ import annotations

import hashlib
import json


def compute_settings_fingerprint(
    *,
    provider: str,
    model: str,
    effective_instructions: str,
    sample_chars: int,
    image_analysis: bool,
) -> str:
    """SHA-256 of canonical JSON ["filecatalog-desc-v1", provider, model, effective_instructions, sample_chars, image_analysis]."""
    payload = [
        "filecatalog-desc-v1",
        str(provider),
        str(model),
        str(effective_instructions),
        int(sample_chars),
        bool(image_analysis),
    ]
    canonical = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
