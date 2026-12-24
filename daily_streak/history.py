"""Inspectable, atomically-written JSON Lines run history."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from daily_streak.models import RunSummary
from daily_streak.state import atomic_write_text, normalize_username


logger = logging.getLogger(__name__)

class HistoryReadError(RuntimeError):
    """Raised when the run history cannot be durably read or verified."""


HISTORY_FILENAME = "history.jsonl"


def summary_to_record(summary: RunSummary) -> dict[str, Any]:
    """Serialize a completed run summary for the durable history log."""

    return {
        "operation_id": summary.operation_id,
        "outcome": summary.outcome.value,
        "started_at": summary.started_at.isoformat(),
        "finished_at": summary.finished_at.isoformat() if summary.finished_at else None,
        "elapsed_seconds": summary.elapsed_seconds,
        "success": summary.success_count,
        "failed": summary.failed_count,
        "unconfirmed": summary.unconfirmed_count,
        "unresolved_override_count": summary.unresolved_override_count,
        "skipped": summary.skipped_count,
        "setup_error": summary.setup_error,
        "results": [result.to_dict() for result in summary.results],
    }


def _parse_utc_timestamp(raw: Any) -> datetime | None:
    """Parse an ISO timestamp string to an aware UTC datetime, or None if invalid."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        cleaned = raw.strip()
        if cleaned.endswith("Z"):
            cleaned = f"{cleaned[:-1]}+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _load_resolved_records(
    data_dir: Path,
    *,
    strict: bool,
) -> list[tuple[str, str, datetime]]:
    """Return (norm_username, clean_uid, utc_ts) tuples for RESOLVED_DISPOSITIONS records."""
    from daily_streak.unconfirmed_resolution import (
        RESOLVED_DISPOSITIONS,
        UnconfirmedResolutionStore,
        UnconfirmedStoreError,
    )

    store = UnconfirmedResolutionStore(data_dir)
    if not store.path.exists():
        return []
    try:
        records = store.load_all(strict=strict)
    except UnconfirmedStoreError as exc:
        if strict:
            raise HistoryReadError(f"Cannot verify unconfirmed resolution store: {exc}") from exc
        logger.warning("Ignoring unreadable unconfirmed resolution store (strict=False): %s", exc)
        return []

    resolved: list[tuple[str, str, datetime]] = []
    for rec in records.values():
        if rec.disposition not in RESOLVED_DISPOSITIONS:
            continue
        ts = _parse_utc_timestamp(rec.timestamp)
        if ts is None:
            continue
        norm_u = normalize_username(rec.recipient_username or "")
        clean_uid = str(rec.recipient_uid or "").strip()
        resolved.append((norm_u, clean_uid, ts))
    return resolved


def _apply_resolutions_to_unresolved(
    unresolved: dict[str, str],
    unresolved_ts: dict[str, datetime | None],
    unresolved_uid: dict[str, str],
    data_dir: Path,
    *,
    strict: bool,
) -> dict[str, str]:
    """Clear recipients whose latest unconfirmed history entry is superseded by a RESOLVED disposition.

    Enforces UID isolation: if both the history entry and the resolution record
    carry non-empty UIDs that differ, the resolution never clears the hold
    (prevents cross-UID username-reuse false clears).
    """
    if not unresolved:
        return unresolved
    resolved = _load_resolved_records(data_dir, strict=strict)
    if not resolved:
        return unresolved

    for norm_user in list(unresolved.keys()):
        rec_ts = unresolved_ts.get(norm_user)
        if rec_ts is None:
            # Fail closed: cannot prove resolution post-dates the unconfirmed attempt
            continue
        hist_uid = unresolved_uid.get(norm_user, "")
        matching_ts: list[datetime] = []
        for res_user, res_uid, res_ts in resolved:
            if hist_uid and res_uid:
                if hist_uid == res_uid:
                    matching_ts.append(res_ts)
            elif (hist_uid and hist_uid == res_uid) or (norm_user and norm_user == res_user):
                matching_ts.append(res_ts)
        if matching_ts and max(matching_ts) >= rec_ts:
            unresolved.pop(norm_user, None)
    return unresolved


class RunHistoryStore:
    """Append and read history without involving GUI or browser code."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / HISTORY_FILENAME

    def append(self, summary: RunSummary) -> None:
        """Atomically add one JSON Lines record while preserving existing bytes."""

        existing = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
        if existing and not existing.endswith("\n"):
            existing += "\n"
        record = json.dumps(summary_to_record(summary), ensure_ascii=False, separators=(",", ":"))
        atomic_write_text(self.path, existing + record + "\n")

    def load(self, limit: int | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
        """Load valid history records, retaining readable records after corruption.

        When strict=True, any malformed JSON line or non-object entry raises
        HistoryReadError to enforce fail-closed behavior for safety-critical checks.
        """

        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        try:
            with self.path.open("r", encoding="utf-8") as file:
                for line_number, line in enumerate(file, start=1):
                    if not line.strip():
                        continue
                    try:
                        value = json.loads(line)
                    except json.JSONDecodeError as err:
                        logger.warning("Ignoring malformed history line %d in %s", line_number, self.path)
                        if strict:
                            raise HistoryReadError(
                                f"Corrupted history line {line_number} in {self.path}: {err}"
                            ) from err
                        continue
                    if not isinstance(value, dict):
                        logger.warning("Ignoring non-object history line %d in %s", line_number, self.path)
                        if strict:
                            raise HistoryReadError(
                                f"Non-object history line {line_number} in {self.path}"
                            )
                        continue
                    records.append(value)
        except (OSError, UnicodeDecodeError) as exc:
            raise HistoryReadError(f"Failed to read history from {self.path}: {exc}") from exc
        return records[-limit:] if limit is not None else records

    def get_all_unresolved_recipients(self, *, strict: bool = True) -> dict[str, str]:
        """Find recipients who have an unresolved (unconfirmed / acknowledged_unconfirmed)

        submission attempt across ALL history records, regardless of logical date.

        Returns a dictionary mapping normalized username to its delivery_status.
        Authoritative SUCCESS / VERIFIED in history OR a newer/equal RESOLVED
        disposition (VERIFIED, CONFIRMED_NOT_SENT, MANUALLY_CLOSED_UNKNOWN) in
        ``UnconfirmedResolutionStore`` clears the historical unresolved hold.
        ``RETRY_AUTHORIZED`` / ``RETRY_CONSUMED``, SKIPPED, CONFIRMED_NOT_SENT
        failures, or older resolutions do NOT clear it.
        When strict=True (default), fails closed with HistoryReadError if history
        or resolution store is malformed or corrupted.
        """
        records = self.load(strict=strict)
        if not records:
            return {}

        unresolved: dict[str, str] = {}
        unresolved_ts: dict[str, datetime | None] = {}
        unresolved_uid: dict[str, str] = {}
        for record in records:
            record_ts = _parse_utc_timestamp(record.get("finished_at") or record.get("started_at"))
            results = record.get("results")
            if not isinstance(results, list):
                continue

            for res in results:
                if not isinstance(res, dict):
                    continue
                username = res.get("username")
                if not username or not isinstance(username, str):
                    continue
                norm_user = normalize_username(username)
                if not norm_user:
                    continue

                status = res.get("status")
                deliv_status = res.get("delivery_status")

                if status == "success" or deliv_status in ("verified", "verified_manual"):
                    unresolved.pop(norm_user, None)
                    unresolved_ts.pop(norm_user, None)
                    unresolved_uid.pop(norm_user, None)
                elif status == "unconfirmed" or deliv_status in ("unconfirmed", "acknowledged_unconfirmed"):
                    unresolved[norm_user] = str(deliv_status or status or "unconfirmed")
                    unresolved_ts[norm_user] = record_ts
                    uid_val = res.get("recipient_uid")
                    unresolved_uid[norm_user] = str(uid_val).strip() if uid_val is not None else ""

        return _apply_resolutions_to_unresolved(
            unresolved,
            unresolved_ts,
            unresolved_uid,
            self.data_dir,
            strict=strict,
        )

    def get_unresolved_recipients_for_date(
        self,
        date_str: str,
        timezone_name: str,
        *,
        strict: bool = True,
    ) -> dict[str, str]:
        """Find recipients who have an unresolved (unconfirmed / acknowledged_unconfirmed)

        submission attempt on the specified logical date.

        Returns a dictionary mapping normalized username to its delivery_status.
        When strict=True (default), fails closed with HistoryReadError if history
        or resolution store is malformed or corrupted.
        """
        records = self.load(strict=strict)
        if not records:
            return {}

        try:
            tz = ZoneInfo(timezone_name)
        except Exception:
            tz = timezone.utc

        unresolved: dict[str, str] = {}
        unresolved_ts: dict[str, datetime | None] = {}
        unresolved_uid: dict[str, str] = {}
        for record in records:
            started_at_str = record.get("started_at")
            if not isinstance(started_at_str, str):
                continue
            try:
                dt = datetime.fromisoformat(started_at_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                record_date = dt.astimezone(tz).date().isoformat()
            except Exception:
                continue

            if record_date != date_str:
                continue

            record_ts = _parse_utc_timestamp(record.get("finished_at") or started_at_str)
            results = record.get("results")
            if not isinstance(results, list):
                continue

            for res in results:
                if not isinstance(res, dict):
                    continue
                username = res.get("username")
                if not username or not isinstance(username, str):
                    continue
                norm_user = normalize_username(username)
                if not norm_user:
                    continue

                status = res.get("status")
                deliv_status = res.get("delivery_status")

                if status == "success" or deliv_status in ("verified", "verified_manual"):
                    unresolved.pop(norm_user, None)
                    unresolved_ts.pop(norm_user, None)
                    unresolved_uid.pop(norm_user, None)
                elif status == "unconfirmed" or deliv_status in ("unconfirmed", "acknowledged_unconfirmed"):
                    unresolved[norm_user] = str(deliv_status or status or "unconfirmed")
                    unresolved_ts[norm_user] = record_ts
                    uid_val = res.get("recipient_uid")
                    unresolved_uid[norm_user] = str(uid_val).strip() if uid_val is not None else ""

        return _apply_resolutions_to_unresolved(
            unresolved,
            unresolved_ts,
            unresolved_uid,
            self.data_dir,
            strict=strict,
        )

    def get_verified_recipients_for_date(
        self,
        date_str: str,
        timezone_name: str,
        *,
        strict: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Find recipients who have an authoritative SUCCESS / VERIFIED delivery

        on the specified logical date.

        Returns a dictionary mapping normalized username to a dict containing:
        - "video": str
        - "completed_at": str (ISO timestamp)
        When strict=True (default), fails closed with HistoryReadError if history is corrupt.
        """
        records = self.load(strict=strict)
        if not records:
            return {}

        try:
            tz = ZoneInfo(timezone_name)
        except Exception:
            tz = timezone.utc

        verified: dict[str, dict[str, Any]] = {}
        for record in records:
            timestamp_str = record.get("finished_at") or record.get("started_at")
            if not isinstance(timestamp_str, str):
                continue
            try:
                dt = datetime.fromisoformat(timestamp_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                record_date = dt.astimezone(tz).date().isoformat()
            except Exception:
                continue

            if record_date != date_str:
                continue

            results = record.get("results")
            if not isinstance(results, list):
                continue

            for res in results:
                if not isinstance(res, dict):
                    continue
                username = res.get("username")
                if not username or not isinstance(username, str):
                    continue
                norm_user = normalize_username(username)
                if not norm_user:
                    continue

                status = str(res.get("status") or "").lower()
                deliv_status = str(res.get("delivery_status") or "").lower()

                # Strictly authoritative success/verified only!
                if status == "success" or deliv_status in ("verified", "verified_manual"):
                    video = str(res.get("selected_video") or "")
                    verified[norm_user] = {
                        "video": video,
                        "completed_at": dt.isoformat(),
                    }

        return verified

    def find_by_operation_id(self, operation_id: str) -> dict[str, Any] | None:
        """Return the most recent history record matching ``operation_id``, or None."""
        clean_id = str(operation_id or "").strip()
        if not clean_id:
            return None
        for record in reversed(self.load(strict=False)):
            if str(record.get("operation_id") or "").strip() == clean_id:
                return record
        return None
