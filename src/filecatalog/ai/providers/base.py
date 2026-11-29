"""Unified AIProvider base class with 60s timeout, 16k output cap, and cancellable 2s/4s retry/backoff."""

from __future__ import annotations

import base64
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from filecatalog.ai.prompts import build_system_prompt, build_user_prompt
from filecatalog.ai.secrets import redact_secret
from filecatalog.scanner.walker import ScanCancelled

DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_OUTPUT_CHARS = 16_000
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
DEFAULT_BACKOFF_SECONDS = (2.0, 4.0)
MAX_ATTEMPTS = 3


class AIProviderError(RuntimeError):
    """Base error for provider failures."""


class AITerminalError(AIProviderError):
    """Terminal provider error (400/401/403 or exhausted retries) that stops further API calls."""


@dataclass(frozen=True)
class AIRequest:
    model: str
    rel_path_display: str
    extension: str
    size_bytes: int
    mtime_ns: int
    text_sample: Optional[str]
    prior_sample: Optional[str]
    image_jpeg_bytes: Optional[bytes]
    limitation_note: Optional[str]
    effective_instructions: str

    def system_prompt(self) -> str:
        return build_system_prompt(self.effective_instructions)

    def user_prompt(self) -> str:
        return build_user_prompt(
            rel_path_display=self.rel_path_display,
            extension=self.extension,
            size_bytes=self.size_bytes,
            mtime_ns=self.mtime_ns,
            text_sample=self.text_sample,
            prior_sample=self.prior_sample,
            limitation_note=self.limitation_note,
            has_image=bool(self.image_jpeg_bytes),
        )

    def image_base64(self) -> Optional[str]:
        if not self.image_jpeg_bytes:
            return None
        return base64.b64encode(self.image_jpeg_bytes).decode("ascii")


def _cancellable_sleep(seconds: float, cancel_event: Optional[threading.Event]) -> None:
    if seconds <= 0:
        return
    if cancel_event is None:
        threading.Event().wait(seconds)
        return
    if cancel_event.wait(seconds):
        raise ScanCancelled("Cancelled during retry backoff.")


def _safe_error_summary(response: httpx.Response, api_key: Optional[str]) -> str:
    """Extract a concise, secret-redacted HTTP error message without echoing raw request payloads."""
    detail = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("status") or "")
            elif isinstance(err, str):
                detail = err
            elif "message" in body:
                detail = str(body["message"])
    except Exception:
        pass
    detail = redact_secret(detail.strip()[:240], api_key)
    if detail:
        return f"HTTP {response.status_code}: {detail}"
    return f"HTTP {response.status_code}"


class AIProvider(ABC):
    """Base direct-REST AI adapter."""

    provider_id: str = ""

    def __init__(
        self,
        api_key: Optional[str],
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        backoff_seconds: tuple[float, ...] = DEFAULT_BACKOFF_SECONDS,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.timeout = float(timeout)
        self.backoff_seconds = backoff_seconds

    @abstractmethod
    def build_generate_request(self, req: AIRequest) -> tuple[str, dict[str, str], dict[str, Any]]:
        """Return (url, headers, json_payload) for a generation request."""

    @abstractmethod
    def parse_generate_response(self, data: dict[str, Any]) -> str:
        """Extract generated plain-text description from provider response JSON."""

    @abstractmethod
    def list_models(self, cancel_event: Optional[threading.Event] = None) -> list[str]:
        """Fetch sorted list of text-capable model IDs from provider."""

    def generate_description(
        self,
        req: AIRequest,
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled("Cancelled before AI request.")

        url, headers, payload = self.build_generate_request(req)
        last_err = "Unknown provider failure"

        with httpx.Client(timeout=httpx.Timeout(self.timeout)) as client:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise ScanCancelled("Cancelled before AI attempt.")
                try:
                    resp = client.post(url, headers=headers, json=payload)
                except httpx.TimeoutException:
                    last_err = f"{self.provider_id} request timed out after {int(self.timeout)}s."
                    if attempt < MAX_ATTEMPTS:
                        delay = self.backoff_seconds[min(attempt - 1, len(self.backoff_seconds) - 1)]
                        _cancellable_sleep(delay, cancel_event)
                        continue
                    raise AITerminalError(last_err)
                except httpx.HTTPError as exc:
                    last_err = redact_secret(
                        f"{self.provider_id} network error ({type(exc).__name__})", self.api_key
                    )
                    if attempt < MAX_ATTEMPTS:
                        delay = self.backoff_seconds[min(attempt - 1, len(self.backoff_seconds) - 1)]
                        _cancellable_sleep(delay, cancel_event)
                        continue
                    raise AITerminalError(last_err)

                if resp.status_code == 200:
                    try:
                        data = resp.json()
                        text = self.parse_generate_response(data)
                    except Exception as exc:
                        raise AITerminalError(
                            f"{self.provider_id} returned unreadable response ({type(exc).__name__})."
                        ) from exc
                    cleaned = text.strip()
                    if not cleaned:
                        raise AITerminalError(f"{self.provider_id} returned an empty description.")
                    return cleaned[:MAX_OUTPUT_CHARS]

                err_summary = _safe_error_summary(resp, self.api_key)
                last_err = f"{self.provider_id} {err_summary}"

                if resp.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_ATTEMPTS:
                    delay = self.backoff_seconds[min(attempt - 1, len(self.backoff_seconds) - 1)]
                    _cancellable_sleep(delay, cancel_event)
                    continue

                # Terminal 400/401/403/404 or exhausted retries
                raise AITerminalError(last_err)

        raise AITerminalError(last_err)


def get_provider(
    provider_id: str,
    api_key: Optional[str],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    backoff_seconds: tuple[float, ...] = DEFAULT_BACKOFF_SECONDS,
) -> AIProvider:
    from filecatalog.ai.providers.anthropic import AnthropicProvider
    from filecatalog.ai.providers.google import GoogleProvider
    from filecatalog.ai.providers.openai import OpenAIProvider
    from filecatalog.ai.providers.openrouter import OpenRouterProvider

    mapping = {
        "openrouter": OpenRouterProvider,
        "openai": OpenAIProvider,
        "anthropic": AnthropicProvider,
        "google": GoogleProvider,
    }
    cls = mapping.get(provider_id.lower())
    if cls is None:
        raise ValueError(f"Unsupported AI provider: {provider_id!r}")
    return cls(api_key, timeout=timeout, backoff_seconds=backoff_seconds)
