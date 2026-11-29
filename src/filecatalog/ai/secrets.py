"""Per-user secrets resolution: session -> environment -> Windows DPAPI encrypted store."""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Optional

PROVIDER_ENV_VARS: dict[str, str] = {
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
}


def app_data_dir() -> Path:
    """Return %LOCALAPPDATA%\\FileCatalog (or override via FILECATALOG_DATA_DIR for tests)."""
    override = os.environ.get("FILECATALOG_DATA_DIR", "").strip()
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        p = Path(local_app) / "FileCatalog"
    else:
        p = Path.home() / ".filecatalog"
    p.mkdir(parents=True, exist_ok=True)
    return p


def keys_dir() -> Path:
    d = app_data_dir() / "keys"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _key_file(provider: str) -> Path:
    safe = "".join(ch for ch in provider.lower() if ch.isalnum() or ch in ("_", "-"))
    if not safe:
        raise ValueError(f"Invalid provider name: {provider!r}")
    return keys_dir() / f"{safe}.bin"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


if sys.platform == "win32":
    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _CryptProtectData = _crypt32.CryptProtectData
    _CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _CryptProtectData.restype = wintypes.BOOL

    _CryptUnprotectData = _crypt32.CryptUnprotectData
    _CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _CryptUnprotectData.restype = wintypes.BOOL

    _LocalFree = _kernel32.LocalFree
    _LocalFree.argtypes = [wintypes.HLOCAL]
    _LocalFree.restype = wintypes.HLOCAL

    CRYPTPROTECT_UI_FORBIDDEN = 0x01
else:
    _crypt32 = None


def dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt bytes using Windows DPAPI (current user scope)."""
    if sys.platform != "win32" or _crypt32 is None:
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    blob_in = _DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    ok = _CryptProtectData(
        ctypes.byref(blob_in),
        "FileCatalog API Key",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(f"CryptProtectData failed with error code {err}")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _LocalFree(blob_out.pbData)


def dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt Windows DPAPI bytes for the current user."""
    if sys.platform != "win32" or _crypt32 is None:
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    blob_in = _DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    ok = _CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(f"CryptUnprotectData failed with error code {err}")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _LocalFree(blob_out.pbData)


def save_dpapi_key(provider: str, api_key: str) -> Path:
    """Encrypt and atomically save an API key in %LOCALAPPDATA%\\FileCatalog\\keys\\<provider>.bin."""
    cleaned = api_key.strip()
    if not cleaned:
        raise ValueError("API key cannot be empty.")
    encrypted = dpapi_protect(cleaned.encode("utf-8"))
    target = _key_file(provider)
    tmp = target.with_suffix(".tmp")
    from filecatalog.paths import atomic_replace

    tmp.write_bytes(encrypted)
    atomic_replace(str(tmp), str(target))
    return target


def load_dpapi_key(provider: str) -> Optional[str]:
    """Load and decrypt a saved DPAPI key if present."""
    target = _key_file(provider)
    if not target.is_file():
        return None
    try:
        raw = target.read_bytes()
        if not raw:
            return None
        return dpapi_unprotect(raw).decode("utf-8").strip() or None
    except OSError:
        return None


def delete_dpapi_key(provider: str) -> bool:
    target = _key_file(provider)
    if target.is_file():
        target.unlink()
        return True
    return False


def has_dpapi_key(provider: str) -> bool:
    return _key_file(provider).is_file()


def get_env_key(provider: str) -> Optional[str]:
    env_name = PROVIDER_ENV_VARS.get(provider)
    if not env_name:
        return None
    val = os.environ.get(env_name, "").strip()
    return val or None


def resolve_api_key(provider: str, *, session_key: Optional[str] = None) -> Optional[str]:
    """Resolve key in exact order: session -> environment variable -> DPAPI key store."""
    if session_key and session_key.strip():
        return session_key.strip()
    env_val = get_env_key(provider)
    if env_val:
        return env_val
    return load_dpapi_key(provider)


def describe_key_source(provider: str, *, session_key: Optional[str] = None) -> str:
    """Describe where the active key comes from without exposing the secret."""
    if session_key and session_key.strip():
        return "Session key (unsaved)"
    env_name = PROVIDER_ENV_VARS.get(provider, "")
    if get_env_key(provider):
        return f"Environment variable ({env_name})"
    if has_dpapi_key(provider):
        return "Saved Windows encrypted key (DPAPI)"
    return "Not configured"


def redact_secret(text: str, secret: Optional[str]) -> str:
    """Remove any accidental occurrence of secret from an error string or log message."""
    if not secret:
        return text
    s = secret.strip()
    if len(s) < 4:
        return text
    return text.replace(s, "[REDACTED]")
