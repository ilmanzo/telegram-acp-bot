"""Redaction of secrets (Telegram bot token and similar) before they reach logs."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

REDACTED = "<redacted>"

_TOKEN_FLAG = "--telegram-token"
_MIN_ABBREVIATION_LENGTH = 3  # argparse accepts any unambiguous prefix of a long option, e.g. ``--t``.
_SECRET_ASSIGNMENT = re.compile(r"^([A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD)[A-Za-z0-9_]*)=.*$", re.DOTALL)
_BOT_URL_TOKEN = re.compile(r"(?<=bot)\d{5,}:[A-Za-z0-9_-]{20,}")

_SECRETS: set[str] = set()


def register_secret(value: str) -> None:
    """Remember a secret so `redact_text` and `redact_argv` mask it everywhere it appears."""

    if value:
        _SECRETS.add(value)


def redact_text(text: str) -> str:
    """Mask registered secrets and Telegram ``bot<token>`` URL segments in *text*."""

    # Longest first so a secret that contains another one is masked entirely.
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return _BOT_URL_TOKEN.sub(REDACTED, text)


def _is_token_flag(flag: str) -> bool:
    return len(flag) >= _MIN_ABBREVIATION_LENGTH and _TOKEN_FLAG.startswith(flag)


def redact_argv(argv: Iterable[str]) -> list[str]:
    """Return a copy of *argv* that is safe to log.

    Masks the value of `--telegram-token` in both ``--flag VALUE`` and ``--flag=VALUE``
    forms (including argparse prefix abbreviations), ``NAME=value`` assignments whose name
    looks secret (``*TOKEN*``, ``*SECRET*``, ``*PASSWORD*``) and any registered secret.
    """

    redacted: list[str] = []
    mask_next = False
    for arg in argv:
        if mask_next:
            mask_next = False
            redacted.append(REDACTED)
            continue
        flag, separator, _ = arg.partition("=")
        if _is_token_flag(flag):
            if separator:
                redacted.append(f"{flag}={REDACTED}")
            else:
                redacted.append(arg)
                mask_next = True
            continue
        if assignment := _SECRET_ASSIGNMENT.match(arg):
            redacted.append(f"{assignment.group(1)}={REDACTED}")
            continue
        redacted.append(redact_text(arg))
    return redacted


class RedactingFilter(logging.Filter):
    """Handler filter that masks secrets in messages, arguments and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = redact_text(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        if record.exc_info:
            trace = logging.Formatter().formatException(record.exc_info)
            redacted_trace = redact_text(trace)
            if redacted_trace != trace:
                record.msg = f"{record.msg}\n{redacted_trace}"
                record.exc_info = record.exc_text = None
        return True
