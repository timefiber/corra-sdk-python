"""Logging: the ``corra`` logger and its children, with secrets redacted.

The SDK never formats a secret into a log message. As a second line of defence every SDK logger
carries :class:`RedactingFilter`, which scrubs bearer/basic credentials, token answers and
anything that looks like a secret access key from a record before any handler sees it.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

ROOT_LOGGER = "corra"

_PATTERNS = (
    # Authorization: Bearer <token> / Basic <b64>
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 ***"),
    # key=value / "key": "value" pairs whose key names a secret
    (re.compile(r"(?i)((?:secret[_-]?access[_-]?key|client[_-]?secret|access[_-]?token|password|"
                r"corra_secret_access_key|authorization)[\"']?\s*[:=]\s*[\"']?)[^\s\"',&}]+"), r"\1***"),
    # A JWT anywhere
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), "***jwt***"),
)


def redact(text: str) -> str:
    """``text`` with credentials replaced by ``***``."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def short_key_id(access_key_id: Optional[str]) -> str:
    """An access key ID in the shortened form logs use: ``CAKQ…5C7H``."""
    if not access_key_id:
        return "<none>"
    if len(access_key_id) <= 8:
        return access_key_id[:2] + "…"
    return f"{access_key_id[:4]}…{access_key_id[-4:]}"


class RedactingFilter(logging.Filter):
    """Removes credentials from a record's message and arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - a broken format string: leave it to logging
            return True
        cleaned = redact(message)
        if cleaned != message or record.args:
            record.msg = cleaned
            record.args = None
        if record.exc_info and record.exc_info[1] is not None and not getattr(record, "_corra_redacted", False):
            # Exception text is formatted later by the handler; render it now, redacted.
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
            record._corra_redacted = True  # type: ignore[attr-defined]
        return True


_FILTER = RedactingFilter()


def get_logger(name: str = ROOT_LOGGER) -> logging.Logger:
    """An SDK logger (``corra`` or ``corra.<child>``) with the redacting filter attached."""
    if name != ROOT_LOGGER and not name.startswith(ROOT_LOGGER + "."):
        name = f"{ROOT_LOGGER}.{name}"
    logger = logging.getLogger(name)
    if _FILTER not in logger.filters:
        logger.addFilter(_FILTER)
    return logger


get_logger(ROOT_LOGGER).addHandler(logging.NullHandler())


def set_stream_logger(name: str = ROOT_LOGGER, level: int = logging.DEBUG,
                      format_string: Optional[str] = None) -> logging.Handler:
    """Send ``name``'s log records (and its children's) to stderr, like ``boto3.set_stream_logger``.

    For debugging. In applications, configure logging your usual way; the SDK only adds a
    ``NullHandler``.
    """
    if format_string is None:
        format_string = "%(asctime)s %(name)s [%(levelname)s] %(message)s"
    logger = get_logger(name)
    logger.setLevel(level)
    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(format_string))
    handler.addFilter(_FILTER)
    logger.addHandler(handler)
    return handler


def kv(**fields: Any) -> str:
    """``key=value`` pairs for a log line (None values left out)."""
    return " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
