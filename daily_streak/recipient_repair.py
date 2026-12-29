"""Authoritative UID-anchored recipient identity verification and username auto-repair."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Mapping, Sequence

from daily_streak.config import INTERNAL_CONFIG_KEYS
from daily_streak.state import normalize_username

logger = logging.getLogger(__name__)


class VerificationStatus(str, Enum):
    """Classification of recipient identity check against native profile API."""

    VERIFIED_UNCHANGED = "VERIFIED_UNCHANGED"
    VERIFIED_USERNAME_CHANGE = "VERIFIED_USERNAME_CHANGE"
    UID_MISMATCH = "UID_MISMATCH"
    INVALID_PROFILE = "INVALID_PROFILE"
    LOOKUP_ERROR = "LOOKUP_ERROR"


@dataclass(frozen=True)
class RecipientRepairResult:
    """Outcome of validating a recipient against the native profile API."""

    status: VerificationStatus
    configured_username: str | None
    configured_uid: int
    returned_username: str | None = None
    returned_uid: int | None = None
    returned_nickname: str | None = None
    avatar_url: str | None = None
    repaired: bool = False
    error_reason: str | None = None
    timestamp: str | None = None

    @property
    def is_verified(self) -> bool:
        """True if identity was verified (either unchanged or safely repaired)."""
        return self.status in (
            VerificationStatus.VERIFIED_UNCHANGED,
            VerificationStatus.VERIFIED_USERNAME_CHANGE,
        )


def extract_recipient_uid(recipient: Mapping[str, Any]) -> int | None:
    """Safely extract the configured numeric user ID from a recipient entry."""
    for key in ("uid", "recipient_uid", "user_id"):
        raw_val = recipient.get(key)
        if raw_val is not None:
            try:
                uid_int = int(str(raw_val).strip())
                if uid_int > 0:
                    return uid_int
            except (ValueError, TypeError):
                continue
    return None


def compute_canonical_conversation_id(uid1: int | str, uid2: int | str) -> str:
    """Compute the canonical 1-on-1 TikTok conversation ID between two UIDs."""
    u1 = int(uid1)
    u2 = int(uid2)
    return f"0:1:{min(u1, u2)}:{max(u1, u2)}"


def validate_and_classify_profile(
    recipient: Mapping[str, Any],
    profile_response: Any,
    expected_uid: int | None = None,
) -> RecipientRepairResult:
    """Validate a native profile API response against the recipient's configured UID.

    Strict rules:
    - Configured UID is the immutable identity anchor.
    - An empty list, null, non-numeric user_id, missing unique_id, or malformed data
      MUST return INVALID_PROFILE and never trigger a repair.
    - If returned user_id matches configured UID:
        - unique_id matches configured username -> VERIFIED_UNCHANGED
        - unique_id differs -> VERIFIED_USERNAME_CHANGE
    - If returned user_id does not match configured UID -> UID_MISMATCH
    """
    raw_user = recipient.get("username")
    configured_username = str(raw_user).strip() if raw_user else None
    configured_uid = extract_recipient_uid(recipient)
    if configured_uid is None and expected_uid is not None:
        try:
            val = int(expected_uid)
            if val > 0:
                configured_uid = val
        except (ValueError, TypeError):
            pass

    if configured_uid is None:
        return RecipientRepairResult(
            status=VerificationStatus.INVALID_PROFILE,
            configured_username=configured_username,
            configured_uid=0,
            error_reason="Recipient has no valid numeric UID configured",
        )

    # 1. Handle empty / null profile response
    if profile_response is None:
        return RecipientRepairResult(
            status=VerificationStatus.INVALID_PROFILE,
            configured_username=configured_username,
            configured_uid=configured_uid,
            error_reason="Native profile API returned null/None response",
        )

    profile_item: Any = profile_response
    if isinstance(profile_response, list):
        if not profile_response:
            return RecipientRepairResult(
                status=VerificationStatus.INVALID_PROFILE,
                configured_username=configured_username,
                configured_uid=configured_uid,
                error_reason="Native profile API returned an empty profile list",
            )
        profile_item = profile_response[0]

    if not isinstance(profile_item, (dict, Mapping)):
        # May be an object with attributes
        if not hasattr(profile_item, "user_id") and not hasattr(profile_item, "unique_id"):
            return RecipientRepairResult(
                status=VerificationStatus.INVALID_PROFILE,
                configured_username=configured_username,
                configured_uid=configured_uid,
                error_reason=f"Malformed profile response: expected Mapping or object, got {type(profile_item).__name__}",
            )

    # 2. Extract and validate numeric user_id
    raw_ret_uid = (
        profile_item.get("user_id")
        if isinstance(profile_item, Mapping)
        else getattr(profile_item, "user_id", None)
    )
    if raw_ret_uid is None and isinstance(profile_item, Mapping):
        raw_ret_uid = profile_item.get("user_id_str") or profile_item.get("uid")

    if raw_ret_uid is None or str(raw_ret_uid).strip() == "":
        return RecipientRepairResult(
            status=VerificationStatus.INVALID_PROFILE,
            configured_username=configured_username,
            configured_uid=configured_uid,
            error_reason="Profile response is missing user_id",
        )

    try:
        returned_uid = int(str(raw_ret_uid).strip())
        if returned_uid <= 0:
            raise ValueError("user_id must be positive")
    except (ValueError, TypeError):
        return RecipientRepairResult(
            status=VerificationStatus.INVALID_PROFILE,
            configured_username=configured_username,
            configured_uid=configured_uid,
            error_reason=f"Profile response has non-numeric or invalid user_id: {raw_ret_uid!r}",
        )

    # 3. Extract unique_id (username)
    raw_unique_id = (
        profile_item.get("unique_id")
        if isinstance(profile_item, Mapping)
        else getattr(profile_item, "unique_id", None)
    )
    if raw_unique_id is None and isinstance(profile_item, Mapping):
        raw_unique_id = profile_item.get("username")

    returned_username = str(raw_unique_id or "").strip().lstrip("@")
    if not returned_username:
        return RecipientRepairResult(
            status=VerificationStatus.INVALID_PROFILE,
            configured_username=configured_username,
            configured_uid=configured_uid,
            returned_uid=returned_uid,
            error_reason="Profile response is missing or has empty unique_id (username)",
        )

    # Extract nickname / display name
    raw_nick = (
        profile_item.get("nick_name")
        if isinstance(profile_item, Mapping)
        else getattr(profile_item, "nick_name", None)
    )
    if raw_nick is None and isinstance(profile_item, Mapping):
        raw_nick = profile_item.get("display_name") or profile_item.get("name")
    returned_nickname = str(raw_nick).strip() if raw_nick else None

    # Extract avatar
    raw_avatar = (
        profile_item.get("avatar_url")
        if isinstance(profile_item, Mapping)
        else getattr(profile_item, "avatar_url", None)
    )
    avatar_url = str(raw_avatar).strip() if raw_avatar else None

    # 4. Compare UID against immutable anchor
    if returned_uid != configured_uid:
        return RecipientRepairResult(
            status=VerificationStatus.UID_MISMATCH,
            configured_username=configured_username,
            configured_uid=configured_uid,
            returned_username=returned_username,
            returned_uid=returned_uid,
            returned_nickname=returned_nickname,
            avatar_url=avatar_url,
            error_reason=(
                f"Identity mismatch: Profile UID {returned_uid} (@{returned_username}) "
                f"does not match configured UID {configured_uid}."
            ),
        )

    # 5. UID matches: compare username
    norm_cfg_user = normalize_username(configured_username) if configured_username else ""
    norm_ret_user = normalize_username(returned_username)

    if norm_cfg_user and norm_cfg_user != norm_ret_user:
        return RecipientRepairResult(
            status=VerificationStatus.VERIFIED_USERNAME_CHANGE,
            configured_username=configured_username,
            configured_uid=configured_uid,
            returned_username=returned_username,
            returned_uid=returned_uid,
            returned_nickname=returned_nickname,
            avatar_url=avatar_url,
        )

    return RecipientRepairResult(
        status=VerificationStatus.VERIFIED_UNCHANGED,
        configured_username=configured_username,
        configured_uid=configured_uid,
        returned_username=returned_username,
        returned_uid=returned_uid,
        returned_nickname=returned_nickname,
        avatar_url=avatar_url,
    )


def create_config_backup(config_path: str | Path) -> Path:
    """Create a timestamped backup copy of config.json before modification."""
    path = Path(config_path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Configuration file to backup not found: {path}")

    timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_name = f"{path.name}.backup_{timestamp_str}"
    backup_path = path.parent / backup_name

    # If a collision happens in the same second, append microsecond suffix
    if backup_path.exists():
        backup_name = f"{path.name}.backup_{timestamp_str}_{datetime.now(timezone.utc).strftime('%f')}"
        backup_path = path.parent / backup_name

    shutil.copy2(path, backup_path)
    logger.info("Created configuration backup at %s", backup_path)
    return backup_path


def save_config_atomic_with_backup(
    config: Mapping[str, Any],
    path: str | Path,
    *,
    create_backup: bool = True,
) -> Path | None:
    """Atomically write configuration with permission preservation, fsync, and backup.

    Steps:
    1. Resolve absolute path and obtain original permissions/ownership.
    2. Create timestamped backup if file exists and create_backup is True.
    3. Write serialized JSON to temporary file in same directory.
    4. Flush buffer and fsync temporary file descriptor.
    5. Set original file mode on temporary file.
    6. Replace target atomically with os.replace.
    7. Fsync parent directory descriptor to ensure directory entry durability.
    """
    config_path = Path(path).resolve()
    config_path.parent.mkdir(parents=True, exist_ok=True)

    backup_path: Path | None = None
    original_mode: int | None = None

    if config_path.exists():
        stat_info = config_path.stat()
        original_mode = stat_info.st_mode & 0o777
        if create_backup:
            backup_path = create_config_backup(config_path)

    descriptor, temporary_name = tempfile.mkstemp(
        dir=config_path.parent,
        prefix=f".{config_path.name}.",
        suffix=".tmp",
        text=True,
    )
    temporary_path = Path(temporary_name)

    try:
        save_dict = {
            k: v for k, v in dict(config).items() if k not in INTERNAL_CONFIG_KEYS
        }
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(save_dict, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        if original_mode is not None:
            try:
                os.chmod(temporary_path, original_mode)
            except OSError as chmod_err:
                logger.debug("Could not chmod temporary config file %s: %s", temporary_path, chmod_err)

        os.replace(temporary_path, config_path)

        # Fsync parent directory to guarantee durable directory metadata
        try:
            dir_fd = os.open(str(config_path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as dir_err:
            logger.debug("Could not fsync parent directory %s: %s", config_path.parent, dir_err)

        logger.info("Atomically updated configuration at %s", config_path)
        return backup_path

    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def apply_recipient_repair(
    config: dict[str, Any],
    recipient: dict[str, Any],
    repair_result: RecipientRepairResult,
    *,
    config_path: str | Path | None = None,
    account_uid: int | str | None = None,
) -> bool:
    """Apply verified username auto-repair to recipient and persist atomically.

    Guarantees:
    - Only applied if repair_result is VERIFIED_USERNAME_CHANGE.
    - Updates only affected recipient's username and nickname/display_name.
    - Preserves existing UID and recipient_uid.
    - Preserves all other recipient fields, video pool, settings, and other recipients.
    - Recalculates canonical conversation_id if account_uid is available.
    - Persists config atomically with timestamped backup if config_path is provided.
    - Never modifies delivery history.
    """
    if repair_result.status != VerificationStatus.VERIFIED_USERNAME_CHANGE:
        return False

    old_username = recipient.get("username")
    new_username = repair_result.returned_username
    verified_uid = repair_result.configured_uid

    if not new_username:
        logger.error("Cannot apply repair: returned_username is empty")
        return False

    repair_timestamp = datetime.now(timezone.utc).isoformat()

    # 1. Update recipient in-memory
    recipient["username"] = new_username
    if repair_result.returned_nickname:
        recipient["name"] = repair_result.returned_nickname
        recipient["display_name"] = repair_result.returned_nickname
    if repair_result.avatar_url:
        recipient["avatar_url"] = repair_result.avatar_url

    # Preserve UIDs
    recipient["uid"] = str(verified_uid)
    recipient["recipient_uid"] = str(verified_uid)

    # Recalculate canonical conversation ID if sender UID is known
    if account_uid is not None:
        try:
            my_uid = int(str(account_uid).strip())
            if my_uid > 0:
                recipient["conversation_id"] = compute_canonical_conversation_id(my_uid, verified_uid)
        except (ValueError, TypeError):
            pass

    # 2. Update recipient entry in config's recipients list
    raw_recipients = config.get("recipients")
    if isinstance(raw_recipients, list):
        target_entry: dict[str, Any] | None = None
        for r in raw_recipients:
            if isinstance(r, dict):
                r_uid = extract_recipient_uid(r)
                if r_uid == verified_uid:
                    target_entry = r
                    break

        if target_entry is not None:
            target_entry["username"] = new_username
            if repair_result.returned_nickname:
                target_entry["name"] = repair_result.returned_nickname
                target_entry["display_name"] = repair_result.returned_nickname
            if repair_result.avatar_url:
                target_entry["avatar_url"] = repair_result.avatar_url
            target_entry["uid"] = str(verified_uid)
            target_entry["recipient_uid"] = str(verified_uid)
            if "conversation_id" in recipient:
                target_entry["conversation_id"] = recipient["conversation_id"]

    logger.info(
        "Auto-repaired recipient UID %s username: '@%s' -> '@%s' (repaired_at=%s)",
        verified_uid,
        old_username,
        new_username,
        repair_timestamp,
    )

    # 3. Persist atomically if path is given
    if config_path is not None:
        try:
            save_config_atomic_with_backup(config, config_path, create_backup=True)
            logger.info("Persisted auto-repaired configuration to %s", config_path)
        except Exception as exc:
            logger.error("Failed to persist auto-repaired config to %s: %s", config_path, exc)
            raise

    return True
