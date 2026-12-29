"""Role-based access control and user authorization for Telegram Controller v2."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from enum import IntEnum
import logging
from pathlib import Path
from typing import Any, Mapping

from daily_streak.telegram.auth_audit import AuthAuditLogger
from daily_streak.telegram.session_store import ConfigSessionStore, ConfigSessionStoreError


logger = logging.getLogger(__name__)


class Role(IntEnum):
    """Hierarchical role levels for Telegram commands and callbacks."""

    UNAUTHORIZED = 0
    VIEWER = 1
    OPERATOR = 2
    OWNER = 3


class AuthManager:
    """Validates chat ID, numeric Telegram user IDs, and dynamic Operator sessions."""

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        configured_chat_id: str | None = None,
        owner_ids: set[int] | None = None,
        operator_ids: set[int] | None = None,
        viewer_ids: set[int] | None = None,
        session_store: ConfigSessionStore | None = None,
        config_path: Path | str | None = None,
        now_provider: Callable[[], datetime] | None = None,
        audit_logger: AuthAuditLogger | None = None,
    ) -> None:
        raw_tg = config.get("telegram", {})
        tg_cfg = raw_tg if isinstance(raw_tg, Mapping) else {}

        # Resolve configured Chat ID
        raw_chat = configured_chat_id if configured_chat_id is not None else tg_cfg.get("chat_id")
        self.configured_chat_id = str(raw_chat).strip() if raw_chat else ""

        self._injected_owners = owner_ids is not None
        self._injected_operators = operator_ids is not None
        self._injected_viewers = viewer_ids is not None

        # Allow explicit dependency injection or read from configuration
        self._owners: set[int] = set(owner_ids) if owner_ids is not None else set()
        self._operators: set[int] = set(operator_ids) if operator_ids is not None else set()
        self._viewers: set[int] = set(viewer_ids) if viewer_ids is not None else set()

        self.audit_logger = audit_logger
        if session_store is not None:
            self.session_store: ConfigSessionStore | None = session_store
        elif config_path is not None and (
            isinstance(tg_cfg.get("operator_auth"), Mapping) or Path(config_path).exists()
        ):
            self.session_store = ConfigSessionStore(
                config_path,
                now_provider=now_provider,
                audit_logger=audit_logger,
            )
        else:
            self.session_store = None

        self._apply_tg_allowlists(tg_cfg)

    def _apply_tg_allowlists(self, tg_cfg: Mapping[str, Any]) -> None:
        if not self._injected_owners:
            self._owners.clear()
        if not self._injected_operators:
            self._operators.clear()
        if not self._injected_viewers:
            self._viewers.clear()

        auth_users = tg_cfg.get("authorized_users")
        if isinstance(auth_users, Mapping):
            if not self._injected_owners:
                self._load_id_set(auth_users.get("owners"), self._owners)
            if not self._injected_operators:
                self._load_id_set(auth_users.get("operators"), self._operators)
            if not self._injected_viewers:
                self._load_id_set(auth_users.get("viewers"), self._viewers)

        if not self._injected_owners:
            legacy_owner = tg_cfg.get("owner_id") or tg_cfg.get("user_id")
            if legacy_owner is not None:
                try:
                    self._owners.add(int(legacy_owner))
                except (ValueError, TypeError):
                    logger.warning("Invalid numeric owner_id in configuration: %s", legacy_owner)

            legacy_auth = tg_cfg.get("authorized_user")
            if legacy_auth is not None:
                try:
                    self._owners.add(int(legacy_auth))
                except (ValueError, TypeError):
                    pass

    @staticmethod
    def _load_id_set(source: Any, target_set: set[int]) -> None:
        if not source:
            return
        if isinstance(source, (int, str)):
            source = [source]
        if isinstance(source, (list, tuple, set)):
            for item in source:
                try:
                    target_set.add(int(item))
                except (ValueError, TypeError):
                    logger.warning("Ignored non-numeric user ID in allowlist: %r", item)

    @staticmethod
    def _is_private_self_chat(user_id: int | None, chat_id: int | str | None, chat_type: str | None) -> bool:
        if chat_type != "private" or chat_id is None or user_id is None or isinstance(user_id, bool):
            return False
        try:
            uid = int(user_id)
            return uid > 0 and str(chat_id).strip() == str(uid)
        except (ValueError, TypeError):
            return False

    def is_login_eligible_user(self, user_id: int | None, chat_id: int | str | None, chat_type: str | None) -> bool:
        """Return True if a private chat user may attempt /login under current config.

        Any Telegram user interacting in a private 1-on-1 chat (from_user.id == chat_id > 0)
        may initiate /login whenever configured_chat_id is set and config validation succeeds,
        without requiring prior inclusion in authorized_users.viewers or allowlists.
        """
        if not self._is_private_self_chat(user_id, chat_id, chat_type):
            return False

        if self.session_store is not None:
            try:
                cfg = self.session_store.load_validated_config()
            except ConfigSessionStoreError:
                return False
            tg_cfg = cfg.get("telegram", {})
            if isinstance(tg_cfg, Mapping):
                self._apply_tg_allowlists(tg_cfg)
                raw_chat = tg_cfg.get("chat_id")
                if raw_chat is not None:
                    self.configured_chat_id = str(raw_chat).strip()

        return bool(self.configured_chat_id)

    def get_role(
        self,
        user_id: int | None,
        chat_id: int | str | None,
        *,
        chat_type: str | None = None,
        touch_session: bool = False,
    ) -> Role:
        """Resolve the Role for a user interacting from a given chat ID.

        Security invariants:
        1. Default-deny: If configured_chat_id is empty/unset or config fails validation, return UNAUTHORIZED.
        2. OWNER (configured exclusively by numeric ID in config.json) always takes precedence
           and never depends on Operator session lifetime.
        3. Dynamic OPERATOR sessions stored in config.json apply when valid and unexpired,
           bound strictly to numeric from_user.id.
        4. Unauthenticated users in configured chat fall back to static allowlists / group VIEWER rules;
           unknown external users remain UNAUTHORIZED.
        """
        operator_auth_enabled = False
        if self.session_store is not None:
            try:
                fresh_cfg = self.session_store.load_validated_config()
            except ConfigSessionStoreError as exc:
                logger.error("Fail-closed auth due to invalid/corrupt config: %s", exc)
                return Role.UNAUTHORIZED

            raw_tg = fresh_cfg.get("telegram", {})
            tg_cfg = raw_tg if isinstance(raw_tg, Mapping) else {}
            raw_chat = tg_cfg.get("chat_id")
            if raw_chat is not None:
                self.configured_chat_id = str(raw_chat).strip()
            self._apply_tg_allowlists(tg_cfg)
            op_auth = tg_cfg.get("operator_auth")
            if isinstance(op_auth, Mapping):
                operator_auth_enabled = bool(op_auth.get("enabled", False))

        if not self.configured_chat_id:
            return Role.UNAUTHORIZED

        is_configured_chat = chat_id is not None and str(chat_id).strip() == self.configured_chat_id
        is_private_self = self._is_private_self_chat(user_id, chat_id, chat_type)

        if not is_configured_chat and not (operator_auth_enabled and is_private_self):
            return Role.UNAUTHORIZED

        uid: int | None = None
        if user_id is not None and not isinstance(user_id, bool):
            try:
                uid = int(user_id)
            except (ValueError, TypeError):
                return Role.UNAUTHORIZED

        # 1. Owner precedence (never depends on Operator session)
        if uid is not None and uid in self._owners:
            return Role.OWNER

        # 2. Dynamic temporary Operator session bound to from_user.id
        if self.session_store is not None and operator_auth_enabled and uid is not None:
            try:
                session_status = self.session_store.get_session_status(uid, touch=touch_session)
            except ConfigSessionStoreError as exc:
                logger.error("Fail-closed session lookup error: %s", exc)
                return Role.UNAUTHORIZED
            if session_status.active:
                return Role.OPERATOR

        # Non-configured private DM without Owner or active Operator session -> UNAUTHORIZED
        if not is_configured_chat:
            return Role.UNAUTHORIZED

        # 3. Legacy/static fallbacks inside configured_chat_id
        # When dynamic operator_auth is enabled in a group chat and only owners are listed
        # (no explicit static operators/viewers list), unauthenticated group members default to VIEWER.
        has_any_allowlist = bool(self._operators or self._viewers) or (
            not operator_auth_enabled and bool(self._owners)
        )
        if not has_any_allowlist:
            if self.configured_chat_id.startswith("-"):
                return Role.VIEWER

            if user_id is not None:
                try:
                    if str(int(user_id)) != self.configured_chat_id:
                        return Role.UNAUTHORIZED
                except (ValueError, TypeError):
                    return Role.UNAUTHORIZED

            return Role.OWNER

        if uid is None:
            return Role.UNAUTHORIZED

        if uid in self._operators:
            return Role.OPERATOR
        if uid in self._viewers:
            return Role.VIEWER

        return Role.UNAUTHORIZED

    def is_authorized(
        self,
        update: Any,
        min_role: Role = Role.VIEWER,
        *,
        refresh_session: bool = False,
        action: str | None = None,
    ) -> tuple[bool, Role, str | None]:
        """Verify update against chat ID, user ID, dynamic Operator session, and min_role.

        Returns (is_allowed, actual_role, error_message).
        Only refreshes an active Operator session when authorization succeeds AND
        refresh_session is explicitly True.
        """
        effective_chat = getattr(update, "effective_chat", None)
        effective_user = getattr(update, "effective_user", None)

        chat_id = getattr(effective_chat, "id", None) if effective_chat else None
        chat_type_raw = getattr(effective_chat, "type", None) if effective_chat else None
        chat_type = str(chat_type_raw).lower() if isinstance(chat_type_raw, str) else None

        user_id: int | None = None
        if effective_user is not None:
            raw_uid = getattr(effective_user, "id", None)
            if isinstance(raw_uid, (int, str)) and not isinstance(raw_uid, bool):
                try:
                    user_id = int(raw_uid)
                except (ValueError, TypeError):
                    pass

        actual_role = self.get_role(user_id, chat_id, chat_type=chat_type, touch_session=False)

        if actual_role < min_role:
            if self.audit_logger is not None and min_role > Role.VIEWER:
                self.audit_logger.record(
                    "rejected_privileged_op",
                    user_id=user_id,
                    outcome="denied",
                    details={
                        "action": action or "unknown",
                        "required_role": min_role.name,
                        "actual_role": actual_role.name,
                    },
                )
            if actual_role == Role.UNAUTHORIZED:
                return False, actual_role, None
            msg = (
                f"⚠️ Quyền không đủ: Thao tác này yêu cầu quyền tối thiểu là {min_role.name}, "
                f"tài khoản của bạn hiện là {actual_role.name}."
            )
            return False, actual_role, msg

        if (
            refresh_session
            and actual_role == Role.OPERATOR
            and self.session_store is not None
            and user_id is not None
        ):
            try:
                refreshed = self.session_store.get_session_status(user_id, touch=True)
            except ConfigSessionStoreError:
                return False, Role.UNAUTHORIZED, None
            if not refreshed.active:
                # Session expired immediately before touch; re-evaluate without session
                fallback_role = self.get_role(user_id, chat_id, chat_type=chat_type, touch_session=False)
                if fallback_role < min_role:
                    if self.audit_logger is not None and min_role > Role.VIEWER:
                        self.audit_logger.record(
                            "rejected_privileged_op",
                            user_id=user_id,
                            outcome="denied",
                            details={
                                "action": action or "unknown",
                                "required_role": min_role.name,
                                "actual_role": fallback_role.name,
                                "reason": "session_expired",
                            },
                        )
                    if fallback_role == Role.UNAUTHORIZED:
                        return False, fallback_role, None
                    return (
                        False,
                        fallback_role,
                        f"⚠️ Phiên Operator đã hết hạn ({min_role.name} required, current {fallback_role.name}).",
                    )

        return True, actual_role, None
