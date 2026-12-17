"""Strict secret redaction and Relay output sanitization helpers."""

from __future__ import annotations

import json
import re
from typing import Any

from harness.config import MAX_REPLY_BYTES

_SAFE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "idempotency_key",
        "entity_key",
        "sort_key",
        "partition_key",
        "primary_key",
        "cache_key",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "thoughts_tokens",
        "cached_tokens",
        "reasoning_tokens",
    }
)

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "authorization",
    "cookie",
    "credential",
    "bearer",
    "api_key",
    "apikey",
    "relay_key",
    "access_key",
    "private_key",
    "jwt",
    "signature",
)

_SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"swrelay\.v1\.[A-Za-z0-9._-]+"), "[REDACTED_RELAY_KEY]"),
    (re.compile(r"whsec_[A-Za-z0-9+/=._-]+"), "[REDACTED_WEBHOOK_SECRET]"),
    (re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (
        re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "[REDACTED_JWT]",
    ),
    (re.compile(r"(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]+"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"AIza[0-9A-Za-z\-_]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"sk-[A-Za-z0-9\-_]{16,}"), "[REDACTED_API_KEY]"),
)


def is_sensitive_key(key: str) -> bool:
    """Return True if a mapping key name likely holds a secret or credential."""
    lowered = key.strip().lower().replace("-", "_")
    if lowered in _SAFE_KEY_NAMES:
        return False
    return any(sub in lowered for sub in _SENSITIVE_KEY_SUBSTRINGS)


def redact_string(value: str) -> str:
    """Scrub known secret/token patterns from a string."""
    redacted = value
    for pattern, replacement in _SECRET_VALUE_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_data(value: Any) -> Any:
    """Recursively redact sensitive keys and secret-like string values."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if is_sensitive_key(key_str):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_data(v)
        return sanitized
    if isinstance(value, list):
        return [redact_data(item) for item in value]
    if isinstance(value, tuple):
        return [redact_data(item) for item in value]
    if isinstance(value, str):
        return redact_string(value)
    return value


def strip_nul_bytes(value: Any) -> Any:
    """Recursively remove NUL bytes from strings and dict keys."""
    if isinstance(value, dict):
        return {str(k).replace("\x00", ""): strip_nul_bytes(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_nul_bytes(item) for item in value]
    if isinstance(value, tuple):
        return [strip_nul_bytes(item) for item in value]
    if isinstance(value, str):
        return value.replace("\x00", "")
    return value


def _serialized_byte_len(obj: dict[str, Any]) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def sanitize_relay_output(output: dict[str, Any], max_bytes: int = MAX_REPLY_BYTES) -> dict[str, Any]:
    """Ensure a Relay reply output object has no NUL bytes and fits within max_bytes (64 KiB)."""
    if not isinstance(output, dict):
        raise TypeError(f"Relay output must be a dict, got {type(output).__name__}.")

    cleaned: dict[str, Any] = strip_nul_bytes(output)
    if _serialized_byte_len(cleaned) <= max_bytes:
        return cleaned

    # Iteratively trim large string fields until the JSON payload fits within max_bytes.
    trimmed = dict(cleaned)
    for field_name in ("summary", "note", "message", "details", "error"):
        val = trimmed.get(field_name)
        if isinstance(val, str) and len(val) > 256:
            trimmed[field_name] = val[:256] + "...[truncated]"
            if _serialized_byte_len(trimmed) <= max_bytes:
                return trimmed

    # Still too large: drop non-essential oversized keys while preserving core contract keys.
    preserved_keys = (
        "contract_version",
        "name",
        "version",
        "accepted",
        "product_id",
        "state",
        "stage",
        "release",
        "request_id",
        "status",
        "served_by_version",
        "ok",
        "received",
        "duplicate",
    )
    compact = {k: trimmed[k] for k in preserved_keys if k in trimmed}
    if "summary" in trimmed and isinstance(trimmed["summary"], str):
        compact["summary"] = trimmed["summary"][:500]
    if _serialized_byte_len(compact) <= max_bytes:
        return compact

    return {"ok": False, "error": "output_exceeded_max_bytes"}
