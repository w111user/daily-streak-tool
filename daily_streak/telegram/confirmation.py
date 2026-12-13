"""Cryptographic one-time confirmation token management with TTL and user/chat binding."""

from __future__ import annotations

from dataclasses import dataclass, field
import secrets
import time
from typing import Any


@dataclass(slots=True)
class RunConfirmation:
    """One-time confirmation token state."""

    token: str
    action: str  # "run", "retry", "stop", "backup", etc.
    user_id: int
    chat_id: str
    message_id: int | None
    created_at: float
    expires_at: float
    target: str | None = None  # e.g. recipient username for retry
    consumed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now: float | None = None) -> bool:
        current_time = now if now is not None else time.time()
        return current_time > self.expires_at


class ConfirmationManager:
    """Stores and validates ephemeral, single-use action confirmation tokens."""

    def __init__(self, default_ttl_seconds: float = 60.0) -> None:
        self.default_ttl_seconds = default_ttl_seconds
        self._confirmations: dict[str, RunConfirmation] = {}

    def create(
        self,
        action: str,
        user_id: int,
        chat_id: str | int,
        *,
        message_id: int | None = None,
        target: str | None = None,
        ttl_seconds: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> RunConfirmation:
        """Issue a new single-use confirmation token bound to user, chat, and action."""
        self.cleanup_expired()

        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        now = time.time()
        token = secrets.token_hex(6)  # 12-char hex token

        conf = RunConfirmation(
            token=token,
            action=action,
            user_id=int(user_id),
            chat_id=str(chat_id).strip(),
            message_id=message_id,
            created_at=now,
            expires_at=now + ttl,
            target=str(target).strip() if target else None,
            consumed=False,
            metadata=dict(metadata or {}),
        )
        self._confirmations[token] = conf
        return conf

    def validate_and_consume(
        self,
        token: str,
        user_id: int,
        chat_id: str | int,
        *,
        expected_action: str | None = None,
    ) -> tuple[bool, RunConfirmation | None, str]:
        """Validate and immediately consume a token.

        Returns (is_valid, confirmation_record, reason_or_message).
        """
        self.cleanup_expired()

        conf = self._confirmations.get(token)
        if conf is None:
            return False, None, "Yêu cầu đã hết hạn hoặc không tồn tại."

        if conf.consumed:
            return False, conf, "Yêu cầu này đã được xử lý trước đó."

        if conf.is_expired():
            conf.consumed = True
            self._confirmations.pop(token, None)
            return False, conf, "Yêu cầu xác nhận đã quá hạn (hết hiệu lực sau 60s)."

        # Validate chat_id binding
        if str(chat_id).strip() != conf.chat_id:
            return False, conf, "Yêu cầu không thuộc về phiên trò chuyện này."

        # Validate user_id binding (only the requesting user may confirm)
        if int(user_id) != conf.user_id:
            return False, conf, "Chỉ người khởi tạo yêu cầu mới có quyền xác nhận thực hiện."

        # Validate expected action if specified
        if expected_action and conf.action != expected_action:
            return False, conf, f"Hành động không khớp ({conf.action} != {expected_action})."

        # Mark consumed and remove
        conf.consumed = True
        self._confirmations.pop(token, None)
        return True, conf, "Xác nhận thành công."

    def cancel(
        self,
        token: str,
        user_id: int,
        chat_id: str | int,
    ) -> tuple[bool, str]:
        """Cancel a pending confirmation token."""
        conf = self._confirmations.get(token)
        if conf is None:
            return False, "Yêu cầu đã hết hạn hoặc không tồn tại."

        if str(chat_id).strip() != conf.chat_id:
            return False, "Yêu cầu không thuộc về phiên trò chuyện này."

        if int(user_id) != conf.user_id:
            return False, "Chỉ người khởi tạo yêu cầu mới có quyền hủy bỏ."

        conf.consumed = True
        self._confirmations.pop(token, None)
        return True, "Đã hủy yêu cầu thành công."

    def cleanup_expired(self) -> int:
        """Prune all expired confirmation tokens."""
        now = time.time()
        expired_tokens = [t for t, c in self._confirmations.items() if c.is_expired(now)]
        for t in expired_tokens:
            self._confirmations.pop(t, None)
        return len(expired_tokens)
