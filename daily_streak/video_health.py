"""Video health monitoring, error classification, circuit breaker, and failover."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import fcntl
import json
import logging
import os
from pathlib import Path
import random
import re
import tempfile
import threading
from typing import Any, Iterator
import urllib.error
import urllib.request

from daily_streak.videos import (
    ContentType,
    _CANONICAL_CACHE,
    extract_canonical_video_id,
    extract_content_item_from_url,
    resolve_content_item,
)


logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_COOLDOWN_HOURS = 6.0
DEFAULT_QUARANTINE_THRESHOLD = 2
DEFAULT_MAX_EVENTS = 50

_SERVICE_609_STATUS_3_RE = re.compile(r"service\s+609\s+ack\s+status\s+code\s+nonzero:\s*3\b", re.IGNORECASE)
_SERVICE_609_OTHER_RE = re.compile(
    r"(?:service\s+609\s+ack\s+status\s+code\s+nonzero:\s*(\d+)|frontier\s+ack\s+code\s+nonzero)",
    re.IGNORECASE,
)

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}


def _get_path_lock(path: Path) -> threading.RLock:
    resolved = path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


class VideoHealthStoreError(ValueError):
    """Raised when data/video-health.json is corrupt or violates schema."""


class VideoHealthState(str, Enum):
    HEALTHY = "HEALTHY"
    SUSPECT = "SUSPECT"
    QUARANTINED = "QUARANTINED"
    RECOVERING = "RECOVERING"


class DeliveryErrorCategory(str, Enum):
    VIDEO_REJECTED = "VIDEO_REJECTED"
    DELIVERY_UNCONFIRMED = "DELIVERY_UNCONFIRMED"
    CONFIRMED_NOT_SENT = "CONFIRMED_NOT_SENT"
    RECIPIENT_ERROR = "RECIPIENT_ERROR"
    SESSION_ERROR = "SESSION_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"


class PreflightOutcome(str, Enum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class ErrorClassification:
    category: DeliveryErrorCategory
    fingerprint: str
    is_video_specific: bool
    is_definitive_video_rejection: bool
    allow_same_recipient_fallback: bool
    reason: str


@dataclass(frozen=True)
class PreflightResult:
    url: str
    canonical_url: str
    canonical_video_id: str
    outcome: PreflightOutcome
    reason: str
    http_status: int | None = None
    content_type: str | None = None


@dataclass
class VideoHealthRecord:
    canonical_video_id: str
    configured_urls: list[str] = field(default_factory=list)
    state: VideoHealthState = VideoHealthState.HEALTHY
    consecutive_video_errors: int = 0
    distinct_failed_recipients: list[str] = field(default_factory=list)
    verified_successes: int = 0
    last_success_at: str | None = None
    last_failure_at: str | None = None
    last_error_classification: str | None = None
    last_error_fingerprint: str | None = None
    quarantined_at: str | None = None
    cooldown_expires_at: str | None = None
    quarantine_reason: str | None = None
    recovery_probe_result: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_video_id": self.canonical_video_id,
            "configured_urls": list(self.configured_urls),
            "state": self.state.value,
            "consecutive_video_errors": int(self.consecutive_video_errors),
            "distinct_failed_recipients": list(self.distinct_failed_recipients),
            "verified_successes": int(self.verified_successes),
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_error_classification": self.last_error_classification,
            "last_error_fingerprint": self.last_error_fingerprint,
            "quarantined_at": self.quarantined_at,
            "cooldown_expires_at": self.cooldown_expires_at,
            "quarantine_reason": self.quarantine_reason,
            "recovery_probe_result": self.recovery_probe_result,
        }

    @classmethod
    def from_dict(cls, key: str, raw: Mapping[str, Any]) -> VideoHealthRecord:
        if not isinstance(raw, Mapping):
            raise VideoHealthStoreError(f"video-health record for '{key}' must be a JSON object.")
        cid = str(raw.get("canonical_video_id") or "").strip()
        if not cid or cid != key:
            raise VideoHealthStoreError(f"video-health key '{key}' does not match canonical_video_id '{cid}'.")
        raw_state = raw.get("state", VideoHealthState.HEALTHY.value)
        try:
            state = VideoHealthState(str(raw_state))
        except ValueError as exc:
            raise VideoHealthStoreError(f"Invalid video health state '{raw_state}' for '{cid}'.") from exc
        urls = raw.get("configured_urls", [])
        if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
            raise VideoHealthStoreError(f"configured_urls must be a list of strings for '{cid}'.")
        failed_recips = raw.get("distinct_failed_recipients", [])
        if not isinstance(failed_recips, list) or not all(isinstance(r, str) for r in failed_recips):
            raise VideoHealthStoreError(f"distinct_failed_recipients must be a list of strings for '{cid}'.")
        consec = raw.get("consecutive_video_errors", 0)
        succ = raw.get("verified_successes", 0)
        if isinstance(consec, bool) or not isinstance(consec, int) or consec < 0:
            raise VideoHealthStoreError(f"consecutive_video_errors must be a non-negative int for '{cid}'.")
        if isinstance(succ, bool) or not isinstance(succ, int) or succ < 0:
            raise VideoHealthStoreError(f"verified_successes must be a non-negative int for '{cid}'.")
        return cls(
            canonical_video_id=cid,
            configured_urls=list(urls),
            state=state,
            consecutive_video_errors=consec,
            distinct_failed_recipients=list(failed_recips),
            verified_successes=succ,
            last_success_at=raw.get("last_success_at"),
            last_failure_at=raw.get("last_failure_at"),
            last_error_classification=raw.get("last_error_classification"),
            last_error_fingerprint=raw.get("last_error_fingerprint"),
            quarantined_at=raw.get("quarantined_at"),
            cooldown_expires_at=raw.get("cooldown_expires_at"),
            quarantine_reason=raw.get("quarantine_reason"),
            recovery_probe_result=raw.get("recovery_probe_result"),
        )


@dataclass
class VideoHealthEvent:
    timestamp: str
    canonical_video_id: str
    url: str
    event_type: str
    from_state: str
    to_state: str
    error_classification: str | None = None
    fingerprint: str | None = None
    recipient_uid: str | None = None
    reason: str | None = None
    fallback_from_attempt_id: str | None = None
    fallback_to_attempt_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_delivery_error(
    error_message: str | None,
    *,
    delivery_status: str | None = None,
    send_action_reached: bool | None = None,
) -> ErrorClassification:
    """Classify delivery failure strictly without misattributing infra/recipient errors to video."""
    msg = str(error_message or "")
    low = msg.lower()
    norm_status = str(delivery_status or "").strip().lower()

    # 1. Dedicated Service 609 ACK status 3 fingerprint (checked before generic network keywords)
    # In rust-engine/src/ack.rs:141-149, server_message_id > 0 is validated BEFORE status_code != 0,
    # so the send frame reached TikTok and delivery outcome MUST remain UNCONFIRMED (never retry same recipient).
    if _SERVICE_609_STATUS_3_RE.search(msg):
        return ErrorClassification(
            category=DeliveryErrorCategory.DELIVERY_UNCONFIRMED,
            fingerprint="SERVICE_609_ACK_STATUS_3",
            is_video_specific=True,
            is_definitive_video_rejection=True,
            allow_same_recipient_fallback=False,
            reason="Service 609 ACK returned status_code=3 after server_message_id assignment (ambiguous; hold recipient, advance video circuit breaker).",
        )

    other_ack = _SERVICE_609_OTHER_RE.search(msg)
    if other_ack:
        return ErrorClassification(
            category=DeliveryErrorCategory.DELIVERY_UNCONFIRMED,
            fingerprint="SERVICE_609_ACK_OTHER",
            is_video_specific=False,
            is_definitive_video_rejection=False,
            allow_same_recipient_fallback=False,
            reason=f"Non-specific ACK rejection ({other_ack.group(0)}); do not auto-quarantine video or retry recipient.",
        )

    # 2. Session / auth errors
    if any(k in low for k in ("401", "403", "sessionid", "cookie", "unauthenticated", "expired session", "login required", "unauthorized")):
        return ErrorClassification(
            category=DeliveryErrorCategory.SESSION_ERROR,
            fingerprint="SESSION_AUTH_ERROR",
            is_video_specific=False,
            is_definitive_video_rejection=False,
            allow_same_recipient_fallback=False,
            reason="Session/authentication failure; not attributable to video.",
        )

    # 3. Network / DNS / transport errors
    if any(k in low for k in ("connecterror", "name or service not known", "dns", "timed out", "timeout", "connection reset", "broken pipe", "network", "eof")):
        return ErrorClassification(
            category=DeliveryErrorCategory.NETWORK_ERROR,
            fingerprint="NETWORK_TRANSPORT_ERROR",
            is_video_specific=False,
            is_definitive_video_rejection=False,
            allow_same_recipient_fallback=False,
            reason="Network/DNS/transport failure; not attributable to video.",
        )

    # 4. Recipient-specific errors
    if any(k in low for k in ("uid mismatch", "cannot message", "blocked", "privacy", "user not found", "recipient not found", "does not match expected uid")):
        return ErrorClassification(
            category=DeliveryErrorCategory.RECIPIENT_ERROR,
            fingerprint="RECIPIENT_FAILURE",
            is_video_specific=False,
            is_definitive_video_rejection=False,
            allow_same_recipient_fallback=False,
            reason="Recipient-specific failure; not attributable to video.",
        )

    # 5. Definitive pre-send video rejection (safe for single same-recipient fallback!)
    video_cues = (
        "photo_unsupported",
        "unknown_content_type",
        "content classification rejected",
        "video unavailable",
        "video removed",
        "video private",
        "share_disabled",
        "video_item_rejected",
        "unsupported content",
    )
    if norm_status in ("confirmed_not_sent", "") and send_action_reached is False and any(c in low for c in video_cues):
        return ErrorClassification(
            category=DeliveryErrorCategory.VIDEO_REJECTED,
            fingerprint="VIDEO_PRE_SEND_REJECTED",
            is_video_specific=True,
            is_definitive_video_rejection=True,
            allow_same_recipient_fallback=True,
            reason="Confirmed pre-send video-specific rejection; safe to fall back once to a healthy video.",
        )

    # 6. Generic confirmed-not-sent
    if norm_status == "confirmed_not_sent":
        return ErrorClassification(
            category=DeliveryErrorCategory.CONFIRMED_NOT_SENT,
            fingerprint="CONFIRMED_NOT_SENT_GENERIC",
            is_video_specific=False,
            is_definitive_video_rejection=False,
            allow_same_recipient_fallback=False,
            reason="Confirmed not sent without definitive video-specific evidence.",
        )

    # 7. Default fail-safe: ambiguous delivery
    return ErrorClassification(
        category=DeliveryErrorCategory.DELIVERY_UNCONFIRMED,
        fingerprint="DELIVERY_UNCONFIRMED_GENERIC",
        is_video_specific=False,
        is_definitive_video_rejection=False,
        allow_same_recipient_fallback=False,
        reason="Ambiguous delivery outcome; recipient must remain held.",
    )


def resolve_canonical_video_id(
    url: str,
    *,
    resolver: Callable[[str], tuple[str, str]] | None = None,
) -> str:
    """Resolve a URL (including short links) to a stable canonical video ID without sending DMs."""
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    if resolver is not None:
        _, cid = resolver(cleaned)
        return str(cid or "").strip() or extract_canonical_video_id(cleaned)

    item_id, content_type = extract_content_item_from_url(cleaned)
    if content_type in (ContentType.VIDEO, ContentType.PHOTO_UNSUPPORTED) and item_id:
        return str(item_id)

    cached = _CANONICAL_CACHE.get(cleaned)
    if cached and cached[1]:
        return str(cached[1])

    fallback = extract_canonical_video_id(cleaned)
    return str(fallback or cleaned)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def preflight_video(
    url: str,
    *,
    fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    timeout_seconds: float = 8.0,
) -> PreflightResult:
    """Perform a read-only availability preflight check for one video URL.

    HTTP 200 alone NEVER proves availability; inconclusive checks never quarantine a video.
    """
    cleaned = str(url or "").strip()
    if fetcher is not None:
        try:
            meta = fetcher(cleaned)
        except Exception as exc:
            return PreflightResult(
                url=cleaned,
                canonical_url=cleaned,
                canonical_video_id=resolve_canonical_video_id(cleaned),
                outcome=PreflightOutcome.INCONCLUSIVE,
                reason=f"Preflight fetcher error (inconclusive): {exc}",
            )
        cid = str(meta.get("canonical_video_id") or resolve_canonical_video_id(cleaned))
        curl = str(meta.get("canonical_url") or cleaned)
        http_status = meta.get("http_status")
        ctype = meta.get("content_type")
        available = meta.get("available")
        if ctype == ContentType.PHOTO_UNSUPPORTED.value:
            return PreflightResult(cleaned, curl, cid, PreflightOutcome.UNAVAILABLE, "Photo/carousel post unsupported for Video Card.", http_status, ctype)
        if available is False or http_status in (404, 410):
            return PreflightResult(cleaned, curl, cid, PreflightOutcome.UNAVAILABLE, str(meta.get("reason") or f"Definitively unavailable (http={http_status})."), http_status, ctype)
        if available is True:
            return PreflightResult(cleaned, curl, cid, PreflightOutcome.AVAILABLE, "Metadata confirmed video available.", http_status, ctype)
        return PreflightResult(cleaned, curl, cid, PreflightOutcome.INCONCLUSIVE, str(meta.get("reason") or "HTTP 200 without definitive IM availability metadata."), http_status, ctype)

    # Default read-only inspection: classify direct URL / redirect without browser automation
    item_id, ctype = extract_content_item_from_url(cleaned)
    if ctype == ContentType.PHOTO_UNSUPPORTED:
        return PreflightResult(
            url=cleaned,
            canonical_url=cleaned,
            canonical_video_id=str(item_id or extract_canonical_video_id(cleaned)),
            outcome=PreflightOutcome.UNAVAILABLE,
            reason="Photo/carousel post unsupported for Video Card delivery.",
            content_type=ctype.value,
        )

    if ctype == ContentType.VIDEO and item_id:
        return PreflightResult(
            url=cleaned,
            canonical_url=cleaned,
            canonical_video_id=item_id,
            outcome=PreflightOutcome.INCONCLUSIVE,
            reason="Direct video URL format valid; HTTP reachability alone cannot confirm TikTok IM shareability.",
            content_type=ctype.value,
        )

    try:
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(
            cleaned,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"},
            method="GET",
        )
        location = cleaned
        status = 200
        try:
            with opener.open(req, timeout=timeout_seconds) as resp:
                status = getattr(resp, "status", 200)
                location = resp.headers.get("Location") or cleaned
        except urllib.error.HTTPError as exc:
            status = exc.code
            if status in (404, 410):
                return PreflightResult(
                    url=cleaned,
                    canonical_url=cleaned,
                    canonical_video_id=resolve_canonical_video_id(cleaned),
                    outcome=PreflightOutcome.UNAVAILABLE,
                    reason=f"Short URL returned HTTP {status}.",
                    http_status=status,
                )
            location = exc.headers.get("Location") or cleaned

        resolved_id, resolved_type = extract_content_item_from_url(location)
        if resolved_type == ContentType.VIDEO and resolved_id:
            _CANONICAL_CACHE[cleaned] = (location.split("?", 1)[0], resolved_id)
        if resolved_type == ContentType.PHOTO_UNSUPPORTED:
            return PreflightResult(
                url=cleaned,
                canonical_url=location.split("?", 1)[0],
                canonical_video_id=str(resolved_id or resolve_canonical_video_id(cleaned)),
                outcome=PreflightOutcome.UNAVAILABLE,
                reason="Redirect resolved to unsupported Photo/carousel post.",
                http_status=status,
                content_type=resolved_type.value,
            )
        return PreflightResult(
            url=cleaned,
            canonical_url=location.split("?", 1)[0],
            canonical_video_id=str(resolved_id or resolve_canonical_video_id(cleaned)),
            outcome=PreflightOutcome.INCONCLUSIVE,
            reason=f"Redirect resolved (HTTP {status}); unauthenticated response cannot confirm IM shareability.",
            http_status=status,
            content_type=resolved_type.value,
        )
    except Exception as exc:
        return PreflightResult(
            url=cleaned,
            canonical_url=cleaned,
            canonical_video_id=resolve_canonical_video_id(cleaned),
            outcome=PreflightOutcome.INCONCLUSIVE,
            reason=f"Preflight network error (inconclusive): {exc}",
        )


def preflight_videos(
    urls: Sequence[str],
    *,
    fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    cache: dict[str, PreflightResult] | None = None,
) -> dict[str, PreflightResult]:
    """Run read-only preflight across URLs with per-run caching."""
    results = cache if cache is not None else {}
    for u in urls:
        cleaned = str(u or "").strip()
        if not cleaned:
            continue
        if cleaned not in results:
            results[cleaned] = preflight_video(cleaned, fetcher=fetcher)
    return results


class VideoHealthManager:
    """Thread-safe and process-safe video health store backed by data/video-health.json."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        cooldown_hours: float = DEFAULT_COOLDOWN_HOURS,
        quarantine_threshold: int = DEFAULT_QUARANTINE_THRESHOLD,
        now_provider: Callable[[], datetime] | None = None,
        max_events: int = DEFAULT_MAX_EVENTS,
        file_mode: int = 0o600,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.health_path = self.data_dir / "video-health.json"
        self._lock_path = self.data_dir / ".video-health.lock"
        self._thread_lock = _get_path_lock(self.health_path)
        self.cooldown_hours = float(cooldown_hours)
        self.quarantine_threshold = max(1, int(quarantine_threshold))
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.max_events = max(1, int(max_events))
        self.file_mode = file_mode

    def _now_utc(self) -> datetime:
        now = self._now_provider()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._thread_lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(self._lock_path, flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _read_unlocked(self) -> tuple[dict[str, VideoHealthRecord], list[dict[str, Any]]]:
        if not self.health_path.exists():
            return {}, []
        try:
            raw_text = self.health_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise VideoHealthStoreError(f"Unable to read video health store: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise VideoHealthStoreError(f"Malformed JSON in video-health.json: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise VideoHealthStoreError("video-health.json root must be a JSON object.")
        if parsed.get("schema_version") != SCHEMA_VERSION:
            raise VideoHealthStoreError(f"Unsupported video-health schema_version: {parsed.get('schema_version')!r}")
        raw_videos = parsed.get("videos", {})
        if not isinstance(raw_videos, Mapping):
            raise VideoHealthStoreError("video-health.json 'videos' must be a JSON object.")
        records = {
            str(k): VideoHealthRecord.from_dict(str(k), v)
            for k, v in raw_videos.items()
        }
        raw_events = parsed.get("events", [])
        if not isinstance(raw_events, list) or not all(isinstance(e, Mapping) for e in raw_events):
            raise VideoHealthStoreError("video-health.json 'events' must be a JSON list of objects.")
        return records, [dict(e) for e in raw_events]

    def _write_unlocked(self, records: Mapping[str, VideoHealthRecord], events: Sequence[Mapping[str, Any]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": self._now_utc().isoformat(),
            "videos": {cid: rec.to_dict() for cid, rec in sorted(records.items())},
            "events": list(events[-self.max_events :]),
        }
        fd, tmp_name = tempfile.mkstemp(dir=self.data_dir, prefix=".video-health.json.", suffix=".tmp", text=True)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, self.file_mode)
            os.replace(tmp_path, self.health_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _ensure_record(
        records: dict[str, VideoHealthRecord],
        canonical_video_id: str,
        url: str | None = None,
    ) -> VideoHealthRecord:
        cid = str(canonical_video_id).strip()
        rec = records.get(cid)
        if rec is None:
            rec = VideoHealthRecord(canonical_video_id=cid)
            records[cid] = rec
        if url:
            cleaned = str(url).strip()
            if cleaned and cleaned not in rec.configured_urls:
                rec.configured_urls.append(cleaned)
        return rec

    def _append_event(self, events: list[dict[str, Any]], event: VideoHealthEvent) -> None:
        events.append(event.to_dict())
        if len(events) > self.max_events:
            del events[: len(events) - self.max_events]

    def record_success(
        self,
        canonical_video_id: str,
        url: str,
        *,
        recipient_uid: str | None = None,
    ) -> VideoHealthRecord:
        now_iso = self._now_utc().isoformat()
        with self._locked():
            records, events = self._read_unlocked()
            rec = self._ensure_record(records, canonical_video_id, url)
            prev_state = rec.state
            rec.verified_successes += 1
            rec.consecutive_video_errors = 0
            rec.distinct_failed_recipients.clear()
            rec.last_success_at = now_iso
            if prev_state in (VideoHealthState.SUSPECT, VideoHealthState.RECOVERING):
                rec.state = VideoHealthState.HEALTHY
                rec.quarantined_at = None
                rec.cooldown_expires_at = None
                rec.quarantine_reason = None
            if prev_state != rec.state:
                self._append_event(
                    events,
                    VideoHealthEvent(
                        timestamp=now_iso,
                        canonical_video_id=rec.canonical_video_id,
                        url=url,
                        event_type="state_transition",
                        from_state=prev_state.value,
                        to_state=rec.state.value,
                        recipient_uid=str(recipient_uid) if recipient_uid else None,
                        reason="Verified delivery restored video health to HEALTHY.",
                    ),
                )
            self._write_unlocked(records, events)
            return rec

    def record_failure(
        self,
        canonical_video_id: str,
        url: str,
        classification: ErrorClassification,
        *,
        recipient_uid: str | None = None,
        fallback_from_attempt_id: str | None = None,
        fallback_to_attempt_id: str | None = None,
    ) -> VideoHealthRecord:
        now = self._now_utc()
        now_iso = now.isoformat()
        with self._locked():
            records, events = self._read_unlocked()
            rec = self._ensure_record(records, canonical_video_id, url)
            prev_state = rec.state
            rec.last_failure_at = now_iso
            rec.last_error_classification = classification.category.value
            rec.last_error_fingerprint = classification.fingerprint

            if classification.is_definitive_video_rejection:
                uid_str = str(recipient_uid).strip() if recipient_uid is not None else ""
                if uid_str and uid_str not in rec.distinct_failed_recipients:
                    rec.distinct_failed_recipients.append(uid_str)
                rec.consecutive_video_errors += 1

                distinct_count = len(rec.distinct_failed_recipients)
                should_quarantine = (
                    distinct_count >= self.quarantine_threshold
                    if uid_str
                    else rec.consecutive_video_errors >= self.quarantine_threshold
                )
                if should_quarantine:
                    rec.state = VideoHealthState.QUARANTINED
                    rec.quarantined_at = now_iso
                    rec.cooldown_expires_at = (now + timedelta(hours=self.cooldown_hours)).isoformat()
                    rec.quarantine_reason = f"{classification.fingerprint}: {classification.reason}"
                elif rec.state == VideoHealthState.HEALTHY:
                    rec.state = VideoHealthState.SUSPECT
                elif rec.state == VideoHealthState.RECOVERING:
                    rec.state = VideoHealthState.QUARANTINED
                    rec.quarantined_at = now_iso
                    rec.cooldown_expires_at = (now + timedelta(hours=self.cooldown_hours)).isoformat()
                    rec.quarantine_reason = f"Recovery failure ({classification.fingerprint})"

            self._append_event(
                events,
                VideoHealthEvent(
                    timestamp=now_iso,
                    canonical_video_id=rec.canonical_video_id,
                    url=url,
                    event_type="state_transition" if prev_state != rec.state else "error_recorded",
                    from_state=prev_state.value,
                    to_state=rec.state.value,
                    error_classification=classification.category.value,
                    fingerprint=classification.fingerprint,
                    recipient_uid=str(recipient_uid) if recipient_uid else None,
                    reason=classification.reason,
                    fallback_from_attempt_id=fallback_from_attempt_id,
                    fallback_to_attempt_id=fallback_to_attempt_id,
                ),
            )
            self._write_unlocked(records, events)
            return rec

    def apply_preflight_results(self, results: Mapping[str, PreflightResult]) -> list[str]:
        """Quarantine definitively UNAVAILABLE videos only; never quarantine INCONCLUSIVE."""
        quarantined_ids: list[str] = []
        now = self._now_utc()
        now_iso = now.isoformat()
        with self._locked():
            records, events = self._read_unlocked()
            mutated = False
            for url, pre in results.items():
                cid = pre.canonical_video_id or resolve_canonical_video_id(url)
                if not cid:
                    continue
                rec = self._ensure_record(records, cid, url)
                if pre.outcome == PreflightOutcome.UNAVAILABLE and rec.state != VideoHealthState.QUARANTINED:
                    prev = rec.state
                    rec.state = VideoHealthState.QUARANTINED
                    rec.quarantined_at = now_iso
                    rec.cooldown_expires_at = (now + timedelta(hours=self.cooldown_hours)).isoformat()
                    rec.quarantine_reason = f"preflight_unavailable: {pre.reason}"
                    rec.last_failure_at = now_iso
                    rec.last_error_classification = DeliveryErrorCategory.VIDEO_REJECTED.value
                    rec.last_error_fingerprint = "PREFLIGHT_UNAVAILABLE"
                    quarantined_ids.append(cid)
                    self._append_event(
                        events,
                        VideoHealthEvent(
                            timestamp=now_iso,
                            canonical_video_id=cid,
                            url=url,
                            event_type="preflight_quarantine",
                            from_state=prev.value,
                            to_state=rec.state.value,
                            error_classification=DeliveryErrorCategory.VIDEO_REJECTED.value,
                            fingerprint="PREFLIGHT_UNAVAILABLE",
                            reason=pre.reason,
                        ),
                    )
                    mutated = True
            if mutated:
                self._write_unlocked(records, events)
        return quarantined_ids

    def attempt_recovery(
        self,
        canonical_video_id: str,
        *,
        availability_checker: Callable[[str], PreflightResult],
        health_probe: Callable[[str], bool],
    ) -> tuple[bool, VideoHealthState, str]:
        """Controlled recovery after cooldown expiration, AVAILABLE check, and passing probe."""
        now = self._now_utc()
        now_iso = now.isoformat()
        cid = str(canonical_video_id).strip()
        with self._locked():
            records, events = self._read_unlocked()
            rec = records.get(cid)
            if rec is None:
                return False, VideoHealthState.HEALTHY, f"Unknown video ID: {cid}"
            if rec.state != VideoHealthState.QUARANTINED:
                return False, rec.state, f"Video {cid} is in state {rec.state.value}, not QUARANTINED."
            if rec.cooldown_expires_at:
                exp = datetime.fromisoformat(rec.cooldown_expires_at)
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if now < exp:
                    return False, rec.state, f"Cooldown active until {rec.cooldown_expires_at}."

            probe_url = rec.configured_urls[0] if rec.configured_urls else cid
            avail = availability_checker(probe_url)
            if avail.outcome != PreflightOutcome.AVAILABLE:
                rec.recovery_probe_result = f"blocked:{avail.outcome.value}"
                self._append_event(
                    events,
                    VideoHealthEvent(
                        timestamp=now_iso,
                        canonical_video_id=cid,
                        url=probe_url,
                        event_type="recovery_blocked",
                        from_state=rec.state.value,
                        to_state=rec.state.value,
                        reason=f"Availability check returned {avail.outcome.value}: {avail.reason}",
                    ),
                )
                self._write_unlocked(records, events)
                return False, rec.state, f"Recovery blocked: availability is {avail.outcome.value}."

            rec.state = VideoHealthState.RECOVERING
            probe_ok = bool(health_probe(cid))
            if not probe_ok:
                rec.state = VideoHealthState.QUARANTINED
                rec.quarantined_at = now_iso
                rec.cooldown_expires_at = (now + timedelta(hours=self.cooldown_hours)).isoformat()
                rec.recovery_probe_result = "failed"
                self._append_event(
                    events,
                    VideoHealthEvent(
                        timestamp=now_iso,
                        canonical_video_id=cid,
                        url=probe_url,
                        event_type="recovery_failed",
                        from_state=VideoHealthState.RECOVERING.value,
                        to_state=VideoHealthState.QUARANTINED.value,
                        reason="Controlled health probe failed; kept quarantined.",
                    ),
                )
                self._write_unlocked(records, events)
                return False, rec.state, "Controlled health probe failed; video remains QUARANTINED."

            rec.state = VideoHealthState.HEALTHY
            rec.consecutive_video_errors = 0
            rec.distinct_failed_recipients.clear()
            rec.quarantined_at = None
            rec.cooldown_expires_at = None
            rec.quarantine_reason = None
            rec.recovery_probe_result = "passed"
            self._append_event(
                events,
                VideoHealthEvent(
                    timestamp=now_iso,
                    canonical_video_id=cid,
                    url=probe_url,
                    event_type="recovery_passed",
                    from_state=VideoHealthState.RECOVERING.value,
                    to_state=VideoHealthState.HEALTHY.value,
                    reason="Availability verified and controlled health probe passed.",
                ),
            )
            self._write_unlocked(records, events)
            return True, rec.state, "Video recovered to HEALTHY."

    def owner_reset_video(self, canonical_video_id: str, *, actor_user_id: int | None = None) -> VideoHealthRecord:
        """Explicit Owner reset returning a video to HEALTHY with audit trail."""
        now_iso = self._now_utc().isoformat()
        cid = str(canonical_video_id).strip()
        with self._locked():
            records, events = self._read_unlocked()
            rec = self._ensure_record(records, cid)
            prev = rec.state
            rec.state = VideoHealthState.HEALTHY
            rec.consecutive_video_errors = 0
            rec.distinct_failed_recipients.clear()
            rec.quarantined_at = None
            rec.cooldown_expires_at = None
            rec.quarantine_reason = None
            rec.recovery_probe_result = "owner_reset"
            self._append_event(
                events,
                VideoHealthEvent(
                    timestamp=now_iso,
                    canonical_video_id=cid,
                    url=rec.configured_urls[0] if rec.configured_urls else cid,
                    event_type="owner_reset",
                    from_state=prev.value,
                    to_state=VideoHealthState.HEALTHY.value,
                    recipient_uid=str(actor_user_id) if actor_user_id is not None else None,
                    reason="Explicit Owner health reset.",
                ),
            )
            self._write_unlocked(records, events)
            return rec

    def _resolve_record_for_url(
        self,
        records: Mapping[str, VideoHealthRecord],
        url: str,
        *,
        resolver: Callable[[str], tuple[str, str]] | None = None,
    ) -> tuple[str, VideoHealthRecord | None]:
        """Resolve a configured URL to its canonical ID and persisted record offline-safely."""
        cid = resolve_canonical_video_id(url, resolver=resolver)
        if cid in records:
            return cid, records[cid]
        norm_url = str(url or "").strip().rstrip("/")
        if norm_url:
            for rec in records.values():
                if any(str(cu or "").strip().rstrip("/") == norm_url for cu in rec.configured_urls):
                    return rec.canonical_video_id, rec
        return cid, None

    def select_video(
        self,
        configured_urls: Sequence[str],
        *,
        excluded_canonical_ids: set[str] | None = None,
        resolver: Callable[[str], tuple[str, str]] | None = None,
        rng: random.Random | None = None,
    ) -> tuple[str, str] | None:
        """Select a (url, canonical_video_id) reading fresh locked health state.

        Deduplicates alternate short URLs by canonical ID, skips QUARANTINED and
        per-run excluded IDs, and prefers HEALTHY/RECOVERING over SUSPECT.
        """
        excluded = set(excluded_canonical_ids or ())
        with self._locked():
            records, _ = self._read_unlocked()

        candidates_by_cid: dict[str, str] = {}
        matched_records: dict[str, VideoHealthRecord | None] = {}
        for raw_url in configured_urls:
            url = str(raw_url or "").strip()
            if not url:
                continue
            cid, rec = self._resolve_record_for_url(records, url, resolver=resolver)
            if not cid or cid in excluded:
                continue
            if rec is not None and rec.state == VideoHealthState.QUARANTINED:
                continue
            # Keep first configured URL per canonical ID (prevents duplicate short-URL bypass)
            if cid not in candidates_by_cid:
                candidates_by_cid[cid] = url
                matched_records[cid] = rec

        if not candidates_by_cid:
            return None

        healthy_pool = [
            (url, cid)
            for cid, url in candidates_by_cid.items()
            if (matched_records.get(cid) is None or matched_records[cid].state in (VideoHealthState.HEALTHY, VideoHealthState.RECOVERING))  # type: ignore[union-attr]
        ]
        pool = healthy_pool or [
            (url, cid)
            for cid, url in candidates_by_cid.items()
            if matched_records.get(cid) is not None and matched_records[cid].state == VideoHealthState.SUSPECT  # type: ignore[union-attr]
        ]
        if not pool:
            return None
        chooser = rng.choice if rng is not None else random.choice
        return chooser(pool)

    def get_summary(
        self,
        configured_urls: Sequence[str],
        *,
        resolver: Callable[[str], tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Return health summary for /videos and /video-health views."""
        with self._locked():
            records, events = self._read_unlocked()

        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        counts = {s.value: 0 for s in VideoHealthState}
        for raw_url in configured_urls:
            url = str(raw_url or "").strip()
            if not url:
                continue
            cid, rec = self._resolve_record_for_url(records, url, resolver=resolver)
            if cid in seen:
                continue
            seen.add(cid)
            state = rec.state if rec is not None else VideoHealthState.HEALTHY
            counts[state.value] += 1
            items.append(
                {
                    "canonical_video_id": cid,
                    "url": url,
                    "configured_urls": list(rec.configured_urls) if rec else [url],
                    "state": state.value,
                    "verified_successes": rec.verified_successes if rec else 0,
                    "consecutive_video_errors": rec.consecutive_video_errors if rec else 0,
                    "last_success_at": rec.last_success_at if rec else None,
                    "last_failure_at": rec.last_failure_at if rec else None,
                    "last_error_classification": rec.last_error_classification if rec else None,
                    "last_error_fingerprint": rec.last_error_fingerprint if rec else None,
                    "quarantine_reason": rec.quarantine_reason if rec else None,
                    "cooldown_expires_at": rec.cooldown_expires_at if rec else None,
                }
            )
        return {
            "total": len(items),
            "counts": counts,
            "videos": items,
            "recent_events": list(events[-10:]),
        }
