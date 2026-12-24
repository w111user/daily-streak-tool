"""Command and callback query router for Telegram Controller v2."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from daily_streak.cli import configured_recipients, configured_videos
from daily_streak.history import HistoryReadError, RunHistoryStore
from daily_streak.live_observer import (
    LATEST_ATTEMPT_FILENAME,
    OBSERVER_ATTEMPT_PREFIX,
    OBSERVER_VERIFICATION_PREFIX,
    AttemptStore,
)
from daily_streak.lock import RunLock
from daily_streak.paths import get_data_dir
from daily_streak.schedule import schedule_from_config
from daily_streak.state import (
    PAUSE_FILENAME,
    STATE_FILENAME,
    DailyState,
    DailyStateStore,
    PauseStore,
    normalize_username,
)
from daily_streak.telegram.auth import AuthManager, Role
from daily_streak.telegram.backup import BackupManager
from daily_streak.telegram.confirmation import ConfirmationManager
from daily_streak.telegram.health import HealthChecker
from daily_streak.telegram.keyboards import (
    back_to_main_keyboard,
    backup_keyboard,
    main_menu_keyboard,
    pagination_keyboard,
    retry_preview_keyboard,
    run_preview_keyboard,
    scheduler_keyboard,
)
from daily_streak.telegram.logs import LogReader
from daily_streak.telegram.systemd import SystemdAdapter


logger = logging.getLogger(__name__)

ITEMS_PER_PAGE = 5


def escape_telegram_markdown(text: Any) -> str:
    """Escape Telegram Markdown v1 metacharacters so user handles never alter entities."""
    raw = str(text if text is not None else "")
    try:
        from telegram.helpers import escape_markdown

        escaped = escape_markdown(raw, version=1)
        if isinstance(escaped, str):
            return escaped
    except Exception:
        pass
    for ch in ("_", "*", "`", "["):
        raw = raw.replace(ch, f"\\{ch}")
    return raw


def sanitize_telegram_code(text: Any) -> str:
    """Prevent embedded backticks from terminating a Telegram Markdown v1 inline code span."""
    return str(text if text is not None else "").replace("`", "'")


def _extract_valid_smid(record: Mapping[str, Any]) -> str | None:
    """Return a non-empty server_message_id string if present on a history or attempt record."""
    for key in ("server_message_id", "smid"):
        raw = record.get(key)
        if raw is not None:
            val = str(raw).strip()
            if val and val.lower() not in ("none", "null", "0", "false"):
                return val
    reconcil = record.get("reconciliation_result")
    if isinstance(reconcil, Mapping):
        for key in ("server_message_id", "smid"):
            raw = reconcil.get(key)
            if raw is not None:
                val = str(raw).strip()
                if val and val.lower() not in ("none", "null", "0", "false"):
                    return val
    return None


def _is_paused_strict(data_dir: Path) -> bool:
    """Read PauseStore strictly, failing closed if daemon-pause.json is corrupt or unreadable."""
    pause_path = data_dir / PAUSE_FILENAME
    if not os.path.lexists(pause_path):
        return False
    if not pause_path.is_file():
        raise HistoryReadError(f"Pause state path is not a regular file: {pause_path}")
    with pause_path.open("r", encoding="utf-8") as file:
        value = json.load(file)
    if not isinstance(value, Mapping):
        raise HistoryReadError(f"Malformed pause state at {pause_path}: root must be an object")
    return bool(value.get("paused"))


def _load_daily_state_strict_readonly(data_dir: Path, today_date: str, tz_str: str) -> DailyState:
    """Read DailyState strictly without mutating disk; raises on malformed or unreadable state."""
    state_path = data_dir / STATE_FILENAME
    if not os.path.lexists(state_path):
        return DailyState.fresh(today_date, tz_str)
    if not state_path.is_file():
        raise HistoryReadError(f"Daily state path is not a regular file: {state_path}")
    with state_path.open("r", encoding="utf-8") as file:
        value = json.load(file)
    if not isinstance(value, Mapping):
        raise HistoryReadError(f"Daily state root must be a JSON object: {state_path}")
    state = DailyState.from_dict(value)
    if state.date != today_date or state.timezone != tz_str:
        return DailyState.fresh(today_date, tz_str)
    return state


def _extract_strict_recipient_uid(recipient: Mapping[str, Any]) -> str | None:
    """Extract a single consistent positive numeric UID string from a recipient mapping, or None."""
    seen: set[str] = set()
    saw_any_key = False
    for key in ("uid", "recipient_uid", "user_id"):
        raw = recipient.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        saw_any_key = True
        s = str(raw).strip()
        if not s.isdigit() or int(s) <= 0:
            return None
        seen.add(str(int(s)))
    if not saw_any_key or len(seen) != 1:
        return None
    return next(iter(seen))


def _record_date_in_tz(record: Mapping[str, Any], tz_str: str) -> str | None:
    try:
        tz = ZoneInfo(tz_str)
    except Exception:
        tz = timezone.utc
    for key in ("finished_at", "send_action_at", "started_at", "completed_at"):
        ts = record.get(key)
        if isinstance(ts, str) and ts.strip():
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(tz).date().isoformat()
            except Exception:
                continue
    return None


def _attempt_sort_tuple(record: Mapping[str, Any], fallback_name: str) -> tuple[int, float, str]:
    """Build a deterministic chronological sort key across ISO timestamps and filenames."""
    for key in ("finished_at", "send_action_at", "started_at", "completed_at"):
        ts = record.get(key)
        if isinstance(ts, str) and ts.strip():
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return (1, dt.timestamp(), ts)
            except Exception:
                return (0, 0.0, ts)
    return (0, 0.0, fallback_name)


def _attempt_completeness_rank(record: Mapping[str, Any]) -> tuple[int, int]:
    """Prefer finalized attempt records over transient in-progress snapshots when deduplicating."""
    has_finished = 1 if record.get("finished_at") else 0
    st = str(record.get("status") or "").strip().lower()
    is_terminal = 0 if st in ("", "in_progress", "observers_started", "observing") else 1
    return (is_terminal, has_finished)


def _load_attempt_store_snapshot_strict(
    data_dir: Path,
    today_date: str,
    tz_str: str,
) -> dict[str, Any]:
    """Parse and reconcile AttemptStore files strictly once for both /retry and /failed.

    Includes all ``observer_attempt_*.json`` files, ``latest_observer_attempt.json``,
    and ``observer_verification_*.json`` records. Raises on any unreadable or
    malformed authoritative file (fail-closed).
    """
    entries = sorted(data_dir.iterdir(), key=lambda p: p.name)

    verified_attempt_ids: set[str] = set()
    for entry in entries:
        if entry.name.startswith(OBSERVER_VERIFICATION_PREFIX) and entry.name.endswith(".json"):
            if not entry.is_file():
                raise HistoryReadError(f"Corrupt verification entry (not a file): {entry}")
            vdata = json.loads(entry.read_text(encoding="utf-8"))
            if not isinstance(vdata, Mapping):
                raise HistoryReadError(f"Corrupt verification file {entry}: root not an object")
            aid = vdata.get("attempt_id")
            vstatus = str(vdata.get("status") or "").lower()
            vdeliv = str(vdata.get("delivery_status") or "").lower()
            if aid and (
                vstatus in ("verified", "verified_manual", "success")
                or vdeliv in ("verified", "verified_manual")
            ):
                verified_attempt_ids.add(str(aid))

    attempt_store = AttemptStore(data_dir)
    att_unresolved = attempt_store.get_unresolved_recipients(strict=True)
    att_verified_today = attempt_store.get_verified_attempts_for_date(today_date, tz_str, strict=True)

    candidate_files = [
        p for p in entries
        if p.name.startswith(OBSERVER_ATTEMPT_PREFIX) and p.name.endswith(".json")
    ]
    latest_path = data_dir / LATEST_ATTEMPT_FILENAME
    if os.path.lexists(latest_path):
        candidate_files.append(latest_path)

    deduped_by_aid: dict[str, tuple[tuple[int, float, str], dict[str, Any]]] = {}
    for afile in candidate_files:
        if not afile.is_file():
            raise HistoryReadError(f"Attempt entry is not a regular file: {afile}")
        data = json.loads(afile.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise HistoryReadError(f"Corrupt observer attempt file {afile}: root not an object")
        raw_u_chk = data.get("recipient_username")
        if bool(data.get("send_action_reached", False)) and (
            not raw_u_chk or not isinstance(raw_u_chk, str) or not raw_u_chk.strip()
        ):
            raise HistoryReadError(
                f"Corrupt observer attempt file {afile}: missing recipient_username on active send attempt"
            )
        aid = str(data.get("attempt_id") or afile.name)
        sort_tup = _attempt_sort_tuple(data, afile.name)
        existing = deduped_by_aid.get(aid)
        if existing is None or (
            _attempt_completeness_rank(data),
            sort_tup,
        ) > (
            _attempt_completeness_rank(existing[1]),
            existing[0],
        ):
            deduped_by_aid[aid] = (sort_tup, data)

    attempt_records = sorted(deduped_by_aid.values(), key=lambda item: item[0])

    verified_users_today: set[str] = set(att_verified_today.keys())
    verified_uids_today: set[str] = set()
    in_progress_by_user: dict[str, str] = {}
    in_progress_by_uid: dict[str, str] = {}
    unresolved_by_user: dict[str, str] = dict(att_unresolved)
    unresolved_by_uid: dict[str, str] = {}
    smid_users_today: set[str] = set()
    smid_uids_today: dict[str, str] = {}
    smid_latest_by_user: dict[str, str | None] = {}
    smid_latest_by_uid: dict[str, str | None] = {}
    latest_attempt_by_user: dict[str, dict[str, Any]] = {}
    latest_attempt_by_uid: dict[str, dict[str, Any]] = {}
    latest_verified_by_user: dict[str, bool] = {}
    latest_verified_by_uid: dict[str, bool] = {}

    for _, data in attempt_records:
        raw_u = data.get("recipient_username")
        norm_u = normalize_username(raw_u) if isinstance(raw_u, str) and raw_u.strip() else ""
        rec_uid = str(data.get("recipient_uid") or "").strip()
        aid = str(data.get("attempt_id") or "")
        is_dry_run = bool(data.get("is_dry_run", False))
        status_low = str(data.get("status") or "").strip().lower()
        term_low = str(data.get("terminal_delivery_status") or "").strip().lower()
        phase_low = str(data.get("phase") or "").strip().lower()
        send_reached = bool(data.get("send_action_reached", False))
        rec_date = _record_date_in_tz(data, tz_str)
        smid = _extract_valid_smid(data)

        if not is_dry_run:
            if norm_u:
                latest_attempt_by_user[norm_u] = data
            if rec_uid:
                latest_attempt_by_uid[rec_uid] = data

        if aid and aid in verified_attempt_ids:
            if not data.get("is_matrix_experiment"):
                if norm_u:
                    latest_verified_by_user[norm_u] = True
                if rec_uid:
                    latest_verified_by_uid[rec_uid] = True
                if rec_date == today_date:
                    if norm_u:
                        verified_users_today.add(norm_u)
                    if rec_uid:
                        verified_uids_today.add(rec_uid)
            if smid:
                if norm_u:
                    smid_latest_by_user[norm_u] = smid
                if rec_uid:
                    smid_latest_by_uid[rec_uid] = smid
                if rec_date == today_date:
                    if norm_u:
                        smid_users_today.add(norm_u)
                    if rec_uid:
                        smid_uids_today[rec_uid] = smid
            continue

        if not is_dry_run:
            if norm_u:
                latest_verified_by_user[norm_u] = False
            if rec_uid:
                latest_verified_by_uid[rec_uid] = False

        if not is_dry_run and (
            status_low in ("in_progress", "observers_started", "observing")
            or phase_low in ("in_progress", "observers_started", "observing")
        ):
            hold_id = aid or "in_progress"
            if norm_u:
                in_progress_by_user[norm_u] = hold_id
                unresolved_by_user[norm_u] = "in_progress"
            if rec_uid:
                in_progress_by_uid[rec_uid] = hold_id
                unresolved_by_uid[rec_uid] = "in_progress"
        elif status_low in ("unconfirmed", "acknowledged_unconfirmed") or term_low in (
            "unconfirmed",
            "acknowledged_unconfirmed",
        ):
            detail = status_low if status_low in ("unconfirmed", "acknowledged_unconfirmed") else term_low
            if norm_u:
                unresolved_by_user[norm_u] = detail
            if rec_uid:
                unresolved_by_uid[rec_uid] = detail
        elif (
            send_reached
            and not is_dry_run
            and status_low not in ("verified", "verified_manual", "success", "confirmed_not_sent", "skipped")
            and term_low not in ("verified", "verified_manual", "success", "confirmed_not_sent", "skipped")
        ):
            detail = status_low or term_low or "unconfirmed"
            if norm_u:
                unresolved_by_user[norm_u] = detail
            if rec_uid:
                unresolved_by_uid[rec_uid] = detail

        if not data.get("is_matrix_experiment") and (
            status_low in ("verified", "verified_manual", "success")
            or term_low in ("verified", "verified_manual", "success")
        ):
            if norm_u:
                latest_verified_by_user[norm_u] = True
            if rec_uid:
                latest_verified_by_uid[rec_uid] = True
            if rec_date == today_date:
                if norm_u:
                    verified_users_today.add(norm_u)
                if rec_uid:
                    verified_uids_today.add(rec_uid)

        if not is_dry_run:
            if norm_u:
                smid_latest_by_user[norm_u] = smid
            if rec_uid:
                smid_latest_by_uid[rec_uid] = smid
            if smid and rec_date == today_date:
                if norm_u:
                    smid_users_today.add(norm_u)
                if rec_uid:
                    smid_uids_today[rec_uid] = smid

    return {
        "attempt_records": attempt_records,
        "verified_attempt_ids": verified_attempt_ids,
        "att_unresolved": att_unresolved,
        "att_verified_today": att_verified_today,
        "verified_users_today": verified_users_today,
        "verified_uids_today": verified_uids_today,
        "in_progress_by_user": in_progress_by_user,
        "in_progress_by_uid": in_progress_by_uid,
        "unresolved_by_user": unresolved_by_user,
        "unresolved_by_uid": unresolved_by_uid,
        "smid_users_today": smid_users_today,
        "smid_uids_today": smid_uids_today,
        "smid_latest_by_user": smid_latest_by_user,
        "smid_latest_by_uid": smid_latest_by_uid,
        "latest_attempt_by_user": latest_attempt_by_user,
        "latest_attempt_by_uid": latest_attempt_by_uid,
        "latest_verified_by_user": latest_verified_by_user,
        "latest_verified_by_uid": latest_verified_by_uid,
    }


def _inspect_attempt_store_strict(
    data_dir: Path,
    norm_aliases: set[str],
    resolved_uid_str: str | None,
    today_date: str,
    tz_str: str,
) -> dict[str, Any]:
    """Project target-specific AttemptStore reconciliation state from the shared snapshot."""
    snap = _load_attempt_store_snapshot_strict(data_dir, today_date, tz_str)

    in_progress_aid: str | None = None
    unresolved_detail: str | None = None
    verified_uid_today: bool = bool(
        any(alias in snap["verified_users_today"] for alias in norm_aliases)
        or (resolved_uid_str and resolved_uid_str in snap["verified_uids_today"])
    )
    smid_found: str | None = None
    latest_matching_attempt: dict[str, Any] | None = None
    latest_matching_verified: bool = False

    for alias in norm_aliases:
        if alias in snap["in_progress_by_user"]:
            in_progress_aid = snap["in_progress_by_user"][alias]
        if alias in snap["unresolved_by_user"]:
            unresolved_detail = snap["unresolved_by_user"][alias]
        if snap["latest_verified_by_user"].get(alias):
            latest_matching_verified = True

    if resolved_uid_str:
        if resolved_uid_str in snap["in_progress_by_uid"]:
            in_progress_aid = snap["in_progress_by_uid"][resolved_uid_str]
        if resolved_uid_str in snap["unresolved_by_uid"]:
            unresolved_detail = snap["unresolved_by_uid"][resolved_uid_str]
        if snap["latest_verified_by_uid"].get(resolved_uid_str):
            latest_matching_verified = True

    verified_attempt_ids: set[str] = snap["verified_attempt_ids"]
    for _, data in snap["attempt_records"]:
        raw_u = data.get("recipient_username")
        norm_u = normalize_username(raw_u) if isinstance(raw_u, str) and raw_u.strip() else ""
        rec_uid = str(data.get("recipient_uid") or "").strip()
        if not ((norm_u in norm_aliases) or bool(resolved_uid_str and rec_uid and rec_uid == resolved_uid_str)):
            continue
        if not bool(data.get("is_dry_run", False)):
            latest_matching_attempt = data
        smid = _extract_valid_smid(data)
        if smid and _record_date_in_tz(data, tz_str) == today_date and (
            not bool(data.get("is_dry_run", False)) or str(data.get("attempt_id") or "") in verified_attempt_ids
        ):
            smid_found = smid

    if latest_matching_attempt is not None and smid_found is None:
        latest_smid = _extract_valid_smid(latest_matching_attempt)
        if latest_smid:
            smid_found = latest_smid

    return {
        "verified_attempt_ids": verified_attempt_ids,
        "att_unresolved": snap["att_unresolved"],
        "att_verified_today": snap["att_verified_today"],
        "in_progress_aid": in_progress_aid,
        "unresolved_detail": unresolved_detail,
        "verified_uid_today": verified_uid_today,
        "latest_matching_verified": latest_matching_verified,
        "smid_found": smid_found,
        "latest_matching_attempt": latest_matching_attempt,
    }


def validate_retry_target(
    config: Mapping[str, Any],
    username: str,
    *,
    expected_uid: str | int | None = None,
    owned_run_lock_token: str | None = None,
    force: bool = False,
    override_unresolved: bool = False,
    reconciled_daily_state: DailyState | None = None,
    account_name: str | None = None,
    now_provider: Callable[[], datetime] | None = None,
    data_dir_override: Path | None = None,
) -> tuple[bool, str, dict[str, Any] | None, dict[str, Any] | None]:
    """Authoritative, fail-closed retry eligibility validator.

    Supports both pre-lock controller checks (``owned_run_lock_token=None``) and
    post-RunLock sender checks (``owned_run_lock_token=sender.run_lock.token``).
    """
    if force or override_unresolved:
        return (
            False,
            "⛔ *Từ chối thử lại:* Không được phép sử dụng `force` hoặc `override_unresolved` trong luồng retry.",
            None,
            None,
        )

    clean_user = str(username or "").lstrip("@").strip()
    if not clean_user:
        return False, "❌ Thiếu username recipient cần thử lại.", None, None

    data_dir = data_dir_override or get_data_dir(config, account_name=account_name)
    if os.path.lexists(data_dir) and not data_dir.is_dir():
        return (
            False,
            f"⛔ *Từ chối thử lại (Fail-Closed):* Đường dẫn dữ liệu không hợp lệ (`{data_dir}`).",
            None,
            None,
        )
    if data_dir.exists():
        try:
            os.listdir(data_dir)
        except OSError as exc:
            return (
                False,
                f"⛔ *Từ chối thử lại (Fail-Closed):* Không thể đọc thư mục dữ liệu (`{exc}`).",
                None,
                None,
            )

    # 1. Ownership-aware RunLock verification
    run_lock = RunLock(data_dir)
    if owned_run_lock_token is not None:
        tok = str(owned_run_lock_token).strip()
        meta = run_lock.read_metadata()
        if not tok or not run_lock.path.is_file() or meta.get("token") != tok:
            return (
                False,
                "⛔ *Từ chối thử lại:* Tiến trình không nắm giữ khóa gửi hợp lệ (`send.lock`).",
                None,
                None,
            )
    else:
        if run_lock.is_active():
            return (
                False,
                "⚠️ *Không thể thử lại lúc này:* Tiến trình gửi khác đang hoạt động (`send.lock`).",
                None,
                None,
            )

    # 2. Strict PauseStore verification
    try:
        if _is_paused_strict(data_dir):
            return (
                False,
                "⏸ *Hệ thống đang ở trạng thái Tạm dừng (`/pause`).*\nVui lòng gõ `/resume` trước khi thử lại.",
                None,
                None,
            )
    except Exception as exc:
        return (
            False,
            f"⛔ *Từ chối thử lại (Fail-Closed):* Không thể đọc trạng thái tạm dừng an toàn (`{exc}`).",
            None,
            None,
        )

    # 3. Recipient & expected UID binding check (with explicit identity-preserving rename support)
    exp_uid_str: str | None = None
    if expected_uid is not None:
        exp_uid_str = str(expected_uid).strip()
        if not exp_uid_str.isdigit() or int(exp_uid_str) <= 0:
            return (
                False,
                f"⛔ *Từ chối thử lại:* UID kỳ vọng trong xác nhận không hợp lệ (`{exp_uid_str or 'N/A'}`).",
                None,
                None,
            )
        exp_uid_str = str(int(exp_uid_str))

    recipients = configured_recipients(config)
    norm_clean = normalize_username(clean_user)
    safe_clean = sanitize_telegram_code(clean_user)
    user_matches = [
        r for r in recipients if normalize_username(str(r.get("username") or "")) == norm_clean
    ]
    if len(user_matches) > 1:
        return (
            False,
            f"⛔ *Từ chối thử lại:* Có nhiều cấu hình trùng username `@{safe_clean}`.",
            None,
            None,
        )

    matched_rec: dict[str, Any] | None = None
    resolved_uid_str: str | None = None
    current_username: str = clean_user

    if len(user_matches) == 1:
        matched_rec = user_matches[0]
        extracted_uid = _extract_strict_recipient_uid(matched_rec)
        raw_disp_uid = sanitize_telegram_code(
            str(matched_rec.get("uid") or matched_rec.get("recipient_uid") or matched_rec.get("user_id") or "").strip()
        )
        if not extracted_uid:
            return (
                False,
                f"❌ Recipient `@{safe_clean}` có UID không hợp lệ hoặc thiếu UID số trong cấu hình (`{raw_disp_uid or 'N/A'}`).",
                matched_rec,
                None,
            )
        if exp_uid_str is not None and extracted_uid != exp_uid_str:
            return (
                False,
                f"⛔ *Từ chối thử lại:* UID của recipient `@{safe_clean}` đã thay đổi (`{extracted_uid}` != `{exp_uid_str}`).",
                matched_rec,
                None,
            )
        if exp_uid_str is not None:
            uid_holders = [r for r in recipients if _extract_strict_recipient_uid(r) == exp_uid_str]
            if len(uid_holders) != 1:
                return (
                    False,
                    f"⛔ *Từ chối thử lại:* UID `{exp_uid_str}` bị trùng lặp hoặc không nhất quán trong cấu hình.",
                    matched_rec,
                    None,
                )
        resolved_uid_str = extracted_uid
        current_username = str(matched_rec.get("username") or clean_user).strip().lstrip("@")
    elif exp_uid_str is not None:
        # Username not found under preview handle: allow ONLY explicit identity-preserving rename with identical UID
        uid_matches = [r for r in recipients if _extract_strict_recipient_uid(r) == exp_uid_str]
        if not uid_matches:
            return (
                False,
                f"❌ Không tìm thấy recipient `@{safe_clean}` trong danh sách cấu hình.",
                None,
                None,
            )
        if len(uid_matches) > 1:
            return (
                False,
                f"⛔ *Từ chối thử lại:* Có nhiều recipient trùng UID `{exp_uid_str}` trong cấu hình.",
                None,
                None,
            )
        matched_rec = uid_matches[0]
        renamed_user = str(matched_rec.get("username") or "").strip().lstrip("@")
        if not renamed_user:
            return (
                False,
                f"❌ Recipient mang UID `{exp_uid_str}` thiếu username hợp lệ trong cấu hình.",
                matched_rec,
                None,
            )
        resolved_uid_str = exp_uid_str
        current_username = renamed_user
    else:
        return (
            False,
            f"❌ Không tìm thấy recipient `@{safe_clean}` trong danh sách cấu hình.",
            None,
            None,
        )

    # 4. Authoritative State, AttemptStore, Reconciliation, and History checks (Fail-Closed)
    if not data_dir.exists() or not data_dir.is_dir():
        return (
            False,
            f"⛔ *Từ chối thử lại (Fail-Closed):* Không tìm thấy thư mục dữ liệu trạng thái (`{data_dir}`).",
            matched_rec,
            None,
        )

    # 4a. Fail closed if unconfirmed resolution store is corrupt or closed unknown for today
    from daily_streak.unconfirmed_resolution import (
        UnconfirmedResolutionStore,
        UnconfirmedStoreError,
    )

    try:
        res_store = UnconfirmedResolutionStore(data_dir)
        sched_tmp = schedule_from_config(config)
        now_tmp = (now_provider() if now_provider else datetime.now(timezone.utc))
        local_tmp = (
            now_tmp.astimezone(sched_tmp.timezone)
            if now_tmp.tzinfo
            else now_tmp.replace(tzinfo=timezone.utc).astimezone(sched_tmp.timezone)
        )
        if res_store.is_closed_unknown_for_date(
            recipient_username=current_username,
            recipient_uid=resolved_uid_str,
            logical_date=local_tmp.strftime("%Y-%m-%d"),
            strict=True,
        ):
            return (
                False,
                f"⛔ *Từ chối thử lại:* Recipient `@{sanitize_telegram_code(current_username)}` đã được đóng thủ công (`MANUALLY_CLOSED_UNKNOWN`) cho chu kỳ `{local_tmp.strftime('%Y-%m-%d')}`.",
                matched_rec,
                None,
            )
    except UnconfirmedStoreError as exc:
        return (
            False,
            f"⛔ *Từ chối thử lại (Fail-Closed):* Dữ liệu resolution UNCONFIRMED bị lỗi (`{sanitize_telegram_code(exc)}`).",
            matched_rec,
            None,
        )

    norm_aliases = {normalize_username(clean_user), normalize_username(current_username)}
    norm_aliases.discard("")

    now_fn = now_provider or (lambda: datetime.now(timezone.utc))
    try:
        schedule = schedule_from_config(config)
        tz_str = str(schedule.timezone)
        now_dt = now_fn()
        local_now = (
            now_dt.astimezone(schedule.timezone)
            if now_dt.tzinfo
            else now_dt.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
        )
        today_date = local_now.date().isoformat()

        disk_daily_state = _load_daily_state_strict_readonly(data_dir, today_date, tz_str)
        history_store = RunHistoryStore(data_dir)
        records = history_store.load(strict=True)
        hist_unresolved = history_store.get_all_unresolved_recipients(strict=True)
        hist_verified_today = history_store.get_verified_recipients_for_date(today_date, tz_str, strict=True)
        att_info = _inspect_attempt_store_strict(
            data_dir,
            norm_aliases=norm_aliases,
            resolved_uid_str=resolved_uid_str,
            today_date=today_date,
            tz_str=tz_str,
        )
    except Exception as exc:
        logger.warning("Retry eligibility storage inspection failed closed for @%s: %s", current_username, exc)
        return (
            False,
            f"⛔ *Từ chối thử lại (Fail-Closed):* Dữ liệu trạng thái hoặc lịch sử bị lỗi/không đọc được (`{sanitize_telegram_code(exc)}`).",
            matched_rec,
            None,
        )

    safe_cur_user = sanitize_telegram_code(current_username)

    # 4a. Direct DailyState completion check
    for alias in norm_aliases:
        if disk_daily_state.is_completed(alias):
            return (
                False,
                f"✅ Recipient `@{safe_cur_user}` đã được gửi thành công trong ngày hôm nay (`{today_date}`). Không được gửi lại.",
                matched_rec,
                None,
            )

    # Locate latest result in history.jsonl across username aliases or matching UID,
    # and check if any today's history record for this UID/alias was verified or has SMID.
    latest_res: dict[str, Any] | None = None
    hist_uid_verified_today = False
    hist_smid_today: str | None = None

    for run in records:
        if not isinstance(run, Mapping):
            continue
        run_date = _record_date_in_tz(run, tz_str)
        results_list = run.get("results", [])
        if not isinstance(results_list, list):
            continue
        for res in results_list:
            if not isinstance(res, dict):
                continue
            res_u = normalize_username(str(res.get("username") or ""))
            res_uid = str(res.get("recipient_uid") or "").strip()
            if res_u in norm_aliases or (resolved_uid_str and res_uid and res_uid == resolved_uid_str):
                latest_res = res
                res_smid = _extract_valid_smid(res)
                if res_smid and run_date == today_date:
                    hist_smid_today = res_smid
                st_low = str(res.get("status") or "").lower()
                deliv_low = str(res.get("delivery_status") or "").lower()
                if run_date == today_date and (
                    st_low == "success" or deliv_low in ("verified", "verified_manual")
                ):
                    hist_uid_verified_today = True

    # 4b. Check verified server_message_id (in latest_res, today's history, or AttemptStore)
    smid = (
        (_extract_valid_smid(latest_res) if latest_res else None)
        or hist_smid_today
        or att_info["smid_found"]
    )
    if smid:
        return (
            False,
            f"⛔ *Từ chối thử lại:* Recipient `@{safe_cur_user}` đã có `server_message_id` (`{sanitize_telegram_code(smid)}`) ghi nhận gửi thành công từ máy chủ.",
            matched_rec,
            latest_res,
        )

    # 4c. Check reconciled DailyState / verified deliveries in RunHistoryStore or AttemptStore
    att_verified_today = att_info["att_verified_today"]
    latest_res_aid = str(latest_res.get("attempt_id") or "").strip() if latest_res else ""
    latest_res_manually_verified = bool(
        (latest_res_aid and latest_res_aid in att_info["verified_attempt_ids"])
        or att_info["latest_matching_verified"]
    )
    reconciled_completed = bool(
        att_info["verified_uid_today"]
        or hist_uid_verified_today
        or latest_res_manually_verified
        or any(alias in hist_verified_today for alias in norm_aliases)
        or any(alias in att_verified_today for alias in norm_aliases)
        or (
            reconciled_daily_state is not None
            and any(reconciled_daily_state.is_completed(alias) for alias in norm_aliases)
        )
    )
    if reconciled_completed:
        return (
            False,
            f"✅ Recipient `@{safe_cur_user}` đã được gửi thành công trong ngày hôm nay (`{today_date}`). Không được gửi lại.",
            matched_rec,
            latest_res,
        )

    # 4d. Reject IN_PROGRESS attempts in AttemptStore
    if att_info["in_progress_aid"]:
        return (
            False,
            f"⛔ *Từ chối thử lại:* Recipient `@{safe_cur_user}` đang có lượt gửi `IN_PROGRESS` chưa hoàn tất đối soát (`{sanitize_telegram_code(att_info['in_progress_aid'])}`).",
            matched_rec,
            latest_res,
        )

    # 4e. Reject any UNCONFIRMED / ACKNOWLEDGED_UNCONFIRMED / unresolved hold across HistoryStore & AttemptStore
    att_unresolved = att_info["att_unresolved"]
    delivery_st = str(latest_res.get("delivery_status") or "").strip().lower() if latest_res else ""
    status = str(latest_res.get("status") or "").strip().lower() if latest_res else ""

    has_unresolved_hold = bool(
        att_info["unresolved_detail"]
        or any(alias in hist_unresolved for alias in norm_aliases)
        or any(alias in att_unresolved for alias in norm_aliases)
        or delivery_st in ("unconfirmed", "acknowledged_unconfirmed")
        or status == "unconfirmed"
    )
    if has_unresolved_hold:
        return (
            False,
            f"⛔ *Từ chối thử lại:* Trạng thái gửi gần nhất của `@{safe_cur_user}` là *Chưa xác nhận (unconfirmed)* hoặc chưa hoàn tất đối soát.\n"
            "Để đảm bảo an toàn không gửi trùng lặp link, hệ thống từ chối tự động thử lại tin nhắn chưa xác nhận.",
            matched_rec,
            latest_res,
        )

    if not latest_res:
        return (
            False,
            f"ℹ️ Không tìm thấy lượt gửi nào trước đó của `@{safe_cur_user}` trong lịch sử gần đây để thử lại.",
            matched_rec,
            None,
        )

    # 4f. Core Invariant: ONLY genuine failed + confirmed_not_sent (never skipped!) is retryable
    if (
        status != "failed"
        or delivery_st != "confirmed_not_sent"
        or bool(latest_res.get("is_dry_run", False))
    ):
        raw_deliv = sanitize_telegram_code(latest_res.get("delivery_status") or "N/A")
        raw_status = sanitize_telegram_code(latest_res.get("status") or "N/A")
        return (
            False,
            f"⛔ *Từ chối thử lại:* Recipient `@{safe_cur_user}` không ở trạng thái an toàn để gửi lại (`status=failed`, `delivery_status=confirmed_not_sent`).\n"
            f"Trạng thái ghi nhận gần nhất: delivery=`{raw_deliv}`, status=`{raw_status}`.",
            matched_rec,
            latest_res,
        )

    return True, "", matched_rec, latest_res


class TelegramRouter:
    """Dispatches commands and callback queries with role enforcement and screen formatting."""

    def __init__(
        self,
        config: Mapping[str, Any],
        config_path: Path,
        auth_manager: AuthManager,
        systemd_adapter: SystemdAdapter,
        confirmation_manager: ConfirmationManager,
        health_checker: HealthChecker,
        log_reader: LogReader,
        backup_manager: BackupManager,
        *,
        account_name: str | None = None,
        now_provider: Callable[[], datetime] | None = None,
        execute_send_callback: Callable[[int | str, str | None, Any | None], Any] | None = None,
        refresh_streaks_callback: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.auth_manager = auth_manager
        self.systemd_adapter = systemd_adapter
        self.confirmation_manager = confirmation_manager
        self.health_checker = health_checker
        self.log_reader = log_reader
        self.backup_manager = backup_manager
        self.account_name = account_name
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.execute_send_callback = execute_send_callback
        self.refresh_streaks_callback = refresh_streaks_callback
        self.active_cancellation_token: Any | None = None

    def _get_data_dir(self) -> Path:
        return get_data_dir(self.config, account_name=self.account_name)

    # -------------------------------------------------------------------------
    # Screen Renderers
    # -------------------------------------------------------------------------

    async def render_main_menu(
        self,
        role: Role = Role.OWNER,
        *,
        pilot_read_only: bool = False,
    ) -> tuple[str, Any]:
        """Main navigation dashboard filtered by caller RBAC role and pilot mode."""
        if pilot_read_only:
            text = (
                "🤖 *Daily Streak Tool — Telegram Control Center v2*\n\n"
                "🔒 *Chế độ:* `PRODUCTION — READ-ONLY PILOT`\n"
                "Chỉ các tính năng tra cứu an toàn (chỉ đọc) được mở trong giai đoạn pilot:\n"
                "• *Dashboard*: Trạng thái tổng quan, timer & tiến độ hôm nay\n"
                "• *Recipient & Video Pool*: Danh sách tài khoản nhận và kho video\n"
                "• *Lịch sử & Sức khỏe*: Kết quả các lượt chạy và chẩn đoán hệ thống"
            )
            return text, main_menu_keyboard(role=Role.VIEWER)

        if role < Role.OPERATOR:
            text = (
                "🤖 *Daily Streak Tool — Telegram Control Center v2*\n\n"
                "Chế độ xem chỉ đọc (`VIEWER`) — chọn một mục bên dưới để tra cứu:\n"
                "• *Dashboard*: Trạng thái tổng quan, tiến độ & runtime\n"
                "• *Recipient*: Danh sách tài khoản nhận streak\n"
                "• *Video Pool*: Danh sách video trong kho\n"
                "• *Lịch sử & Sức khỏe*: Lịch sử chạy và chẩn đoán hệ thống"
            )
            return text, main_menu_keyboard(role=role)

        if role < Role.OWNER:
            text = (
                "🤖 *Daily Streak Tool — Telegram Control Center v2*\n\n"
                "Chọn một mục bên dưới hoặc gõ lệnh để vận hành hệ thống (`OPERATOR`):\n"
                "• *Dashboard*: Trạng thái tổng quan, tiến độ & runtime\n"
                "• *Gửi thủ công*: Khởi chạy gửi video hôm nay\n"
                "• *Recipient*: Danh sách tài khoản nhận streak\n"
                "• *Lỗi gửi & Xem log*: Tra cứu lỗi gửi và nhật ký hệ thống"
            )
            return text, main_menu_keyboard(role=role)

        text = (
            "🤖 *Daily Streak Tool — Telegram Control Center v2*\n\n"
            "Chọn một mục bên dưới hoặc gõ lệnh để quản lý hệ thống:\n"
            "• *Dashboard*: Trạng thái tổng quan, tiến độ & runtime\n"
            "• *Scheduler*: Quản lý systemd timer và tạm dừng\n"
            "• *Gửi thủ công*: Khởi chạy gửi video hôm nay\n"
            "• *Recipient*: Danh sách tài khoản nhận streak\n"
            "• *Lỗi gửi*: Xem chi tiết các lỗi gửi gần nhất"
        )
        return text, main_menu_keyboard(role=role)

    async def render_dashboard(self) -> tuple[str, Any]:
        """Render /status comprehensive dashboard."""
        data_dir = self._get_data_dir()
        schedule = schedule_from_config(self.config)
        now_dt = self.now_provider()
        local_now = (
            now_dt.astimezone(schedule.timezone)
            if now_dt.tzinfo
            else now_dt.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
        )
        today_date = local_now.date().isoformat()
        daily_state = DailyStateStore(data_dir).load(today_date, str(schedule.timezone))

        recipients = configured_recipients(self.config)
        total_recipients = len(recipients)
        completed_recipients = sum(
            1
            for r in recipients
            if isinstance(r.get("username"), str) and daily_state.is_completed(r["username"])
        )
        videos = configured_videos(self.config)

        run_lock = RunLock(data_dir)
        is_send_active = run_lock.is_active()
        pause_store = PauseStore(data_dir)
        is_paused = pause_store.is_paused()

        # Systemd status
        timer_st = await self.systemd_adapter.get_timer_status()
        service_st = await self.systemd_adapter.get_service_status()

        # History latest
        try:
            records = RunHistoryStore(data_dir).load(limit=1)
        except Exception as exc:
            logger.warning("Could not load history for dashboard: %s", exc)
            records = []
        last_run = records[-1] if records else None
        last_line = ""
        if isinstance(last_run, dict):
            finished_at = last_run.get("finished_at") or last_run.get("completed_at") or "N/A"
            succ = last_run.get("success", last_run.get("success_count", 0))
            fail = last_run.get("failed", last_run.get("failed_count", 0))
            last_line = f"\n• *Lượt gần nhất:* `{finished_at}` (thành công: {succ}, thất bại: {fail})"

        engine_name = self.config.get("engine", {}).get("mode", "rust_wss")
        account_line = f"• *Tài khoản:* `{self.account_name}`\n" if self.account_name else ""
        controller_pid = getattr(self.health_checker, "controller_pid", None) or os.getpid()

        text = (
            "📊 *Bảng điều khiển (Operational Dashboard)*\n\n"
            f"{account_line}"
            f"• *Telegram Controller:* PID `{controller_pid}` (Active)\n"
            f"• *Delivery Engine:* `{engine_name}`\n"
            f"• *Systemd Timer:* `{'Active' if timer_st.get('is_active') else 'Inactive'}` "
            f"(`{timer_st.get('enabled_state')}`)\n"
            f"• *Sender Service:* `{service_st.get('active_state')}` (kết quả: `{service_st.get('result')}`)\n"
            f"• *Tiến độ hôm nay ({today_date}):* `{completed_recipients}/{total_recipients}` hoàn tất\n"
            f"• *Kho video:* `{len(videos)}` video khả dụng\n"
            f"• *Lịch tự động:* `{schedule.time_text}` ({schedule.timezone})\n"
            f"• *Kích hoạt kế tiếp:* `{timer_st.get('next_trigger', 'N/A')}`\n"
            f"• *Khóa gửi (`send.lock`):* `{'Đang chạy' if is_send_active else 'Rảnh'}`\n"
            f"• *Tạm dừng (`daemon-pause`):* `{'ĐANG TẠM DỪNG' if is_paused else 'Không'}`"
            f"{last_line}"
        )
        return text, back_to_main_keyboard()

    async def render_scheduler(self, role: Role = Role.OWNER) -> tuple[str, Any]:
        """Render /scheduler control menu."""
        timer_st = await self.systemd_adapter.get_timer_status()
        service_st = await self.systemd_adapter.get_service_status()
        pause_store = PauseStore(self._get_data_dir())
        is_paused = pause_store.is_paused()

        timer_active = timer_st.get("is_active", False)
        text = (
            "⏰ *Quản lý Scheduler & Lịch chạy tự động*\n\n"
            f"• *Timer (`daily-streak.timer`):* `{'Đang bật (Active)' if timer_active else 'Đã tắt (Inactive)'}`\n"
            f"• *Trạng thái nạp:* `{timer_st.get('enabled_state', 'unknown')}`\n"
            f"• *Lần chạy kế tiếp:* `{timer_st.get('next_trigger', 'N/A')}`\n"
            f"• *Lần kích hoạt trước:* `{timer_st.get('last_trigger', 'N/A')}`\n"
            f"• *Trạng thái tạm dừng (`/pause`):* `{'TẠM DỪNG (PAUSED)' if is_paused else 'Bình thường'}`\n\n"
            "_Sử dụng các nút bên dưới để bật/tắt timer hoặc tạm dừng lịch gửi._"
        )
        return text, scheduler_keyboard(
            timer_active=timer_active,
            is_paused=is_paused,
            can_stop=(role >= Role.OWNER),
        )

    async def render_run_preview(
        self,
        user_id: int,
        chat_id: str | int,
        message_id: int | None = None,
    ) -> tuple[str, Any]:
        """Render Step 1 (Preview) for /run command."""
        data_dir = self._get_data_dir()
        run_lock = RunLock(data_dir)
        if run_lock.is_active():
            text = (
                "⚠️ *Không thể bắt đầu gửi link:* Một tiến trình gửi khác đang hoạt động (`send.lock`).\n"
                "Vui lòng đợi lượt gửi hiện tại kết thúc."
            )
            return text, back_to_main_keyboard()

        pause_store = PauseStore(data_dir)
        if pause_store.is_paused():
            text = (
                "⏸ *Hệ thống đang ở trạng thái Tạm dừng (`/pause`).*\n"
                "Vui lòng gõ `/resume` hoặc bỏ tạm dừng trước khi bắt đầu gửi thủ công."
            )
            return text, back_to_main_keyboard()

        schedule = schedule_from_config(self.config)
        now_dt = self.now_provider()
        local_now = (
            now_dt.astimezone(schedule.timezone)
            if now_dt.tzinfo
            else now_dt.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
        )
        today_date = local_now.date().isoformat()
        daily_state = DailyStateStore(data_dir).load(today_date, str(schedule.timezone))

        recipients = configured_recipients(self.config)
        total = len(recipients)
        completed = sum(
            1 for r in recipients
            if isinstance(r.get("username"), str) and daily_state.is_completed(r["username"])
        )
        unresolved = sum(
            1 for r in recipients
            if not (r.get("uid") or r.get("recipient_uid")) or r.get("unresolved")
        )
        pending = total - completed
        videos = configured_videos(self.config)

        conf = self.confirmation_manager.create(
            action="run",
            user_id=user_id,
            chat_id=chat_id,
            message_id=message_id,
        )

        text = (
            "⚠️ *Xác nhận khởi chạy gửi link TikTok thủ công*\n\n"
            f"• *Ngày gửi:* `{today_date}`\n"
            f"• *Tổng số recipient:* `{total}`\n"
            f"• *Đã hoàn tất hôm nay:* `{completed}`\n"
            f"• *Cần gửi tiếp:* `{pending}` tài khoản\n"
            f"• *Chưa định danh (unresolved):* `{unresolved}` tài khoản\n"
            f"• *Kho video khả dụng:* `{len(videos)}` video\n\n"
            "⏳ *Yêu cầu xác nhận sẽ hết hạn sau 60 giây.*"
        )
        return text, run_preview_keyboard(conf.token)

    def check_retry_eligibility(
        self,
        username: str,
        *,
        expected_uid: str | int | None = None,
        owned_run_lock_token: str | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None, dict[str, Any] | None]:
        """Check all authoritative retry invariants for a recipient.

        Returns:
            (eligible, message_or_reason, matched_recipient, latest_result)
        """
        return validate_retry_target(
            self.config,
            username,
            expected_uid=expected_uid,
            owned_run_lock_token=owned_run_lock_token,
            account_name=self.account_name,
            now_provider=self.now_provider,
            data_dir_override=self._get_data_dir(),
        )

    async def render_retry_preview(
        self,
        username: str,
        user_id: int,
        chat_id: str | int,
        message_id: int | None = None,
    ) -> tuple[str, Any]:
        """Render preview and confirmation for single recipient retry."""
        clean_user = username.lstrip("@").strip()
        eligible, err_msg, matched_rec, latest_res = self.check_retry_eligibility(clean_user)
        if not eligible or not matched_rec or not latest_res:
            return err_msg, back_to_main_keyboard()

        uid = _extract_strict_recipient_uid(matched_rec)
        if not uid:
            return (
                f"❌ Recipient `@{sanitize_telegram_code(clean_user)}` có UID không hợp lệ hoặc thiếu UID số trong cấu hình.",
                back_to_main_keyboard(),
            )
        canonical_target = str(matched_rec.get("username") or clean_user).strip().lstrip("@")

        conf = self.confirmation_manager.create(
            action="retry",
            user_id=user_id,
            chat_id=chat_id,
            target=canonical_target,
            message_id=message_id,
            metadata={
                "expected_uid": uid,
                "preview_username": canonical_target,
            },
        )

        err_msg = sanitize_telegram_code(latest_res.get("error_message") or "Lỗi không xác định")
        disp_name = sanitize_telegram_code(matched_rec.get("name", canonical_target))
        escaped_header_target = escape_telegram_markdown(canonical_target)

        text = (
            f"🔄 *Xác nhận thử lại gửi tin nhắn cho @{escaped_header_target}*\n\n"
            f"• *Tên recipient:* `{disp_name}`\n"
            f"• *UID:* `{uid}`\n"
            f"• *Lỗi ghi nhận trước đó:* `{err_msg}`\n"
            f"• *Trạng thái:* `confirmed_not_sent` (an toàn để thử lại)\n\n"
            "⏳ *Yêu cầu xác nhận sẽ hết hạn sau 60 giây.*"
        )
        return text, retry_preview_keyboard(conf.token)

    async def render_recipients(self, page: int = 1) -> tuple[str, Any]:
        """Render paginated recipient listing."""
        recipients = configured_recipients(self.config)
        if not recipients:
            return "👥 Không có recipient nào được cấu hình.", back_to_main_keyboard()

        data_dir = self._get_data_dir()
        schedule = schedule_from_config(self.config)
        now_dt = self.now_provider()
        local_now = (
            now_dt.astimezone(schedule.timezone)
            if now_dt.tzinfo
            else now_dt.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
        )
        today_date = local_now.date().isoformat()
        daily_state = DailyStateStore(data_dir).load(today_date, str(schedule.timezone))

        total_pages = (len(recipients) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        cur_page = max(1, min(page, total_pages))
        start_idx = (cur_page - 1) * ITEMS_PER_PAGE
        page_items = recipients[start_idx : start_idx + ITEMS_PER_PAGE]

        lines = [f"👥 *Danh sách Recipient (Trang {cur_page}/{total_pages})*\n"]
        for r in page_items:
            name = escape_telegram_markdown(r.get("name") or "Unnamed")
            username = r.get("username") or "N/A"
            uid = sanitize_telegram_code(r.get("uid") or r.get("recipient_uid") or "N/A")
            completed = daily_state.is_completed(username) if username != "N/A" else False
            status_tag = "✅ Đã gửi" if completed else "⏳ Chưa gửi"
            lines.append(
                f"• *{name}* (`@{sanitize_telegram_code(username)}`)\n  UID: `{uid}` | Trạng thái: {status_tag}"
            )

        keyboard = pagination_keyboard(cur_page, total_pages, "recipients")
        return "\n".join(lines), keyboard

    async def render_videos(self, page: int = 1) -> tuple[str, Any]:
        """Render paginated video pool listing with canonical ID and health status."""
        from daily_streak.video_health import (
            VideoHealthManager,
            VideoHealthStoreError,
            resolve_canonical_video_id,
        )

        videos = configured_videos(self.config)
        if not videos:
            return "🎬 Kho video đang trống. Vui lòng thêm video vào cấu hình.", back_to_main_keyboard()

        health_by_cid: dict[str, dict[str, Any]] = {}
        health_by_url: dict[str, dict[str, Any]] = {}
        health_corrupt = False
        try:
            summary = VideoHealthManager(self._get_data_dir(), now_provider=self.now_provider).get_summary(videos)
            for item in summary.get("videos", []):
                cid_key = str(item.get("canonical_video_id") or "")
                if cid_key:
                    health_by_cid[cid_key] = item
                item_url = str(item.get("url") or "").strip().rstrip("/")
                if item_url:
                    health_by_url[item_url] = item
                for curl in item.get("configured_urls") or []:
                    clean_curl = str(curl or "").strip().rstrip("/")
                    if clean_curl:
                        health_by_url[clean_curl] = item
        except VideoHealthStoreError:
            health_corrupt = True

        icons = {
            "HEALTHY": "✅",
            "SUSPECT": "⚠️",
            "QUARANTINED": "⛔",
            "RECOVERING": "🔄",
        }

        total_pages = (len(videos) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        cur_page = max(1, min(page, total_pages))
        start_idx = (cur_page - 1) * ITEMS_PER_PAGE
        page_items = videos[start_idx : start_idx + ITEMS_PER_PAGE]

        lines = [f"🎬 *Kho Video TikTok (Trang {cur_page}/{total_pages})*\n"]
        if health_corrupt:
            lines.append("⚠️ _Tệp `video-health.json` bị lỗi định dạng (fail-safe: hiển thị UNKNOWN)._\n")
        for idx, v in enumerate(page_items, start=start_idx + 1):
            url = str(v)
            cid = resolve_canonical_video_id(url)
            info = health_by_url.get(url.strip().rstrip("/")) or health_by_cid.get(cid)
            if health_corrupt or info is None:
                badge = "❔ `UNKNOWN`" if health_corrupt else "✅ `HEALTHY`"
                lines.append(f"{idx}. {badge} — `{url}`")
            else:
                st = str(info.get("state", "HEALTHY"))
                display_cid = str(info.get("canonical_video_id") or cid)
                icon = icons.get(st, "•")
                last_ok = info.get("last_success_at") or "chưa có"
                last_err = info.get("last_failure_at") or "không"
                lines.append(
                    f"{idx}. {icon} `{st}` (ID: `{sanitize_telegram_code(display_cid)}`)\n"
                    f"   `{url}`\n"
                    f"   Thành công cuối: `{sanitize_telegram_code(last_ok)}` | Lỗi cuối: `{sanitize_telegram_code(last_err)}`"
                )

        keyboard = pagination_keyboard(cur_page, total_pages, "videos")
        return "\n".join(lines), keyboard

    async def render_video_health(self, role: Role = Role.VIEWER) -> tuple[str, Any]:
        """Render /video-health summary with optional Owner-only reset buttons."""
        from daily_streak.telegram.keyboards import video_health_keyboard
        from daily_streak.video_health import VideoHealthManager, VideoHealthStoreError

        videos = configured_videos(self.config)
        try:
            summary = VideoHealthManager(self._get_data_dir(), now_provider=self.now_provider).get_summary(videos)
        except VideoHealthStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái Video Health (fail-safe)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )

        counts = summary["counts"]
        lines = [
            "🩺 *Tổng quan Sức khỏe Video (Video Health Monitor)*\n",
            f"• *Tổng video (canonical):* `{summary['total']}`",
            f"• ✅ *HEALTHY:* `{counts.get('HEALTHY', 0)}`",
            f"• ⚠️ *SUSPECT:* `{counts.get('SUSPECT', 0)}`",
            f"• ⛔ *QUARANTINED:* `{counts.get('QUARANTINED', 0)}`",
            f"• 🔄 *RECOVERING:* `{counts.get('RECOVERING', 0)}`",
        ]

        resettable_ids: list[str] = []
        items = summary.get("videos", [])
        if items:
            lines.append("\n*Chi tiết:*")
            for item in items:
                st = str(item.get("state", "HEALTHY"))
                cid = str(item.get("canonical_video_id", ""))
                if st in ("SUSPECT", "QUARANTINED", "RECOVERING") and cid:
                    resettable_ids.append(cid)
                reason = item.get("quarantine_reason") or item.get("last_error_fingerprint") or "-"
                lines.append(
                    f"• `{sanitize_telegram_code(cid)}` — `{st}` (ok={item.get('verified_successes', 0)}, err={item.get('consecutive_video_errors', 0)}, note=`{sanitize_telegram_code(str(reason)[:60])}`)"
                )

        recent = summary.get("recent_events", [])[-5:]
        if recent:
            lines.append("\n*Chuyển đổi gần nhất:*")
            for ev in reversed(recent):
                lines.append(
                    f"• `{sanitize_telegram_code(str(ev.get('timestamp', ''))[:19])}` `{sanitize_telegram_code(ev.get('canonical_video_id', ''))}`: "
                    f"`{ev.get('from_state')}` → `{ev.get('to_state')}` (`{sanitize_telegram_code(ev.get('event_type', ''))}`)"
                )

        markup = video_health_keyboard(resettable_ids, can_reset=(role >= Role.OWNER and bool(resettable_ids)))
        return "\n".join(lines), markup

    async def render_unconfirmed_list(self, page: int = 1, page_size: int = 5) -> tuple[str, Any]:
        """Render paginated list of active UNCONFIRMED delivery holds."""
        from daily_streak.telegram.keyboards import unconfirmed_list_keyboard
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedStoreError,
            list_active_unconfirmed,
        )

        try:
            active = list_active_unconfirmed(self._get_data_dir(), strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái UNCONFIRMED (Fail-Closed)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )

        if not active:
            return (
                "✅ *Danh sách UNCONFIRMED*\n\n"
                "Không có delivery hold `UNCONFIRMED` nào đang mở.\n"
                "_(Lưu ý: `confirmed_not_sent` được theo dõi riêng trong `/failed`.)_",
                back_to_main_keyboard(),
            )

        total = len(active)
        total_pages = max(1, (total + page_size - 1) // page_size)
        cur_page = max(1, min(int(page), total_pages))
        start = (cur_page - 1) * page_size
        slice_items = active[start : start + page_size]

        lines = [
            f"⚠️ *Danh sách UNCONFIRMED (Trang {cur_page}/{total_pages} — Tổng: {total})*",
            "_Trạng thái `UNCONFIRMED` là chưa rõ kết quả gửi (KHÁC `confirmed_not_sent`). Không tự động retry._\n",
        ]
        for idx, att in enumerate(slice_items, start=start + 1):
            aid = sanitize_telegram_code(str(getattr(att, "attempt_id", "")))
            uname = sanitize_telegram_code(str(getattr(att, "recipient_username", "") or "unknown"))
            uid = sanitize_telegram_code(str(getattr(att, "recipient_uid", "") or "N/A"))
            ts = sanitize_telegram_code(str(getattr(att, "finished_at", None) or getattr(att, "started_at", "") or "N/A")[:19])
            cls_name = sanitize_telegram_code(str(getattr(att, "error_classification", None) or "UNCLASSIFIED"))
            err = sanitize_telegram_code(str(getattr(att, "error_message", None) or getattr(att, "status", "UNCONFIRMED"))[:80])
            lines.append(
                f"{idx}. `@{uname}` (UID: `{uid}`)\n"
                f"   • Attempt: `{aid}`\n"
                f"   • Thời gian: `{ts}` | Loại: `{cls_name}`\n"
                f"   • Lý do: `{err}`"
            )
        lines.append("\nXem chi tiết: `/unconfirmed <attempt_id>` | Thống kê: `/unconfirmed stats`")
        return "\n".join(lines), unconfirmed_list_keyboard(cur_page, total_pages)

    async def render_unconfirmed_detail(
        self,
        attempt_id: str,
        *,
        reconciliation_note: str | None = None,
    ) -> tuple[str, Any]:
        """Render detailed information for one UNCONFIRMED attempt."""
        from daily_streak.live_observer import AttemptStore
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedResolutionStore,
            UnconfirmedStoreError,
            is_attempt_unconfirmed,
        )

        clean_id = str(attempt_id or "").strip()
        if not clean_id:
            return "❌ Thiếu `attempt_id`.", back_to_main_keyboard()

        data_dir = self._get_data_dir()
        att = AttemptStore(data_dir).load(clean_id)
        if att is None:
            return f"❌ Không tìm thấy attempt `{sanitize_telegram_code(clean_id)}`.", back_to_main_keyboard()

        try:
            rec = UnconfirmedResolutionStore(data_dir).get(clean_id, strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái resolution (Fail-Closed)*\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )

        status_label = "UNCONFIRMED" if is_attempt_unconfirmed(att) else str(getattr(att, "status", "UNKNOWN")).upper()
        disp_label = rec.disposition.value if rec else "ACTIVE_HOLD"
        recon_text = reconciliation_note or (rec.reconciliation_evidence if rec and rec.reconciliation_evidence else "Chưa có bằng chứng đối soát DM trực tiếp.")
        lines = [
            f"🔎 *Chi tiết Attempt `{sanitize_telegram_code(clean_id)}`*\n",
            f"• *Trạng thái gốc (bất biến):* `{sanitize_telegram_code(status_label)}`",
            f"• *Disposition hiện tại:* `{sanitize_telegram_code(disp_label)}`",
            f"• *Recipient:* `@{sanitize_telegram_code(str(att.recipient_username or 'unknown'))}`",
            f"• *Stable UID:* `{sanitize_telegram_code(str(att.recipient_uid or 'N/A'))}`",
            f"• *Video ID:* `{sanitize_telegram_code(str(att.canonical_video_id or 'N/A'))}`",
            f"• *Thời gian:* `{sanitize_telegram_code(str(att.finished_at or att.started_at or 'N/A'))}`",
            f"• *Phân loại lỗi:* `{sanitize_telegram_code(str(att.error_classification or 'UNCLASSIFIED'))}`",
            f"• *Ghi chú:* `{sanitize_telegram_code(str(att.error_message or '-')[:120])}`",
            f"• *Đối soát DM:* `{sanitize_telegram_code(str(recon_text)[:120])}`",
        ]
        if rec and rec.new_attempt_id:
            lines.append(f"• *Attempt retry liên kết:* `{sanitize_telegram_code(rec.new_attempt_id)}`")
        if rec and rec.retry_auth_consumed:
            lines.append("• *Quyền retry 1 lần:* `ĐÃ SỬ DỤNG` (không cho phép retry tự động)")
        lines.append("\n_Lưu ý: Không tìm thấy tin nhắn trong lịch sử DM KHÔNG chứng minh chưa gửi._")
        return "\n".join(lines), back_to_main_keyboard()

    async def render_unconfirmed_stats(self) -> tuple[str, Any]:
        """Render aggregated UNCONFIRMED statistics by error classification and age."""
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedStoreError,
            compute_unconfirmed_stats,
            list_active_unconfirmed,
        )

        try:
            active = list_active_unconfirmed(self._get_data_dir(), strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái UNCONFIRMED (Fail-Closed)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )

        stats = compute_unconfirmed_stats(active, now=self.now_provider())
        lines = [
            "📊 *Thống kê UNCONFIRMED*\n",
            f"• *Tổng hold đang hoạt động:* `{stats['total']}`",
            "\n*Theo phân loại lỗi:*",
        ]
        if stats["by_classification"]:
            for cls_name, count in stats["by_classification"].items():
                lines.append(f"• `{sanitize_telegram_code(cls_name)}`: `{count}`")
        else:
            lines.append("• Không có.")
        age = stats["by_age"]
        lines.extend([
            "\n*Theo tuổi:*",
            f"• `< 24h`: `{age['<24h']}`",
            f"• `24h – 72h`: `{age['24h-72h']}`",
            f"• `> 72h`: `{age['>72h']}`",
            f"• `Không rõ`: `{age['unknown']}`",
        ])
        return "\n".join(lines), back_to_main_keyboard()

    async def render_unconfirmed_resolve(self, attempt_id: str) -> tuple[str, Any]:
        """Render Owner-only resolution panel for one UNCONFIRMED attempt."""
        from daily_streak.telegram.keyboards import unconfirmed_resolve_keyboard
        from daily_streak.unconfirmed_resolution import (
            RESOLVED_DISPOSITIONS,
            UnconfirmedResolutionStore,
            UnconfirmedStoreError,
        )
        from daily_streak.live_observer import AttemptStore

        clean_id = str(attempt_id or "").strip()
        text, _ = await self.render_unconfirmed_detail(clean_id)
        data_dir = self._get_data_dir()
        att = AttemptStore(data_dir).load(clean_id)
        if att is None:
            return text, back_to_main_keyboard()
        try:
            rec = UnconfirmedResolutionStore(data_dir).get(clean_id, strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái resolution (Fail-Closed)*\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )
        if rec is not None and rec.disposition in RESOLVED_DISPOSITIONS:
            return (
                f"{text}\n\nℹ️ Attempt này đã được xử lý (`{rec.disposition.value}`).",
                back_to_main_keyboard(),
            )
        return (
            f"{text}\n\n*Chọn hành động xử lý (Chỉ dành cho Owner):*",
            unconfirmed_resolve_keyboard(clean_id),
        )

    async def render_unconfirmed_manage_menu(self) -> tuple[str, Any]:
        """Render top-level UNCONFIRMED management menu (individual, video group, ALL)."""
        from daily_streak.telegram.keyboards import unconfirmed_manage_menu_keyboard
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedStoreError,
            list_active_unconfirmed,
        )

        try:
            active = list_active_unconfirmed(self._get_data_dir(), strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái UNCONFIRMED (Fail-Closed)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )
        lines = [
            "🛠 *UNCONFIRMED MANAGEMENT*\n",
            f"• *Tổng hold đang mở (mọi trang):* `{len(active)}`",
            "",
            "1. Individual attempts — Xem & xử lý từng attempt",
            "2. Group by video — Gom nhóm theo canonical Video ID",
            "3. ALL UNCONFIRMED — Xử lý toàn bộ (cảnh báo & xác nhận 2 bước)",
            "\n_Không hỗ trợ bulk retry. `AUTHORIZE ONE RETRY` chỉ dành cho từng attempt riêng lẻ._",
        ]
        return "\n".join(lines), unconfirmed_manage_menu_keyboard()

    async def render_unconfirmed_video_groups(self) -> tuple[str, Any]:
        """Render UNCONFIRMED grouped across ALL pages by canonical video identity."""
        from daily_streak.telegram.keyboards import unconfirmed_video_groups_keyboard
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedStoreError,
            group_active_unconfirmed_by_video,
        )

        try:
            groups = group_active_unconfirmed_by_video(self._get_data_dir(), strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái UNCONFIRMED (Fail-Closed)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )
        if not groups:
            return (
                "✅ *UNCONFIRMED BY VIDEO*\n\nKhông có hold `UNCONFIRMED` nào đang mở.",
                back_to_main_keyboard(),
            )
        total = sum(len(g.attempt_ids) for g in groups)
        lines = [
            f"🎬 *UNCONFIRMED BY VIDEO* (Tổng: `{total}` attempts)\n",
        ]
        for grp in groups:
            rec_count = len(grp.recipient_uids)
            lines.append(
                f"• *{sanitize_telegram_code(grp.display_label)}* — `{len(grp.attempt_ids)}` attempts (`{rec_count}` recipients)"
            )
        return "\n".join(lines), unconfirmed_video_groups_keyboard(groups)

    async def render_unconfirmed_group_detail(
        self,
        group_key: str,
        *,
        role: Role = Role.VIEWER,
    ) -> tuple[str, Any]:
        """Render details and Owner actions for one video group."""
        from daily_streak.telegram.keyboards import unconfirmed_group_detail_keyboard
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedStoreError,
            group_active_unconfirmed_by_video,
        )

        clean_key = str(group_key or "").strip()
        try:
            groups = group_active_unconfirmed_by_video(self._get_data_dir(), strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái UNCONFIRMED (Fail-Closed)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )
        target = next((g for g in groups if g.group_key == clean_key), None)
        if target is None:
            return (
                f"ℹ️ Nhóm video `{sanitize_telegram_code(clean_key)}` không còn attempt `UNCONFIRMED` nào.",
                unconfirmed_group_detail_keyboard(clean_key, can_mutate=False),
            )
        lines = [
            f"🎬 *Chi tiết Nhóm: {sanitize_telegram_code(target.display_label)}*\n",
            f"• *Canonical ID:* `{sanitize_telegram_code(target.canonical_video_id or 'UNKNOWN')}`",
        ]
        if target.video_urls:
            lines.append(f"• *URL:* `{sanitize_telegram_code(target.video_urls[0])}`")
        lines.extend([
            f"• *Số attempt UNCONFIRMED:* `{len(target.attempt_ids)}`",
            f"• *Số recipient bị ảnh hưởng:* `{len(target.recipient_uids)}`",
            "\n*Danh sách Attempt (tối đa 10 đầu):*",
        ])
        for att in target.attempts[:10]:
            aid = sanitize_telegram_code(str(getattr(att, "attempt_id", "")))
            ts = sanitize_telegram_code(str(getattr(att, "finished_at", None) or getattr(att, "started_at", "") or "N/A")[:19])
            reason = sanitize_telegram_code(str(getattr(att, "error_classification", None) or getattr(att, "error_message", None) or "UNCONFIRMED")[:60])
            lines.append(f"• `{aid}` (`{ts}`) — `{reason}`")
        if len(target.attempts) > 10:
            lines.append(f"_… và {len(target.attempts) - 10} attempt khác (xem VIEW ATTEMPTS)._")
        if target.excluded_reasons:
            lines.append("\n*Đã loại trừ:* " + ", ".join(sanitize_telegram_code(r) for r in target.excluded_reasons))
        lines.append("\n_Lưu ý: Không hỗ trợ bulk retry cho nhóm video._")
        return "\n".join(lines), unconfirmed_group_detail_keyboard(target.group_key, can_mutate=(role >= Role.OWNER))

    async def render_unconfirmed_group_attempts(
        self,
        group_key: str,
        page: int = 1,
        page_size: int = 5,
    ) -> tuple[str, Any]:
        """Render paginated attempt list inside a single video group."""
        from daily_streak.telegram.keyboards import unconfirmed_group_attempts_keyboard
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedStoreError,
            group_active_unconfirmed_by_video,
        )

        clean_key = str(group_key or "").strip()
        try:
            groups = group_active_unconfirmed_by_video(self._get_data_dir(), strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái UNCONFIRMED (Fail-Closed)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )
        target = next((g for g in groups if g.group_key == clean_key), None)
        if target is None or not target.attempts:
            return (
                f"ℹ️ Nhóm video `{sanitize_telegram_code(clean_key)}` không còn attempt `UNCONFIRMED`.",
                unconfirmed_group_attempts_keyboard(clean_key, 1, 1),
            )
        total = len(target.attempts)
        total_pages = max(1, (total + page_size - 1) // page_size)
        cur_page = max(1, min(int(page), total_pages))
        start = (cur_page - 1) * page_size
        slice_items = target.attempts[start : start + page_size]
        lines = [
            f"📋 *{sanitize_telegram_code(target.display_label)} (Trang {cur_page}/{total_pages} — Tổng: {total})*\n"
        ]
        for idx, att in enumerate(slice_items, start=start + 1):
            aid = sanitize_telegram_code(str(getattr(att, "attempt_id", "")))
            uname = sanitize_telegram_code(str(getattr(att, "recipient_username", "") or "unknown"))
            uid = sanitize_telegram_code(str(getattr(att, "recipient_uid", "") or "N/A"))
            ts = sanitize_telegram_code(str(getattr(att, "finished_at", None) or getattr(att, "started_at", "") or "N/A")[:19])
            lines.append(f"{idx}. `@{uname}` (UID: `{uid}`) — `{aid}` (`{ts}`)")
        return "\n".join(lines), unconfirmed_group_attempts_keyboard(target.group_key, cur_page, total_pages)

    async def render_unconfirmed_all_preview(
        self,
        *,
        token: str | None = None,
        role: Role = Role.VIEWER,
    ) -> tuple[str, Any]:
        """Render read-only warning preview covering ALL UNCONFIRMED attempts across every page."""
        from daily_streak.telegram.keyboards import unconfirmed_all_preview_keyboard
        from daily_streak.unconfirmed_resolution import (
            UnconfirmedStoreError,
            group_active_unconfirmed_by_video,
        )

        try:
            groups = group_active_unconfirmed_by_video(self._get_data_dir(), strict=True)
        except UnconfirmedStoreError as exc:
            return (
                "⛔ *Lỗi đọc trạng thái UNCONFIRMED (Fail-Closed)*\n\n"
                f"`{sanitize_telegram_code(exc)}`",
                back_to_main_keyboard(),
            )
        total = sum(len(g.attempt_ids) for g in groups)
        if total == 0:
            return (
                "✅ *ALL UNCONFIRMED*\n\nKhông có hold `UNCONFIRMED` nào đang mở.",
                unconfirmed_all_preview_keyboard(None, can_mutate=False),
            )
        lines = [
            "⚠️ *WARNING — BULK UNCONFIRMED ACTION*\n",
            "You are about to manage *ALL UNCONFIRMED* attempts.",
            f"\n*Total affected attempts:* `{total}`",
        ]
        for grp in groups:
            lines.append(f"• {sanitize_telegram_code(grp.display_label)}: `{len(grp.attempt_ids)}`")
        lines.extend([
            "\nThis operation covers *ALL pages*.",
            "\n*Important:*",
            "• `UNCONFIRMED` does not prove delivery or non-delivery.",
            "• Closing an attempt does not mean it was successfully sent.",
            "• Closing an attempt does not mean it failed to send.",
            "• Bulk closure does not authorize another send.",
            "• The original attempt history will be preserved.",
            "\nOnly the Owner can confirm this operation.",
        ])
        return "\n".join(lines), unconfirmed_all_preview_keyboard(token, can_mutate=(role >= Role.OWNER))

    async def render_failed(self) -> tuple[str, Any]:
        """Render grouped failed deliveries inspection with authoritative state filtering."""
        data_dir = self._get_data_dir()
        if not data_dir.exists() or not data_dir.is_dir():
            return (
                "⚠️ *Báo cáo Lỗi gửi Gần nhất (Failed Deliveries)*\n\n"
                "⛔ Không thể đọc thư mục dữ liệu trạng thái để phân loại lỗi gửi.",
                back_to_main_keyboard(),
            )

        schedule = schedule_from_config(self.config)
        tz_str = str(schedule.timezone)
        now_dt = self.now_provider()
        local_now = (
            now_dt.astimezone(schedule.timezone)
            if now_dt.tzinfo
            else now_dt.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
        )
        today_date = local_now.date().isoformat()

        try:
            daily_state = _load_daily_state_strict_readonly(data_dir, today_date, tz_str)
            history_store = RunHistoryStore(data_dir)
            all_records = history_store.load(strict=True)
            hist_unresolved = history_store.get_all_unresolved_recipients(strict=True)
            hist_verified_today = history_store.get_verified_recipients_for_date(today_date, tz_str, strict=True)
            att_snap = _load_attempt_store_snapshot_strict(data_dir, today_date, tz_str)
        except Exception as exc:
            logger.warning("Failed deliveries inspection aborted due to corrupt/unreadable state: %s", exc)
            return (
                "⚠️ *Báo cáo Lỗi gửi Gần nhất (Failed Deliveries)*\n\n"
                f"⛔ Không thể xác minh dữ liệu trạng thái/lịch sử an toàn (`{sanitize_telegram_code(exc)}`).",
                back_to_main_keyboard(),
            )

        verified_attempt_ids: set[str] = att_snap["verified_attempt_ids"]
        completed_today: set[str] = set(daily_state.recipients.keys())
        completed_today.update(hist_verified_today.keys())
        completed_today.update(att_snap["verified_users_today"])
        completed_uids_today: set[str] = set(att_snap["verified_uids_today"])

        unresolved_users: dict[str, str] = {}
        unresolved_users.update(hist_unresolved)
        unresolved_users.update(att_snap["unresolved_by_user"])
        unresolved_uids: dict[str, str] = dict(att_snap["unresolved_by_uid"])

        smid_users_today: set[str] = att_snap["smid_users_today"]
        smid_uids_today: dict[str, str] = att_snap["smid_uids_today"]
        smid_latest_by_user: dict[str, str | None] = att_snap["smid_latest_by_user"]
        smid_latest_by_uid: dict[str, str | None] = att_snap["smid_latest_by_uid"]
        latest_verified_by_user: dict[str, bool] = att_snap["latest_verified_by_user"]
        latest_verified_by_uid: dict[str, bool] = att_snap["latest_verified_by_uid"]

        records = all_records[-20:] if all_records else []

        confirmed_not_sent: list[str] = []
        unconfirmed: list[str] = []
        identity_mismatch: list[str] = []
        network_preflight: list[str] = []
        other_failures: list[str] = []

        seen_users: set[str] = set()
        for run in reversed(records):
            for res in run.get("results", []):
                if not isinstance(res, dict):
                    continue
                raw_user = str(res.get("username") or "").strip().lstrip("@")
                norm_user = normalize_username(raw_user) if raw_user else ""
                res_uid = str(res.get("recipient_uid") or "").strip()
                res_aid = str(res.get("attempt_id") or "").strip()
                user_key = norm_user or str(res.get("recipient_name") or "unknown")
                if user_key in seen_users:
                    continue

                status = str(res.get("status") or "").strip().lower()
                delivery_st = str(res.get("delivery_status") or "").strip().lower()
                err = str(res.get("error_message") or "")
                reached = bool(res.get("send_action_reached", False))
                disp_user = sanitize_telegram_code(raw_user or user_key)
                safe_err = sanitize_telegram_code(err[:60])

                # 1. Unresolved / unconfirmed hold ALWAYS takes precedence over a later SKIPPED or failed record
                hold_state = unresolved_users.get(norm_user) if norm_user else None
                if hold_state is None and res_uid:
                    hold_state = unresolved_uids.get(res_uid)
                if hold_state is not None:
                    seen_users.add(user_key)
                    desc_err = safe_err if status != "skipped" else f"Đang giữ khóa an toàn ({hold_state}): {safe_err}"
                    unconfirmed.append(f"`@{disp_user}` (send\\_reached: {reached or True}) — `{desc_err}`")
                    continue

                # 2. Already completed today, verified via verification record, or succeeded on latest outcome is NEVER failed
                is_verified_override = bool(
                    (res_aid and res_aid in verified_attempt_ids)
                    or (norm_user and latest_verified_by_user.get(norm_user))
                    or (res_uid and latest_verified_by_uid.get(res_uid))
                )
                if (
                    is_verified_override
                    or (norm_user and norm_user in completed_today)
                    or (res_uid and res_uid in completed_uids_today)
                    or status == "success"
                    or delivery_st in ("verified", "verified_manual")
                ):
                    seen_users.add(user_key)
                    continue

                # 3. SKIPPED entries are NEVER retryable failures; skip them without marking retryable
                if status == "skipped" or bool(res.get("is_dry_run", False)):
                    seen_users.add(user_key)
                    continue

                seen_users.add(user_key)
                item_desc = f"`@{disp_user}` (send\\_reached: {reached}) — `{safe_err}`"

                has_smid = bool(
                    _extract_valid_smid(res)
                    or (norm_user and norm_user in smid_users_today)
                    or (res_uid and res_uid in smid_uids_today)
                    or (norm_user and smid_latest_by_user.get(norm_user))
                    or (res_uid and smid_latest_by_uid.get(res_uid))
                )

                if delivery_st in ("unconfirmed", "acknowledged_unconfirmed") or status == "unconfirmed":
                    unconfirmed.append(item_desc)
                elif status == "failed" and delivery_st == "confirmed_not_sent" and not has_smid:
                    confirmed_not_sent.append(item_desc)
                elif status == "failed" and ("identity" in err.lower() or "uid" in err.lower()):
                    identity_mismatch.append(item_desc)
                elif status == "failed" and (
                    "network" in err.lower() or "timeout" in err.lower() or "preflight" in err.lower()
                ):
                    network_preflight.append(item_desc)
                elif status == "failed":
                    other_failures.append(item_desc)

        # Surface recipients present only in AttemptStore (including latest_observer_attempt.json only)
        for norm_u, hold_state in sorted(unresolved_users.items()):
            if norm_u not in seen_users:
                seen_users.add(norm_u)
                safe_u = sanitize_telegram_code(norm_u)
                safe_hold = sanitize_telegram_code(hold_state)
                unconfirmed.append(f"`@{safe_u}` (send\\_reached: True) — `AttemptStore hold ({safe_hold})`")

        for norm_u, adata in sorted(att_snap["latest_attempt_by_user"].items()):
            if norm_u in seen_users or norm_u in completed_today or latest_verified_by_user.get(norm_u):
                continue
            ast = str(adata.get("status") or "").strip().lower()
            aterm = str(adata.get("terminal_delivery_status") or "").strip().lower()
            if ast in ("skipped", "verified", "verified_manual", "success") or aterm in (
                "skipped",
                "verified",
                "verified_manual",
                "success",
            ):
                continue
            seen_users.add(norm_u)
            safe_u = sanitize_telegram_code(norm_u)
            aerr = sanitize_telegram_code(
                str(adata.get("error_message") or adata.get("failure_reason") or aterm or ast or "failed")[:60]
            )
            areached = bool(adata.get("send_action_reached", False))
            other_failures.append(
                f"`@{safe_u}` (send\\_reached: {areached}) — `AttemptStore ({aerr})`"
            )

        lines = ["⚠️ *Báo cáo Lỗi gửi Gần nhất (Failed Deliveries)*\n"]

        if confirmed_not_sent:
            lines.append("📌 *Chắc chắn chưa gửi (Confirmed Not Sent)* — _Có thể retry:_")
            for item in confirmed_not_sent:
                lines.append(f"• {item}")
            lines.append("")

        if unconfirmed:
            lines.append("⛔ *Chưa xác nhận (Unconfirmed)* — _Không được tự động retry:_")
            for item in unconfirmed:
                lines.append(f"• {item}")
            lines.append("")

        if identity_mismatch:
            lines.append("🔒 *Lệch định danh UID / Username:*")
            for item in identity_mismatch:
                lines.append(f"• {item}")
            lines.append("")

        if network_preflight:
            lines.append("🌐 *Lỗi mạng / Preflight kiểm tra ban đầu:*")
            for item in network_preflight:
                lines.append(f"• {item}")
            lines.append("")

        if other_failures:
            lines.append("❌ *Lỗi khác (Không đủ điều kiện tự động retry):*")
            for item in other_failures:
                lines.append(f"• {item}")
            lines.append("")

        if not (confirmed_not_sent or unconfirmed or identity_mismatch or network_preflight or other_failures):
            lines.append("✅ Không ghi nhận recipient nào bị lỗi trong các lượt gửi gần nhất.")
        else:
            lines.append("\n_Để thử lại một recipient an toàn, gõ lệnh:_ `/retry @username`")

        return "\n".join(lines), back_to_main_keyboard()

    async def render_history(self, page: int = 1) -> tuple[str, Any]:
        """Render paginated execution history."""
        data_dir = self._get_data_dir()
        history_store = RunHistoryStore(data_dir)
        records = history_store.load(limit=50)

        if not records:
            return "📜 Chưa có dữ liệu lịch sử chạy nào được ghi nhận.", back_to_main_keyboard()

        reversed_records = list(reversed(records))
        total_pages = (len(reversed_records) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        cur_page = max(1, min(page, total_pages))
        start_idx = (cur_page - 1) * ITEMS_PER_PAGE
        page_items = reversed_records[start_idx : start_idx + ITEMS_PER_PAGE]

        lines = [f"📜 *Lịch sử Thực thi (Trang {cur_page}/{total_pages})*\n"]
        for run in page_items:
            completed_at = run.get("finished_at") or run.get("completed_at") or run.get("started_at") or "N/A"
            dur = run.get("elapsed_seconds", run.get("duration_seconds", 0.0))
            dur_text = f"{dur:.1f}s" if isinstance(dur, (int, float)) else "N/A"
            succ = run.get("success", run.get("success_count", 0))
            fail = run.get("failed", run.get("failed_count", 0))
            unconf = run.get("unconfirmed", run.get("unconfirmed_count", 0))
            skip = run.get("skipped", run.get("skipped_count", 0))
            trigger = run.get("trigger", "batch")
            op_id = str(run.get("operation_id") or "").strip()
            outcome = str(run.get("outcome") or "").strip()
            meta_suffix = ""
            if outcome:
                meta_suffix += f" • `{sanitize_telegram_code(outcome)}`"
            if op_id:
                meta_suffix += f" • ID: `{sanitize_telegram_code(op_id)}`"
            lines.append(
                f"• `{completed_at}` `[{trigger}]` ({dur_text}){meta_suffix}\n"
                f"  ✅ Thành công: {succ} | ❌ Lỗi: {fail} | ⚠️ Chưa rõ: {unconf} | ⏭ Bỏ qua: {skip}"
            )

        keyboard = pagination_keyboard(cur_page, total_pages, "history")
        return "\n".join(lines), keyboard

    async def render_logs(self, page: int = 1, limit: int = 25) -> tuple[str, Any]:
        """Render bounded, secret-redacted logs."""
        log_lines = self.log_reader.read_tail(limit=limit)
        text = self.log_reader.format_for_telegram(log_lines)
        return text, back_to_main_keyboard()

    async def render_health(self) -> tuple[str, Any]:
        """Render /health comprehensive diagnostics."""
        report = await self.health_checker.check()
        return report.to_markdown(), back_to_main_keyboard()

    async def render_backup(self, user_id: int, chat_id: str | int) -> tuple[str, Any]:
        """Render /backup management menu."""
        backups = self.backup_manager.list_backups()
        lines = ["💾 *Quản lý Sao lưu Dữ liệu (Backup)*\n"]

        if backups:
            lines.append("Các bản sao lưu hiện có:")
            for b in backups[:5]:
                size_kb = b["size_bytes"] / 1024
                lines.append(f"• `{b['filename']}` ({size_kb:.1f} KB) — `{b['modified_at']}`")
        else:
            lines.append("_(Chưa có bản sao lưu nào trong thư mục backups/)_")

        conf = self.confirmation_manager.create(
            action="backup",
            user_id=user_id,
            chat_id=chat_id,
        )
        lines.append("\nNhấn nút bên dưới để tạo bản sao lưu atomic mới ngay lập tức:")
        return "\n".join(lines), backup_keyboard(conf.token)

    async def render_version(self) -> tuple[str, Any]:
        """Render /version information."""
        import platform
        import sys

        engine_name = sanitize_telegram_code(self.config.get("engine", {}).get("mode", "rust_wss"))
        cfg_resolved = sanitize_telegram_code(self.config_path.resolve())
        py_ver = sanitize_telegram_code(sys.version.split()[0])
        os_desc = sanitize_telegram_code(f"{platform.system()} {platform.release()}")
        arch_desc = sanitize_telegram_code(platform.machine())
        acc_desc = sanitize_telegram_code(self.account_name or "default")
        text = (
            "ℹ️ *Thông tin Phiên bản Hệ thống*\n\n"
            "• *Ứng dụng:* `Daily Streak Tool v2.4.0rc1 (Telegram Controller v2)`\n"
            f"• *Đường dẫn cấu hình:* `{cfg_resolved}`\n"
            f"• *Delivery Engine:* `{engine_name}`\n"
            f"• *Python Version:* `{py_ver}`\n"
            f"• *Hệ điều hành:* `{os_desc}`\n"
            f"• *Kiến trúc CPU:* `{arch_desc}`\n"
            f"• *Tài khoản hoạt động:* `{acc_desc}`"
        )
        return text, back_to_main_keyboard()

    async def render_help(
        self,
        role: Role = Role.OWNER,
        *,
        pilot_read_only: bool = False,
    ) -> tuple[str, Any]:
        """Render /help user reference tailored to the caller's RBAC role and pilot policy."""
        effective_role = Role.VIEWER if pilot_read_only else role
        lines = [
            "❓ *Hướng dẫn Sử dụng Telegram Remote Controller v2*\n",
        ]
        if pilot_read_only:
            lines.append("🔒 *Chế độ hiện tại:* `PRODUCTION — READ-ONLY PILOT` _(các thao tác gửi/scheduler tạm khóa)_\n")
        lines.extend([
            "*Lệnh xem thông tin (Read-Only):*",
            "• `/start` / `/menu` — Mở Menu tương tác dạng nút bấm",
            "• `/status` — Dashboard tổng quan hệ thống",
            "• `/health` — Kiểm tra sức khỏe các thành phần",
            "• `/history` — Xem lịch sử các lượt gửi gần nhất",
            "• `/last` — Kết quả lượt gửi gần nhất",
            "• `/recipients` — Xem danh sách tài khoản nhận",
            "• `/videos` — Danh sách video trong kho & trạng thái sức khỏe",
            "• `/video-health` — Tổng quan sức khỏe video & lịch sử chuyển đổi",
            "• `/unconfirmed` — Danh sách hold UNCONFIRMED (`stats`, `manage`, `groups`, `all`, `<attempt_id>`)",
            "• `/failed` — Xem danh sách các recipient bị lỗi",
            "• `/streaks` — Xem trạng thái streak TikTok đã lưu",
            "• `/next` — Lịch gửi tự động kế tiếp",
            "• `/version` — Thông tin phiên bản",
            "• `/login <mật_khẩu>` — Xác thực phiên Operator (chỉ trong chat riêng)",
            "• `/session` — Xem trạng thái phiên & quyền hạn hiện tại",
            "• `/logout` — Đăng xuất phiên Operator hiện tại",
            "• `/whoami` — Xem User ID, Chat ID và quyền hạn của bạn",
        ])
        if effective_role >= Role.OPERATOR:
            lines.extend([
                "\n*Lệnh vận hành (Operator & Owner):*",
                "• `/run` — Khởi chạy gửi link thủ công (xác nhận 60s)",
                "• `/run-details <operation_id>` — Xem chi tiết kết quả/lý do bỏ qua từng người nhận",
                "• `/cancel-run` — Dừng an toàn lượt gửi đang diễn ra",
                "• `/retry @username` — Thử lại cho một recipient bị lỗi",
                "• `/pause` — Tạm dừng gửi tự động",
                "• `/resume` — Tiếp tục gửi tự động",
                "• `/scheduler-start` — Bật `daily-streak.timer`",
                "• `/logs` — Xem nhật ký hệ thống gần nhất",
            ])
        if effective_role >= Role.OWNER:
            lines.extend([
                "\n*Lệnh quản trị (Chỉ dành cho Owner):*",
                "• `/owners` — Xem danh sách Owner đã cấu hình",
                "• `/add-owner <user_id>` — Thêm Owner mới (xác nhận 2 bước)",
                "• `/remove-owner <user_id>` — Gỡ Owner (bảo vệ Owner cuối cùng)",
                "• `/unconfirmed resolve <attempt_id>` — Xử lý hold UNCONFIRMED (Reconcile / Đóng / Retry 1 lần)",
                "• `/unconfirmed manage` — Quản lý hàng loạt theo nhóm video hoặc ALL (xác nhận 2 bước, không bulk retry)",
                "• `/stop` — Tắt `daily-streak.timer`",
                "• `/backup` — Tạo bản sao lưu cấu hình & dữ liệu",
            ])
        return "\n".join(lines), back_to_main_keyboard()

    # -------------------------------------------------------------------------
    # Actions & Mutations
    # -------------------------------------------------------------------------

    async def execute_pause(self) -> str:
        """Pause automated batches durably."""
        pause_store = PauseStore(self._get_data_dir())
        pause_store.pause(reason="telegram_operator")
        return (
            "⏸ *Đã kích hoạt tạm dừng gửi tự động (`daemon-pause.json`).*\n\n"
            "Các lượt chạy theo lịch timer sẽ tự động bị bỏ qua cho đến khi bạn gõ `/resume`."
        )

    async def execute_resume(self) -> str:
        """Clear durable pause."""
        pause_store = PauseStore(self._get_data_dir())
        was_paused = pause_store.resume()
        status_msg = "Trước đó hệ thống không ở trạng thái tạm dừng." if not was_paused else "Đã hủy tạm dừng thành công."
        return f"▶️ *Đã tiếp tục gửi tự động.*\n\n{status_msg}"

    async def execute_stop_timer(self) -> str:
        """Stop systemd timer."""
        success, msg = await self.systemd_adapter.stop_timer()
        if success:
            return f"🛑 *Đã dừng `daily-streak.timer` thành công:*\n`{msg}`"
        return f"❌ *Không thể dừng timer:*\n`{msg}`"

    async def execute_start_timer(self) -> str:
        """Start systemd timer."""
        success, msg = await self.systemd_adapter.start_timer()
        if success:
            return f"✅ *Đã bật `daily-streak.timer` thành công:*\n`{msg}`"
        return f"❌ *Không thể bật timer:*\n`{msg}`"

    async def execute_cancel_run(self) -> str:
        """Signal safe cancellation to in-flight sender batch."""
        if self.active_cancellation_token is not None:
            self.active_cancellation_token.set()
            return (
                "🛑 *Đã gửi yêu cầu hủy lượt gửi!*\n\n"
                "Tiến trình đang cho phép recipient hiện tại hoàn tất an toàn để tránh tin nhắn chưa rõ trạng thái. "
                "Các recipient tiếp theo sẽ không được gửi."
            )
        data_dir = self._get_data_dir()
        run_lock = RunLock(data_dir)
        if not run_lock.is_active():
            return "ℹ️ Hiện tại không có lượt gửi link nào đang hoạt động để hủy."
        return "⚠️ Không tìm thấy cancellation token của controller. Tiến trình có thể do tiến trình độc lập khác khởi chạy."

    async def execute_backup_now(self) -> str:
        """Execute atomic backup creation."""
        res = self.backup_manager.create_backup()
        kb_size = res["size_bytes"] / 1024
        return (
            "💾 *Tạo bản sao lưu thành công!*\n\n"
            f"• *Tập tin:* `{res['filename']}`\n"
            f"• *Kích thước:* `{kb_size:.1f} KB`\n"
            f"• *SHA-256:* `{res['sha256']}`\n"
            f"• *Thời gian:* `{res['created_at']}`"
        )
