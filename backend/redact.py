"""Redaction for text that leaves this machine (LLM prompts) or is stored.

Snapshots from appserver-mcp are already redacted there. This covers what the
operator pastes (stack traces, extra context) and any tool output Pulse forwards:
secret-looking key=value pairs, JSON fields, Authorization headers, credentials in
URLs, and card numbers (Luhn-valid 13-19 digit runs).
"""

from __future__ import annotations

import re
from typing import Any

# Long words match anywhere in a name; short ones (pan, pin...) only as a whole name part,
# so `company` or `shipping` are left alone while `card_pan` and `cardPan` are not.
_LONG = r"(?:password|passwd|secret|token|api[-_]?key|apikey|access[-_]?key|private[-_]?key|credential|authorization|session[-_]?id|cookie)"
_SHORT = r"(?:pwd|pin|pan|ssn|cvv|cvc)"
SECRET_NAME = re.compile(
    rf"(?i:{_LONG})|(?:^|[_.\-])(?i:{_SHORT})(?:$|[_.\-])|[a-z](?:Pwd|Pin|Pan|Ssn|Cvv|Cvc)(?:$|[A-Z_])"
)
_KEY = rf"(?:[\w.\-]*(?i:{_LONG})[\w.\-]*|(?<![A-Za-z0-9])(?:[\w\-]*[_.\-])?(?i:{_SHORT})(?![A-Za-z0-9])(?:[_.\-][\w.\-]*)?)"
_KV = re.compile(rf"(?P<key>{_KEY})(?P<sep>\s*[=:]\s*)(?P<val>\"[^\"]*\"|'[^']*'|[^\s,;&]+)")
_JSON_KV = re.compile(rf"(?P<key>\"{_KEY}\")(?P<sep>\s*:\s*)(?P<val>\"[^\"]*\"|[^\s,}}]+)")
_AUTH = re.compile(r"(?i)\b(authorization|proxy-authorization)\s*:\s*\S+(?:\s+\S+)?")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_URL_CREDS = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^/\s:@]+):(?P<pw>[^/\s@]+)@", re.I)
_LUHN_RUN = re.compile(r"(?<!\d)(\d[\d -]{11,22}\d)(?!\d)")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _mask_card(m: re.Match[str]) -> str:
    raw = m.group(1)
    digits = re.sub(r"\D", "", raw)
    if 13 <= len(digits) <= 19 and _luhn(digits):
        return "****" + digits[-4:]
    return raw


_SOURCE_EXT = (".java", ".kt", ".scala", ".groovy")


def _mask_kv(m: re.Match[str]) -> str:
    # `PasswordEncoder.java:42` in a stack frame is a file and line, not a secret.
    if m.group("key").lower().endswith(_SOURCE_EXT):
        return m.group(0)
    return f"{m.group('key')}{m.group('sep')}***"


def redact_text(text: str) -> str:
    if not text:
        return text or ""
    out = _AUTH.sub(lambda m: f"{m.group(1)}: ***", text)
    out = _BEARER.sub("Bearer ***", out)
    out = _URL_CREDS.sub(lambda m: f"{m.group('scheme')}{m.group('user')}:***@", out)
    out = _JSON_KV.sub(lambda m: f"{m.group('key')}{m.group('sep')}\"***\"", out)
    out = _KV.sub(_mask_kv, out)
    out = _LUHN_RUN.sub(_mask_card, out)
    return out


def redact_locals(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    cleaned = []
    for item in items or []:
        name = str(item.get("name", ""))
        value = item.get("value")
        if SECRET_NAME.search(name):
            value = "***"
        elif isinstance(value, str):
            value = redact_text(value)
        cleaned.append({**item, "value": value})
    return cleaned
