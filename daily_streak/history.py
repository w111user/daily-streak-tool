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
        Only authoritative SUCCESS / VERIFIED clears an unresolved recipient.
        SKIPPED, CONFIRMED_NOT_SENT, or dry-run failures do NOT clear it.
        When strict=True (default), fails closed with HistoryReadError if the history
        file is malformed or corrupted.
        """
        records = self.load(strict=strict)
        if not records:
            return {}

        unresolved: dict[str, str] = {}
        for record in records:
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
                elif status == "unconfirmed" or deliv_status in ("unconfirmed", "acknowledged_unconfirmed"):
                    unresolved[norm_user] = str(deliv_status or status or "unconfirmed")

        return unresolved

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
        When strict=True (default), fails closed with HistoryReadError if the history
        file is malformed or corrupted.
        """
        records = self.load(strict=strict)
        if not records:
            return {}

        try:
            tz = ZoneInfo(timezone_name)
        except Exception:
            tz = timezone.utc

        unresolved: dict[str, str] = {}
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
                elif status == "unconfirmed" or deliv_status in ("unconfirmed", "acknowledged_unconfirmed"):
                    unresolved[norm_user] = str(deliv_status or status or "unconfirmed")

        return unresolved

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
