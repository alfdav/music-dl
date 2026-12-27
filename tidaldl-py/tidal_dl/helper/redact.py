"""Redact Tidal tokens and login material from logs and bug text."""

from __future__ import annotations

import logging
import re

_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/=]+")
_JSON_SECRET = re.compile(
    r'(?i)("(?:access_token|refresh_token|token|user_code|verification_uri(?:_complete)?)"\s*:\s*")([^"]+)(")'
)
_ASSIGNED_SECRET = re.compile(
    r"(?i)\b(access_token|refresh_token|user_code|verification_uri(?:_complete)?)\s*[:=]\s*\S+"
)
_URL = re.compile(r"(?i)\b(?:https?|ftp)://[^\s\"'<>]+")
_WINDOWS_PATH = re.compile(r"(?<![\w.~])[A-Za-z]:\\[^\n\"'<>|]+")
_POSIX_PATH = re.compile(r"(?<![\w.~:/])/[^\n\"'<>|]+")


def redact_secrets(text: str | None) -> str:
    """Return ``text`` with tokens, refresh tokens, and device codes removed."""
    if not text:
        return ""
    redacted = _BEARER.sub("Bearer [REDACTED]", text)
    redacted = _JSON_SECRET.sub(r"\1[REDACTED]\3", redacted)
    redacted = _ASSIGNED_SECRET.sub(lambda match: f"{match.group(1)}=[REDACTED]", redacted)
    return redacted


def redact_log_text(text: str | None) -> str:
    """Return ``text`` with secrets, stream links, and file paths removed."""
    redacted = redact_secrets(text)
    redacted = _URL.sub("[REDACTED_URL]", redacted)
    redacted = _WINDOWS_PATH.sub("[REDACTED_PATH]", redacted)
    redacted = _POSIX_PATH.sub("[REDACTED_PATH]", redacted)
    return redacted


class _RecordRedactingFilter:
    """Logging filter base: redacts every record's formatted message in place."""

    _redact = staticmethod(redact_secrets)

    def filter(self, record) -> bool:
        try:
            formatted = record.getMessage()
            record.msg = self._redact(formatted)
            record.args = None
        except Exception:  # noqa: BLE001
            # The record could not be formatted — its raw message may carry
            # secrets or paths, so log a placeholder instead of passing it through.
            record.msg = "[unformattable log record redacted]"
            record.args = None
        return True


class RedactingFilter(_RecordRedactingFilter):
    """Logging filter that redacts secrets on every record."""


class LogRedactingFilter(_RecordRedactingFilter):
    """Logging filter for the local log file: secrets, links and paths."""

    _redact = staticmethod(redact_log_text)


def install_redacting_logging() -> None:
    """Attach a redacting filter to the root logger and existing handlers."""
    redactor = RedactingFilter()
    root = logging.getLogger()
    root.addFilter(redactor)
    for handler in root.handlers:
        handler.addFilter(redactor)
    logging.getLogger("music-dl").addFilter(redactor)
