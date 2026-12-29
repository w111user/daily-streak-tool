"""Optional desktop and Telegram notifications for sender adapters."""

from __future__ import annotations

import asyncio
import logging
import platform
import subprocess
from typing import Any, Mapping


from daily_streak.models import (
    RecipientStatus,
    RunOutcome,
    SkipReason,
    classify_skip_reason,
)

logger = logging.getLogger(__name__)

_SKIP_REASON_LABELS_VI: dict[str, str] = {
    SkipReason.ALREADY_SENT_TODAY.value: "Đã gửi trong ngày",
    SkipReason.MANUALLY_CLOSED_UNKNOWN.value: "Đã đóng thủ công chưa rõ kết quả",
    SkipReason.UNRESOLVED_HOLD.value: "Đang có hold chưa xác nhận",
    SkipReason.NOT_ELIGIBLE.value: "Không đủ điều kiện",
    SkipReason.PAUSED_OR_CANCELLED.value: "Đã tạm dừng hoặc hủy",
    SkipReason.NO_HEALTHY_VIDEO.value: "Không còn video khỏe mạnh",
    SkipReason.UNKNOWN.value: "Không xác định",
}

_SKIP_REASON_LABELS_EN: dict[str, str] = {
    SkipReason.ALREADY_SENT_TODAY.value: "Already sent today",
    SkipReason.MANUALLY_CLOSED_UNKNOWN.value: "Manually closed (unknown)",
    SkipReason.UNRESOLVED_HOLD.value: "Unresolved hold",
    SkipReason.NOT_ELIGIBLE.value: "Not eligible",
    SkipReason.PAUSED_OR_CANCELLED.value: "Paused or cancelled",
    SkipReason.NO_HEALTHY_VIDEO.value: "No healthy video",
    SkipReason.UNKNOWN.value: "Unknown",
}


def _safe_md_code(value: object) -> str:
    return str(value).replace("`", "'").replace("\n", " ").strip()


def _safe_md_text(value: object) -> str:
    text = str(value)
    for ch in ("\\", "_", "*", "`", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


def _extract_skip_reason_counts(summary: Any) -> dict[str, int]:
    fn = getattr(summary, "skip_reason_counts", None)
    if callable(fn):
        return dict(fn())
    results = getattr(summary, "results", None) or []
    counts: dict[str, int] = {}
    for res in results:
        st = res.get("status") if isinstance(res, dict) else getattr(res, "status", None)
        st_val = getattr(st, "value", st)
        if str(st_val).lower() != RecipientStatus.SKIPPED.value:
            continue
        key = classify_skip_reason(res).value
        counts[key] = counts.get(key, 0) + 1
    return counts


def _extract_outcome(summary: Any) -> RunOutcome:
    out = getattr(summary, "outcome", None)
    if isinstance(out, RunOutcome):
        return out
    setup_err = getattr(summary, "setup_error", None)
    if setup_err:
        return RunOutcome.ERROR
    success = int(getattr(summary, "success_count", 0) or 0)
    failed = int(getattr(summary, "failed_count", 0) or 0)
    unconfirmed = int(getattr(summary, "unconfirmed_count", 0) or 0)
    skipped = int(getattr(summary, "skipped_count", 0) or 0)
    if success == 0 and failed == 0 and unconfirmed == 0 and skipped == 0:
        return RunOutcome.NO_ELIGIBLE_RECIPIENTS
    if success == 0 and failed == 0 and unconfirmed == 0 and skipped > 0:
        counts = _extract_skip_reason_counts(summary)
        if list(counts.keys()) == [SkipReason.NOT_ELIGIBLE.value]:
            return RunOutcome.NO_ELIGIBLE_RECIPIENTS
        return RunOutcome.ALL_SKIPPED_NO_DELIVERY
    if failed > 0 or unconfirmed > 0:
        return RunOutcome.PARTIAL_FAILURE if success > 0 else RunOutcome.ERROR
    if success > 0:
        return RunOutcome.DELIVERED
    return RunOutcome.ERROR


class Notifier:
    """Notification adapter that remains usable without desktop packages."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        raw_telegram = config.get("telegram", {})
        telegram_config: Mapping[str, Any] = (
            raw_telegram if isinstance(raw_telegram, Mapping) else {}
        )
        self.telegram_enabled = bool(telegram_config.get("enabled"))
        self.bot_token = telegram_config.get("bot_token")
        self.chat_id = telegram_config.get("chat_id")

    def desktop(self, title: str, message: str) -> None:
        """Try to display a desktop notification without making it required."""

        try:
            if platform.system() == "Darwin":
                safe_title = title.replace('"', '\\"')
                safe_message = message.replace('"', '\\"')
                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        f'display notification "{safe_message}" with title "{safe_title}"',
                    ],
                    check=False,
                )
                return
            try:
                from plyer import notification
            except ImportError:
                logger.info("Desktop notifications are unavailable (install the desktop extra).")
                return
            notification.notify(
                title=title,
                message=message,
                app_name="TikTok Streak Sender",
                timeout=10,
            )
        except Exception:
            logger.exception("Failed to send desktop notification")

    async def telegram(self, message: str) -> None:
        if not self.telegram_enabled:
            return
        if not self.bot_token or not self.chat_id:
            logger.warning("Telegram is enabled but bot_token/chat_id is missing")
            return
        try:
            from telegram import Bot
        except ImportError:
            logger.warning("Telegram notifications require the telegram optional extra")
            return

        try:
            bot = Bot(token=str(self.bot_token))
            await bot.send_message(chat_id=self.chat_id, text=message)
        except Exception:
            logger.exception("Failed to send Telegram notification")

    async def captcha_alert(self, page_url: str) -> None:
        message = (
            "TikTok CAPTCHA detected. Please solve it in the open browser window; "
            "the sender will resume automatically after it clears.\n\n"
            f"Page: {page_url}"
        )
        self.desktop("TikTok CAPTCHA detected", message)
        await self.telegram(message)

    def captcha_alert_sync(self, page_url: str) -> None:
        asyncio.run(self.captcha_alert(page_url))

    async def batch_completion(self, summary: Any) -> None:
        """Send a concise Telegram summary after an automated batch finishes."""
        message = format_batch_completion_message(summary)
        try:
            await self.telegram(message)
        except Exception:
            logger.exception("Failed to send batch completion notification")

    def batch_completion_sync(self, summary: Any) -> None:
        asyncio.run(self.batch_completion(summary))


def format_batch_completion_message(summary: Any) -> str:
    """Format the concise Telegram batch completion summary."""
    success = int(getattr(summary, "success_count", 0) or 0)
    failed = int(getattr(summary, "failed_count", 0) or 0)
    unconfirmed = int(getattr(summary, "unconfirmed_count", 0) or 0)
    ack_unconfirmed = int(getattr(summary, "acknowledged_unconfirmed_count", 0) or 0)
    skipped = int(getattr(summary, "skipped_count", 0) or 0)
    setup_error = getattr(summary, "setup_error", None)
    op_id = str(getattr(summary, "operation_id", "") or "").strip()
    outcome = _extract_outcome(summary)
    unconfirmed_text = (
        f"{unconfirmed} ({ack_unconfirmed} acknowledged)"
        if ack_unconfirmed
        else f"{unconfirmed}"
    )

    if outcome is RunOutcome.ERROR:
        header = "Daily Streak Tool \u2014 batch finished with errors"
    elif outcome is RunOutcome.NO_ELIGIBLE_RECIPIENTS:
        header = "Daily Streak Tool \u2014 NO_ELIGIBLE_RECIPIENTS (no messages sent)"
    elif outcome is RunOutcome.ALL_SKIPPED_NO_DELIVERY:
        header = "Daily Streak Tool \u2014 batch completed (NO DELIVERY — all skipped)"
    elif outcome is RunOutcome.PARTIAL_FAILURE:
        header = "Daily Streak Tool \u2014 batch completed with partial failures"
    else:
        header = "Daily Streak Tool \u2014 batch completed"

    lines = [
        header,
        f"Success: {success}",
        f"Failed: {failed}",
        f"Unconfirmed: {unconfirmed_text}",
        f"Skipped: {skipped}",
    ]
    if op_id:
        lines.append(f"Operation ID: {op_id}")
    if setup_error:
        lines.append(f"Error: {setup_error}")
    if skipped > 0:
        lines.append("Skip reasons:")
        for key, cnt in _extract_skip_reason_counts(summary).items():
            label = _SKIP_REASON_LABELS_EN.get(key, key)
            lines.append(f"- {label}: {cnt}")
    return "\n".join(lines)


def format_manual_run_notification(summary: Any, *, target_recipient: str | None = None) -> str:
    """Format a truthful Vietnamese Telegram Markdown notification for manual runs."""
    clean_target = str(target_recipient).strip().lstrip("@") if target_recipient else ""
    target_note = f" cho `@{_safe_md_code(clean_target)}`" if clean_target else ""

    setup_error = getattr(summary, "setup_error", None)
    if setup_error:
        if str(setup_error).startswith("RETRY_REJECTED:"):
            clean_reason = str(setup_error).split("RETRY_REJECTED:", 1)[1].strip()
            return f"⛔ *Từ chối gửi lại cho @{_safe_md_text(clean_target)}:*\n{_safe_md_text(clean_reason)}"
        return f"❌ *Lỗi khởi chạy gửi link:*\n`{_safe_md_code(setup_error)}`"

    success = int(getattr(summary, "success_count", 0) or 0)
    failed = int(getattr(summary, "failed_count", 0) or 0)
    unconfirmed = int(getattr(summary, "unconfirmed_count", 0) or 0)
    skipped = int(getattr(summary, "skipped_count", 0) or 0)
    op_id = str(getattr(summary, "operation_id", "") or "").strip()
    outcome = _extract_outcome(summary)

    counts_block = (
        f"Thành công: `{success}`\n"
        f"Thất bại: `{failed}`\n"
        f"Chưa xác nhận: `{unconfirmed}`\n"
        f"Bỏ qua: `{skipped}`"
    )

    if outcome is RunOutcome.NO_ELIGIBLE_RECIPIENTS:
        lines = [
            f"⚠️ *NO\\_ELIGIBLE\\_RECIPIENTS — Không có người nhận đủ điều kiện*{target_note}",
            "",
            counts_block,
            "",
            "Không có tin nhắn nào được gửi trong lượt này.",
        ]
    elif outcome is RunOutcome.ALL_SKIPPED_NO_DELIVERY:
        lines = [
            f"⚠️ *Lượt chạy hoàn tất nhưng không có người nhận nào được gửi*{target_note}",
            "",
            counts_block,
            "",
            "Không có tin nhắn nào được gửi trong lượt này.",
        ]
    elif outcome is RunOutcome.ERROR:
        lines = [
            f"❌ *Lượt gửi TikTok thủ công gặp lỗi*{target_note}",
            "",
            counts_block,
        ]
    elif outcome is RunOutcome.PARTIAL_FAILURE:
        lines = [
            f"⚠️ *Lượt gửi TikTok thủ công hoàn tất với một số lỗi*{target_note}",
            "",
            counts_block,
        ]
    else:
        lines = [
            f"✅ *Hoàn tất lượt gửi*{target_note}",
            "",
            counts_block,
        ]

    if skipped > 0:
        reason_counts = _extract_skip_reason_counts(summary)
        if reason_counts:
            lines.append("")
            lines.append("Lý do bỏ qua:")
            for key, cnt in reason_counts.items():
                label = _SKIP_REASON_LABELS_VI.get(key, _SKIP_REASON_LABELS_VI[SkipReason.UNKNOWN.value])
                lines.append(f"- {label}: `{cnt}`")

    if op_id:
        lines.append("")
        lines.append(f"Chi tiết từng người nhận: `/run-details {_safe_md_code(op_id)}`")

    return "\n".join(lines)
