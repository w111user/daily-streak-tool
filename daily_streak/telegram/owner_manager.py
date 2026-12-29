"""Thread-safe and process-safe Owner management backed by ConfigSessionStore."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from daily_streak.telegram.session_store import (
    ConfigSessionStore,
    ConfigSessionStoreError,
    _validate_authorized_users,
    _validate_positive_int_id,
)


_LEGACY_OWNER_KEYS = ("owner_id", "user_id", "authorized_user")


@dataclass(frozen=True)
class OwnerMutationResult:
    """Result of an Owner initialization, addition, or removal operation."""

    success: bool
    status: str
    owners: list[int]
    target_user_id: int | None = None
    self_removal: bool = False
    operator_session_revoked: bool = False
    error: str | None = None


class OwnerManager:
    """Manages Telegram Controller Owner IDs atomically using ConfigSessionStore."""

    def __init__(self, session_store: ConfigSessionStore) -> None:
        self.session_store = session_store

    @staticmethod
    def _extract_owners_unlocked(config: Mapping[str, Any]) -> list[int]:
        raw_tg = config.get("telegram")
        if raw_tg is None:
            return []
        if not isinstance(raw_tg, Mapping):
            raise ConfigSessionStoreError("Configuration 'telegram' section must be a JSON object.")

        owners = _validate_authorized_users(raw_tg.get("authorized_users"))
        for key in _LEGACY_OWNER_KEYS:
            raw_val = raw_tg.get(key)
            if raw_val is None or isinstance(raw_val, bool):
                continue
            try:
                parsed = int(raw_val)
            except (ValueError, TypeError):
                continue
            if parsed > 0:
                owners.add(parsed)
        return sorted(owners)

    @staticmethod
    def _ensure_authorized_users_unlocked(config: dict[str, Any]) -> dict[str, Any]:
        tg = config.setdefault("telegram", {})
        if not isinstance(tg, dict):
            raise ConfigSessionStoreError("Configuration 'telegram' section must be a JSON object.")
        auth_users = tg.get("authorized_users")
        if auth_users is None:
            auth_users = {}
            tg["authorized_users"] = auth_users
        if not isinstance(auth_users, dict):
            raise ConfigSessionStoreError("telegram.authorized_users must be a JSON object.")
        return auth_users

    def list_owners(self) -> list[int]:
        """Return sorted list of configured numeric Owner IDs (fail-closed on corrupt config)."""
        with self.session_store._locked():
            config, _ = self.session_store._read_and_validate_unlocked()
            return self._extract_owners_unlocked(config)

    def init_owner(self, user_id: int | str) -> OwnerMutationResult:
        """Bootstrap the first Owner when and only when the Owner list is currently empty."""
        uid = _validate_positive_int_id(user_id, "init_owner")

        with self.session_store._locked():
            config, _ = self.session_store._read_and_validate_unlocked()
            current = self._extract_owners_unlocked(config)
            if current:
                return OwnerMutationResult(
                    success=False,
                    status="ALREADY_INITIALIZED",
                    owners=current,
                    target_user_id=uid,
                    error="Owner list is already initialized.",
                )

            auth_users = self._ensure_authorized_users_unlocked(config)
            updated = [uid]
            auth_users["owners"] = updated
            self.session_store._write_atomic_unlocked(config)
            self.session_store._last_observed_owners = {uid}
            self.session_store._emit_audit(
                "owner_init",
                user_id=uid,
                outcome="success",
                details={"owner_count": 1},
            )
            return OwnerMutationResult(
                success=True,
                status="INITIALIZED",
                owners=updated,
                target_user_id=uid,
            )

    def add_owner(
        self,
        target_user_id: int | str,
        *,
        actor_user_id: int | None = None,
    ) -> OwnerMutationResult:
        """Add a numeric Telegram user ID to telegram.authorized_users.owners."""
        target_uid = _validate_positive_int_id(target_user_id, "add_owner")
        actor_uid: int | None = None
        if actor_user_id is not None:
            actor_uid = _validate_positive_int_id(actor_user_id, "actor_user_id")

        with self.session_store._locked():
            config, _ = self.session_store._read_and_validate_unlocked()
            current = self._extract_owners_unlocked(config)

            if actor_uid is not None and actor_uid not in current:
                self.session_store._emit_audit(
                    "owner_add",
                    user_id=actor_uid,
                    outcome="denied",
                    details={"target_user_id": target_uid, "reason": "actor_not_owner"},
                )
                return OwnerMutationResult(
                    success=False,
                    status="ACTOR_NOT_OWNER",
                    owners=current,
                    target_user_id=target_uid,
                    error="Actor is no longer an authorized Owner.",
                )

            if target_uid in current:
                return OwnerMutationResult(
                    success=False,
                    status="DUPLICATE_OWNER",
                    owners=current,
                    target_user_id=target_uid,
                    error="User is already an Owner.",
                )

            auth_users = self._ensure_authorized_users_unlocked(config)
            updated = sorted(set(current) | {target_uid})
            auth_users["owners"] = updated
            self.session_store._write_atomic_unlocked(config)
            self.session_store._last_observed_owners = set(updated)
            self.session_store._emit_audit(
                "owner_add",
                user_id=actor_uid,
                outcome="success",
                details={"target_user_id": target_uid, "owner_count": len(updated)},
            )
            return OwnerMutationResult(
                success=True,
                status="ADDED",
                owners=updated,
                target_user_id=target_uid,
            )

    def remove_owner(
        self,
        target_user_id: int | str,
        *,
        actor_user_id: int | None = None,
    ) -> OwnerMutationResult:
        """Remove a numeric Owner ID while enforcing last-Owner protection and revoking Operator sessions."""
        target_uid = _validate_positive_int_id(target_user_id, "remove_owner")
        actor_uid: int | None = None
        if actor_user_id is not None:
            actor_uid = _validate_positive_int_id(actor_user_id, "actor_user_id")

        with self.session_store._locked():
            config, _ = self.session_store._read_and_validate_unlocked()
            current = self._extract_owners_unlocked(config)

            if actor_uid is not None and actor_uid not in current:
                self.session_store._emit_audit(
                    "owner_remove",
                    user_id=actor_uid,
                    outcome="denied",
                    details={"target_user_id": target_uid, "reason": "actor_not_owner"},
                )
                return OwnerMutationResult(
                    success=False,
                    status="ACTOR_NOT_OWNER",
                    owners=current,
                    target_user_id=target_uid,
                    error="Actor is no longer an authorized Owner.",
                )

            if target_uid not in current:
                return OwnerMutationResult(
                    success=False,
                    status="NOT_AN_OWNER",
                    owners=current,
                    target_user_id=target_uid,
                    error="User is not currently an Owner.",
                )

            if len(current) <= 1:
                self.session_store._emit_audit(
                    "owner_remove",
                    user_id=actor_uid,
                    outcome="denied",
                    details={"target_user_id": target_uid, "reason": "last_owner_protected"},
                )
                return OwnerMutationResult(
                    success=False,
                    status="LAST_OWNER_PROTECTED",
                    owners=current,
                    target_user_id=target_uid,
                    error="Cannot remove the last remaining Owner.",
                )

            updated = [uid for uid in current if uid != target_uid]
            self_removal = actor_uid is not None and actor_uid == target_uid

            auth_users = self._ensure_authorized_users_unlocked(config)
            auth_users["owners"] = updated

            tg = config["telegram"]
            for key in _LEGACY_OWNER_KEYS:
                raw_val = tg.get(key)
                if raw_val is None or isinstance(raw_val, bool):
                    continue
                try:
                    if int(raw_val) == target_uid:
                        del tg[key]
                except (ValueError, TypeError):
                    pass

            operator_session_revoked = False
            op_auth = tg.get("operator_auth")
            if isinstance(op_auth, dict):
                sessions = op_auth.get("sessions")
                uid_key = str(target_uid)
                if isinstance(sessions, dict) and uid_key in sessions:
                    del sessions[uid_key]
                    operator_session_revoked = True

            self.session_store._write_atomic_unlocked(config)
            self.session_store._last_observed_owners = set(updated)
            self.session_store._emit_audit(
                "owner_remove",
                user_id=actor_uid,
                outcome="success",
                details={
                    "target_user_id": target_uid,
                    "self_removal": self_removal,
                    "operator_session_revoked": operator_session_revoked,
                    "owner_count": len(updated),
                },
            )
            return OwnerMutationResult(
                success=True,
                status="REMOVED",
                owners=updated,
                target_user_id=target_uid,
                self_removal=self_removal,
                operator_session_revoked=operator_session_revoked,
            )
