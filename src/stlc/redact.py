"""Secret redaction applied to everything that is logged, audited, sent to an LLM, or reported.

Two layers: exact values of known secret environment variables, and patterns that look like
credentials on a command line, in a URL query string, or in an auth header (decision D3).
"""

from __future__ import annotations

import os
import re
from typing import Any

SECRET_ENV_VARS = (
    "LT_ACCESS_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "M365_PASSWORD",
)
MASK = "[REDACTED]"
_PATTERNS = [
    re.compile(r"(?i)(--(?:key|access-key|accesskey|password|token)[=\s]+)(\S+)"),
    re.compile(r"(?i)([?&](?:accessKey|access_key|key|token|password)=)([^&\s\"']+)"),
    re.compile(r"(?i)(authorization:\s*(?:bearer|basic)\s+)(\S+)"),
    re.compile(r"(?i)(x-api-key:\s*)(\S+)"),
    re.compile(r"(sk-ant-[A-Za-z0-9_\-]{8,})"),
    re.compile(r"(?i)(https?://)([^/\s:@]+):([^@\s/]+)@"),  # user:pass@host
    re.compile(r"(/share/)([A-Za-z0-9_\-]{12,})"),  # TestMu share link: a bearer URL
]


def _secret_values() -> list[str]:
    vals = [os.environ.get(name, "") for name in SECRET_ENV_VARS]
    return sorted({v for v in vals if len(v) >= 4}, key=len, reverse=True)


def redact_text(text: str) -> str:
    """Mask known secret values and credential-shaped substrings."""
    for value in _secret_values():
        text = text.replace(value, MASK)
    for pat in _PATTERNS:
        if pat.groups == 1:
            text = pat.sub(MASK, text)
        elif pat.groups == 3:
            text = pat.sub(lambda m: f"{m.group(1)}{MASK}@", text)
        else:
            text = pat.sub(lambda m: f"{m.group(1)}{MASK}", text)
    return text


def redact(obj: Any) -> Any:
    """Recursively redact strings inside dicts / lists / tuples."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {k: redact(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return type(obj)(redact(v) for v in obj)
    return obj
