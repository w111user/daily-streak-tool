"""Typed outcome models shared by desktop, CLI, and daemon adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import uuid


class RecipientStatus(str, Enum):
    """The terminal outcome of one recipient within a sending run."""

    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    UNCONFIRMED = "unconfirmed"


class DeliveryStatus(str, Enum):
    """The delivery verification state of an attempted message."""

    VERIFIED = "verified"
    VERIFIED_MANUAL = "verified_manual"
    CONFIRMED_NOT_SENT = "confirmed_not_sent"
    UNCONFIRMED = "unconfirmed"
    ACKNOWLEDGED_UNCONFIRMED = "acknowledged_unconfirmed"


class SkipReason(str, Enum):
    """Structured reason why a recipient was skipped during a run."""

    ALREADY_SENT_TODAY = "already_sent_today"
    MANUALLY_CLOSED_UNKNOWN = "manually_closed_unknown"
    UNRESOLVED_HOLD = "unresolved_hold"
    NOT_ELIGIBLE = "not_eligible"
    PAUSED_OR_CANCELLED = "paused_or_cancelled"
    NO_HEALTHY_VIDEO = "no_healthy_video"
    UNKNOWN = "unknown"


class RunOutcome(str, Enum):
    """High-level outcome classification distinguishing execution from delivery."""

    DELIVERED = "delivered"
    PARTIAL_FAILURE = "partial_failure"
    ALL_SKIPPED_NO_DELIVERY = "all_skipped_no_delivery"
    NO_ELIGIBLE_RECIPIENTS = "no_eligible_recipients"
    ERROR = "error"


def classify_skip_reason(result_or_dict: object) -> SkipReason:
    """Classify a skipped recipient result into a structured SkipReason."""
    if isinstance(result_or_dict, dict):
        raw_reason = result_or_dict.get("skip_reason")
        err = str(result_or_dict.get("error_message") or "")
        is_dry = bool(result_or_dict.get("is_dry_run"))
    else:
        raw_reason = getattr(result_or_dict, "skip_reason", None)
        err = str(getattr(result_or_dict, "error_message", "") or "")
        is_dry = bool(getattr(result_or_dict, "is_dry_run", False))

    if raw_reason:
        clean = str(raw_reason).strip().lower()
        for member in SkipReason:
            if clean == member.value:
                return member

    low = err.lower()
    if "already sent successfully" in low or "already completed" in low:
        return SkipReason.ALREADY_SENT_TODAY
    if "manually closed (unknown)" in low or "manually_closed_unknown" in low:
        return SkipReason.MANUALLY_CLOSED_UNKNOWN
    if "unresolved" in low:
        return SkipReason.UNRESOLVED_HOLD
    if "no healthy video" in low:
        return SkipReason.NO_HEALTHY_VIDEO
    if "paused" in low or "cancelled" in low or "canceled" in low:
        return SkipReason.PAUSED_OR_CANCELLED
    if (
        "not eligible" in low
        or "ineligible" in low
        or "disabled" in low
        or "missing username" in low
        or "username is missing" in low
        or "invalid uid" in low
        or is_dry
    ):
        return SkipReason.NOT_ELIGIBLE
    return SkipReason.UNKNOWN


@dataclass(slots=True)
class RecipientResult:
    """A recorded outcome for one intended recipient delivery."""

    recipient_name: str
    status: RecipientStatus
    username: str | None = None
    selected_video: str | None = None
    attempts: int = 0
    error_message: str | None = None
    elapsed_seconds: float | None = None
    delivery_status: DeliveryStatus | None = None
    unresolved_override: bool = False
    verification_source: str | None = None
    manual_confirmation: dict[str, object] | None = None
    selected_engine: str | None = None
    recipient_uid: str | None = None
    conversation_id: str | None = None
    is_dry_run: bool = False
    send_action_reached: bool = False
    skip_reason: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is RecipientStatus.SUCCESS

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "recipient_name": self.recipient_name,
            "username": self.username,
            "selected_video": self.selected_video,
            "status": self.status.value,
            "attempts": self.attempts,
            "error_message": self.error_message,
            "elapsed_seconds": self.elapsed_seconds,
            "delivery_status": self.delivery_status.value if self.delivery_status else None,
            "unresolved_override": self.unresolved_override,
        }
        if self.verification_source is not None:
            payload["verification_source"] = self.verification_source
        if self.manual_confirmation is not None:
            payload["manual_confirmation"] = self.manual_confirmation
        if self.selected_engine is not None:
            payload["selected_engine"] = self.selected_engine
        if self.recipient_uid is not None:
            payload["recipient_uid"] = self.recipient_uid
        if self.conversation_id is not None:
            payload["conversation_id"] = self.conversation_id
        if self.is_dry_run:
            payload["is_dry_run"] = self.is_dry_run
        if self.skip_reason is not None:
            payload["skip_reason"] = self.skip_reason
        payload["send_action_reached"] = self.send_action_reached
        return payload


@dataclass(slots=True)
class RunSummary:
    """Aggregate result for one sender run and its durable history record."""

    results: list[RecipientResult] = field(default_factory=list)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    setup_error: str | None = None
    selected_engine: str | None = None
    operation_id: str = field(default_factory=lambda: f"run_{uuid.uuid4().hex[:8]}")

    def add_result(self, result: RecipientResult) -> None:
        self.results.append(result)

    def finish(self, finished_at: datetime | None = None) -> "RunSummary":
        self.finished_at = finished_at or datetime.now(timezone.utc)
        return self

    @property
    def elapsed_seconds(self) -> float | None:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def success_count(self) -> int:
        return sum(result.status is RecipientStatus.SUCCESS for result in self.results)

    @property
    def failed_count(self) -> int:
        return sum(result.status is RecipientStatus.FAILED for result in self.results)

    @property
    def unconfirmed_count(self) -> int:
        return sum(result.status is RecipientStatus.UNCONFIRMED for result in self.results)

    @property
    def acknowledged_unconfirmed_count(self) -> int:
        return sum(
            result.delivery_status is DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED
            for result in self.results
        )

    @property
    def unresolved_override_count(self) -> int:
        return sum(result.unresolved_override for result in self.results)

    @property
    def skipped_count(self) -> int:
        return sum(result.status is RecipientStatus.SKIPPED for result in self.results)

    def skip_reason_counts(self) -> dict[str, int]:
        """Count skipped recipients grouped by structured SkipReason value."""
        counts: dict[str, int] = {}
        for result in self.results:
            if result.status is not RecipientStatus.SKIPPED:
                continue
            reason_key = classify_skip_reason(result).value
            counts[reason_key] = counts.get(reason_key, 0) + 1
        return counts

    @property
    def outcome(self) -> RunOutcome:
        """Truthful run outcome distinguishing execution completion from delivery."""
        if self.setup_error:
            return RunOutcome.ERROR
        if not self.results:
            return RunOutcome.NO_ELIGIBLE_RECIPIENTS
        if self.success_count == 0 and self.failed_count == 0 and self.unconfirmed_count == 0 and self.skipped_count > 0:
            reason_counts = self.skip_reason_counts()
            if list(reason_counts.keys()) == [SkipReason.NOT_ELIGIBLE.value]:
                return RunOutcome.NO_ELIGIBLE_RECIPIENTS
            return RunOutcome.ALL_SKIPPED_NO_DELIVERY
        if self.failed_count > 0 or self.unconfirmed_count > 0:
            return RunOutcome.PARTIAL_FAILURE if self.success_count > 0 else RunOutcome.ERROR
        if self.success_count > 0:
            return RunOutcome.DELIVERED
        return RunOutcome.ERROR
