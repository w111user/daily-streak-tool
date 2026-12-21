"""Durable, fail-closed UNCONFIRMED delivery resolution & audit store.

Preserves original AttemptStore records (``observer_attempt_*.json``) permanently
and records administrative dispositions and single-use retry authorizations in a
separate atomic, file-locked sidecar store (``data/unconfirmed-resolutions.json``)
plus an append-only audit log (``data/unconfirmed-audit.jsonl``).

Security & Safety Invariants:
- Never modifies or deletes original ``observer_attempt_*.json`` files.
- Never stores passwords, bot tokens, or cookies.
- Fails closed (raises ``UnconfirmedStoreError``) on corrupt or malformed JSON
  without truncating or overwriting the file.
- ``MANUALLY_CLOSED_UNKNOWN`` closes the active management hold without claiming
  delivery or non-delivery and blocks same-day accidental resend/retry.
- At most one retry authorization can ever be consumed per original attempt ID.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
import fcntl
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Callable, Iterator, Mapping

from daily_streak.state import normalize_username

logger = logging.getLogger(__name__)

UNCONFIRMED_RESOLUTIONS_FILENAME = "unconfirmed-resolutions.json"
UNCONFIRMED_AUDIT_FILENAME = "unconfirmed-audit.jsonl"
SCHEMA_VERSION = 1

_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


class UnconfirmedStoreError(RuntimeError):
    """Raised when unconfirmed-resolutions.json is corrupt or unreadable (fail-closed)."""


class UnconfirmedDisposition(str, Enum):
    """Recorded resolution disposition for an UNCONFIRMED delivery attempt."""

    VERIFIED = "VERIFIED"
    CONFIRMED_NOT_SENT = "CONFIRMED_NOT_SENT"
    MANUALLY_CLOSED_UNKNOWN = "MANUALLY_CLOSED_UNKNOWN"
    RETRY_AUTHORIZED = "RETRY_AUTHORIZED"
    RETRY_CONSUMED = "RETRY_CONSUMED"


RESOLVED_DISPOSITIONS: frozenset[UnconfirmedDisposition] = frozenset(
    {
        UnconfirmedDisposition.VERIFIED,
        UnconfirmedDisposition.CONFIRMED_NOT_SENT,
        UnconfirmedDisposition.MANUALLY_CLOSED_UNKNOWN,
    }
)


@dataclass(slots=True)
class ResolutionRecord:
    """Durable administrative disposition or retry linkage for one original attempt."""

    original_attempt_id: str
    recipient_uid: str
    recipient_username: str
    disposition: UnconfirmedDisposition
    previous_state: str
    actor_id: int
    timestamp: str
    reason: str
    closed_for_date: str | None = None
    retry_auth_consumed: bool = False
    new_attempt_id: str | None = None
    reconciliation_evidence: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["disposition"] = self.disposition.value
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ResolutionRecord":
        if not isinstance(raw, Mapping):
            raise UnconfirmedStoreError("Resolution entry is not a JSON object.")
        attempt_id = str(raw.get("original_attempt_id") or "").strip()
        if not attempt_id:
            raise UnconfirmedStoreError("Resolution entry missing original_attempt_id.")
        raw_disp = str(raw.get("disposition") or "").strip().upper()
        try:
            disp = UnconfirmedDisposition(raw_disp)
        except ValueError as exc:
            raise UnconfirmedStoreError(f"Unknown disposition '{raw_disp}' for {attempt_id}.") from exc
        raw_actor = raw.get("actor_id", 0)
        try:
            actor_id = int(raw_actor)
        except (TypeError, ValueError) as exc:
            raise UnconfirmedStoreError(f"Invalid actor_id '{raw_actor}' for {attempt_id}.") from exc
        return cls(
            original_attempt_id=attempt_id,
            recipient_uid=str(raw.get("recipient_uid") or "").strip(),
            recipient_username=str(raw.get("recipient_username") or "").strip(),
            disposition=disp,
            previous_state=str(raw.get("previous_state") or "UNCONFIRMED").strip(),
            actor_id=actor_id,
            timestamp=str(raw.get("timestamp") or "").strip(),
            reason=str(raw.get("reason") or "").strip(),
            closed_for_date=str(raw["closed_for_date"]).strip() if raw.get("closed_for_date") else None,
            retry_auth_consumed=bool(raw.get("retry_auth_consumed", False)),
            new_attempt_id=str(raw["new_attempt_id"]).strip() if raw.get("new_attempt_id") else None,
            reconciliation_evidence=(
                str(raw["reconciliation_evidence"]).strip()
                if raw.get("reconciliation_evidence")
                else None
            ),
        )


def _get_process_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    encoded = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _attempt_attr(attempt: Any, key: str, default: Any = None) -> Any:
    if isinstance(attempt, Mapping):
        return attempt.get(key, default)
    return getattr(attempt, key, default)


class UnconfirmedResolutionStore:
    """Thread-safe, process-safe durable store for UNCONFIRMED resolutions."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / UNCONFIRMED_RESOLUTIONS_FILENAME
        self.lock_path = self.data_dir / f".{UNCONFIRMED_RESOLUTIONS_FILENAME}.lock"
        self.audit_path = self.data_dir / UNCONFIRMED_AUDIT_FILENAME
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    def _now_iso(self) -> str:
        now = self._now_provider()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc).isoformat()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        proc_lock = _get_process_lock(self.path)
        with proc_lock:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _load_unlocked(self) -> dict[str, ResolutionRecord]:
        if not self.path.exists():
            return {}
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except Exception as exc:
            raise UnconfirmedStoreError(f"Corrupt resolution store {self.path}: {exc}") from exc

        if not isinstance(parsed, Mapping):
            raise UnconfirmedStoreError(f"Corrupt resolution store {self.path}: root must be an object.")
        schema_version = parsed.get("schema_version")
        if schema_version != SCHEMA_VERSION:
            raise UnconfirmedStoreError(
                f"Unsupported schema_version '{schema_version}' in {self.path}."
            )
        raw_records = parsed.get("records")
        if not isinstance(raw_records, Mapping):
            raise UnconfirmedStoreError(f"Corrupt resolution store {self.path}: 'records' must be an object.")

        records: dict[str, ResolutionRecord] = {}
        for key, value in raw_records.items():
            rec = ResolutionRecord.from_dict(value)
            if rec.original_attempt_id != str(key):
                raise UnconfirmedStoreError(
                    f"Mismatched resolution record key '{key}' != '{rec.original_attempt_id}'."
                )
            records[rec.original_attempt_id] = rec
        return records

    def _save_unlocked(self, records: Mapping[str, ResolutionRecord]) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": self._now_iso(),
            "records": {aid: rec.to_dict() for aid, rec in sorted(records.items())},
        }
        _atomic_write_json_0600(self.path, payload)

    def _append_audit_unlocked(
        self,
        *,
        original_attempt_id: str,
        recipient_uid: str,
        actor_id: int,
        action: str,
        reason: str,
        previous_state: str,
        resulting_disposition: str,
        retry_auth_consumed: bool,
        new_attempt_id: str | None = None,
        evidence: str | None = None,
    ) -> None:
        event = {
            "timestamp": self._now_iso(),
            "original_attempt_id": str(original_attempt_id),
            "recipient_uid": str(recipient_uid or ""),
            "actor_id": int(actor_id),
            "action": str(action),
            "reason": str(reason or ""),
            "previous_state": str(previous_state or "UNCONFIRMED"),
            "resulting_disposition": str(resulting_disposition),
            "retry_auth_consumed": bool(retry_auth_consumed),
            "new_attempt_id": str(new_attempt_id) if new_attempt_id else None,
            "evidence": str(evidence) if evidence else None,
        }
        line = json.dumps(event, ensure_ascii=False) + "\n"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.audit_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(self.audit_path, 0o600)
        except Exception:
            logger.exception("Failed to append unconfirmed resolution audit event")
            raise

    def load_all(self, *, strict: bool = True) -> dict[str, ResolutionRecord]:
        """Load all persisted resolution records."""
        try:
            with self._locked():
                return self._load_unlocked()
        except UnconfirmedStoreError:
            if strict:
                raise
            logger.warning("Ignoring corrupt unconfirmed resolution store (non-strict read): %s", self.path)
            return {}

    def get(self, attempt_id: str, *, strict: bool = True) -> ResolutionRecord | None:
        aid = str(attempt_id or "").strip()
        if not aid:
            return None
        return self.load_all(strict=strict).get(aid)

    def is_resolved(self, attempt_id: str, *, strict: bool = True) -> bool:
        rec = self.get(attempt_id, strict=strict)
        return rec is not None and rec.disposition in RESOLVED_DISPOSITIONS

    def is_closed_unknown_for_date(
        self,
        *,
        recipient_username: str | None = None,
        recipient_uid: str | None = None,
        logical_date: str,
        strict: bool = True,
    ) -> bool:
        """Return True if recipient was MANUALLY_CLOSED_UNKNOWN for the given logical date."""
        clean_date = str(logical_date or "").strip()
        if not clean_date:
            return False
        norm_user = normalize_username(recipient_username or "")
        clean_uid = str(recipient_uid or "").strip()
        records = self.load_all(strict=strict)
        for rec in records.values():
            if rec.disposition != UnconfirmedDisposition.MANUALLY_CLOSED_UNKNOWN:
                continue
            if rec.closed_for_date != clean_date:
                continue
            if clean_uid and rec.recipient_uid and rec.recipient_uid == clean_uid:
                return True
            if norm_user and normalize_username(rec.recipient_username) == norm_user:
                return True
        return False

    def record_reconciled_verified(
        self,
        attempt: Any,
        *,
        actor_id: int,
        evidence: str,
        reason: str = "read_only_reconciliation_verified",
    ) -> ResolutionRecord:
        """Mark an attempt VERIFIED using the authoritative AttemptStore manual verification path."""
        from daily_streak.live_observer import AttemptStore

        aid = str(_attempt_attr(attempt, "attempt_id", "")).strip()
        uid = str(_attempt_attr(attempt, "recipient_uid", "") or "").strip()
        uname = str(_attempt_attr(attempt, "recipient_username", "") or "").strip()
        prev_state = str(_attempt_attr(attempt, "status", "UNCONFIRMED") or "UNCONFIRMED").strip()
        if not aid:
            raise ValueError("attempt_id is required")

        now_iso = self._now_iso()
        with self._locked():
            records = self._load_unlocked()
            existing = records.get(aid)
            prev_label = existing.disposition.value if existing else prev_state
            rec = ResolutionRecord(
                original_attempt_id=aid,
                recipient_uid=uid,
                recipient_username=uname,
                disposition=UnconfirmedDisposition.VERIFIED,
                previous_state=prev_label,
                actor_id=int(actor_id),
                timestamp=now_iso,
                reason=str(reason),
                closed_for_date=existing.closed_for_date if existing else None,
                retry_auth_consumed=bool(existing.retry_auth_consumed) if existing else False,
                new_attempt_id=existing.new_attempt_id if existing else None,
                reconciliation_evidence=str(evidence or ""),
            )
            records[aid] = rec
            self._save_unlocked(records)
            AttemptStore(self.data_dir).save_manual_verification(
                aid,
                {
                    "attempt_id": aid,
                    "recipient_uid": uid,
                    "recipient_username": uname,
                    "status": "verified",
                    "delivery_status": "verified",
                    "verification_source": "telegram_unconfirmed_reconcile",
                    "evidence": str(evidence or ""),
                    "actor_id": int(actor_id),
                    "verified_at": now_iso,
                },
            )
            self._append_audit_unlocked(
                original_attempt_id=aid,
                recipient_uid=uid,
                actor_id=int(actor_id),
                action="reconcile_verified",
                reason=reason,
                previous_state=prev_label,
                resulting_disposition=UnconfirmedDisposition.VERIFIED.value,
                retry_auth_consumed=rec.retry_auth_consumed,
                new_attempt_id=rec.new_attempt_id,
                evidence=evidence,
            )
            return rec

    def record_reconciled_not_sent(
        self,
        attempt: Any,
        *,
        actor_id: int,
        evidence: str,
        reason: str = "read_only_reconciliation_confirmed_not_sent",
    ) -> ResolutionRecord:
        """Record CONFIRMED_NOT_SENT disposition without rewriting original attempt file."""
        aid = str(_attempt_attr(attempt, "attempt_id", "")).strip()
        uid = str(_attempt_attr(attempt, "recipient_uid", "") or "").strip()
        uname = str(_attempt_attr(attempt, "recipient_username", "") or "").strip()
        prev_state = str(_attempt_attr(attempt, "status", "UNCONFIRMED") or "UNCONFIRMED").strip()
        if not aid:
            raise ValueError("attempt_id is required")

        now_iso = self._now_iso()
        with self._locked():
            records = self._load_unlocked()
            existing = records.get(aid)
            prev_label = existing.disposition.value if existing else prev_state
            rec = ResolutionRecord(
                original_attempt_id=aid,
                recipient_uid=uid,
                recipient_username=uname,
                disposition=UnconfirmedDisposition.CONFIRMED_NOT_SENT,
                previous_state=prev_label,
                actor_id=int(actor_id),
                timestamp=now_iso,
                reason=str(reason),
                closed_for_date=existing.closed_for_date if existing else None,
                retry_auth_consumed=bool(existing.retry_auth_consumed) if existing else False,
                new_attempt_id=existing.new_attempt_id if existing else None,
                reconciliation_evidence=str(evidence or ""),
            )
            records[aid] = rec
            self._save_unlocked(records)
            self._append_audit_unlocked(
                original_attempt_id=aid,
                recipient_uid=uid,
                actor_id=int(actor_id),
                action="reconcile_confirmed_not_sent",
                reason=reason,
                previous_state=prev_label,
                resulting_disposition=UnconfirmedDisposition.CONFIRMED_NOT_SENT.value,
                retry_auth_consumed=rec.retry_auth_consumed,
                new_attempt_id=rec.new_attempt_id,
                evidence=evidence,
            )
            return rec

    def record_reconciled_inconclusive(
        self,
        attempt: Any,
        *,
        actor_id: int,
        evidence: str,
        reason: str = "read_only_reconciliation_inconclusive",
    ) -> None:
        """Audit an inconclusive reconciliation while leaving UNCONFIRMED untouched."""
        aid = str(_attempt_attr(attempt, "attempt_id", "")).strip()
        uid = str(_attempt_attr(attempt, "recipient_uid", "") or "").strip()
        prev_state = str(_attempt_attr(attempt, "status", "UNCONFIRMED") or "UNCONFIRMED").strip()
        with self._locked():
            records = self._load_unlocked()
            existing = records.get(aid)
            self._append_audit_unlocked(
                original_attempt_id=aid,
                recipient_uid=uid,
                actor_id=int(actor_id),
                action="reconcile_inconclusive",
                reason=reason,
                previous_state=existing.disposition.value if existing else prev_state,
                resulting_disposition="UNCONFIRMED",
                retry_auth_consumed=bool(existing.retry_auth_consumed) if existing else False,
                new_attempt_id=existing.new_attempt_id if existing else None,
                evidence=evidence,
            )

    def close_without_retry(
        self,
        attempt: Any,
        *,
        actor_id: int,
        logical_date: str,
        reason: str = "owner_closed_without_retry",
    ) -> ResolutionRecord:
        """Close management hold as MANUALLY_CLOSED_UNKNOWN without rewriting original attempt."""
        aid = str(_attempt_attr(attempt, "attempt_id", "")).strip()
        uid = str(_attempt_attr(attempt, "recipient_uid", "") or "").strip()
        uname = str(_attempt_attr(attempt, "recipient_username", "") or "").strip()
        prev_state = str(_attempt_attr(attempt, "status", "UNCONFIRMED") or "UNCONFIRMED").strip()
        if not aid:
            raise ValueError("attempt_id is required")

        now_iso = self._now_iso()
        with self._locked():
            records = self._load_unlocked()
            existing = records.get(aid)
            if existing and existing.disposition in RESOLVED_DISPOSITIONS:
                raise ValueError(f"Attempt {aid} already has resolved disposition {existing.disposition.value}.")
            prev_label = existing.disposition.value if existing else prev_state
            rec = ResolutionRecord(
                original_attempt_id=aid,
                recipient_uid=uid,
                recipient_username=uname,
                disposition=UnconfirmedDisposition.MANUALLY_CLOSED_UNKNOWN,
                previous_state=prev_label,
                actor_id=int(actor_id),
                timestamp=now_iso,
                reason=str(reason),
                closed_for_date=str(logical_date or "").strip() or None,
                retry_auth_consumed=bool(existing.retry_auth_consumed) if existing else False,
                new_attempt_id=existing.new_attempt_id if existing else None,
                reconciliation_evidence=existing.reconciliation_evidence if existing else None,
            )
            records[aid] = rec
            self._save_unlocked(records)
            self._append_audit_unlocked(
                original_attempt_id=aid,
                recipient_uid=uid,
                actor_id=int(actor_id),
                action="close_without_retry",
                reason=reason,
                previous_state=prev_label,
                resulting_disposition=UnconfirmedDisposition.MANUALLY_CLOSED_UNKNOWN.value,
                retry_auth_consumed=rec.retry_auth_consumed,
                new_attempt_id=rec.new_attempt_id,
            )
            return rec

    def authorize_and_consume_one_retry(
        self,
        attempt: Any,
        *,
        actor_id: int,
        reason: str = "owner_authorized_single_retry",
    ) -> ResolutionRecord:
        """Atomically consume the single permitted manual retry authorization for an attempt."""
        aid = str(_attempt_attr(attempt, "attempt_id", "")).strip()
        uid = str(_attempt_attr(attempt, "recipient_uid", "") or "").strip()
        uname = str(_attempt_attr(attempt, "recipient_username", "") or "").strip()
        prev_state = str(_attempt_attr(attempt, "status", "UNCONFIRMED") or "UNCONFIRMED").strip()
        if not aid:
            raise ValueError("attempt_id is required")

        now_iso = self._now_iso()
        with self._locked():
            records = self._load_unlocked()
            existing = records.get(aid)
            if existing is not None:
                if existing.disposition in RESOLVED_DISPOSITIONS:
                    raise ValueError(
                        f"Attempt {aid} is already resolved ({existing.disposition.value}); retry refused."
                    )
                if existing.retry_auth_consumed:
                    raise ValueError(
                        f"Retry authorization for attempt {aid} was already consumed; duplicate retry refused."
                    )
            prev_label = existing.disposition.value if existing else prev_state
            rec = ResolutionRecord(
                original_attempt_id=aid,
                recipient_uid=uid,
                recipient_username=uname,
                disposition=UnconfirmedDisposition.RETRY_CONSUMED,
                previous_state=prev_label,
                actor_id=int(actor_id),
                timestamp=now_iso,
                reason=str(reason),
                closed_for_date=None,
                retry_auth_consumed=True,
                new_attempt_id=None,
                reconciliation_evidence=existing.reconciliation_evidence if existing else None,
            )
            records[aid] = rec
            self._save_unlocked(records)
            self._append_audit_unlocked(
                original_attempt_id=aid,
                recipient_uid=uid,
                actor_id=int(actor_id),
                action="authorize_one_retry",
                reason=reason,
                previous_state=prev_label,
                resulting_disposition=UnconfirmedDisposition.RETRY_CONSUMED.value,
                retry_auth_consumed=True,
            )
            return rec

    def link_retry_attempt(
        self,
        original_attempt_id: str,
        new_attempt_id: str,
        *,
        new_status: str,
        actor_id: int,
    ) -> ResolutionRecord:
        """Link a newly executed retry attempt ID to the original UNCONFIRMED attempt record."""
        aid = str(original_attempt_id or "").strip()
        new_aid = str(new_attempt_id or "").strip()
        with self._locked():
            records = self._load_unlocked()
            existing = records.get(aid)
            if existing is None:
                raise ValueError(f"Missing retry authorization record for {aid}.")
            existing.new_attempt_id = new_aid
            existing.reconciliation_evidence = f"Linked retry attempt {new_aid} ({new_status})"
            records[aid] = existing
            self._save_unlocked(records)
            self._append_audit_unlocked(
                original_attempt_id=aid,
                recipient_uid=existing.recipient_uid,
                actor_id=int(actor_id),
                action="retry_attempt_linked",
                reason=f"retry_result:{new_status}",
                previous_state=existing.disposition.value,
                resulting_disposition=existing.disposition.value,
                retry_auth_consumed=existing.retry_auth_consumed,
                new_attempt_id=new_aid,
                evidence=new_status,
            )
            return existing


def is_attempt_unconfirmed(attempt: Any) -> bool:
    """Return True if an AttemptState represents an ambiguous/unconfirmed delivery outcome."""
    status = str(_attempt_attr(attempt, "status", "") or "").strip().lower()
    terminal = str(_attempt_attr(attempt, "terminal_delivery_status", "") or "").strip().lower()
    phase = str(_attempt_attr(attempt, "phase", "") or "").strip().lower()
    send_reached = bool(_attempt_attr(attempt, "send_action_reached", False))
    is_dry_run = bool(_attempt_attr(attempt, "is_dry_run", False))
    if status in ("unconfirmed", "acknowledged_unconfirmed") or terminal in (
        "unconfirmed",
        "acknowledged_unconfirmed",
    ):
        return True
    if (status in ("in_progress", "observers_started") or phase in ("in_progress", "observers_started")) and not is_dry_run:
        return True
    if status in ("verified", "verified_manual", "success", "confirmed_not_sent", "skipped") or terminal in (
        "verified",
        "verified_manual",
        "success",
        "confirmed_not_sent",
        "skipped",
    ):
        return False
    return send_reached and not is_dry_run


def list_active_unconfirmed(
    data_dir: str | Path,
    *,
    strict: bool = True,
) -> list[Any]:
    """Return active unresolved UNCONFIRMED AttemptState records sorted newest-first."""
    from daily_streak.live_observer import AttemptStore

    store = AttemptStore(data_dir)
    res_store = UnconfirmedResolutionStore(data_dir)
    resolutions = res_store.load_all(strict=strict)
    verified_ids = store._get_verified_attempt_ids()

    active: list[Any] = []
    for att in store.load_all():
        aid = str(getattr(att, "attempt_id", "") or "").strip()
        if not aid:
            continue
        if aid in verified_ids:
            continue
        rec = resolutions.get(aid)
        if rec is not None and rec.disposition in RESOLVED_DISPOSITIONS:
            continue
        if is_attempt_unconfirmed(att):
            active.append(att)

    active.sort(
        key=lambda a: str(getattr(a, "finished_at", None) or getattr(a, "started_at", "") or ""),
        reverse=True,
    )
    return active


def compute_unconfirmed_stats(
    attempts: list[Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate active UNCONFIRMED holds by error classification and age bucket."""
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    ref_now = ref_now.astimezone(timezone.utc)

    by_class: Counter[str] = Counter()
    by_age = {"<24h": 0, "24h-72h": 0, ">72h": 0, "unknown": 0}

    for att in attempts:
        cls_key = str(getattr(att, "error_classification", None) or "UNCLASSIFIED").strip()
        by_class[cls_key] += 1
        dt = _parse_iso_datetime(getattr(att, "finished_at", None) or getattr(att, "started_at", None))
        if dt is None:
            by_age["unknown"] += 1
        else:
            age_hours = max(0.0, (ref_now - dt).total_seconds() / 3600.0)
            if age_hours < 24.0:
                by_age["<24h"] += 1
            elif age_hours <= 72.0:
                by_age["24h-72h"] += 1
            else:
                by_age[">72h"] += 1

    return {
        "total": len(attempts),
        "by_classification": dict(by_class.most_common()),
        "by_age": by_age,
    }
