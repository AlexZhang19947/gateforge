"""Unified secret scanner and redaction pipeline.

All persisted trace events, CAS blobs, contract payloads, and logs must pass
through this module before touching disk.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "<REDACTED>"

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("slack_app_token", re.compile(r"\bxapp-[A-Za-z0-9-]{10,}\b")),
    ("linear_key", re.compile(r"\blin_api_[A-Za-z0-9]{16,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_header", re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)(?!<REDACTED>)([A-Za-z0-9._~+/=-]{8,})")),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|SECRET|PASSWORD|PRIVATE_KEY)[A-Z0-9_]*)"
            r"(\s*[:=]\s*['\"]?)(?!<REDACTED>)([^\s'\",;}{]{6,})(['\"]?)"
        ),
    ),
)


def redact_text(text: str) -> str:
    """Replace recognized secret patterns in text with a safe placeholder."""
    result = text
    for name, pattern in _SECRET_PATTERNS:
        if name == "bearer_header":
            result = pattern.sub(rf"\1{REDACTED}", result)
        elif name == "kv_secret":
            result = pattern.sub(rf"\1\2{REDACTED}\4", result)
        else:
            result = pattern.sub(REDACTED, result)
    return result


def contains_secret(text: str) -> bool:
    """Return True if any recognized secret pattern is present in text."""
    return any(pattern.search(text) is not None for _, pattern in _SECRET_PATTERNS)


def redact_obj(obj: Any) -> Any:
    """Recursively redact strings in JSON-compatible structures."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(item) for item in obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    return obj
