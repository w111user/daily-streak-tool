"""Interactive inline keyboard layouts and navigation map builders for Telegram Controller v2."""

from __future__ import annotations

from typing import Any

from daily_streak.telegram.auth import Role


try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:  # Fallback when running in environments without python-telegram-bot
    class InlineKeyboardButton:  # type: ignore[no-redef]
        def __init__(self, text: str, callback_data: str) -> None:
            self.text = text
            self.callback_data = callback_data

    class InlineKeyboardMarkup:  # type: ignore[no-redef]
        def __init__(self, inline_keyboard: list[list[Any]]) -> None:
            self.inline_keyboard = inline_keyboard


_MENU_ITEMS: tuple[tuple[str, str, Role], ...] = (
    ("📊 Dashboard", "menu:dashboard", Role.VIEWER),
    ("⏰ Scheduler", "menu:scheduler", Role.OPERATOR),
    ("🚀 Gửi thủ công", "menu:run_preview", Role.OPERATOR),
    ("👥 Recipient", "menu:recipients:1", Role.VIEWER),
    ("🎬 Video Pool", "menu:videos:1", Role.VIEWER),
    ("⚠️ Lỗi gửi", "menu:failed", Role.VIEWER),
    ("📜 Lịch sử", "menu:history:1", Role.VIEWER),
    ("📝 Xem log", "menu:logs:1", Role.OPERATOR),
    ("🩺 Sức khỏe", "menu:health", Role.VIEWER),
    ("💾 Sao lưu", "menu:backup", Role.OWNER),
    ("ℹ️ Phiên bản", "menu:version", Role.VIEWER),
    ("❓ Trợ giúp", "menu:help", Role.VIEWER),
)


def main_menu_keyboard(role: Role = Role.OWNER) -> Any:
    """Build a role-filtered navigation menu exposing only permitted destinations."""
    if role < Role.VIEWER:
        return InlineKeyboardMarkup([])

    permitted = [
        InlineKeyboardButton(label, callback_data=cb_data)
        for label, cb_data, min_role in _MENU_ITEMS
        if role >= min_role
    ]
    keyboard: list[list[Any]] = [
        permitted[idx : idx + 2] for idx in range(0, len(permitted), 2)
    ]
    return InlineKeyboardMarkup(keyboard)


def back_to_main_keyboard() -> Any:
    """Single 'Back to Main Menu' button."""
    keyboard = [
        [InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")]
    ]
    return InlineKeyboardMarkup(keyboard)


def pagination_keyboard(
    current_page: int,
    total_pages: int,
    prefix: str,
    *,
    back_target: str = "main",
) -> Any:
    """Build reusable pagination row with back button."""
    total = max(1, total_pages)
    current = max(1, min(current_page, total))

    nav_row: list[Any] = []
    if current > 1:
        nav_row.append(InlineKeyboardButton("◀ Trước", callback_data=f"page:{prefix}:{current - 1}"))
    else:
        nav_row.append(InlineKeyboardButton("•", callback_data="noop"))

    nav_row.append(InlineKeyboardButton(f"{current}/{total}", callback_data="noop"))

    if current < total:
        nav_row.append(InlineKeyboardButton("Sau ▶", callback_data=f"page:{prefix}:{current + 1}"))
    else:
        nav_row.append(InlineKeyboardButton("•", callback_data="noop"))

    keyboard = [
        nav_row,
        [InlineKeyboardButton("« Quay lại Menu chính", callback_data=f"menu:{back_target}")],
    ]
    return InlineKeyboardMarkup(keyboard)


def run_preview_keyboard(token: str) -> Any:
    """Confirmation keyboard for manual batch execution."""
    keyboard = [
        [
            InlineKeyboardButton("✅ Xác nhận gửi (Confirm)", callback_data=f"run_confirm:{token}"),
            InlineKeyboardButton("❌ Hủy (Cancel)", callback_data=f"run_cancel:{token}"),
        ],
        [InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def retry_preview_keyboard(token: str) -> Any:
    """Confirmation keyboard for single-recipient retry."""
    keyboard = [
        [
            InlineKeyboardButton("✅ Xác nhận thử lại", callback_data=f"retry_confirm:{token}"),
            InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"retry_cancel:{token}"),
        ],
        [InlineKeyboardButton("« Quay lại Lỗi gửi", callback_data="menu:failed")],
    ]
    return InlineKeyboardMarkup(keyboard)


def scheduler_keyboard(
    *,
    timer_active: bool,
    is_paused: bool,
    can_stop: bool = True,
) -> Any:
    """Interactive control submenu for systemd timer and pause state."""
    keyboard: list[list[Any]] = []
    if timer_active:
        if can_stop:
            keyboard.append([InlineKeyboardButton("🛑 Dừng Timer tự động", callback_data="menu:stop_preview")])
    else:
        keyboard.append([InlineKeyboardButton("▶ Bật Timer tự động", callback_data="scheduler_start")])

    pause_btn = (
        InlineKeyboardButton("▶ Tiếp tục (Resume)", callback_data="scheduler_resume")
        if is_paused
        else InlineKeyboardButton("⏸ Tạm dừng (Pause)", callback_data="scheduler_pause")
    )
    keyboard.append([pause_btn])
    keyboard.append([InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")])
    return InlineKeyboardMarkup(keyboard)


def stop_confirm_keyboard(token: str) -> Any:
    """Two-step confirmation to stop systemd timer."""
    keyboard = [
        [
            InlineKeyboardButton("⚠️ Xác nhận Dừng Timer", callback_data=f"stop_confirm:{token}"),
            InlineKeyboardButton("❌ Hủy (Cancel)", callback_data=f"stop_cancel:{token}"),
        ],
        [InlineKeyboardButton("« Quay lại Scheduler", callback_data="menu:scheduler")],
    ]
    return InlineKeyboardMarkup(keyboard)


def streaks_keyboard() -> Any:
    """Interactive streak refresh keyboard."""
    keyboard = [
        [InlineKeyboardButton("↻ Làm mới streak", callback_data="streaks_refresh")],
        [InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def backup_keyboard(token: str) -> Any:
    """Interactive backup menu."""
    keyboard = [
        [InlineKeyboardButton("💾 Tạo bản sao lưu ngay", callback_data=f"backup_confirm:{token}")],
        [InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def owner_add_confirm_keyboard(token: str) -> Any:
    """Two-step confirmation keyboard for adding a Telegram Owner."""
    keyboard = [
        [
            InlineKeyboardButton("✅ Xác nhận thêm Owner", callback_data=f"owner_add_confirm:{token}"),
            InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"owner_add_cancel:{token}"),
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


def owner_remove_confirm_keyboard(token: str) -> Any:
    """Two-step confirmation keyboard for removing a Telegram Owner."""
    keyboard = [
        [
            InlineKeyboardButton("⚠️ Xác nhận gỡ Owner", callback_data=f"owner_remove_confirm:{token}"),
            InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"owner_remove_cancel:{token}"),
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


def video_health_keyboard(
    resettable_video_ids: list[str],
    *,
    can_reset: bool = False,
) -> Any:
    """Keyboard for /video-health with optional Owner-only reset buttons."""
    keyboard: list[list[Any]] = []
    if can_reset:
        for cid in resettable_video_ids[:5]:
            short_id = cid[-8:] if len(cid) > 8 else cid
            keyboard.append(
                [InlineKeyboardButton(f"♻️ Reset video …{short_id}", callback_data=f"video_health_reset_preview:{cid}")]
            )
    keyboard.append([InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")])
    return InlineKeyboardMarkup(keyboard)


def video_health_reset_confirm_keyboard(token: str) -> Any:
    """Two-step confirmation keyboard for Owner video health reset."""
    keyboard = [
        [
            InlineKeyboardButton("✅ Xác nhận Reset", callback_data=f"video_health_reset_confirm:{token}"),
            InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"video_health_reset_cancel:{token}"),
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_list_keyboard(current_page: int, total_pages: int) -> Any:
    """Pagination keyboard for /unconfirmed with Manage UNCONFIRMED entry point."""
    keyboard: list[list[Any]] = []
    if total_pages > 1:
        nav: list[Any] = []
        if current_page > 1:
            nav.append(InlineKeyboardButton("« Trước", callback_data=f"unconf_page:{current_page - 1}"))
        nav.append(InlineKeyboardButton(f"Trang {current_page}/{total_pages}", callback_data="noop"))
        if current_page < total_pages:
            nav.append(InlineKeyboardButton("Sau »", callback_data=f"unconf_page:{current_page + 1}"))
        keyboard.append(nav)
    keyboard.append([InlineKeyboardButton("🛠 Manage UNCONFIRMED", callback_data="unconf_manage")])
    keyboard.append([InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")])
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_manage_menu_keyboard() -> Any:
    """Top-level UNCONFIRMED management menu (individual, by video, ALL)."""
    keyboard = [
        [InlineKeyboardButton("1️⃣ Individual attempts", callback_data="unconf_page:1")],
        [InlineKeyboardButton("2️⃣ Group by video", callback_data="unconf_groups")],
        [InlineKeyboardButton("3️⃣ ALL UNCONFIRMED", callback_data="unconf_all_preview")],
        [InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_video_groups_keyboard(groups: list[Any]) -> Any:
    """Video-group selection keyboard using stable canonical IDs."""
    keyboard: list[list[Any]] = []
    for grp in groups:
        key = str(getattr(grp, "group_key", ""))
        label = str(getattr(grp, "display_label", key))
        count = len(getattr(grp, "attempt_ids", []))
        btn_label = f"Manage Unknown ({count})" if key == "__UNKNOWN__" else f"Manage {label[-12:] if len(label) > 12 else label} ({count})"
        keyboard.append([InlineKeyboardButton(btn_label, callback_data=f"unconf_grp:{key}")])
    keyboard.append([InlineKeyboardButton("⚠️ ALL UNCONFIRMED", callback_data="unconf_all_preview")])
    keyboard.append([InlineKeyboardButton("« Back", callback_data="unconf_manage")])
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_group_detail_keyboard(group_key: str, *, can_mutate: bool = False) -> Any:
    """Actions for one video group (NO bulk retry option)."""
    keyboard: list[list[Any]] = []
    if can_mutate:
        keyboard.append([InlineKeyboardButton("🔍 RECONCILE GROUP", callback_data=f"unconf_grp_reconcile_preview:{group_key}")])
        keyboard.append([InlineKeyboardButton("🗂 CLOSE WITHOUT RETRY — GROUP", callback_data=f"unconf_grp_close_preview:{group_key}")])
    keyboard.append([InlineKeyboardButton("📋 VIEW ATTEMPTS", callback_data=f"unconf_grp_view:{group_key}:1")])
    keyboard.append([InlineKeyboardButton("« BACK", callback_data="unconf_groups")])
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_group_attempts_keyboard(group_key: str, current_page: int, total_pages: int) -> Any:
    """Pagination keyboard for attempts inside one video group."""
    keyboard: list[list[Any]] = []
    if total_pages > 1:
        nav: list[Any] = []
        if current_page > 1:
            nav.append(InlineKeyboardButton("« Trước", callback_data=f"unconf_grp_view:{group_key}:{current_page - 1}"))
        nav.append(InlineKeyboardButton(f"Trang {current_page}/{total_pages}", callback_data="noop"))
        if current_page < total_pages:
            nav.append(InlineKeyboardButton("Sau »", callback_data=f"unconf_grp_view:{group_key}:{current_page + 1}"))
        keyboard.append(nav)
    keyboard.append([InlineKeyboardButton("« Back to Group", callback_data=f"unconf_grp:{group_key}")])
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_all_preview_keyboard(token: str | None, *, can_mutate: bool = False) -> Any:
    """Warning preview keyboard for ALL UNCONFIRMED."""
    keyboard: list[list[Any]] = []
    if can_mutate and token:
        keyboard.append([InlineKeyboardButton("▶️ CONTINUE", callback_data=f"unconf_all_continue:{token}")])
        keyboard.append([InlineKeyboardButton("❌ CANCEL", callback_data=f"unconf_all_cancel:{token}")])
    else:
        keyboard.append([InlineKeyboardButton("« BACK", callback_data="unconf_manage")])
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_all_actions_keyboard(token: str) -> Any:
    """Owner bulk action selection for ALL UNCONFIRMED (NO bulk retry)."""
    keyboard = [
        [InlineKeyboardButton("🔍 RECONCILE ALL", callback_data=f"unconf_all_reconcile_confirm:{token}")],
        [InlineKeyboardButton("🗂 CLOSE WITHOUT RETRY — ALL", callback_data=f"unconf_all_close_phrase:{token}")],
        [InlineKeyboardButton("❌ CANCEL", callback_data=f"unconf_all_cancel:{token}")],
    ]
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_bulk_confirm_keyboard(action_prefix: str, token: str) -> Any:
    """Two-step confirmation keyboard for bulk group actions."""
    label = "🔍 Xác nhận RECONCILE" if "reconcile" in action_prefix else "🗂 Xác nhận ĐÓNG (Không retry)"
    keyboard = [
        [
            InlineKeyboardButton(label, callback_data=f"{action_prefix}_confirm:{token}"),
            InlineKeyboardButton("❌ CANCEL", callback_data=f"{action_prefix}_cancel:{token}"),
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_all_final_cancel_keyboard(token: str) -> Any:
    """Explicit CANCEL OPERATION button shown alongside the ForceReply CLOSE ALL prompt."""
    keyboard = [
        [InlineKeyboardButton("❌ CANCEL OPERATION", callback_data=f"unconf_all_cancel:{token}")]
    ]
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_resolve_keyboard(attempt_id: str) -> Any:
    """Owner-only resolution action keyboard for a single UNCONFIRMED attempt."""
    keyboard = [
        [InlineKeyboardButton("🔍 A. RECONCILE (Kiểm tra lại)", callback_data=f"unconf_reconcile:{attempt_id}")],
        [InlineKeyboardButton("🗂 B. CLOSE WITHOUT RETRY", callback_data=f"unconf_close_preview:{attempt_id}")],
        [InlineKeyboardButton("🔁 C. AUTHORIZE ONE RETRY", callback_data=f"unconf_retry_preview:{attempt_id}")],
        [InlineKeyboardButton("« Quay lại Menu chính", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def unconfirmed_confirm_keyboard(action_prefix: str, token: str) -> Any:
    """Two-step confirmation keyboard for Owner close or one-time retry."""
    label = "🔁 Xác nhận GỬI LẠI 1 LẦN" if action_prefix == "unconf_retry" else "🗂 Xác nhận ĐÓNG (Không retry)"
    keyboard = [
        [
            InlineKeyboardButton(label, callback_data=f"{action_prefix}_confirm:{token}"),
            InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"{action_prefix}_cancel:{token}"),
        ]
    ]
    return InlineKeyboardMarkup(keyboard)
