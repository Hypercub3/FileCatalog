"""Per-provider/key-hash model discovery cache under %LOCALAPPDATA%\\FileCatalog\\models\\."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from filecatalog.ai.providers.base import get_provider
from filecatalog.ai.secrets import app_data_dir
from filecatalog.config import atomic_write_json


@dataclass
class ModelDiscoveryResult:
    provider: str
    models: list[str]
    fetched_utc: str
    from_cache: bool = False


def models_cache_dir() -> Path:
    d = app_data_dir() / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_path_for(provider: str, api_key: Optional[str]) -> Path:
    safe_prov = "".join(ch for ch in provider.lower() if ch.isalnum() or ch in ("_", "-"))
    cleaned_key = (api_key or "").strip()
    key_tag = (
        hashlib.sha256(cleaned_key.encode("utf-8")).hexdigest()[:16]
        if cleaned_key
        else "anon"
    )
    return models_cache_dir() / f"{safe_prov}_{key_tag}.json"


def load_cached_models(provider: str, api_key: Optional[str]) -> Optional[ModelDiscoveryResult]:
    p = cache_path_for(provider, api_key)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        models = [str(m) for m in (data.get("models") or []) if str(m).strip()]
        fetched_utc = str(data.get("fetched_utc") or "")
        return ModelDiscoveryResult(
            provider=provider,
            models=sorted(set(models)),
            fetched_utc=fetched_utc,
            from_cache=True,
        )
    except (OSError, json.JSONDecodeError):
        return None


def fetch_and_cache_models(
    provider: str,
    api_key: Optional[str],
    *,
    cancel_event: Optional[threading.Event] = None,
) -> ModelDiscoveryResult:
    client = get_provider(provider, api_key)
    models = client.list_models(cancel_event=cancel_event)
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "provider": provider,
        "fetched_utc": now_utc,
        "models": models,
    }
    atomic_write_json(cache_path_for(provider, api_key), payload)
    return ModelDiscoveryResult(
        provider=provider,
        models=models,
        fetched_utc=now_utc,
        from_cache=False,
    )
