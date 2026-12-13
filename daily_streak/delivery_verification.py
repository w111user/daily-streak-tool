"""Native Delivery Verification Service for Daily Streak Tool.

Strictly verifies TikTok Direct Message delivery outcomes, correlating:
- Recipient UID / conversation ID
- Authoritative sender UID
- Video item ID
- Message type (Type 8 for Native Video Cards)
- aweType (800 for Video Card payload)
- Server message ID (matching server ACK)
- Client message UUID
- Send timestamp window

Semantics:
- VERIFIED: Outgoing Video Card confirmed present in history with matching attributes.
- ACKNOWLEDGED_UNCONFIRMED: Server ACK was received, but message not yet visible in history.
- UNCONFIRMED: Ambiguous network error or delivery attempt reached without ACK or verification.
- CONFIRMED_NOT_SENT: Stopped before transmission (missing UID, unresolved hold, pre-send failure).
- SKIPPED: Dry run or intentionally skipped recipient.
- VERIFY_TIMEOUT: Polling timed out without observing message.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import logging
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)


class VerificationStatus(str, Enum):
    """Strict delivery verification status categories."""

    VERIFIED = "VERIFIED"
    ACKNOWLEDGED_UNCONFIRMED = "ACKNOWLEDGED_UNCONFIRMED"
    UNCONFIRMED = "UNCONFIRMED"
    CONFIRMED_NOT_SENT = "CONFIRMED_NOT_SENT"
    SKIPPED = "SKIPPED"
    VERIFY_TIMEOUT = "VERIFY_TIMEOUT"


@dataclass(frozen=True)
class VerificationResult:
    """Detailed outcome of delivery verification."""

    status: VerificationStatus
    detail: str
    recipient: str
    recipient_uid: str | None = None
    conversation_id: str | None = None
    server_message_id: int | None = None
    client_message_id: str | None = None
    message_type: int | None = None
    create_time_us: int | None = None
    create_time_ms: int | None = None
    video_item_id: str | None = None
    awe_type: int | None = None
    extra_evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def is_verified(self) -> bool:
        return self.status == VerificationStatus.VERIFIED

    @property
    def is_hold_eligible(self) -> bool:
        """Determines if this status constitutes an unresolved hold requiring operator attention."""
        return self.status in (
            VerificationStatus.ACKNOWLEDGED_UNCONFIRMED,
            VerificationStatus.UNCONFIRMED,
            VerificationStatus.VERIFY_TIMEOUT,
        )


class DeliveryVerificationService:
    """Validates delivery attempts against native message history records."""

    def __init__(self, current_user_uid: str | int | None = None) -> None:
        self.current_user_uid = str(current_user_uid) if current_user_uid is not None else None

    @staticmethod
    def parse_message_content(content_raw: str | bytes | None) -> dict[str, Any]:
        """Safely parse inner JSON payload from message content."""
        if not content_raw:
            return {}
        if isinstance(content_raw, bytes):
            try:
                content_raw = content_raw.decode("utf-8", errors="replace")
            except Exception:
                return {}
        try:
            val = json.loads(content_raw)
            return val if isinstance(val, dict) else {}
        except Exception:
            return {}

    def match_message(
        self,
        msg: Mapping[str, Any],
        *,
        expected_sender_uid: str | int | None = None,
        expected_video_id: str | None = None,
        expected_server_msg_id: int | None = None,
        expected_client_msg_id: str | None = None,
        min_create_time_ms: int = 0,
    ) -> bool:
        """Evaluate if an ImMessage matches the delivery criteria."""
        # 1. Check sender UID if known
        sender_val = msg.get("sender_uid") or msg.get("sender")
        if sender_val is not None and expected_sender_uid is not None:
            if str(sender_val) != str(expected_sender_uid):
                return False

        # 2. Check server message ID exact match
        msg_smid = msg.get("server_message_id")
        if expected_server_msg_id is not None and msg_smid is not None:
            try:
                if int(msg_smid) == int(expected_server_msg_id):
                    return True
            except (ValueError, TypeError):
                pass

        # 3. Check client message ID (UUID)
        client_mid = msg.get("client_message_id")
        if expected_client_msg_id and client_mid:
            if str(client_mid).strip().lower() == str(expected_client_msg_id).strip().lower():
                return True

        # 4. Check timestamp window
        raw_time = msg.get("create_time_us") or msg.get("create_time_ms") or msg.get("create_time") or 0
        msg_time_ms = raw_time // 1000 if raw_time > 100_000_000_000_000 else raw_time
        if min_create_time_ms > 0 and msg_time_ms > 0 and msg_time_ms < min_create_time_ms:
            return False

        # 5. Check video card attributes
        msg_type = msg.get("message_type")
        content_obj = self.parse_message_content(msg.get("content"))
        awe_type = content_obj.get("aweType")
        item_id = content_obj.get("itemId")

        # Type 8 is TikTok Video Card
        if msg_type == 8 or awe_type == 800:
            if expected_video_id and item_id:
                if str(item_id).strip() == str(expected_video_id).strip():
                    return True

        return False

    def verify_attempt(
        self,
        attempt: Mapping[str, Any],
        history_messages: Sequence[Mapping[str, Any]],
        *,
        expected_video_id: str | None = None,
    ) -> VerificationResult:
        """Verify an individual delivery attempt against history messages."""
        recipient = str(attempt.get("recipient") or attempt.get("recipient_username") or "")
        recipient_uid = str(attempt.get("recipient_uid") or "") if attempt.get("recipient_uid") else None
        conversation_id = str(attempt.get("conversation_id") or "") if attempt.get("conversation_id") else None
        status_raw = str(attempt.get("status") or "").upper()
        terminal_status = str(attempt.get("terminal_delivery_status") or "").lower()
        is_dry_run = bool(attempt.get("is_dry_run", False))
        send_reached = bool(attempt.get("send_action_reached", False))

        # Check explicit dry-run / skipped
        if is_dry_run or status_raw == "SKIPPED" or terminal_status == "skipped":
            return VerificationResult(
                status=VerificationStatus.SKIPPED,
                detail="Attempt was a dry-run or intentionally skipped; no network mutation performed.",
                recipient=recipient,
                recipient_uid=recipient_uid,
                conversation_id=conversation_id,
            )

        # Check confirmed_not_sent
        if terminal_status == "confirmed_not_sent" or (not send_reached and status_raw in ("FAILED", "SKIPPED")):
            err_detail = attempt.get("error_detail") or "Stopped before delivery submission."
            return VerificationResult(
                status=VerificationStatus.CONFIRMED_NOT_SENT,
                detail=f"Confirmed not sent: {err_detail}",
                recipient=recipient,
                recipient_uid=recipient_uid,
                conversation_id=conversation_id,
            )

        # Target identifiers
        expected_server_id = None
        raw_smid = attempt.get("server_message_id")
        if raw_smid is not None:
            try:
                expected_server_id = int(raw_smid)
            except (ValueError, TypeError):
                pass

        expected_client_id = attempt.get("client_message_id")
        target_video = expected_video_id or attempt.get("video_item_id")
        send_time_ms = 0
        started_at = attempt.get("started_at")
        if started_at:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
                send_time_ms = int(dt.timestamp() * 1000)
            except Exception:
                pass

        # Filter messages for this conversation if conversation_id is known
        candidate_messages = history_messages
        if conversation_id:
            candidate_messages = [
                m for m in history_messages if str(m.get("conversation_id", "")) == conversation_id
            ]

        # Search for matching message in history
        sender_uid = self.current_user_uid or attempt.get("sender_uid")
        matched_msg = None
        for msg in candidate_messages:
            if self.match_message(
                msg,
                expected_sender_uid=sender_uid,
                expected_video_id=target_video,
                expected_server_msg_id=expected_server_id,
                expected_client_msg_id=expected_client_id,
                min_create_time_ms=send_time_ms - 60000 if send_time_ms > 0 else 0,
            ):
                matched_msg = msg
                break

        if matched_msg:
            content_obj = self.parse_message_content(matched_msg.get("content"))
            smid = matched_msg.get("server_message_id")
            raw_c_time = matched_msg.get("create_time_us") or matched_msg.get("create_time_ms") or matched_msg.get("create_time") or 0
            if raw_c_time > 100_000_000_000_000:
                c_us = raw_c_time
                c_ms = raw_c_time // 1000
            elif raw_c_time > 0:
                c_us = raw_c_time * 1000
                c_ms = raw_c_time
            else:
                c_us = None
                c_ms = None

            return VerificationResult(
                status=VerificationStatus.VERIFIED,
                detail=f"Message verified in conversation history with server_message_id={smid}.",
                recipient=recipient,
                recipient_uid=recipient_uid,
                conversation_id=str(matched_msg.get("conversation_id") or conversation_id or ""),
                server_message_id=int(smid) if smid is not None else expected_server_id,
                client_message_id=matched_msg.get("client_message_id") or expected_client_id,
                message_type=matched_msg.get("message_type"),
                create_time_us=c_us,
                create_time_ms=c_ms,
                video_item_id=str(content_obj.get("itemId") or target_video or ""),
                awe_type=content_obj.get("aweType"),
                extra_evidence={"raw_content": matched_msg.get("content")},
            )

        # If not matched in history but server ACK was recorded
        if expected_server_id:
            return VerificationResult(
                status=VerificationStatus.ACKNOWLEDGED_UNCONFIRMED,
                detail=(
                    f"Server delivery ACK received (server_message_id={expected_server_id}), "
                    "but message was not observed in conversation history window."
                ),
                recipient=recipient,
                recipient_uid=recipient_uid,
                conversation_id=conversation_id,
                server_message_id=expected_server_id,
                client_message_id=expected_client_id,
                video_item_id=target_video,
            )

        # If send was reached without ACK
        return VerificationResult(
            status=VerificationStatus.UNCONFIRMED,
            detail=attempt.get("error_detail") or "Delivery unconfirmed; no ACK or history record found.",
            recipient=recipient,
            recipient_uid=recipient_uid,
            conversation_id=conversation_id,
            client_message_id=expected_client_id,
            video_item_id=target_video,
        )
