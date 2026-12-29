"""Playwright Conversation & Network Observer for controlled live sending.

Implements the single-recipient, single-attempt live observation architecture:
- PlaywrightSendExecutor
- ConversationObserver
- NetworkObserver
- LiveReconciler
- AttemptState & AttemptStore (crash-safe persistence & recovery)
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Sequence
import uuid
from zoneinfo import ZoneInfo

from daily_streak.browser import (
    is_context_closed,
    launch_browser_session,
    load_cookies,
)
from daily_streak.history import HistoryReadError, RunHistoryStore
from daily_streak.models import (
    DeliveryStatus,
    RecipientResult,
    RecipientStatus,
    RunSummary,
)
from daily_streak.paths import ensure_data_dir, get_data_dir
from daily_streak.recipients import MESSAGE_INPUT_SELECTOR
from daily_streak.sender import (
    DELIVERY_VERIFICATION_SCRIPT,
    DeliveryConfirmedNotSentError,
    DeliveryUnconfirmedError,
    DeliveryVerificationError,
    TikTokSender,
    extract_video_identifier,
)
from daily_streak.state import (
    DailyState,
    atomic_write_json,
    atomic_write_text,
    logical_date,
    normalize_username,
)
from daily_streak.videos import extract_canonical_video_id, resolve_canonical_video

logger = logging.getLogger(__name__)

OBSERVER_ATTEMPT_PREFIX = "observer_attempt_"
OBSERVER_VERIFICATION_PREFIX = "observer_verification_"
LATEST_ATTEMPT_FILENAME = "latest_observer_attempt.json"


# ---------------------------------------------------------------------------
# Attempt State & Persistence Models
# ---------------------------------------------------------------------------


class PreSendDraftMismatchError(RuntimeError):
    """Raised when composer draft does not match expected payload before send."""


class PreSendPrematureSubmissionError(RuntimeError):
    """Raised when outgoing messages appear in conversation DOM during draft entry before send."""


class AttemptPhase:
    INITIALIZED = "INITIALIZED"
    VALIDATED = "VALIDATED"
    CONVERSATION_OPENED = "CONVERSATION_OPENED"
    BASELINE_CAPTURED = "BASELINE_CAPTURED"
    OBSERVERS_STARTED = "OBSERVERS_STARTED"
    IN_PROGRESS = "IN_PROGRESS"
    OBSERVING = "OBSERVING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass
class NetworkEventRecord:
    timestamp: str
    event_type: str  # "request", "response", "requestfailed", "websocket_frame"
    elapsed_ms: float
    method: str | None = None
    url_path: str = ""
    status: int | None = None
    content_type: str | None = None
    error_text: str | None = None
    sanitized_metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ObservedMessageRecord:
    observed_at: str
    elapsed_ms: float
    index: int
    sender_classification: str  # "outgoing", "incoming", "unknown"
    is_myself: bool | None = None
    has_peer_avatar: bool = False
    is_row_reverse: bool = False
    fiber_item_id: str | None = None
    matched_video_id: str | None = None
    message_text: str = ""
    has_shared_video_card: bool = False
    card_links: list[str] = field(default_factory=list)
    has_send_error: bool = False
    raw_snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AttemptState:
    attempt_id: str
    recipient_username: str
    recipient_name: str
    sender_account: str
    selected_video_url: str
    canonical_video_id: str
    started_at: str
    status: str  # IN_PROGRESS, VERIFIED, UNCONFIRMED, CONFIRMED_NOT_SENT
    phase: str
    conversation_id: str | None = None
    send_action_at: str | None = None
    send_action_reached: bool = False
    finished_at: str | None = None
    baseline_message_count: int = 0
    baseline_message_fingerprints: list[str] = field(default_factory=list)
    observed_messages: list[ObservedMessageRecord] = field(default_factory=list)
    observed_network_events: list[NetworkEventRecord] = field(default_factory=list)
    reconciliation_result: dict[str, Any] | None = None
    terminal_delivery_status: str = DeliveryStatus.CONFIRMED_NOT_SENT.value
    error_message: str | None = None
    case_id: str | None = None
    case_type: str = "video_card"
    expected_payload: str | None = None
    is_matrix_experiment: bool = False
    raw_ws_frames: list[dict[str, Any]] = field(default_factory=list)
    selected_engine: str | None = None
    recipient_uid: str | None = None
    client_message_id: str | None = None
    server_message_id: str | None = None
    verification_source: str | None = None
    error_classification: str | None = None
    is_dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "attempt_id": self.attempt_id,
            "recipient_username": self.recipient_username,
            "recipient_name": self.recipient_name,
            "sender_account": self.sender_account,
            "selected_video_url": self.selected_video_url,
            "canonical_video_id": self.canonical_video_id,
            "started_at": self.started_at,
            "status": self.status,
            "phase": self.phase,
            "conversation_id": self.conversation_id,
            "send_action_at": self.send_action_at,
            "send_action_reached": self.send_action_reached,
            "finished_at": self.finished_at,
            "baseline_message_count": self.baseline_message_count,
            "baseline_message_fingerprints": self.baseline_message_fingerprints,
            "observed_messages": [m.to_dict() for m in self.observed_messages],
            "observed_network_events": [e.to_dict() for e in self.observed_network_events],
            "raw_ws_frames": self.raw_ws_frames,
            "reconciliation_result": self.reconciliation_result,
            "terminal_delivery_status": self.terminal_delivery_status,
            "error_message": self.error_message,
            "case_id": self.case_id,
            "case_type": self.case_type,
            "expected_payload": self.expected_payload,
            "is_matrix_experiment": self.is_matrix_experiment,
        }
        if self.selected_engine is not None:
            payload["selected_engine"] = self.selected_engine
        if self.recipient_uid is not None:
            payload["recipient_uid"] = self.recipient_uid
        if self.client_message_id is not None:
            payload["client_message_id"] = self.client_message_id
        if self.server_message_id is not None:
            payload["server_message_id"] = self.server_message_id
        if self.verification_source is not None:
            payload["verification_source"] = self.verification_source
        if self.error_classification is not None:
            payload["error_classification"] = self.error_classification
        if self.is_dry_run:
            payload["is_dry_run"] = True
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AttemptState:
        return cls(
            attempt_id=data.get("attempt_id", ""),
            recipient_username=data.get("recipient_username", ""),
            recipient_name=data.get("recipient_name", ""),
            sender_account=data.get("sender_account", ""),
            selected_video_url=data.get("selected_video_url", ""),
            canonical_video_id=data.get("canonical_video_id", ""),
            started_at=data.get("started_at", ""),
            status=data.get("status", "IN_PROGRESS"),
            phase=data.get("phase", "INITIALIZING"),
            conversation_id=data.get("conversation_id"),
            send_action_at=data.get("send_action_at"),
            send_action_reached=bool(data.get("send_action_reached", False)),
            finished_at=data.get("finished_at"),
            baseline_message_count=int(data.get("baseline_message_count", 0)),
            baseline_message_fingerprints=data.get("baseline_message_fingerprints", []) or [],
            reconciliation_result=data.get("reconciliation_result"),
            terminal_delivery_status=data.get("terminal_delivery_status", DeliveryStatus.CONFIRMED_NOT_SENT.value),
            error_message=data.get("error_message"),
            case_id=data.get("case_id"),
            case_type=data.get("case_type", "video_card"),
            expected_payload=data.get("expected_payload"),
            is_matrix_experiment=bool(data.get("is_matrix_experiment", False)),
            raw_ws_frames=data.get("raw_ws_frames", []) or [],
            selected_engine=data.get("selected_engine"),
            recipient_uid=data.get("recipient_uid"),
            client_message_id=data.get("client_message_id"),
            server_message_id=data.get("server_message_id"),
            verification_source=data.get("verification_source"),
            error_classification=data.get("error_classification"),
            is_dry_run=bool(data.get("is_dry_run", False)),
        )


class AttemptStore:
    """Crash-safe persistence for one-shot live test attempts."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _file_path(self, attempt_id: str) -> Path:
        return self.data_dir / f"{OBSERVER_ATTEMPT_PREFIX}{attempt_id}.json"

    def _verification_file_path(self, attempt_id: str) -> Path:
        return self.data_dir / f"{OBSERVER_VERIFICATION_PREFIX}{attempt_id}.json"

    def _latest_path(self) -> Path:
        return self.data_dir / LATEST_ATTEMPT_FILENAME

    def save(self, attempt: AttemptState) -> None:
        """Atomically persist the attempt state."""
        payload = attempt.to_dict()
        file_path = self._file_path(attempt.attempt_id)
        atomic_write_json(file_path, payload)
        atomic_write_json(self._latest_path(), payload)

    def load(self, attempt_id: str) -> AttemptState | None:
        """Load an attempt state by ID."""
        path = self._file_path(attempt_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return AttemptState.from_dict(data)
        except Exception as exc:
            logger.warning("Failed to load attempt %s: %s", attempt_id, exc)
            return None

    def load_latest(self) -> AttemptState | None:
        """Load the most recent attempt state."""
        path = self._latest_path()
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return AttemptState.from_dict(data)
        except Exception as exc:
            logger.warning("Failed to load latest attempt: %s", exc)
            return None

    def load_all(self) -> list[AttemptState]:
        """Load all persisted attempt states."""
        attempts: list[AttemptState] = []
        for file in sorted(self.data_dir.glob(f"{OBSERVER_ATTEMPT_PREFIX}*.json")):
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
                attempts.append(AttemptState.from_dict(data))
            except Exception as exc:
                logger.warning("Failed to load attempt from %s: %s", file, exc)
        return attempts

    def save_manual_verification(self, attempt_id: str, payload: dict[str, Any]) -> Path:
        """Atomically persist a manual UI confirmation annotation for an attempt without modifying original attempt."""
        file_path = self._verification_file_path(attempt_id)
        atomic_write_json(file_path, payload)
        return file_path

    def get_manual_verification(self, attempt_id: str) -> dict[str, Any] | None:
        """Read a manual verification annotation for an attempt if present."""
        path = self._verification_file_path(attempt_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to read manual verification file %s: %s", path, exc)
            return None

    def _get_verified_attempt_ids(self) -> set[str]:
        """Collect all attempt IDs that have an active verified/verified_manual confirmation annotation."""
        verified_ids: set[str] = set()
        for vfile in self.data_dir.glob(f"{OBSERVER_VERIFICATION_PREFIX}*.json"):
            try:
                vdata = json.loads(vfile.read_text(encoding="utf-8"))
                if not isinstance(vdata, dict):
                    continue
                aid = vdata.get("attempt_id")
                vstatus = str(vdata.get("status") or "").lower()
                vdeliv = str(vdata.get("delivery_status") or "").lower()
                if aid and (vstatus in ("verified", "verified_manual", "success") or vdeliv in ("verified", "verified_manual")):
                    verified_ids.add(str(aid))
            except Exception:
                continue
        return verified_ids

    def get_unresolved_recipients(self, *, strict: bool = True) -> dict[str, str]:
        """Return a mapping of username -> status for any unconfirmed or in-progress attempts in AttemptStore."""
        from daily_streak.unconfirmed_resolution import (
            RESOLVED_DISPOSITIONS,
            UnconfirmedResolutionStore,
            UnconfirmedStoreError,
        )

        verified_attempt_ids = self._get_verified_attempt_ids()
        try:
            resolutions = UnconfirmedResolutionStore(self.data_dir).load_all(strict=strict)
        except UnconfirmedStoreError as exc:
            if strict:
                raise HistoryReadError(f"Corrupt unconfirmed resolution store: {exc}") from exc
            resolutions = {}

        unresolved: dict[str, str] = {}
        for file in sorted(self.data_dir.glob(f"{OBSERVER_ATTEMPT_PREFIX}*.json")):
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except Exception as exc:
                if strict:
                    raise HistoryReadError(f"Corrupt observer attempt file {file}: {exc}") from exc
                continue

            if not isinstance(data, dict):
                if strict:
                    raise HistoryReadError(f"Corrupt observer attempt file {file}: root not an object")
                continue

            attempt_id = data.get("attempt_id")
            if attempt_id and str(attempt_id) in verified_attempt_ids:
                continue
            if attempt_id:
                rec = resolutions.get(str(attempt_id))
                if rec is not None and rec.disposition in RESOLVED_DISPOSITIONS:
                    continue

            username = data.get("recipient_username")
            if not username or not isinstance(username, str):
                if strict and bool(data.get("send_action_reached", False)):
                    raise HistoryReadError(
                        f"Corrupt observer attempt file {file}: missing recipient_username on active send attempt"
                    )
                continue
            norm_user = normalize_username(username)
            if not norm_user:
                continue

            status = str(data.get("status") or "").strip().lower()
            terminal_status = str(data.get("terminal_delivery_status") or "").strip().lower()
            send_reached = bool(data.get("send_action_reached", False))
            is_dry_run = bool(data.get("is_dry_run", False))
            phase = str(data.get("phase") or "").strip().lower()

            # Rule 1: Explicitly unconfirmed or acknowledged_unconfirmed
            # Stale terminal status must never overwrite an unconfirmed dispatch.
            if (
                status in ("unconfirmed", "acknowledged_unconfirmed")
                or terminal_status in ("unconfirmed", "acknowledged_unconfirmed")
            ):
                unresolved[norm_user] = "unconfirmed"
                continue

            # Rule 2: Active or interrupted in-progress dispatches
            # If the attempt was interrupted while in_progress or observers_started,
            # dispatch may have started. A stale default terminal_delivery_status
            # (such as the initial default "confirmed_not_sent") must NOT clear it.
            if status in ("in_progress", "observers_started") or phase in ("in_progress", "observers_started"):
                if not is_dry_run:
                    unresolved[norm_user] = "unconfirmed"
                continue

            # Rule 3: Authoritative terminal states confirming no unresolved hold
            # 3a. Verified deliveries
            if (
                status in ("verified", "verified_manual", "success")
                or terminal_status in ("verified", "verified_manual", "success")
            ):
                continue

            # 3b. Authoritative non-mutation / skipped terminal states
            # Confirmed not sent or skipped (e.g. dry-run, already maintained) explicitly confirms no mutation occurred.
            if (
                status in ("confirmed_not_sent", "skipped")
                or terminal_status in ("confirmed_not_sent", "skipped")
            ):
                continue

            # Rule 4: Ambiguous attempt fallback with send_action_reached
            # If send_action_reached is True, but the terminal outcome could not be
            # authoritatively verified as success, confirmed_not_sent, or skipped:
            # Fail closed: must remain unresolved.
            if send_reached and not is_dry_run:
                unresolved[norm_user] = "unconfirmed"
                continue

        return unresolved

    def get_verified_attempts_for_date(
        self,
        date_str: str,
        timezone_name: str,
        *,
        strict: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Find recipients who have an authoritative VERIFIED attempt in AttemptStore

        on the specified logical date.
        Returns a dict mapping normalized username to:
        - "video": str
        - "completed_at": str (ISO timestamp)
        - "attempt_id": str
        """
        try:
            tz = ZoneInfo(timezone_name)
        except Exception:
            tz = timezone.utc

        verified_attempt_ids = self._get_verified_attempt_ids()
        verified: dict[str, dict[str, Any]] = {}
        for file in self.data_dir.glob(f"{OBSERVER_ATTEMPT_PREFIX}*.json"):
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except Exception as exc:
                if strict:
                    raise HistoryReadError(f"Corrupt observer attempt file {file}: {exc}") from exc
                continue

            if not isinstance(data, dict):
                if strict:
                    raise HistoryReadError(f"Corrupt observer attempt file {file}: root not an object")
                continue

            username = data.get("recipient_username")
            if not username or not isinstance(username, str):
                continue
            norm_user = normalize_username(username)
            if not norm_user:
                continue

            attempt_id = data.get("attempt_id")
            status = str(data.get("status") or "").strip().lower()
            terminal_status = str(data.get("terminal_delivery_status") or "").strip().lower()
            is_verified = (
                status in ("verified", "verified_manual", "success")
                or terminal_status in ("verified", "verified_manual", "success")
                or (attempt_id and str(attempt_id) in verified_attempt_ids)
            )

            if not is_verified:
                continue

            if data.get("is_matrix_experiment"):
                # Matrix experiment messages are intentionally distinct from normal daily streak completions
                continue

            finished_str = data.get("finished_at") or data.get("send_action_at") or data.get("started_at")
            if not isinstance(finished_str, str):
                continue

            try:
                dt = datetime.fromisoformat(finished_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                attempt_date = dt.astimezone(tz).date().isoformat()
            except Exception:
                continue

            if attempt_date != date_str:
                continue

            video = str(data.get("selected_video_url") or "")
            attempt_id = str(data.get("attempt_id") or "")

            if norm_user not in verified or dt.isoformat() > verified[norm_user]["completed_at"]:
                verified[norm_user] = {
                    "video": video,
                    "completed_at": dt.isoformat(),
                    "attempt_id": attempt_id,
                }

        return verified

    def recover_in_progress_attempts(self, history_store: Any = None) -> list[dict[str, Any]]:
        """Recover any prior attempts interrupted mid-execution.

        In accordance with safety requirements:
        If the process crashed while an attempt was IN_PROGRESS (or post-send),
        it is marked UNCONFIRMED and never automatically repeated.
        If history_store is provided and send was reached, it is also synchronized
        to the persistent RunHistoryStore.
        """
        recovered: list[dict[str, Any]] = []
        for file in self.data_dir.glob(f"{OBSERVER_ATTEMPT_PREFIX}*.json"):
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except Exception:
                continue

            status = data.get("status")
            send_reached = data.get("send_action_reached", False)
            is_dry_run = bool(data.get("is_dry_run", False))
            if status in (AttemptPhase.IN_PROGRESS, "IN_PROGRESS", AttemptPhase.OBSERVERS_STARTED):
                if is_dry_run:
                    data["status"] = "SKIPPED"
                    data["terminal_delivery_status"] = "skipped"
                    data["send_action_reached"] = False
                    data["error_message"] = "Interrupted dry-run attempt."
                    data["finished_at"] = datetime.now(timezone.utc).isoformat()
                    atomic_write_json(file, data)
                    recovered.append(data)
                    continue

                logger.warning(
                    "Recovering interrupted observer attempt %s for @%s: "
                    "send_reached=%s. Transitioning to UNCONFIRMED.",
                    data.get("attempt_id"),
                    data.get("recipient_username"),
                    send_reached,
                )
                data["status"] = (
                    DeliveryStatus.UNCONFIRMED.value
                    if send_reached
                    else DeliveryStatus.CONFIRMED_NOT_SENT.value
                )
                data["terminal_delivery_status"] = data["status"]
                data["error_message"] = (
                    "Interrupted by abnormal process termination or crash. "
                    "Preserved as unresolved to prevent duplicate sends."
                )
                data["finished_at"] = datetime.now(timezone.utc).isoformat()
                atomic_write_json(file, data)
                recovered.append(data)

                # Sync with RunHistoryStore if send was reached
                if history_store is not None and send_reached:
                    try:
                        u_name = data.get("recipient_username", "")
                        rec_res = RecipientResult(
                            recipient_name=u_name,
                            username=u_name,
                            selected_video=data.get("selected_video_url", ""),
                            status=RecipientStatus.UNCONFIRMED,
                            delivery_status=DeliveryStatus.UNCONFIRMED,
                            attempts=1,
                            error_message=data.get("error_message"),
                        )
                        started_dt = datetime.fromisoformat(
                            data.get("started_at", datetime.now(timezone.utc).isoformat())
                        )
                        finished_dt = datetime.fromisoformat(data["finished_at"])
                        summary = RunSummary(
                            results=[rec_res],
                            started_at=started_dt,
                            finished_at=finished_dt,
                        )
                        history_store.append(summary)
                    except Exception as hist_exc:
                        logger.warning("Failed appending recovered attempt to history store: %s", hist_exc)
        return recovered


# ---------------------------------------------------------------------------
# Conversation Observer
# ---------------------------------------------------------------------------

CONVERSATION_EXTRACT_SCRIPT = r"""
() => {
    const items = Array.from(document.querySelectorAll("[data-e2e='dm-new-chat-item']"));
    const extractFiberData = (sharedEl) => {
        if (!sharedEl) return { itemId: null, isMyself: null };
        const reactKey = Object.keys(sharedEl).find(k => k.startsWith("__reactFiber"));
        if (!reactKey) return { itemId: null, isMyself: null };
        let curr = sharedEl[reactKey];
        let itemId = null;
        let isMyself = null;
        for (let d = 0; d < 15 && curr; d++) {
            if (curr.memoizedProps) {
                if (curr.memoizedProps.itemId && !itemId) {
                    itemId = String(curr.memoizedProps.itemId);
                }
                if (typeof curr.memoizedProps.isMyself === "boolean" && isMyself === null) {
                    isMyself = curr.memoizedProps.isMyself;
                }
            }
            curr = curr.return;
        }
        return { itemId, isMyself };
    };

    return items.map((item, idx) => {
        const text = (item.innerText || item.textContent || "").trim();
        const sharedVideo = item.querySelector("[data-e2e='dm-new-shared-video']");
        const links = Array.from(item.querySelectorAll("a")).map(a => a.href || "");
        const hContainer = item.querySelector("[class*='HorizontalContainer']") || item;
        const isRowReverse = window.getComputedStyle(hContainer).flexDirection === "row-reverse";
        const hasPeerAvatar = Boolean(item.querySelector("a[href*='/@'] img") && !isRowReverse);
        let { itemId, isMyself } = extractFiberData(sharedVideo || item);

        if (!itemId && links.length > 0) {
            for (const link of links) {
                const m = link.match(/\/video\/(\d+)/);
                if (m) {
                    itemId = m[1];
                    break;
                }
            }
        }

        const hasSendError = Boolean(
            item.querySelector("[data-e2e*='send-fail'], [class*='failed'], [class*='error'], [aria-label*='failed' i]")
        );

        return {
            index: idx,
            text_snippet: text.slice(0, 2000),
            has_shared_video: Boolean(sharedVideo),
            links: links,
            is_row_reverse: isRowReverse,
            has_peer_avatar: hasPeerAvatar,
            is_myself: isMyself,
            item_id: itemId,
            has_send_error: hasSendError,
        };
    });
}
"""


class ConversationObserver:
    """Observes DOM changes and messages in the open TikTok DM conversation."""

    def __init__(self, page: Any, expected_username: str, expected_video_id: str) -> None:
        self.page = page
        self.expected_username = normalize_username(expected_username)
        self.expected_video_id = str(expected_video_id)
        self.baseline_count = 0
        self.baseline_fingerprints: list[str] = []
        self.observed_messages: list[ObservedMessageRecord] = []
        self.is_active = False
        self._start_monotonic = time.monotonic()

    async def capture_baseline(self) -> int:
        """Capture the pre-send message list baseline."""
        try:
            items: list[dict[str, Any]] = await self.page.evaluate(CONVERSATION_EXTRACT_SCRIPT)
            self.baseline_count = len(items)
            self.baseline_fingerprints = [
                f"{item.get('item_id') or ''}|{(item.get('text_snippet') or '')[:40]}"
                for item in items
            ]
            logger.info(
                "ConversationObserver: Baseline captured with %d messages.",
                self.baseline_count,
            )
            return self.baseline_count
        except Exception as exc:
            logger.warning("ConversationObserver: Error capturing baseline: %s", exc)
            self.baseline_count = 0
            self.baseline_fingerprints = []
            return 0

    def start(self) -> None:
        """Mark observer active."""
        self._start_monotonic = time.monotonic()
        self.is_active = True
        logger.info("ConversationObserver started at offset 0.00s.")

    def stop(self) -> None:
        """Mark observer inactive."""
        self.is_active = False

    async def poll_changes(self) -> list[ObservedMessageRecord]:
        """Poll the DOM for newly added message items."""
        if not self.is_active:
            return []

        try:
            current_items: list[dict[str, Any]] = await self.page.evaluate(CONVERSATION_EXTRACT_SCRIPT)
        except Exception as exc:
            logger.debug("ConversationObserver: poll error: %s", exc)
            return []

        elapsed_ms = (time.monotonic() - self._start_monotonic) * 1000.0
        now_iso = datetime.now(timezone.utc).isoformat()

        # Build baseline fingerprint frequencies to prevent existing messages from being falsely treated as new
        from collections import Counter
        baseline_counts = Counter(self.baseline_fingerprints)
        current_seen: Counter[str] = Counter()
        observed_counts = Counter(
            f"{m.fiber_item_id or ''}|{m.message_text[:40]}"
            for m in self.observed_messages
        )

        for item in current_items:
            idx = item.get("index", 0)
            item_id = item.get("item_id")
            text = item.get("text_snippet", "")
            fingerprint = f"{item_id or ''}|{text[:40]}"
            current_seen[fingerprint] += 1

            # If this message was part of the baseline, skip the baseline occurrence
            if current_seen[fingerprint] <= baseline_counts[fingerprint]:
                continue

            # Calculate how many new instances of this fingerprint exist in current_items beyond baseline
            new_occurrences_in_current = current_seen[fingerprint] - baseline_counts[fingerprint]
            # If we already recorded this occurrence in an earlier poll, skip
            if new_occurrences_in_current <= observed_counts[fingerprint]:
                continue

            # Check if this exact DOM element (index and item_id) was already recorded
            if any(m.index == idx and m.fiber_item_id == item_id for m in self.observed_messages):
                continue

            observed_counts[fingerprint] += 1

            is_myself = item.get("is_myself")
            is_row_reverse = bool(item.get("is_row_reverse"))
            has_peer_avatar = bool(item.get("has_peer_avatar"))
            has_send_error = bool(item.get("has_send_error"))

            # Determine sender classification
            if is_myself is True:
                sender_class = "outgoing"
            elif is_myself is False or has_peer_avatar:
                sender_class = "incoming"
            elif is_row_reverse and not has_peer_avatar:
                sender_class = "outgoing"
            else:
                sender_class = "unknown"

            record = ObservedMessageRecord(
                observed_at=now_iso,
                elapsed_ms=round(elapsed_ms, 2),
                index=idx,
                sender_classification=sender_class,
                is_myself=is_myself,
                has_peer_avatar=has_peer_avatar,
                is_row_reverse=is_row_reverse,
                fiber_item_id=str(item_id) if item_id else None,
                matched_video_id=self.expected_video_id if (self.expected_video_id in text or (item_id and self.expected_video_id in str(item_id))) else None,
                message_text=text,
                has_shared_video_card=bool(item.get("has_shared_video")),
                card_links=item.get("links", []),
                has_send_error=has_send_error,
                raw_snippet=text[:100],
            )
            self.observed_messages.append(record)
            logger.info(
                "ConversationObserver: Newly observed message at index %d: sender=%s, has_card=%s, item_id=%s",
                idx,
                sender_class,
                record.has_shared_video_card,
                record.fiber_item_id,
            )

        return self.observed_messages


# ---------------------------------------------------------------------------
# Network Observer
# ---------------------------------------------------------------------------

RELEVANT_PATH_PATTERNS = [
    re.compile(r"/v1/message/send", re.IGNORECASE),
    re.compile(r"/v1/message/", re.IGNORECASE),
    re.compile(r"/im/chat", re.IGNORECASE),
    re.compile(r"/im/message", re.IGNORECASE),
    re.compile(r"/im/", re.IGNORECASE),
    re.compile(r"/api/v1/item", re.IGNORECASE),
    re.compile(r"/aweme/v1/aweme/detail", re.IGNORECASE),
    re.compile(r"/webcast/", re.IGNORECASE),
    re.compile(r"/share/", re.IGNORECASE),
]


class NetworkObserver:
    """Observes and correlates HTTP and WebSocket network activity."""

    def __init__(
        self,
        context: Any,
        page: Any,
        *,
        raw_ws_capture: bool = False,
        raw_ws_dir: Path | None = None,
        attempt_id: str | None = None,
    ) -> None:
        self.context = context
        self.page = page
        self.events: list[NetworkEventRecord] = []
        self._start_monotonic = time.monotonic()
        self.is_active = False
        self._seen_requests: set[int] = set()
        self._seen_responses: set[int] = set()
        self._async_tasks: list[asyncio.Task[Any]] = []

        # Raw WebSocket capture configuration & state
        self.raw_ws_capture = raw_ws_capture
        self.raw_ws_dir = Path(raw_ws_dir) if raw_ws_dir else None
        self.attempt_id = attempt_id or "unspecified"
        self._raw_ws_active = False
        self._raw_ws_armed_at: float | None = None
        self._send_action_monotonic: float | None = None
        self._send_action_at_iso: str | None = None
        self.window_duration_seconds: float = 3.0
        self.max_frames: int = 20
        self.max_total_bytes: int = 1_048_576  # 1 MB
        self._captured_bytes_total: int = 0
        self._raw_frame_counter: int = 0
        self.raw_captured_frames: list[dict[str, Any]] = []

    def enable_raw_ws_capture(
        self,
        *,
        window_duration: float = 3.0,
        max_frames: int = 20,
        max_total_bytes: int = 1_048_576,
    ) -> None:
        """Arm raw binary WebSocket frame capture for the imminent send transaction."""
        if not self.raw_ws_capture or not self.raw_ws_dir:
            return
        try:
            self.raw_ws_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.raw_ws_dir, 0o700)
            self.window_duration_seconds = window_duration
            self.max_frames = max_frames
            self.max_total_bytes = max_total_bytes
            self._raw_ws_active = True
            self._raw_ws_armed_at = time.monotonic()
            logger.info("Raw WebSocket frame capture ARMED for attempt %s", self.attempt_id)
        except Exception as exc:
            logger.warning("Failed to initialize raw WebSocket directory: %s", exc)

    def mark_send_action(self, send_action_at_iso: str | None = None) -> None:
        """Record the moment the Send button was clicked to establish the post-send window."""
        self._send_action_monotonic = time.monotonic()
        self._send_action_at_iso = send_action_at_iso or datetime.now(timezone.utc).isoformat()
        logger.info(
            "Raw WebSocket capture: send action marked at %s (window %.1fs)",
            self._send_action_at_iso,
            self.window_duration_seconds,
        )

    def is_raw_capture_active(self) -> bool:
        """Check if raw capture is currently active and within bounds."""
        if not (self.raw_ws_capture and self._raw_ws_active and self.raw_ws_dir):
            return False

        now = time.monotonic()
        # If send action occurred, enforce window_duration_seconds after send_action
        if self._send_action_monotonic is not None:
            if now > self._send_action_monotonic + self.window_duration_seconds:
                self._raw_ws_active = False
                logger.info(
                    "Raw WebSocket capture window expired (%.1fs elapsed after send action). Total frames: %d.",
                    now - self._send_action_monotonic,
                    self._raw_frame_counter,
                )
                return False
        elif self._raw_ws_armed_at is not None:
            # Pre-send safety timeout: if armed but send_action never marked, expire after 10s
            if now > self._raw_ws_armed_at + 10.0:
                self._raw_ws_active = False
                logger.warning("Raw WebSocket capture timed out before send action was marked.")
                return False

        # Frame cap check
        if self._raw_frame_counter >= self.max_frames:
            self._raw_ws_active = False
            logger.info("Raw WebSocket capture reached hard frame cap (%d frames).", self.max_frames)
            return False

        # Byte cap check
        if self._captured_bytes_total >= self.max_total_bytes:
            self._raw_ws_active = False
            logger.info("Raw WebSocket capture reached byte cap (%d bytes).", self.max_total_bytes)
            return False

        return True

    def stop_raw_ws_capture(self) -> None:
        """Explicitly disarm raw capture."""
        self._raw_ws_active = False

    def _save_raw_frame(
        self,
        direction: str,
        payload_bytes: bytes,
        ws_url: str,
        elapsed_ms: float,
        timestamp_iso: str,
        *,
        monotonic_idx: int,
        reason: str = "bounded_send_window",
    ) -> dict[str, Any] | None:
        import hashlib

        # Check total byte cap before writing
        if self._captured_bytes_total + len(payload_bytes) > self.max_total_bytes:
            logger.warning(
                "Skipping raw frame capture: appending %d bytes exceeds max total cap (%d bytes).",
                len(payload_bytes),
                self.max_total_bytes,
            )
            self._raw_ws_active = False
            return None

        h = hashlib.sha256(payload_bytes).hexdigest()
        opcode = 2
        self._raw_frame_counter += 1
        seq_num = self._raw_frame_counter
        filename = f"raw_ws_{self.attempt_id}_{seq_num:02d}_{direction}.bin"
        filepath = self.raw_ws_dir / filename

        # Compute elapsed time relative to send action if marked
        elapsed_since_send_ms = None
        if self._send_action_monotonic is not None:
            elapsed_since_send_ms = round((time.monotonic() - self._send_action_monotonic) * 1000.0, 2)

        try:
            with open(filepath, "xb") as f:
                f.write(payload_bytes)
            os.chmod(filepath, 0o600)
            self._captured_bytes_total += len(payload_bytes)

            record = {
                "attempt_id": self.attempt_id,
                "frame_index": seq_num,
                "monotonic_index": monotonic_idx,
                "timestamp": timestamp_iso,
                "elapsed_ms": round(elapsed_ms, 2),
                "elapsed_since_send_ms": elapsed_since_send_ms,
                "direction": direction,
                "opcode": opcode,
                "payload_bytes": len(payload_bytes),
                "socket_identity": ws_url,
                "file_name": filename,
                "file_path": str(filepath),
                "sha256": h,
                "capture_reason": reason,
            }
            self.raw_captured_frames.append(record)
            logger.info(
                "Saved raw %s frame #%02d (%d bytes, SHA256: %s) to %s (permissions 0600)",
                direction,
                seq_num,
                len(payload_bytes),
                h,
                filepath,
            )

            if self._raw_frame_counter >= self.max_frames:
                self._raw_ws_active = False
                logger.info("Raw WebSocket capture reached hard frame cap (%d frames). Disarming.", self.max_frames)

            return record
        except FileExistsError:
            logger.error("Raw WebSocket frame file %s already exists! Exclusive creation violated.", filepath)
            return None
        except Exception as exc:
            logger.error("Failed saving raw WebSocket frame to %s: %s", filepath, exc)
            return None

    def start(self) -> None:
        """Attach listeners to Playwright context and page."""
        self._start_monotonic = time.monotonic()
        self.is_active = True

        # Attach listeners to context if available (captures all pages including share modal video_page)
        if hasattr(self.context, "on") and callable(self.context.on):
            try:
                self.context.on("request", self._on_request)
                self.context.on("response", self._on_response)
                self.context.on("requestfailed", self._on_requestfailed)
                self.context.on("page", self._on_new_page)
            except Exception as exc:
                logger.debug("Failed attaching context listeners: %s", exc)

        # Attach websocket listeners to pre-existing pages in context if any
        if hasattr(self.context, "pages"):
            try:
                for p in self.context.pages:
                    if p != self.page and hasattr(p, "on") and callable(p.on):
                        p.on("websocket", self._on_websocket)
            except Exception:
                pass

        # Fallback or supplementary listeners on page
        if hasattr(self.page, "on") and callable(self.page.on):
            if not (hasattr(self.context, "on") and callable(self.context.on)):
                self.page.on("request", self._on_request)
                self.page.on("response", self._on_response)
                self.page.on("requestfailed", self._on_requestfailed)
            self.page.on("websocket", self._on_websocket)

        logger.info("NetworkObserver started: listeners attached to context and page.")

    async def flush(self) -> None:
        """Wait for any pending background response capture tasks."""
        if self._async_tasks:
            await asyncio.gather(*self._async_tasks, return_exceptions=True)
            self._async_tasks.clear()

    def stop(self) -> None:
        """Mark observer inactive."""
        self.is_active = False
        self._raw_ws_active = False

    def _on_new_page(self, new_page: Any) -> None:
        if hasattr(new_page, "on") and callable(new_page.on):
            try:
                new_page.on("websocket", self._on_websocket)
            except Exception:
                pass

    def _sanitize_url(self, raw_url: str) -> str:
        """Strip query parameters containing sensitive tokens or credentials."""
        try:
            from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

            parsed = urlparse(raw_url)
            query = parse_qs(parsed.query)
            # Remove any sensitive parameters
            sensitive_keys = {"token", "sessionid", "pass", "pwd", "auth", "secret"}
            clean_query = {k: v for k, v in query.items() if not any(s in k.lower() for s in sensitive_keys)}
            return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(clean_query, doseq=True), ""))
        except Exception:
            return raw_url.split("?")[0]

    def _is_relevant(self, url: str, method: str = "") -> bool:
        if any(ign in url for ign in ("mon.tiktok", "mcs.tiktok", "/telemetry", "google-analytics")):
            return False
        if method.upper() in ("POST", "PUT", "PATCH"):
            return True
        return any(pattern.search(url) for pattern in RELEVANT_PATH_PATTERNS)

    def _on_request(self, request: Any) -> None:
        if not self.is_active:
            return
        req_id = id(request)
        if req_id in self._seen_requests:
            return
        self._seen_requests.add(req_id)

        url = getattr(request, "url", "")
        method = getattr(request, "method", "UNKNOWN")
        if not self._is_relevant(url, method):
            return

        elapsed_ms = (time.monotonic() - self._start_monotonic) * 1000.0
        now_iso = datetime.now(timezone.utc).isoformat()
        sanitized_url = self._sanitize_url(url)

        # Parse query params and sanitize headers
        raw_headers = getattr(request, "headers", {}) or {}
        sanitized_headers: dict[str, str] = {}
        for hk, hv in raw_headers.items():
            hk_lower = hk.lower()
            if any(s in hk_lower for s in ("cookie", "auth", "token", "secret", "ticket", "password")):
                sanitized_headers[hk] = "[REDACTED]"
            else:
                sanitized_headers[hk] = str(hv)

        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(url)
        raw_qs = parse_qs(parsed.query)
        sanitized_qs: dict[str, list[str]] = {}
        for qk, qvs in raw_qs.items():
            qk_lower = qk.lower()
            if any(s in qk_lower for s in ("token", "session", "ticket", "sig", "bogus", "auth", "secret")):
                sanitized_qs[qk] = ["[REDACTED]"]
            else:
                sanitized_qs[qk] = qvs

        post_data_info = None
        try:
            buf = getattr(request, "post_data_buffer", None)
            if buf:
                import base64
                try:
                    text_str = buf.decode("utf-8")
                    try:
                        post_data_info = {"type": "json", "data": json.loads(text_str)}
                    except Exception:
                        post_data_info = {"type": "text", "data": text_str[:1500]}
                except Exception:
                    post_data_info = {
                        "type": "binary_base64",
                        "len": len(buf),
                        "b64": base64.b64encode(buf).decode("ascii"),
                    }
        except Exception:
            pass

        sanitized_metadata: dict[str, Any] = {
            "resource_type": getattr(request, "resource_type", ""),
            "query_param_names": list(raw_qs.keys()),
            "sanitized_query_params": sanitized_qs,
            "sanitized_headers": sanitized_headers,
            "post_data": post_data_info,
        }

        event = NetworkEventRecord(
            timestamp=now_iso,
            event_type="request",
            elapsed_ms=round(elapsed_ms, 2),
            method=method,
            url_path=sanitized_url,
            sanitized_metadata=sanitized_metadata,
        )
        self.events.append(event)
        logger.debug("NetworkObserver: Request %s %s at %.1fms", method, sanitized_url, elapsed_ms)

    def _on_response(self, response: Any) -> None:
        if not self.is_active:
            return
        resp_id = id(response)
        if resp_id in self._seen_responses:
            return
        self._seen_responses.add(resp_id)

        url = getattr(response, "url", "")
        request = getattr(response, "request", None)
        method = getattr(request, "method", "UNKNOWN") if request else "UNKNOWN"
        if not self._is_relevant(url, method):
            return

        elapsed_ms = (time.monotonic() - self._start_monotonic) * 1000.0
        now_iso = datetime.now(timezone.utc).isoformat()
        status = getattr(response, "status", None)
        headers = getattr(response, "headers", {}) or {}
        content_type = headers.get("content-type")
        sanitized_url = self._sanitize_url(url)

        # Sanitize response headers
        sanitized_resp_headers: dict[str, str] = {}
        for rhk, rhv in headers.items():
            rhk_lower = rhk.lower()
            if any(s in rhk_lower for s in ("cookie", "set-cookie", "auth", "token", "secret")):
                sanitized_resp_headers[rhk] = "[REDACTED]"
            else:
                sanitized_resp_headers[rhk] = str(rhv)

        metadata: dict[str, Any] = {
            "status": status,
            "content_type": content_type,
            "headers": sanitized_resp_headers,
        }

        if "/v1/message/send" in url and status == 200:
            metadata["endpoint_type"] = "message_send_submission"

        event = NetworkEventRecord(
            timestamp=now_iso,
            event_type="response",
            elapsed_ms=round(elapsed_ms, 2),
            method=method,
            url_path=sanitized_url,
            status=status,
            content_type=content_type,
            sanitized_metadata=metadata,
        )
        self.events.append(event)
        logger.info(
            "NetworkObserver: Response %d for %s %s at %.1fms",
            status,
            method,
            sanitized_url,
            elapsed_ms,
        )

        # Schedule body capture if available
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._capture_response_body(response, event))
            self._async_tasks.append(task)
        except Exception:
            pass

    async def _capture_response_body(self, response: Any, event: NetworkEventRecord) -> None:
        try:
            body_bytes = await response.body()
            import base64
            try:
                text_str = body_bytes.decode("utf-8")
                try:
                    event.sanitized_metadata["response_body"] = {"type": "json", "data": json.loads(text_str)}
                except Exception:
                    event.sanitized_metadata["response_body"] = {"type": "text", "data": text_str[:2000]}
            except Exception:
                event.sanitized_metadata["response_body"] = {
                    "type": "binary_base64",
                    "len": len(body_bytes),
                    "b64": base64.b64encode(body_bytes).decode("ascii"),
                }
        except Exception as exc:
            event.sanitized_metadata["response_body_error"] = str(exc)

    def _on_requestfailed(self, request: Any) -> None:
        if not self.is_active:
            return
        url = getattr(request, "url", "")
        method = getattr(request, "method", "UNKNOWN")
        if not self._is_relevant(url, method):
            return

        elapsed_ms = (time.monotonic() - self._start_monotonic) * 1000.0
        now_iso = datetime.now(timezone.utc).isoformat()
        failure = getattr(request, "failure", None)
        if callable(failure):
            try:
                error_text = str(failure())
            except Exception:
                error_text = "Request failed"
        elif failure:
            error_text = str(failure)
        else:
            error_text = "Request failed"

        event = NetworkEventRecord(
            timestamp=now_iso,
            event_type="requestfailed",
            elapsed_ms=round(elapsed_ms, 2),
            method=method,
            url_path=self._sanitize_url(url),
            error_text=error_text,
        )
        self.events.append(event)
        logger.warning(
            "NetworkObserver: Request failure for %s %s: %s",
            method,
            event.url_path,
            error_text,
        )

    def _on_websocket(self, ws: Any) -> None:
        if not self.is_active:
            return
        url = getattr(ws, "url", "")
        sanitized_url = self._sanitize_url(url)
        elapsed_ms = (time.monotonic() - self._start_monotonic) * 1000.0
        now_iso = datetime.now(timezone.utc).isoformat()

        logger.info("NetworkObserver: WebSocket connection opened: %s", sanitized_url)
        self.events.append(
            NetworkEventRecord(
                timestamp=now_iso,
                event_type="websocket_open",
                elapsed_ms=round(elapsed_ms, 2),
                url_path=sanitized_url,
            )
        )

        try:
            ws.on(
                "framereceived",
                lambda payload: self._on_ws_frame("received", payload, sanitized_url),
            )
            ws.on(
                "framesent",
                lambda payload: self._on_ws_frame("sent", payload, sanitized_url),
            )
        except Exception as exc:
            logger.debug("NetworkObserver: WebSocket frame listener attachment error: %s", exc)

    def _on_ws_frame(self, direction: str, payload: Any, ws_url: str) -> None:
        if not self.is_active:
            return
        elapsed_ms = (time.monotonic() - self._start_monotonic) * 1000.0
        payload_bytes = (
            payload
            if isinstance(payload, bytes)
            else payload.encode("utf-8")
            if isinstance(payload, str)
            else payload.get("payload", b"")
            if isinstance(payload, dict)
            else b""
        )
        if isinstance(payload_bytes, str):
            payload_bytes = payload_bytes.encode("utf-8")
        payload_len = len(payload_bytes)
        now_iso = datetime.now(timezone.utc).isoformat()

        # Record standard sanitized event metadata
        self.events.append(
            NetworkEventRecord(
                timestamp=now_iso,
                event_type="websocket_frame",
                elapsed_ms=round(elapsed_ms, 2),
                url_path=ws_url,
                sanitized_metadata={
                    "direction": direction,
                    "payload_bytes": payload_len,
                },
            )
        )

        # Handle targeted raw frame capture on IM gateway
        monotonic_idx = len(self.events)
        if (
            self.is_raw_capture_active()
            and "aid=1459" in ws_url
            and "fpid=9" in ws_url
            and payload_len > 0
        ):
            self._save_raw_frame(
                direction,
                payload_bytes,
                ws_url,
                elapsed_ms,
                now_iso,
                monotonic_idx=monotonic_idx,
                reason="bounded_send_window",
            )


# ---------------------------------------------------------------------------
# Live Reconciler
# ---------------------------------------------------------------------------


class LiveReconciler:
    """Evaluates combined UI and Network evidence under strict safety rules."""

    def reconcile(
        self,
        attempt: AttemptState,
        expected_video_id: str = "",
        expected_canonical_url: str = "",
        *,
        case_type: str = "video_card",
        expected_text: str | None = None,
    ) -> tuple[DeliveryStatus, dict[str, Any]]:
        """Evaluate evidence and return (DeliveryStatus, decision_details)."""
        expected_text = expected_text or attempt.expected_payload
        effective_case_type = case_type or getattr(attempt, "case_type", "video_card") or "video_card"

        reconciliation_details: dict[str, Any] = {
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
            "send_action_reached": attempt.send_action_reached,
            "baseline_count": attempt.baseline_message_count,
            "total_observed_messages": len(attempt.observed_messages),
            "case_type": effective_case_type,
            "evidence_classes": {},
        }

        # 1. Pre-send failure check
        if not attempt.send_action_reached:
            reconciliation_details["evidence_classes"]["execution"] = "PRE_SEND_ERROR"
            reconciliation_details["decision_rationale"] = (
                "Irreversible send action was NOT reached before failure; message was definitely not sent."
            )
            return DeliveryStatus.CONFIRMED_NOT_SENT, reconciliation_details

        # 2. Inspect outgoing DOM messages
        outgoing_matches: list[ObservedMessageRecord] = []
        for msg in attempt.observed_messages:
            if msg.sender_classification != "outgoing":
                continue

            if effective_case_type in ("text", "multiline_text", "long_text"):
                # Must not be a video card
                if msg.has_shared_video_card:
                    continue
                if expected_text:
                    exp_norm = " ".join(expected_text.replace("\xa0", " ").strip().split())
                    msg_norm = " ".join(msg.message_text.replace("\xa0", " ").strip().split())
                    case_marker = expected_text.splitlines()[0].strip() if expected_text.startswith("[OBSERVER-MATRIX-") else ""
                    if case_marker and case_marker in msg.message_text:
                        if len(exp_norm) <= 150:
                            if exp_norm in msg_norm:
                                outgoing_matches.append(msg)
                        else:
                            head = exp_norm[:50]
                            tail = exp_norm[-30:]
                            if head in msg_norm and tail in msg_norm:
                                outgoing_matches.append(msg)
                    elif exp_norm in msg_norm or msg_norm in exp_norm:
                        outgoing_matches.append(msg)

            elif effective_case_type == "plain_url":
                if msg.has_shared_video_card:
                    continue
                target_url = expected_canonical_url or expected_text or ""
                if target_url and (target_url in msg.message_text or any(target_url in link for link in msg.card_links)):
                    outgoing_matches.append(msg)

            else:  # video_card or native_video_card
                has_id_match = bool(
                    expected_video_id
                    and (
                        (msg.fiber_item_id and expected_video_id in msg.fiber_item_id)
                        or expected_video_id in msg.message_text
                        or any(expected_video_id in link for link in msg.card_links)
                    )
                )
                has_url_match = bool(
                    expected_canonical_url
                    and (
                        expected_canonical_url in msg.message_text
                        or any(expected_canonical_url in link for link in msg.card_links)
                    )
                )
                if has_id_match or has_url_match:
                    outgoing_matches.append(msg)

        reconciliation_details["matching_outgoing_messages"] = len(outgoing_matches)

        # 3. Inspect network responses
        send_responses = [
            e
            for e in attempt.observed_network_events
            if e.event_type == "response" and "/v1/message/send" in e.url_path
        ]
        http_success = any(r.status == 200 for r in send_responses)
        reconciliation_details["http_send_responses"] = [
            {"status": r.status, "url": r.url_path} for r in send_responses
        ]
        reconciliation_details["http_success"] = http_success

        # 4. Check for explicit HTTP error responses or request failures on message send
        send_failures = [
            e
            for e in attempt.observed_network_events
            if (e.event_type == "response" and "/v1/message/send" in e.url_path and e.status and e.status >= 400)
            or (e.event_type == "requestfailed" and "/v1/message/send" in e.url_path)
        ]
        if send_failures:
            fail_event = send_failures[0]
            reconciliation_details["evidence_classes"] = {
                "dom_evidence": "OVERRIDDEN_BY_NETWORK_ERROR",
                "network_evidence": f"HTTP_ERROR_{fail_event.status or 'FAILED'}",
            }
            reconciliation_details["decision_rationale"] = (
                f"HTTP request to /v1/message/send failed ({fail_event.status or fail_event.error_text}); "
                "DOM message cannot be confirmed as delivered."
            )
            return DeliveryStatus.UNCONFIRMED, reconciliation_details

        # Check if outgoing match exhibits a DOM send error state
        if len(outgoing_matches) == 1 and outgoing_matches[0].has_send_error:
            reconciliation_details["evidence_classes"] = {
                "dom_evidence": "DOM_MESSAGE_HAS_ERROR_STATE",
                "network_evidence": "HTTP_200_CORRELATED" if http_success else "NONE",
            }
            reconciliation_details["decision_rationale"] = (
                "Observed outgoing message exhibits a failed delivery or retry state in DOM."
            )
            return DeliveryStatus.UNCONFIRMED, reconciliation_details

        # 5. Apply strict decision matrix
        if len(outgoing_matches) == 1:
            matched_msg = outgoing_matches[0]
            if effective_case_type in ("text", "multiline_text", "long_text"):
                asset_ev = "MATCHED_TEXT_PAYLOAD"
            elif effective_case_type == "plain_url":
                asset_ev = "MATCHED_PLAIN_URL"
            else:
                asset_ev = "MATCHED_VIDEO_ID" if matched_msg.fiber_item_id else "MATCHED_CARD"

            reconciliation_details["evidence_classes"] = {
                "dom_evidence": "DIRECTLY_OBSERVED",
                "sender_evidence": "CONFIRMED_OUTGOING",
                "asset_evidence": asset_ev,
                "network_evidence": "HTTP_200_CORRELATED" if http_success else "DOM_STANDALONE",
            }
            reconciliation_details["matched_message"] = matched_msg.to_dict()
            reconciliation_details["decision_rationale"] = (
                f"Exactly one newly added outgoing message confidently matched the {effective_case_type} payload."
            )
            return DeliveryStatus.VERIFIED, reconciliation_details

        elif len(outgoing_matches) > 1:
            reconciliation_details["evidence_classes"] = {
                "dom_evidence": "AMBIGUOUS_MULTIPLE_MATCHES",
                "network_evidence": "HTTP_200_CORRELATED" if http_success else "NONE",
            }
            reconciliation_details["decision_rationale"] = (
                f"Multiple ({len(outgoing_matches)}) matching outgoing messages observed; ambiguous delivery state."
            )
            return DeliveryStatus.UNCONFIRMED, reconciliation_details

        # If zero matching outgoing messages found
        if http_success:
            reconciliation_details["evidence_classes"] = {
                "dom_evidence": "NOT_OBSERVED_IN_CONVERSATION",
                "network_evidence": "DIRECTLY_OBSERVED_HTTP_200",
            }
            reconciliation_details["decision_rationale"] = (
                "HTTP 200 response received on /v1/message/send, but new outgoing message was not observed in DOM within observation window."
            )
            return DeliveryStatus.UNCONFIRMED, reconciliation_details

        reconciliation_details["evidence_classes"] = {
            "dom_evidence": "NOT_OBSERVED",
            "network_evidence": "NO_HTTP_SUCCESS_OBSERVED",
        }
        reconciliation_details["decision_rationale"] = (
            "Send button clicked, but neither matching conversation message nor definitive HTTP success was confirmed."
        )
        return DeliveryStatus.UNCONFIRMED, reconciliation_details


# ---------------------------------------------------------------------------
# Playwright Send Executor (The One-Shot Orchestrator)
# ---------------------------------------------------------------------------


class PlaywrightSendExecutor:
    """Orchestrates exactly ONE controlled Playwright send with dual observers."""

    def __init__(
        self,
        config: Mapping[str, Any],
        target_username: str,
        selected_video_url: str,
        *,
        data_dir: str | Path | None = None,
        observation_window_seconds: float = 15.0,
        allow_same_day: bool = False,
    ) -> None:
        self.config = dict(config)
        self.target_username = normalize_username(target_username)
        self.selected_video_url = selected_video_url.strip()
        self.data_dir = Path(data_dir or get_data_dir(self.config))
        self.observation_window_seconds = max(5.0, float(observation_window_seconds))
        self.allow_same_day = allow_same_day
        self.store = AttemptStore(self.data_dir)
        self.history_store = RunHistoryStore(self.data_dir)

    def validate_preflight(self) -> None:
        """Enforce strict experiment constraints before launching browser."""
        # 1. Target recipient validation
        if not self.target_username:
            raise ValueError("Target recipient username cannot be empty.")

        # Historical unresolved recipient protection: strictly reject khoa_memezlol
        if self.target_username == "khoa_memezlol":
            raise ValueError(
                "Recipient @khoa_memezlol has a previously recorded UNCONFIRMED attempt from 2026-11-05 "
                "and is strictly excluded from this experiment per safety policy."
            )

        # 2. Recover any crashed attempts first so that unconfirmed records are materialized
        self.store.recover_in_progress_attempts(self.history_store)

        # 3. Check all unresolved recipients across history
        try:
            unresolved = self.history_store.get_all_unresolved_recipients()
        except Exception as exc:
            raise HistoryReadError(f"Cannot read history to verify unresolved recipients: {exc}") from exc

        # Also check AttemptStore directly as defense-in-depth against history corruption
        store_unresolved = self.store.get_unresolved_recipients()
        combined_unresolved = {**store_unresolved, **unresolved}

        if self.target_username in combined_unresolved:
            prior_state = combined_unresolved[self.target_username]
            raise ValueError(
                f"Recipient @{self.target_username} has an unresolved prior submission "
                f"({prior_state}) in history; one-shot live test strictly aborts without sending."
            )

        # 4. Video URL validation
        if not self.selected_video_url:
            raise ValueError("Selected video URL cannot be empty.")
        canonical_url, video_id = resolve_canonical_video(self.selected_video_url)

        # 5. Check if recipient was ALREADY VERIFIED TODAY across DailyState, RunHistoryStore, or AttemptStore
        from daily_streak.state import DailyStateStore, logical_date

        sched_conf = self.config.get("schedule", {}) if isinstance(self.config.get("schedule"), dict) else {}
        tz_name = str(sched_conf.get("timezone", "Asia/Ho_Chi_Minh"))
        cur_date = logical_date(tz_name, datetime.now(timezone.utc))
        state_store = DailyStateStore(self.data_dir)
        daily_state = state_store.load(cur_date, tz_name)
        # Reconcile missing completions if DailyStateStore failed to persist earlier
        daily_state = state_store.reconcile_with_history(
            daily_state,
            self.history_store,
            attempt_store=self.store,
            strict=True,
        )
        if daily_state.is_completed(self.target_username):
            if not self.allow_same_day:
                raise ValueError(
                    f"Recipient @{self.target_username} was already verified on {cur_date}; "
                    "aborting one-shot live test to prevent duplicate send."
                )

    async def execute_one_shot_test(self) -> AttemptState:
        """Execute the full validated one-shot live send with dual observers."""
        from daily_streak.lock import RunLock

        run_lock = RunLock(self.data_dir)
        run_lock.acquire()
        try:
            return await self._execute_one_shot_test_locked()
        finally:
            run_lock.release()

    async def _execute_one_shot_test_locked(self) -> AttemptState:
        self.validate_preflight()

        canonical_url, video_id = resolve_canonical_video(self.selected_video_url)
        attempt_id = str(uuid.uuid4())
        now_iso = datetime.now(timezone.utc).isoformat()

        attempt = AttemptState(
            attempt_id=attempt_id,
            recipient_username=self.target_username,
            recipient_name=self.target_username,
            sender_account="w11user",  # Verified sender account
            selected_video_url=self.selected_video_url,
            canonical_video_id=video_id,
            started_at=now_iso,
            status=AttemptPhase.INITIALIZED,
            phase=AttemptPhase.INITIALIZED,
            selected_engine="playwright",
        )
        self.store.save(attempt)

        # Construct sender instance to reuse login and recipient selection logic
        from daily_streak.notifications import Notifier
        from daily_streak.videos import VideoPool

        sender = TikTokSender(
            self.config,
            Notifier(self.config),
            VideoPool(self.config),
        )

        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            session = await launch_browser_session(playwright, self.config)
            try:
                cookie_file = sender._resolve_cookie_file()
                cookies_loaded = await session.load_cookies(cookie_file)
                page = await session.get_page()

                # Verify login
                await sender._ensure_logged_in(page, cookies_loaded=cookies_loaded)
                attempt.phase = AttemptPhase.VALIDATED
                self.store.save(attempt)

                # Open target conversation
                configured_display_name = None
                for rec in self.config.get("recipients", []):
                    if (rec.get("username") or "").lstrip("@").lower() == self.target_username.lower():
                        configured_display_name = rec.get("name")
                        break

                dm_page, _ = await sender.recipient_service.select_recipient_for_username_with_page(
                    page,
                    self.target_username,
                    sender.notifier,
                    configured_display_name=configured_display_name,
                )
                await sender._handle_tiktok_interruptions(dm_page)
                await sender._verify_chat_header_identity(dm_page, self.target_username, context=session.context)
                attempt.phase = AttemptPhase.CONVERSATION_OPENED
                self.store.save(attempt)

                # Initialize Observers
                conversation_observer = ConversationObserver(
                    dm_page, self.target_username, video_id
                )
                baseline_count = await conversation_observer.capture_baseline()
                attempt.baseline_message_count = baseline_count
                attempt.baseline_message_fingerprints = conversation_observer.baseline_fingerprints
                attempt.phase = AttemptPhase.BASELINE_CAPTURED
                self.store.save(attempt)

                raw_dir = self.data_dir / "raw_ws_captures"
                network_observer = NetworkObserver(
                    session.context,
                    dm_page,
                    raw_ws_capture=True,
                    raw_ws_dir=raw_dir,
                    attempt_id=attempt_id,
                )
                network_observer.start()
                conversation_observer.start()

                attempt.phase = AttemptPhase.OBSERVERS_STARTED
                self.store.save(attempt)

                # PERSIST ATTEMPT IN PROGRESS BEFORE IRREVERSIBLE SEND ACTION
                attempt.status = AttemptPhase.IN_PROGRESS
                attempt.phase = AttemptPhase.IN_PROGRESS
                self.store.save(attempt)

                def on_pre_send() -> None:
                    network_observer.enable_raw_ws_capture(window_duration=3.0, max_frames=20)
                    logger.info("Pre-send boundary reached: armed raw WebSocket capture.")

                def on_send_submitted() -> None:
                    attempt.send_action_reached = True
                    now_iso = datetime.now(timezone.utc).isoformat()
                    attempt.send_action_at = now_iso
                    self.store.save(attempt)
                    network_observer.mark_send_action(now_iso)
                    logger.info("Submission boundary reached: Send button clicked.")

                # Execute exactly one send via native share dialog
                video_page = await session.context.new_page()
                try:
                    await sender._share_video_card(
                        video_page,
                        recipient={"name": self.target_username, "username": self.target_username},
                        canonical_url=canonical_url,
                        video_id=video_id,
                        on_pre_send=on_pre_send,
                        on_submitted=on_send_submitted,
                    )
                except Exception as send_exc:
                    logger.error("Exception during share video card: %s", send_exc)
                    if not attempt.send_action_reached:
                        attempt.error_message = f"Pre-send failure: {send_exc}"
                        attempt.status = DeliveryStatus.CONFIRMED_NOT_SENT.value
                        attempt.terminal_delivery_status = attempt.status
                        attempt.finished_at = datetime.now(timezone.utc).isoformat()
                        self.store.save(attempt)
                        return attempt
                    else:
                        attempt.error_message = f"Post-send failure: {send_exc}"
                finally:
                    if hasattr(video_page, "close"):
                        try:
                            await video_page.close()
                        except Exception:
                            pass

                # Bounded Observation Window
                logger.info(
                    "Entering bounded observation window: %.1fs duration.",
                    self.observation_window_seconds,
                )
                deadline = time.monotonic() + self.observation_window_seconds
                while time.monotonic() < deadline:
                    if is_context_closed(session.context) or getattr(dm_page, "is_closed", lambda: False)():
                        logger.warning("Browser closed during observation window.")
                        break

                    await conversation_observer.poll_changes()
                    await asyncio.sleep(0.5)

                # Final poll
                await conversation_observer.poll_changes()
                await network_observer.flush()

                # Collect observed records
                attempt.observed_messages = conversation_observer.observed_messages
                attempt.observed_network_events = network_observer.events
                attempt.raw_ws_frames = network_observer.raw_captured_frames

                # Reconcile Evidence
                reconciler = LiveReconciler()
                delivery_status, details = reconciler.reconcile(
                    attempt, video_id, canonical_url
                )

                attempt.reconciliation_result = details
                attempt.terminal_delivery_status = delivery_status.value
                attempt.status = delivery_status.value
                attempt.phase = AttemptPhase.COMPLETED
                attempt.finished_at = datetime.now(timezone.utc).isoformat()

                # Persist durable attempt
                self.store.save(attempt)

                # Append run summary to history
                rec_result = RecipientResult(
                    recipient_name=self.target_username,
                    username=self.target_username,
                    selected_video=self.selected_video_url,
                    status=(
                        RecipientStatus.SUCCESS
                        if delivery_status == DeliveryStatus.VERIFIED
                        else (
                            RecipientStatus.UNCONFIRMED
                            if delivery_status in (DeliveryStatus.UNCONFIRMED, DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED)
                            else RecipientStatus.FAILED
                        )
                    ),
                    attempts=1 if attempt.send_action_reached else 0,
                    delivery_status=delivery_status,
                    error_message=attempt.error_message,
                )
                summary = RunSummary(
                    results=[rec_result],
                    started_at=datetime.fromisoformat(attempt.started_at),
                    finished_at=datetime.fromisoformat(attempt.finished_at),
                )
                self.history_store.append(summary)

                # Persist daily state if delivery was authoritatively verified
                if delivery_status == DeliveryStatus.VERIFIED:
                    try:
                        from daily_streak.state import DailyStateStore, logical_date
                        sched_conf = self.config.get("schedule", {}) if isinstance(self.config.get("schedule"), dict) else {}
                        tz_name = str(sched_conf.get("timezone", "Asia/Ho_Chi_Minh"))
                        now_dt = datetime.fromisoformat(attempt.finished_at)
                        cur_date = logical_date(tz_name, now_dt)
                        state_store = DailyStateStore(self.data_dir)
                        state = state_store.load(cur_date, tz_name)
                        state_store.record_success(
                            state,
                            username=self.target_username,
                            video=self.selected_video_url,
                            completed_at=now_dt,
                        )
                        logger.info("DailyStateStore: Recorded delivery success for @%s", self.target_username)
                    except Exception as state_exc:
                        logger.warning("DailyStateStore: Failed to record success for @%s: %s", self.target_username, state_exc)

                return attempt

            finally:
                if "network_observer" in locals():
                    network_observer.stop_raw_ws_capture()
                    network_observer.stop()
                await session.close()


# ---------------------------------------------------------------------------
# Multi-Format Send Helpers & Matrix Executor
# ---------------------------------------------------------------------------


async def send_text_message(
    dm_page: Any,
    text: str,
    *,
    on_submitted: Callable[[], None] | None = None,
    action_timeout_ms: int = 10000,
    chat_item_selector: str = "[data-e2e='dm-new-chat-item']",
) -> None:
    """Type and submit a text message into the TikTok DM Draft.js composer with pre-send validation."""
    input_locator = dm_page.locator(MESSAGE_INPUT_SELECTOR).first
    await input_locator.wait_for(state="visible", timeout=action_timeout_ms)

    # 1. Capture baseline message count before any composer interaction
    chat_item_locator = dm_page.locator(chat_item_selector)
    try:
        baseline_items_count = await chat_item_locator.count()
    except Exception:
        baseline_items_count = 0

    await input_locator.click()

    # 2. Clear any residual draft content
    try:
        current_content = await input_locator.evaluate(
            "(el) => (el.innerText || el.textContent || '').trim()"
        )
    except Exception:
        current_content = ""

    if current_content:
        await dm_page.keyboard.press("ControlOrMeta+A")
        await dm_page.keyboard.press("Backspace")
        try:
            await input_locator.evaluate(
                """(el) => {
                    if (el && (el.innerText || el.textContent || '').trim()) {
                        el.focus();
                        document.execCommand('selectAll', false, null);
                        document.execCommand('delete', false, null);
                    }
                }"""
            )
        except Exception:
            pass

    # 3. Safe Draft Insertion via native execCommand insertText
    # Dispatches native input events atomically without firing keydown Enter events.
    # Never use Shift+Enter in a typing loop because TikTok Draft.js treats Enter as submit.
    inserted = False
    try:
        inserted = bool(
            await input_locator.evaluate(
                """(el, val) => {
                    if (!el) return false;
                    el.focus();
                    document.execCommand('selectAll', false, null);
                    return document.execCommand('insertText', false, val);
                }""",
                text,
            )
        )
    except Exception as exc:
        logger.debug("execCommand insertText failed: %s; attempting fallback", exc)
        inserted = False

    if not inserted:
        # Fallback to Playwright fill() if execCommand is unsupported
        await input_locator.fill(text)

    # 4. Out-of-order / Premature send check:
    # Ensure no outgoing message was submitted or enqueued by the editor during text insertion
    try:
        current_items_count = await chat_item_locator.count()
    except Exception:
        current_items_count = baseline_items_count

    if current_items_count > baseline_items_count:
        raise PreSendPrematureSubmissionError(
            f"Premature outgoing message detected in conversation DOM "
            f"({current_items_count} items vs {baseline_items_count} baseline) "
            "during text entry before explicit send action."
        )

    # 5. Pre-send content validation:
    # Read the composer's text content and verify exact match against expected payload
    raw_draft = await input_locator.evaluate(
        "(el) => (el.innerText || el.textContent || '')"
    )
    draft_text = raw_draft.replace("\xa0", " ").strip()
    norm_expected = " ".join(text.replace("\xa0", " ").strip().split())
    norm_draft = " ".join(draft_text.split())

    if norm_draft != norm_expected:
        raise PreSendDraftMismatchError(
            f"Draft content mismatch in composer: expected {len(norm_expected)} chars "
            f"({norm_expected[:50]!r}...), got {len(norm_draft)} chars ({norm_draft[:50]!r}...)"
        )

    expected_lines = [l.strip() for l in text.replace("\xa0", " ").splitlines() if l.strip()]
    for exp_line in expected_lines:
        if exp_line not in draft_text:
            raise PreSendDraftMismatchError(
                f"Missing expected line in draft content: {exp_line!r}"
            )

    # 6. Single explicit submission boundary
    if on_submitted:
        on_submitted()

    await dm_page.keyboard.press("Enter")


@dataclass
class MatrixTestCase:
    case_id: str
    case_type: str  # "text", "multiline_text", "long_text", "plain_url", "native_video_card"
    description: str
    payload: str
    expected_video_id: str = ""
    expected_canonical_url: str = ""


def get_standard_matrix_cases(video_url: str, canonical_video_id: str = "") -> list[MatrixTestCase]:
    """Return the exact 5 predefined matrix test cases."""
    return [
        MatrixTestCase(
            case_id="OBSERVER-MATRIX-01",
            case_type="text",
            description="Short plain text delivery test",
            payload="[OBSERVER-MATRIX-01] Plain text delivery test.",
        ),
        MatrixTestCase(
            case_id="OBSERVER-MATRIX-02",
            case_type="multiline_text",
            description="Vietnamese Unicode and multiline text",
            payload=(
                "[OBSERVER-MATRIX-02]\n"
                "Xin chào! Đây là bài kiểm tra gửi tin tiếng Việt.\n"
                "Kiểm tra dấu câu, xuống dòng và ký tự Unicode: ă â ê ô ơ ư đ."
            ),
        ),
        MatrixTestCase(
            case_id="OBSERVER-MATRIX-03",
            case_type="long_text",
            description="Longer text (250–400 chars, multiple sentences, line breaks)",
            payload=(
                "[OBSERVER-MATRIX-03]\n"
                "Thử nghiệm độ dài tin nhắn trung bình trong TikTok Direct Message.\n"
                "Mục tiêu là kiểm tra khả năng hiển thị, ngắt dòng và cơ chế trích xuất DOM của ConversationObserver.\n"
                "Đoạn văn này đảm bảo độ dài vượt qua giới hạn thông thường mà không chạm ngưỡng giới hạn ký tự của nền tảng."
            ),
        ),
        MatrixTestCase(
            case_id="OBSERVER-MATRIX-04",
            case_type="plain_url",
            description="URL as plain text (not native video card)",
            payload=video_url,
            expected_canonical_url=video_url,
        ),
        MatrixTestCase(
            case_id="OBSERVER-MATRIX-05",
            case_type="native_video_card",
            description="Native TikTok shared video card dialog flow",
            payload=video_url,
            expected_video_id=canonical_video_id,
            expected_canonical_url=video_url,
        ),
    ]


class PlaywrightMatrixExecutor:
    """Orchestrates the Live Multi-Format Send Matrix: one recipient, maximum 5 messages."""

    def __init__(
        self,
        config: Mapping[str, Any],
        target_username: str,
        selected_video_url: str,
        *,
        data_dir: str | Path | None = None,
        observation_window_seconds: float = 15.0,
        custom_cases: list[MatrixTestCase] | None = None,
    ) -> None:
        self.config = dict(config)
        self.target_username = normalize_username(target_username)
        self.selected_video_url = selected_video_url.strip()
        self.data_dir = Path(data_dir or get_data_dir(self.config))
        self.observation_window_seconds = max(5.0, float(observation_window_seconds))
        self.store = AttemptStore(self.data_dir)
        self.history_store = RunHistoryStore(self.data_dir)

        canonical_url, video_id = resolve_canonical_video(self.selected_video_url)
        self.canonical_video_url = canonical_url
        self.canonical_video_id = video_id

        self.cases = custom_cases or get_standard_matrix_cases(
            self.selected_video_url, self.canonical_video_id
        )
        if len(self.cases) > 5:
            raise ValueError(f"Matrix experiment strictly permits at most 5 cases (configured: {len(self.cases)})")

    def validate_preflight(self) -> None:
        """Enforce strict safety constraints before launching browser."""
        if not self.target_username:
            raise ValueError("Target recipient username cannot be empty.")

        if self.target_username == "khoa_memezlol":
            raise ValueError(
                "Recipient @khoa_memezlol has a previously recorded UNCONFIRMED attempt from 2026-11-05 "
                "and is strictly excluded from this experiment per safety policy."
            )

        if self.target_username == "huylong276":
            raise ValueError(
                "Recipient @huylong276 already has an authoritative verified delivery on the current logical date "
                "and is excluded to prevent duplicate live sending."
            )

        # 2. Recover any crashed in-progress attempts first
        self.store.recover_in_progress_attempts(self.history_store)

        # 3. Check all unresolved recipients across history and attempt stores
        try:
            unresolved = self.history_store.get_all_unresolved_recipients()
        except Exception as exc:
            raise HistoryReadError(f"Cannot read history to verify unresolved recipients: {exc}") from exc

        store_unresolved = self.store.get_unresolved_recipients()
        combined_unresolved = {**store_unresolved, **unresolved}

        if self.target_username in combined_unresolved:
            prior_state = combined_unresolved[self.target_username]
            raise ValueError(
                f"Recipient @{self.target_username} has an unresolved prior submission "
                f"({prior_state}) in history; matrix test strictly aborts without sending."
            )

        # 4. Check if recipient was ALREADY VERIFIED TODAY in normal daily runs
        from daily_streak.state import DailyStateStore, logical_date

        sched_conf = self.config.get("schedule", {}) if isinstance(self.config.get("schedule"), dict) else {}
        tz_name = str(sched_conf.get("timezone", "Asia/Ho_Chi_Minh"))
        cur_date = logical_date(tz_name, datetime.now(timezone.utc))
        state_store = DailyStateStore(self.data_dir)
        daily_state = state_store.load(cur_date, tz_name)
        daily_state = state_store.reconcile_with_history(
            daily_state,
            self.history_store,
            attempt_store=self.store,
            strict=True,
        )
        if daily_state.is_completed(self.target_username):
            raise ValueError(
                f"Recipient @{self.target_username} was already verified on {cur_date}; "
                "aborting matrix test to prevent duplicate sends."
            )

        # 5. Check video URL and case count
        if not self.selected_video_url:
            raise ValueError("Selected video URL cannot be empty.")
        if len(self.cases) > 5:
            raise ValueError(f"Matrix experiment strictly permits at most 5 cases (configured: {len(self.cases)})")

    async def execute_matrix(self) -> dict[str, Any]:
        """Execute the full multi-format send matrix sequentially under a single run lock."""
        from daily_streak.lock import RunLock

        run_lock = RunLock(self.data_dir)
        run_lock.acquire()
        try:
            return await self._execute_matrix_locked()
        finally:
            run_lock.release()

    async def _execute_matrix_locked(self) -> dict[str, Any]:
        self.validate_preflight()

        session_id = f"matrix_sess_{uuid.uuid4().hex[:8]}"
        session_results: list[AttemptState] = []
        stopped_early = False
        stop_reason = ""

        # Construct sender instance for login and DM navigation
        from daily_streak.notifications import Notifier
        from daily_streak.videos import VideoPool

        sender = TikTokSender(
            self.config,
            Notifier(self.config),
            VideoPool(self.config),
        )

        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            session = await launch_browser_session(playwright, self.config)
            try:
                cookie_file = sender._resolve_cookie_file()
                cookies_loaded = await session.load_cookies(cookie_file)
                page = await session.get_page()

                # Verify login
                await sender._ensure_logged_in(page, cookies_loaded=cookies_loaded)

                # Open target DM conversation
                dm_page, _ = await sender.recipient_service.select_recipient_for_username_with_page(
                    page,
                    self.target_username,
                    sender.notifier,
                )
                await sender._handle_tiktok_interruptions(dm_page)
                await sender._verify_chat_header_identity(dm_page, self.target_username, context=session.context)

                reconciler = LiveReconciler()

                for case_idx, case in enumerate(self.cases, 1):
                    logger.info(
                        "--- Starting Matrix Case %d/%d [%s]: %s ---",
                        case_idx,
                        len(self.cases),
                        case.case_id,
                        case.description,
                    )

                    # Re-verify conversation integrity before each case
                    if is_context_closed(session.context) or getattr(dm_page, "is_closed", lambda: False)():
                        stopped_early = True
                        stop_reason = "Browser context or DM page closed unexpectedly between cases."
                        logger.error(stop_reason)
                        break

                    await sender._handle_tiktok_interruptions(dm_page)
                    await sender._verify_chat_header_identity(dm_page, self.target_username, context=session.context)

                    attempt_id = f"matrix_{session_id}_{case.case_id.lower()}_{uuid.uuid4().hex[:6]}"
                    now_iso = datetime.now(timezone.utc).isoformat()

                    attempt = AttemptState(
                        attempt_id=attempt_id,
                        recipient_username=self.target_username,
                        recipient_name=self.target_username,
                        sender_account="w11user",
                        selected_video_url=self.selected_video_url,
                        canonical_video_id=self.canonical_video_id,
                        started_at=now_iso,
                        status=AttemptPhase.INITIALIZED,
                        phase=AttemptPhase.INITIALIZED,
                        case_id=case.case_id,
                        case_type=case.case_type,
                        expected_payload=case.payload,
                        is_matrix_experiment=True,
                        selected_engine="playwright",
                    )
                    self.store.save(attempt)

                    # Baseline capture
                    conversation_observer = ConversationObserver(
                        dm_page, self.target_username, self.canonical_video_id
                    )
                    baseline_count = await conversation_observer.capture_baseline()
                    attempt.baseline_message_count = baseline_count
                    attempt.baseline_message_fingerprints = conversation_observer.baseline_fingerprints

                    # Start observers
                    network_observer = NetworkObserver(session.context, dm_page)
                    network_observer.start()
                    conversation_observer.start()

                    attempt.phase = AttemptPhase.IN_PROGRESS
                    attempt.status = AttemptPhase.IN_PROGRESS
                    self.store.save(attempt)

                    def on_send_submitted() -> None:
                        attempt.send_action_reached = True
                        attempt.send_action_at = datetime.now(timezone.utc).isoformat()
                        self.store.save(attempt)
                        logger.info("Submission boundary reached for case %s.", case.case_id)

                    try:
                        if case.case_type in ("text", "multiline_text", "long_text", "plain_url"):
                            await send_text_message(dm_page, case.payload, on_submitted=on_send_submitted)
                        elif case.case_type in ("video_card", "native_video_card"):
                            video_page = await session.context.new_page()
                            try:
                                await sender._share_video_card(
                                    video_page,
                                    recipient={"name": self.target_username, "username": self.target_username},
                                    canonical_url=self.canonical_video_url,
                                    video_id=self.canonical_video_id,
                                    on_submitted=on_send_submitted,
                                )
                            finally:
                                if hasattr(video_page, "close"):
                                    try:
                                        await video_page.close()
                                    except Exception:
                                        pass
                        else:
                            raise ValueError(f"Unsupported matrix case type: {case.case_type}")

                    except Exception as send_exc:
                        logger.error("Exception during send execution for %s: %s", case.case_id, send_exc)
                        if isinstance(send_exc, PreSendPrematureSubmissionError):
                            # Premature send leaked out during typing: must fail closed to prevent duplicates
                            attempt.send_action_reached = True
                            attempt.error_message = f"Premature send detected during typing: {send_exc}"
                            attempt.status = DeliveryStatus.UNCONFIRMED.value
                            attempt.terminal_delivery_status = attempt.status
                            attempt.finished_at = datetime.now(timezone.utc).isoformat()
                            self.store.save(attempt)
                            session_results.append(attempt)
                            stopped_early = True
                            stop_reason = f"Premature send on {case.case_id}: {send_exc}"

                            # Synchronize unresolved state to persistent RunHistoryStore
                            try:
                                rec_res = RecipientResult(
                                    recipient_name=self.target_username,
                                    username=self.target_username,
                                    selected_video=self.selected_video_url,
                                    status=RecipientStatus.UNCONFIRMED,
                                    delivery_status=DeliveryStatus.UNCONFIRMED,
                                    attempts=1,
                                    error_message=attempt.error_message,
                                )
                                summary = RunSummary(
                                    results=[rec_res],
                                    started_at=datetime.fromisoformat(attempt.started_at),
                                    finished_at=datetime.fromisoformat(attempt.finished_at),
                                )
                                self.history_store.append(summary)
                            except Exception as hist_exc:
                                logger.warning("Failed appending premature send to history store: %s", hist_exc)
                            break
                        elif not attempt.send_action_reached:
                            attempt.error_message = f"Pre-send failure: {send_exc}"
                            attempt.status = DeliveryStatus.CONFIRMED_NOT_SENT.value
                            attempt.terminal_delivery_status = attempt.status
                            attempt.finished_at = datetime.now(timezone.utc).isoformat()
                            self.store.save(attempt)
                            session_results.append(attempt)
                            stopped_early = True
                            stop_reason = f"Pre-send failure on {case.case_id}: {send_exc}"
                            break
                        else:
                            attempt.error_message = f"Post-send failure: {send_exc}"

                    # Bounded Observation Window (15 seconds)
                    deadline = time.monotonic() + self.observation_window_seconds
                    while time.monotonic() < deadline:
                        if is_context_closed(session.context) or getattr(dm_page, "is_closed", lambda: False)():
                            logger.warning("Browser closed during observation window for %s.", case.case_id)
                            break
                        await conversation_observer.poll_changes()
                        await asyncio.sleep(0.5)

                    # Final poll & stop observers
                    await conversation_observer.poll_changes()
                    network_observer.stop()
                    conversation_observer.stop()

                    attempt.observed_messages = conversation_observer.observed_messages
                    attempt.observed_network_events = network_observer.events

                    # Reconcile Evidence
                    delivery_status, details = reconciler.reconcile(
                        attempt,
                        self.canonical_video_id,
                        self.canonical_video_url,
                        case_type=case.case_type,
                        expected_text=case.payload,
                    )

                    attempt.reconciliation_result = details
                    attempt.terminal_delivery_status = delivery_status.value
                    attempt.status = delivery_status.value
                    attempt.phase = AttemptPhase.COMPLETED
                    attempt.finished_at = datetime.now(timezone.utc).isoformat()
                    self.store.save(attempt)
                    session_results.append(attempt)

                    logger.info(
                        "Case %s completed with status: %s (rationale: %s)",
                        case.case_id,
                        delivery_status.value,
                        details.get("decision_rationale"),
                    )

                    # Stop conditions: only proceed if current case is authoritatively VERIFIED
                    if delivery_status != DeliveryStatus.VERIFIED:
                        stopped_early = True
                        stop_reason = (
                            f"Case {case.case_id} concluded with status {delivery_status.value} "
                            "(expected VERIFIED); matrix stopped immediately."
                        )
                        logger.warning(stop_reason)

                        # Synchronize unresolved state to persistent RunHistoryStore
                        rec_res = RecipientResult(
                            recipient_name=self.target_username,
                            username=self.target_username,
                            selected_video=self.selected_video_url,
                            status=(
                                RecipientStatus.UNCONFIRMED
                                if delivery_status in (DeliveryStatus.UNCONFIRMED, DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED)
                                else RecipientStatus.FAILED
                            ),
                            attempts=1 if attempt.send_action_reached else 0,
                            delivery_status=delivery_status,
                            error_message=f"Matrix case {case.case_id} failed: {attempt.error_message or details.get('decision_rationale')}",
                        )
                        started_dt = datetime.fromisoformat(attempt.started_at)
                        finished_dt = datetime.fromisoformat(attempt.finished_at)
                        self.history_store.append(RunSummary(results=[rec_res], started_at=started_dt, finished_at=finished_dt))
                        break

                    # Between-case cleanup and small stabilization delay
                    await asyncio.sleep(2.0)

                return {
                    "session_id": session_id,
                    "target_username": self.target_username,
                    "canonical_video_id": self.canonical_video_id,
                    "canonical_video_url": self.canonical_video_url,
                    "cases_configured": len(self.cases),
                    "cases_attempted": len(session_results),
                    "verified_count": sum(1 for r in session_results if r.status == DeliveryStatus.VERIFIED.value),
                    "unconfirmed_count": sum(1 for r in session_results if r.status == DeliveryStatus.UNCONFIRMED.value),
                    "confirmed_not_sent_count": sum(1 for r in session_results if r.status == DeliveryStatus.CONFIRMED_NOT_SENT.value),
                    "stopped_early": stopped_early,
                    "stop_reason": stop_reason,
                    "results": session_results,
                }

            finally:
                if "network_observer" in locals():
                    network_observer.stop_raw_ws_capture()
                    network_observer.stop()
                await session.close()


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if len(sys.argv) > 1 and sys.argv[1] in ("matrix", "matrix-resume"):
        user_arg = sys.argv[2] if len(sys.argv) > 2 else "huynsiucapkhaai"
        video_arg = sys.argv[3] if len(sys.argv) > 3 else "https://vt.tiktok.com/ZSgMXHJB2/"
        from daily_streak.config import load_config

        cfg = load_config("config.json")
        custom_cases = None
        if sys.argv[1] == "matrix-resume":
            _, vid_id = resolve_canonical_video(video_arg)
            all_std = get_standard_matrix_cases(video_arg, vid_id)
            custom_cases = [c for c in all_std if c.case_id != "OBSERVER-MATRIX-01"]

        matrix_executor = PlaywrightMatrixExecutor(cfg, user_arg, video_arg, custom_cases=custom_cases)
        matrix_res = asyncio.run(matrix_executor.execute_matrix())
        summary_payload = {k: v for k, v in matrix_res.items() if k != "results"}
        print("\n=== MATRIX EXECUTION COMPLETE ===")
        print(json.dumps(summary_payload, indent=2))
