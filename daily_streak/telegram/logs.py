"""Bounded, secret-redacted log reader for Telegram Controller v2."""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Sequence


logger = logging.getLogger(__name__)

# Secret redaction regular expressions
REDACTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"((?:sessionid|session_id)\s*[:=]\s*)[^\s;&\"']+", re.IGNORECASE), r"\1[REDACTED_SESSION]"),
    (re.compile(r"((?:ttwid)\s*[:=]\s*)[^\s;&\"']+", re.IGNORECASE), r"\1[REDACTED_TTWID]"),
    (re.compile(r"([0-9]{8,12}:[a-zA-Z0-9_\-]{30,45})"), "[REDACTED_BOT_TOKEN]"),
    (re.compile(r"((?:bot_token|token)\s*[:=]\s*[\"']?)[^\s;&\"',}]+([\"']?)", re.IGNORECASE), r"\1[REDACTED_BOT_TOKEN]\2"),
    (re.compile(r"\$argon2(?:id|i|d)\$[^\s\"'}]+"), "[REDACTED_PASSWORD_HASH]"),
    (re.compile(r"(password_hash\s*[:=]\s*[\"']?)[^\s;&\"'}]+([\"']?)", re.IGNORECASE), r"\1[REDACTED_PASSWORD_HASH]\2"),
    (re.compile(r"(password\s*[:=]\s*[\"']?)[^\s;&\"'}]+([\"']?)", re.IGNORECASE), r"\1[REDACTED_PASSWORD]\2"),
    (re.compile(r"((?:device_id)\s*[:=]\s*)[0-9]{15,22}", re.IGNORECASE), r"\1[REDACTED_DEVICE_ID]"),
    (re.compile(r"(Authorization:\s*Bearer\s+)[^\s\"']+", re.IGNORECASE), r"\1[REDACTED_AUTH]"),
    (re.compile(r"((?:passport_csrf_token|sid_guard|sid_tt)\s*[:=]\s*)[^\s;&\"']+", re.IGNORECASE), r"\1[REDACTED_COOKIE]"),
    (re.compile(r"((?:msToken|X-Bogus|_signature)\s*[:=]\s*)[^\s;&\"']+", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
]


def redact_secrets(text: str) -> str:
    """Sanitize log text to prevent leaking credentials or device context."""
    redacted = text
    for pattern, replacement in REDACTION_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class LogReader:
    """Reads and sanitizes application logs safely."""

    def __init__(self, log_path: Path | str) -> None:
        self.log_path = Path(log_path)

    def read_tail(
        self,
        *,
        limit: int = 25,
        level_filter: str | None = None,
    ) -> list[str]:
        """Read the last `limit` lines from the log file with optional severity filtering."""
        if not self.log_path.is_file():
            return [f"Log file not found at {self.log_path}"]

        try:
            with self.log_path.open("r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except Exception as exc:
            return [f"Failed to read log file: {exc}"]

        # Filter by severity if requested
        if level_filter:
            lvl = level_filter.upper()
            lines = [line for line in lines if lvl in line.upper()]

        # Slice tail
        tail_lines = lines[-limit:] if limit > 0 else lines

        # Redact secrets
        return [redact_secrets(line.rstrip()) for line in tail_lines]

    def format_for_telegram(
        self,
        lines: Sequence[str],
        *,
        title: str = "Nhật ký hệ thống (Logs)",
    ) -> str:
        """Format redacted log lines for Telegram message code block."""
        if not lines:
            return f"📋 *{title}*\n\n_(Không có dữ liệu nhật ký phù hợp)_"

        body = "\n".join(lines)
        # Avoid exceeding Telegram's 4096 character message limit
        if len(body) > 3500:
            body = "...\n" + body[-3450:]

        return f"📋 *{title}*\n```\n{body}\n```"
