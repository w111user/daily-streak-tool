"""Structured security audit logger for Telegram authentication & RBAC events."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Iterator, Mapping

from daily_streak.telegram.logs import redact_secrets


logger = logging.getLogger("daily_streak.telegram.auth_audit")

DEFAULT_AUDIT_MAX_BYTES = 256 * 1024  # 256 KiB per file (bounded <= ~1.5 MiB with 5 backups)
DEFAULT_AUDIT_BACKUP_COUNT = 5

AUTH_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "login_success",
        "login_failure",
        "lockout",
        "session_created",
        "session_renewed",
        "session_expired",
        "logout",
        "password_hash_rotation",
        "owner_auth_change",
        "rejected_privileged_op",
    }
)

_SENSITIVE_DETAIL_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "hash",
    "token",
    "cookie",
    "secret",
    "text",
    "message",
    "raw",
)

_AUDIT_LOCKS_GUARD = threading.Lock()
_AUDIT_LOCKS: dict[Path, threading.RLock] = {}


def _get_audit_path_lock(audit_path: Path) -> threading.RLock:
    resolved = audit_path.resolve()
    with _AUDIT_LOCKS_GUARD:
        lock = _AUDIT_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _AUDIT_LOCKS[resolved] = lock
        return lock


def _sanitize_value(key: str, value: Any) -> Any:
    lower_key = key.lower()
    if any(tok in lower_key for tok in _SENSITIVE_DETAIL_TOKENS) and lower_key not in {
        "message_deleted",
        "password_message_deleted",
        "password_hash_rotated",
    }:
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {str(k): _sanitize_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_sanitize_value(key, item) for item in value]
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_secrets(str(value))


class AuthAuditLogger:
    """Thread-safe, process-locked, bounded-rotation JSONL audit logger."""

    def __init__(
        self,
        audit_log_path: Path | str | None = None,
        *,
        now_provider: Callable[[], datetime] | None = None,
        max_bytes: int = DEFAULT_AUDIT_MAX_BYTES,
        backup_count: int = DEFAULT_AUDIT_BACKUP_COUNT,
        file_mode: int = 0o600,
    ) -> None:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer.")
        if isinstance(backup_count, bool) or not isinstance(backup_count, int) or backup_count < 0:
            raise ValueError("backup_count must be a non-negative integer.")

        self.audit_log_path = Path(audit_log_path) if audit_log_path is not None else None
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.file_mode = file_mode
        self._lock: threading.RLock | threading.Lock = (
            _get_audit_path_lock(self.audit_log_path)
            if self.audit_log_path is not None
            else threading.Lock()
        )
        self._lock_file_path = (
            self.audit_log_path.parent / f".{self.audit_log_path.name}.lock"
            if self.audit_log_path is not None
            else None
        )

    def rotated_path(self, index: int) -> Path:
        """Return the path for rotated backup index (1..backup_count)."""
        if self.audit_log_path is None:
            raise RuntimeError("No audit_log_path configured.")
        return self.audit_log_path.parent / f"{self.audit_log_path.name}.{index}"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        assert self.audit_log_path is not None
        assert self._lock_file_path is not None
        with self._lock:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(self._lock_file_path, flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _rotate_if_needed_unlocked(self, incoming_bytes_len: int) -> None:
        assert self.audit_log_path is not None
        if not self.audit_log_path.exists():
            return
        try:
            current_size = self.audit_log_path.stat().st_size
        except OSError:
            return

        if current_size <= 0 or (current_size + incoming_bytes_len) <= self.max_bytes:
            return

        if self.backup_count == 0:
            fd, tmp_name = tempfile.mkstemp(
                dir=self.audit_log_path.parent,
                prefix=f".{self.audit_log_path.name}.",
                suffix=".tmp",
            )
            tmp_path = Path(tmp_name)
            try:
                os.fchmod(fd, self.file_mode)
                os.fsync(fd)
                os.close(fd)
                os.replace(tmp_path, self.audit_log_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            return

        # Clean up oldest allowed backup and any excess backups beyond backup_count
        for excess in list(self.audit_log_path.parent.glob(f"{self.audit_log_path.name}.*")):
            suffix = excess.name[len(self.audit_log_path.name) + 1 :]
            if suffix.isdigit() and int(suffix) >= self.backup_count:
                excess.unlink(missing_ok=True)

        for idx in range(self.backup_count, 1, -1):
            src = self.rotated_path(idx - 1)
            dst = self.rotated_path(idx)
            if src.exists():
                os.chmod(src, self.file_mode)
                os.replace(src, dst)

        backup_1 = self.rotated_path(1)
        os.chmod(self.audit_log_path, self.file_mode)
        os.replace(self.audit_log_path, backup_1)

    def record(
        self,
        action: str,
        *,
        user_id: int | None,
        outcome: str,
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an authentication or authorization audit event with bounded atomic rotation."""
        now = self.now_provider()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        clean_details: dict[str, Any] = {}
        if isinstance(details, Mapping):
            for k, v in details.items():
                key_str = str(k)
                clean_details[key_str] = _sanitize_value(key_str, v)

        entry: dict[str, Any] = {
            "timestamp": now.isoformat(),
            "user_id": int(user_id) if user_id is not None else None,
            "action": str(action),
            "outcome": str(outcome),
        }
        if clean_details:
            entry["details"] = clean_details

        log_line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        level = logging.WARNING if outcome in {"denied", "failure", "locked_out", "error"} else logging.INFO
        logger.log(
            level,
            "telegram_auth_audit action=%s user_id=%s outcome=%s",
            entry["action"],
            entry["user_id"],
            entry["outcome"],
        )

        if self.audit_log_path is not None:
            payload = (log_line + "\n").encode("utf-8")
            try:
                with self._locked():
                    self._rotate_if_needed_unlocked(len(payload))
                    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
                    fd = os.open(self.audit_log_path, flags, self.file_mode)
                    try:
                        os.fchmod(fd, self.file_mode)
                        written = 0
                        while written < len(payload):
                            written += os.write(fd, payload[written:])
                        os.fsync(fd)
                    finally:
                        os.close(fd)
            except Exception as exc:
                logger.warning("Failed to persist auth audit entry to %s: %s", self.audit_log_path, exc)

        return entry

    def read_entries(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Read persisted audit entries from the active JSONL file if present."""
        if self.audit_log_path is None or not self.audit_log_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        with self._locked():
            lines = self.audit_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if limit is not None and limit > 0:
            lines = lines[-limit:]
        for line in lines:
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                entries.append(parsed)
        return entries
