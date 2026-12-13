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
