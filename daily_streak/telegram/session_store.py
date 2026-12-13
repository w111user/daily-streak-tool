"""Dynamic Operator authentication & ConfigSessionStore backed by config.json."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
from typing import Any, Iterator, Mapping

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from daily_streak.telegram.auth_audit import AuthAuditLogger


DEFAULT_IDLE_TIMEOUT_MINUTES = 60
DEFAULT_ABSOLUTE_TIMEOUT_HOURS = 12.0
DEFAULT_WARNING_BEFORE_EXPIRY_MINUTES = 5
DEFAULT_MAX_FAILED_ATTEMPTS = 5
DEFAULT_LOCKOUT_MINUTES = 15

_ARGON2_HASHER = PasswordHasher(
    type=Type.ID,
    time_cost=3,
    memory_cost=19456,
    parallelism=1,
    hash_len=32,
    salt_len=16,
)
_ARGON2_LOCK = threading.Lock()

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}


def _get_path_lock(config_path: Path) -> threading.RLock:
    resolved = config_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


class ConfigSessionStoreError(ValueError):
    """Raised when configuration or operator_auth state is missing, corrupt, or invalid."""


@dataclass(frozen=True)
class SessionPolicy:
    """Validated session timeout and lockout policy."""

    idle_timeout_minutes: int = DEFAULT_IDLE_TIMEOUT_MINUTES
    absolute_timeout_hours: float = DEFAULT_ABSOLUTE_TIMEOUT_HOURS
    warning_before_expiry_minutes: int = DEFAULT_WARNING_BEFORE_EXPIRY_MINUTES
    max_failed_attempts: int = DEFAULT_MAX_FAILED_ATTEMPTS
    lockout_minutes: int = DEFAULT_LOCKOUT_MINUTES


@dataclass(frozen=True)
class AuthAttemptResult:
    """Result of an Operator password authentication attempt."""

    success: bool
    status: str  # AUTHENTICATED | INVALID_PASSWORD | LOCKED_OUT | DISABLED | ERROR
    user_id: int
    session: dict[str, Any] | None = None
    locked_until: datetime | None = None
    remaining_lockout_seconds: int = 0
    failed_attempts: int = 0
    error: str | None = None


@dataclass(frozen=True)
class SessionStatus:
    """Point-in-time status for a user's dynamic Operator session."""

    active: bool
    status: str  # ACTIVE | EXPIRED | NONE | INVALIDATED
    user_id: int | None
    issued_at: datetime | None = None
    last_activity_at: datetime | None = None
    idle_expires_at: datetime | None = None
    absolute_expires_at: datetime | None = None
    remaining_idle_seconds: int = 0
    remaining_absolute_seconds: int = 0
    expiring_soon: bool = False
    warning_before_expiry_minutes: int = DEFAULT_WARNING_BEFORE_EXPIRY_MINUTES


def hash_operator_password(plaintext: str) -> str:
    """Hash a plaintext Operator password using Argon2id with a random salt."""
    if not isinstance(plaintext, str) or not plaintext.strip():
        raise ValueError("Operator password must be a non-empty string.")
    with _ARGON2_LOCK:
        return _ARGON2_HASHER.hash(plaintext)


def verify_operator_password(password_hash: str, plaintext: str) -> bool:
    """Verify a plaintext password against a stored Argon2id PHC hash."""
    if not isinstance(password_hash, str) or not password_hash.startswith("$argon2id$"):
        return False
    if not isinstance(plaintext, str) or not plaintext:
        return False
    try:
        with _ARGON2_LOCK:
            return bool(_ARGON2_HASHER.verify(password_hash, plaintext))
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def password_hash_fingerprint(password_hash: str) -> str:
    """Compute a non-reversible SHA-256 fingerprint of a stored Argon2id hash string."""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()


def _parse_iso_datetime(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ConfigSessionStoreError(f"Field '{field_name}' must be a non-empty ISO-8601 timestamp string.")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ConfigSessionStoreError(f"Field '{field_name}' has invalid ISO-8601 timestamp.") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_positive_int_id(raw_key: Any, context: str) -> int:
    if isinstance(raw_key, bool):
        raise ConfigSessionStoreError(f"Invalid numeric user ID in {context}.")
    if isinstance(raw_key, int):
        uid = raw_key
    elif isinstance(raw_key, str) and raw_key.strip().isdigit():
        uid = int(raw_key.strip())
    else:
        raise ConfigSessionStoreError(f"Invalid numeric user ID in {context}: {raw_key!r}")
    if uid <= 0:
        raise ConfigSessionStoreError(f"User ID must be positive in {context}: {uid}")
    return uid


def _validate_authorized_users(auth_users: Any) -> set[int]:
    if auth_users is None:
        return set()
    if not isinstance(auth_users, Mapping):
        raise ConfigSessionStoreError("telegram.authorized_users must be a JSON object.")

    owners: set[int] = set()
    for role_key in ("owners", "operators", "viewers"):
        if role_key not in auth_users or auth_users[role_key] is None:
            continue
        raw_list = auth_users[role_key]
        if not isinstance(raw_list, list):
            raise ConfigSessionStoreError(f"telegram.authorized_users.{role_key} must be a list.")
        for item in raw_list:
            uid = _validate_positive_int_id(item, f"telegram.authorized_users.{role_key}")
            if role_key == "owners":
                owners.add(uid)
    return owners


def validate_operator_auth_schema(config: Any) -> SessionPolicy:
    """Strictly validate config['telegram']['operator_auth'] and authorized_users.

    Backward compatible: if telegram.operator_auth is absent, returns default disabled policy.
    Raises ConfigSessionStoreError on any malformed structure or type mismatch.
    """
    if not isinstance(config, Mapping):
        raise ConfigSessionStoreError("Configuration root must be a JSON object.")

    raw_tg = config.get("telegram")
    if raw_tg is None:
        return SessionPolicy()
    if not isinstance(raw_tg, Mapping):
        raise ConfigSessionStoreError("Configuration 'telegram' section must be a JSON object.")

    _validate_authorized_users(raw_tg.get("authorized_users"))

    if "operator_auth" not in raw_tg or raw_tg["operator_auth"] is None:
        return SessionPolicy()

    op_auth = raw_tg["operator_auth"]
    if not isinstance(op_auth, Mapping):
        raise ConfigSessionStoreError("telegram.operator_auth must be a JSON object.")

    enabled = op_auth.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigSessionStoreError("telegram.operator_auth.enabled must be a boolean.")

    pw_hash = op_auth.get("password_hash", "")
    if pw_hash is None:
        pw_hash = ""
    if not isinstance(pw_hash, str):
        raise ConfigSessionStoreError("telegram.operator_auth.password_hash must be a string.")
    if enabled and (not pw_hash or not pw_hash.startswith("$argon2id$")):
        raise ConfigSessionStoreError("telegram.operator_auth.password_hash must be an Argon2id hash when enabled=true.")
    if pw_hash and not pw_hash.startswith("$argon2id$"):
        raise ConfigSessionStoreError("telegram.operator_auth.password_hash must use $argon2id$ format.")

    raw_policy = op_auth.get("session_policy", {})
    if raw_policy is None:
        raw_policy = {}
    if not isinstance(raw_policy, Mapping):
        raise ConfigSessionStoreError("telegram.operator_auth.session_policy must be a JSON object.")

    idle_mins = raw_policy.get("idle_timeout_minutes", DEFAULT_IDLE_TIMEOUT_MINUTES)
    if isinstance(idle_mins, bool) or not isinstance(idle_mins, int) or idle_mins <= 0:
        raise ConfigSessionStoreError("session_policy.idle_timeout_minutes must be an integer > 0.")

    abs_hours = raw_policy.get("absolute_timeout_hours", DEFAULT_ABSOLUTE_TIMEOUT_HOURS)
    if isinstance(abs_hours, bool) or not isinstance(abs_hours, (int, float)) or float(abs_hours) <= 0:
        raise ConfigSessionStoreError("session_policy.absolute_timeout_hours must be a number > 0.")

    warn_mins = raw_policy.get("warning_before_expiry_minutes", DEFAULT_WARNING_BEFORE_EXPIRY_MINUTES)
    if isinstance(warn_mins, bool) or not isinstance(warn_mins, int) or warn_mins < 0:
        raise ConfigSessionStoreError("session_policy.warning_before_expiry_minutes must be an integer >= 0.")

    max_attempts = op_auth.get("max_failed_attempts", DEFAULT_MAX_FAILED_ATTEMPTS)
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts <= 0:
        raise ConfigSessionStoreError("telegram.operator_auth.max_failed_attempts must be an integer > 0.")

    lockout_mins = op_auth.get("lockout_minutes", DEFAULT_LOCKOUT_MINUTES)
    if isinstance(lockout_mins, bool) or not isinstance(lockout_mins, int) or lockout_mins <= 0:
        raise ConfigSessionStoreError("telegram.operator_auth.lockout_minutes must be an integer > 0.")

    sessions = op_auth.get("sessions", {})
    if sessions is not None:
        if not isinstance(sessions, Mapping):
            raise ConfigSessionStoreError("telegram.operator_auth.sessions must be a JSON object.")
        for key, entry in sessions.items():
            key_uid = _validate_positive_int_id(key, "telegram.operator_auth.sessions key")
            if not isinstance(entry, Mapping):
                raise ConfigSessionStoreError(f"Session entry for {key} must be a JSON object.")
            entry_uid = _validate_positive_int_id(entry.get("user_id"), f"sessions[{key}].user_id")
            if entry_uid != key_uid:
                raise ConfigSessionStoreError(f"Session key {key_uid} does not match user_id {entry_uid}.")
            sid = entry.get("session_id")
            if not isinstance(sid, str) or not sid.strip():
                raise ConfigSessionStoreError(f"sessions[{key}].session_id must be a non-empty string.")
            if entry.get("role") != "OPERATOR":
                raise ConfigSessionStoreError(f"sessions[{key}].role must be 'OPERATOR'.")
            _parse_iso_datetime(entry.get("issued_at"), f"sessions[{key}].issued_at")
            _parse_iso_datetime(entry.get("last_activity_at"), f"sessions[{key}].last_activity_at")
            _parse_iso_datetime(entry.get("idle_expires_at"), f"sessions[{key}].idle_expires_at")
            _parse_iso_datetime(entry.get("absolute_expires_at"), f"sessions[{key}].absolute_expires_at")
            digest = entry.get("password_hash_digest")
            if not isinstance(digest, str) or not digest.strip():
                raise ConfigSessionStoreError(f"sessions[{key}].password_hash_digest must be a non-empty string.")

    rate_limits = op_auth.get("rate_limits", {})
    if rate_limits is not None:
        if not isinstance(rate_limits, Mapping):
            raise ConfigSessionStoreError("telegram.operator_auth.rate_limits must be a JSON object.")
        for key, entry in rate_limits.items():
            _validate_positive_int_id(key, "telegram.operator_auth.rate_limits key")
            if not isinstance(entry, Mapping):
                raise ConfigSessionStoreError(f"Rate limit entry for {key} must be a JSON object.")
            failed = entry.get("failed_attempts", 0)
            if isinstance(failed, bool) or not isinstance(failed, int) or failed < 0:
                raise ConfigSessionStoreError(f"rate_limits[{key}].failed_attempts must be an integer >= 0.")
            for dt_field in ("first_failed_at", "last_failed_at", "locked_until"):
                if entry.get(dt_field) is not None:
                    _parse_iso_datetime(entry.get(dt_field), f"rate_limits[{key}].{dt_field}")

    return SessionPolicy(
        idle_timeout_minutes=idle_mins,
        absolute_timeout_hours=float(abs_hours),
        warning_before_expiry_minutes=warn_mins,
        max_failed_attempts=max_attempts,
        lockout_minutes=lockout_mins,
    )


class ConfigSessionStore:
    """Thread-safe, process-locked, atomic Operator session & lockout store in config.json."""

    def __init__(
        self,
        config_path: Path | str,
        *,
        now_provider: Callable[[], datetime] | None = None,
        audit_logger: AuthAuditLogger | None = None,
        file_mode: int = 0o600,
    ) -> None:
        self.config_path = Path(config_path)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.audit_logger = audit_logger
        self.file_mode = file_mode
        self._thread_lock = _get_path_lock(self.config_path)
        self._lock_file_path = self.config_path.parent / f".{self.config_path.name}.lock"
        self._last_observed_owners: set[int] | None = None

    def _now_utc(self) -> datetime:
        now = self.now_provider()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _emit_audit(
        self,
        action: str,
        *,
        user_id: int | None,
        outcome: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if self.audit_logger is not None:
            self.audit_logger.record(action, user_id=user_id, outcome=outcome, details=details)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._thread_lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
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

    def _read_and_validate_unlocked(self) -> tuple[dict[str, Any], SessionPolicy]:
        if not self.config_path.exists():
            raise ConfigSessionStoreError(f"Configuration file not found: {self.config_path}")
        try:
            raw_text = self.config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigSessionStoreError(f"Unable to read configuration file: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ConfigSessionStoreError(f"Malformed JSON in configuration file: {exc}") from exc

        policy = validate_operator_auth_schema(parsed)
        assert isinstance(parsed, dict)

        raw_tg = parsed.get("telegram")
        if isinstance(raw_tg, Mapping):
            owners = _validate_authorized_users(raw_tg.get("authorized_users"))
            legacy_owner = raw_tg.get("owner_id") or raw_tg.get("user_id")
            if legacy_owner is not None:
                try:
                    owners.add(int(legacy_owner))
                except (ValueError, TypeError):
                    pass
            legacy_auth = raw_tg.get("authorized_user")
            if legacy_auth is not None:
                try:
                    owners.add(int(legacy_auth))
                except (ValueError, TypeError):
                    pass
            if self._last_observed_owners is None:
                self._last_observed_owners = set(owners)
            elif owners != self._last_observed_owners:
                added = sorted(owners - self._last_observed_owners)
                removed = sorted(self._last_observed_owners - owners)
                self._last_observed_owners = set(owners)
                self._emit_audit(
                    "owner_auth_change",
                    user_id=None,
                    outcome="updated",
                    details={"added_count": len(added), "removed_count": len(removed), "owner_count": len(owners)},
                )

        return parsed, policy

    def _write_atomic_unlocked(self, config: dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self.config_path.parent,
            prefix=f".{self.config_path.name}.",
            suffix=".tmp",
            text=True,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(config, file, indent=2, ensure_ascii=False)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary_path, self.file_mode)
            os.replace(temporary_path, self.config_path)
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _ensure_operator_auth_dicts(config: dict[str, Any]) -> dict[str, Any]:
        tg = config.setdefault("telegram", {})
        if not isinstance(tg, dict):
            raise ConfigSessionStoreError("Configuration 'telegram' section must be a JSON object.")
        op_auth = tg.setdefault("operator_auth", {})
        if not isinstance(op_auth, dict):
            raise ConfigSessionStoreError("telegram.operator_auth must be a JSON object.")
        if "sessions" not in op_auth or op_auth["sessions"] is None:
            op_auth["sessions"] = {}
        if "rate_limits" not in op_auth or op_auth["rate_limits"] is None:
            op_auth["rate_limits"] = {}
        return op_auth

    def load_validated_config(self) -> dict[str, Any]:
        """Load and strictly validate config.json (fail-closed on any corruption)."""
        with self._locked():
            cfg, _ = self._read_and_validate_unlocked()
            return deepcopy(cfg)

    def get_owner_ids(self) -> set[int]:
        """Return currently configured Owner IDs from validated config.json."""
        with self._locked():
            cfg, _ = self._read_and_validate_unlocked()
            tg = cfg.get("telegram", {})
            if not isinstance(tg, Mapping):
                return set()
            owners = _validate_authorized_users(tg.get("authorized_users"))
            for k in ("owner_id", "user_id", "authorized_user"):
                raw_v = tg.get(k)
                if raw_v is not None:
                    try:
                        owners.add(int(raw_v))
                    except (ValueError, TypeError):
                        pass
            return owners

    def _purge_invalidated_or_expired_unlocked(
        self,
        config: dict[str, Any],
        policy: SessionPolicy,
        now: datetime,
    ) -> tuple[bool, set[int]]:
        """Purge sessions invalidated by hash rotation/disablement or expiration.

        Returns (config_mutated, set_of_user_ids_whose_sessions_just_expired).
        """
        raw_tg = config.get("telegram")
        if not isinstance(raw_tg, dict):
            return False, set()
        op_auth = raw_tg.get("operator_auth")
        if not isinstance(op_auth, dict):
            return False, set()

        sessions = op_auth.get("sessions")
        if not isinstance(sessions, dict) or not sessions:
            return False, set()

        enabled = bool(op_auth.get("enabled", False))
        pw_hash = str(op_auth.get("password_hash") or "")
        current_digest = password_hash_fingerprint(pw_hash) if (enabled and pw_hash) else ""

        mutated = False
        expired_uids: set[int] = set()
        rotated_uids: list[int] = []

        for key in list(sessions.keys()):
            entry = sessions[key]
            uid = int(key)
            entry_digest = str(entry.get("password_hash_digest", ""))
            if not enabled or not current_digest or entry_digest != current_digest:
                del sessions[key]
                rotated_uids.append(uid)
                mutated = True
                continue

            idle_exp = _parse_iso_datetime(entry["idle_expires_at"], f"sessions[{key}].idle_expires_at")
            abs_exp = _parse_iso_datetime(entry["absolute_expires_at"], f"sessions[{key}].absolute_expires_at")
            if now >= idle_exp or now >= abs_exp:
                del sessions[key]
                expired_uids.add(uid)
                mutated = True
                reason = "absolute_timeout" if now >= abs_exp else "idle_timeout"
                self._emit_audit(
                    "session_expired",
                    user_id=uid,
                    outcome="expired",
                    details={"reason": reason},
                )

        if rotated_uids:
            self._emit_audit(
                "password_hash_rotation",
                user_id=None,
                outcome="sessions_invalidated",
                details={"invalidated_user_count": len(rotated_uids)},
            )

        return mutated, expired_uids

    def authenticate(self, user_id: int, plaintext_password: str) -> AuthAttemptResult:
        """Authenticate a numeric Telegram user ID with password, lockout, and session creation."""
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return AuthAttemptResult(
                success=False,
                status="ERROR",
                user_id=0,
                error="Invalid Telegram user ID.",
            )

        now = self._now_utc()
        uid_key = str(user_id)

        with self._locked():
            config, policy = self._read_and_validate_unlocked()
            mutated, _ = self._purge_invalidated_or_expired_unlocked(config, policy, now)

            raw_tg = config.get("telegram")
            if not isinstance(raw_tg, Mapping) or not isinstance(raw_tg.get("operator_auth"), Mapping):
                if mutated:
                    self._write_atomic_unlocked(config)
                self._emit_audit(
                    "login_failure",
                    user_id=user_id,
                    outcome="failure",
                    details={"reason": "operator_auth_disabled"},
                )
                return AuthAttemptResult(
                    success=False,
                    status="DISABLED",
                    user_id=user_id,
                    error="Operator authentication is disabled.",
                )

            op_auth = self._ensure_operator_auth_dicts(config)
            if not bool(op_auth.get("enabled", False)):
                if mutated:
                    self._write_atomic_unlocked(config)
                self._emit_audit(
                    "login_failure",
                    user_id=user_id,
                    outcome="failure",
                    details={"reason": "operator_auth_disabled"},
                )
                return AuthAttemptResult(
                    success=False,
                    status="DISABLED",
                    user_id=user_id,
                    error="Operator authentication is disabled.",
                )

            rate_limits: dict[str, Any] = op_auth["rate_limits"]
            user_rl = dict(rate_limits.get(uid_key) or {})
            locked_until_raw = user_rl.get("locked_until")
            if locked_until_raw is not None:
                locked_until = _parse_iso_datetime(locked_until_raw, f"rate_limits[{uid_key}].locked_until")
                if locked_until > now:
                    if mutated:
                        self._write_atomic_unlocked(config)
                    rem_secs = int((locked_until - now).total_seconds())
                    self._emit_audit(
                        "lockout",
                        user_id=user_id,
                        outcome="locked_out",
                        details={"remaining_seconds": rem_secs},
                    )
                    return AuthAttemptResult(
                        success=False,
                        status="LOCKED_OUT",
                        user_id=user_id,
                        locked_until=locked_until,
                        remaining_lockout_seconds=rem_secs,
                        failed_attempts=int(user_rl.get("failed_attempts", 0)),
                    )
                # Lockout window expired cleanly; reset counter before new check
                rate_limits.pop(uid_key, None)
                user_rl = {}
                mutated = True

            pw_hash = str(op_auth.get("password_hash") or "")
            if not verify_operator_password(pw_hash, plaintext_password):
                failed_count = int(user_rl.get("failed_attempts", 0)) + 1
                first_failed = user_rl.get("first_failed_at") or now.isoformat()
                new_rl: dict[str, Any] = {
                    "failed_attempts": failed_count,
                    "first_failed_at": first_failed,
                    "last_failed_at": now.isoformat(),
                    "locked_until": None,
                }
                locked_until_dt: datetime | None = None
                rem_secs = 0
                status = "INVALID_PASSWORD"
                if failed_count >= policy.max_failed_attempts:
                    locked_until_dt = now + timedelta(minutes=policy.lockout_minutes)
                    new_rl["locked_until"] = locked_until_dt.isoformat()
                    rem_secs = int((locked_until_dt - now).total_seconds())
                    status = "LOCKED_OUT"

                rate_limits[uid_key] = new_rl
                self._write_atomic_unlocked(config)
                self._emit_audit(
                    "login_failure",
                    user_id=user_id,
                    outcome="failure",
                    details={"failed_attempts": failed_count},
                )
                if locked_until_dt is not None:
                    self._emit_audit(
                        "lockout",
                        user_id=user_id,
                        outcome="locked_out",
                        details={"failed_attempts": failed_count, "lockout_minutes": policy.lockout_minutes},
                    )
                return AuthAttemptResult(
                    success=False,
                    status=status,
                    user_id=user_id,
                    locked_until=locked_until_dt,
                    remaining_lockout_seconds=rem_secs,
                    failed_attempts=failed_count,
                )

            # Password verified: clear failure counter and issue a single replacement session
            rate_limits.pop(uid_key, None)
            sessions: dict[str, Any] = op_auth["sessions"]
            had_existing = uid_key in sessions
            abs_exp = now + timedelta(hours=policy.absolute_timeout_hours)
            idle_exp = min(now + timedelta(minutes=policy.idle_timeout_minutes), abs_exp)
            session_entry = {
                "session_id": secrets.token_hex(16),
                "user_id": user_id,
                "role": "OPERATOR",
                "issued_at": now.isoformat(),
                "last_activity_at": now.isoformat(),
                "idle_expires_at": idle_exp.isoformat(),
                "absolute_expires_at": abs_exp.isoformat(),
                "password_hash_digest": password_hash_fingerprint(pw_hash),
            }
            sessions[uid_key] = session_entry
            self._write_atomic_unlocked(config)

            self._emit_audit(
                "login_success",
                user_id=user_id,
                outcome="success",
                details={"replaced_previous_session": had_existing},
            )
            self._emit_audit(
                "session_created",
                user_id=user_id,
                outcome="success",
                details={
                    "idle_expires_at": session_entry["idle_expires_at"],
                    "absolute_expires_at": session_entry["absolute_expires_at"],
                    "replaced_previous_session": had_existing,
                },
            )
            return AuthAttemptResult(
                success=True,
                status="AUTHENTICATED",
                user_id=user_id,
                session=deepcopy(session_entry),
            )

    def get_session_status(
        self,
        user_id: int | None,
        *,
        touch: bool = False,
    ) -> SessionStatus:
        """Return session validity and lifetimes; optionally renew idle expiry on valid activity."""
        if user_id is None or isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return SessionStatus(active=False, status="NONE", user_id=None)

        now = self._now_utc()
        uid_key = str(user_id)

        with self._locked():
            config, policy = self._read_and_validate_unlocked()
            mutated, expired_uids = self._purge_invalidated_or_expired_unlocked(config, policy, now)

            raw_tg = config.get("telegram")
            op_auth = raw_tg.get("operator_auth") if isinstance(raw_tg, dict) else None
            sessions = op_auth.get("sessions") if isinstance(op_auth, dict) else None

            if not isinstance(sessions, dict) or uid_key not in sessions:
                if mutated:
                    self._write_atomic_unlocked(config)
                status_str = "EXPIRED" if user_id in expired_uids else "NONE"
                return SessionStatus(
                    active=False,
                    status=status_str,
                    user_id=user_id,
                    warning_before_expiry_minutes=policy.warning_before_expiry_minutes,
                )

            entry = sessions[uid_key]
            issued_at = _parse_iso_datetime(entry["issued_at"], f"sessions[{uid_key}].issued_at")
            last_activity_at = _parse_iso_datetime(entry["last_activity_at"], f"sessions[{uid_key}].last_activity_at")
            idle_exp = _parse_iso_datetime(entry["idle_expires_at"], f"sessions[{uid_key}].idle_expires_at")
            abs_exp = _parse_iso_datetime(entry["absolute_expires_at"], f"sessions[{uid_key}].absolute_expires_at")

            if touch:
                last_activity_at = now
                idle_exp = min(now + timedelta(minutes=policy.idle_timeout_minutes), abs_exp)
                entry["last_activity_at"] = last_activity_at.isoformat()
                entry["idle_expires_at"] = idle_exp.isoformat()
                self._write_atomic_unlocked(config)
                self._emit_audit(
                    "session_renewed",
                    user_id=user_id,
                    outcome="success",
                    details={
                        "idle_expires_at": entry["idle_expires_at"],
                        "absolute_expires_at": entry["absolute_expires_at"],
                    },
                )
            elif mutated:
                self._write_atomic_unlocked(config)

            rem_idle = max(0, int((idle_exp - now).total_seconds()))
            rem_abs = max(0, int((abs_exp - now).total_seconds()))
            min_rem = min(rem_idle, rem_abs)
            warn_threshold_secs = policy.warning_before_expiry_minutes * 60
            expiring_soon = policy.warning_before_expiry_minutes > 0 and min_rem <= warn_threshold_secs

            return SessionStatus(
                active=True,
                status="ACTIVE",
                user_id=user_id,
                issued_at=issued_at,
                last_activity_at=last_activity_at,
                idle_expires_at=idle_exp,
                absolute_expires_at=abs_exp,
                remaining_idle_seconds=rem_idle,
                remaining_absolute_seconds=rem_abs,
                expiring_soon=expiring_soon,
                warning_before_expiry_minutes=policy.warning_before_expiry_minutes,
            )

    def logout(self, user_id: int | None) -> bool:
        """Revoke the active Operator session for user_id if one exists."""
        if user_id is None or isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return False

        now = self._now_utc()
        uid_key = str(user_id)

        with self._locked():
            config, policy = self._read_and_validate_unlocked()
            mutated, _ = self._purge_invalidated_or_expired_unlocked(config, policy, now)
            raw_tg = config.get("telegram")
            op_auth = raw_tg.get("operator_auth") if isinstance(raw_tg, dict) else None
            sessions = op_auth.get("sessions") if isinstance(op_auth, dict) else None

            removed = False
            if isinstance(sessions, dict) and uid_key in sessions:
                del sessions[uid_key]
                removed = True
                mutated = True

            if mutated:
                self._write_atomic_unlocked(config)

            if removed:
                self._emit_audit(
                    "logout",
                    user_id=user_id,
                    outcome="success",
                )
            return removed

    def set_password_hash(self, new_password_hash: str, *, enable: bool | None = None) -> int:
        """Rotate telegram.operator_auth.password_hash and immediately invalidate all sessions."""
        if not isinstance(new_password_hash, str) or not new_password_hash.startswith("$argon2id$"):
            raise ValueError("Password hash must use $argon2id$ format.")
        with self._locked():
            config, _ = self._read_and_validate_unlocked()
            op_auth = self._ensure_operator_auth_dicts(config)
            sessions: dict[str, Any] = op_auth["sessions"]
            invalidated_count = len(sessions)
            sessions.clear()
            op_auth["password_hash"] = new_password_hash
            if enable is not None:
                op_auth["enabled"] = bool(enable)
            self._write_atomic_unlocked(config)
            self._emit_audit(
                "password_hash_rotation",
                user_id=None,
                outcome="success",
                details={
                    "invalidated_user_count": invalidated_count,
                    "enabled": bool(op_auth.get("enabled", False)),
                },
            )
            return invalidated_count
