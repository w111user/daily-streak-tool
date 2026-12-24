"""Telegram Controller v2 — Hybrid Full Control Center for Daily Streak Tool."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
import inspect
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any, Mapping, Sequence
import uuid

from daily_streak.config import DEFAULT_CONFIG_PATH, load_config
from daily_streak.daemon import DaemonService, create_daemon_service, create_sender, supports_kwarg
from daily_streak.history import RunHistoryStore
from daily_streak.lock import RunLock, RunLockedError
from daily_streak.models import RunSummary, SkipReason, classify_skip_reason
from daily_streak.notifications import _SKIP_REASON_LABELS_VI, format_manual_run_notification
from daily_streak.paths import get_data_dir
from daily_streak.schedule import next_run, schedule_from_config
from daily_streak.state import DailyStateStore, PauseStore
from daily_streak.streak_reader import StreakCache, format_streak_display
from daily_streak.telegram.auth import AuthManager, Role
from daily_streak.telegram.auth_audit import AuthAuditLogger
from daily_streak.telegram.backup import BackupManager
from daily_streak.telegram.confirmation import ConfirmationManager, RunConfirmation
from daily_streak.telegram.health import HealthChecker
from daily_streak.telegram.keyboards import (
    back_to_main_keyboard,
    main_menu_keyboard,
    owner_add_confirm_keyboard,
    owner_remove_confirm_keyboard,
    stop_confirm_keyboard,
    streaks_keyboard,
    video_health_reset_confirm_keyboard,
    unconfirmed_all_actions_keyboard,
    unconfirmed_all_final_cancel_keyboard,
    unconfirmed_bulk_confirm_keyboard,
    unconfirmed_confirm_keyboard,
)
from daily_streak.telegram.lock import ControllerLock
from daily_streak.telegram.logs import LogReader
from daily_streak.telegram.owner_manager import OwnerManager
from daily_streak.telegram.router import (
    TelegramRouter,
    escape_telegram_markdown,
    sanitize_telegram_code,
)
from daily_streak.telegram.session_store import (
    ConfigSessionStore,
    ConfigSessionStoreError,
)
from daily_streak.telegram.systemd import MockSystemdAdapter, SystemdAdapter, SystemdSchedulerAdapter


logger = logging.getLogger(__name__)

CONFIRMATION_EXPIRATION_SECONDS = 60.0
ConfigLoader = Callable[[str | Path], dict[str, Any]]
SenderFactory = Callable[[Mapping[str, Any]], Any]


def _format_duration_compact(seconds: int) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} giờ {mins} phút"
    if mins > 0:
        return f"{mins} phút {secs} giây"
    return f"{secs} giây"


class TelegramExtraRequiredError(RuntimeError):
    """Raised when python-telegram-bot is required but not installed."""


class ThreadSafeCancellationToken:
    """Thread-safe cancellation token bridging the asyncio controller loop and worker threads."""

    def __init__(self, delegate: Any | None = None) -> None:
        self._event = threading.Event()
        self._delegate = delegate
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        if delegate is not None and callable(getattr(delegate, "is_set", None)) and delegate.is_set():
            self._event.set()

    def set(self) -> None:
        self._event.set()
        delegate = self._delegate
        if delegate is None or not callable(getattr(delegate, "set", None)):
            return
        if isinstance(delegate, asyncio.Event):
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is not None and (self._loop is None or running_loop is self._loop):
                delegate.set()
            elif self._loop is not None and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(delegate.set)
        else:
            delegate.set()

    def is_set(self) -> bool:
        if self._event.is_set():
            return True
        delegate = self._delegate
        if delegate is not None and callable(getattr(delegate, "is_set", None)):
            if bool(delegate.is_set()):
                self._event.set()
                return True
        return False


class TelegramControllerV2:
    """Hybrid command-and-inline-keyboard control center for Daily Streak Tool."""

    def __init__(
        self,
        config_path: str | Path = DEFAULT_CONFIG_PATH,
        *,
        account_name: str | None = None,
        config_loader: ConfigLoader = load_config,
        daemon_service: DaemonService | None = None,
        sender_factory: SenderFactory = create_sender,
        now_provider: Callable[[], datetime] | None = None,
        streak_refresher: Callable[..., Any] | None = None,
        systemd_adapter: SystemdAdapter | None = None,
        auth_manager: AuthManager | None = None,
        session_store: ConfigSessionStore | None = None,
        audit_logger: AuthAuditLogger | None = None,
        confirmation_manager: ConfirmationManager | None = None,
        start_onboarding_only: bool = False,
        staging_read_only: bool = False,
        production_read_only_pilot: bool = False,
        unconfirmed_reconciler: Callable[..., Any] | None = None,
    ) -> None:
        if staging_read_only and production_read_only_pilot:
            raise ValueError("staging_read_only and production_read_only_pilot are mutually exclusive")
        self.config_path = Path(config_path)
        self.config_loader = config_loader
        self.sender_factory = sender_factory
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self._daemon_service = daemon_service
        self._start_onboarding_only = bool(start_onboarding_only) or bool(production_read_only_pilot)
        self._staging_read_only = bool(staging_read_only)
        self._production_read_only_pilot = bool(production_read_only_pilot)
        self._sender_lock = asyncio.Lock()
        self._bulk_op_lock = asyncio.Lock()
        self._streaks_refresh_lock = asyncio.Lock()
        self._streak_refresher = streak_refresher
        self._unconfirmed_reconciler = unconfirmed_reconciler
        self._retired_phrase_prompts: dict[int, tuple[str, int, str]] = {}
        self._recent_retired_all_by_user_chat: dict[tuple[int, str], str] = {}

        initial_config = self.config_loader(self.config_path)

        resolved_account = str(account_name).strip() if account_name else None
        if not resolved_account:
            raw_acc = initial_config.get("account_name") or initial_config.get("account")
            if raw_acc:
                resolved_account = str(raw_acc).strip()
            elif (
                len(self.config_path.parts) >= 3
                and self.config_path.parts[-3] == "accounts"
                and self.config_path.name.endswith(".json")
            ):
                resolved_account = self.config_path.parent.name
            elif (
                len(self.config_path.parts) >= 2
                and self.config_path.parts[-2] == "accounts"
                and self.config_path.suffix == ".json"
            ):
                resolved_account = self.config_path.stem
        self.account_name = resolved_account if resolved_account and resolved_account != "default" else None

        raw_telegram = initial_config.get("telegram", {})
        telegram_cfg: Mapping[str, Any] = (
            raw_telegram if isinstance(raw_telegram, Mapping) else {}
        )
        self.bot_token = str(telegram_cfg.get("bot_token", "")).strip()
        self.configured_chat_id = str(telegram_cfg.get("chat_id", "")).strip()
        self.commands_enabled = bool(telegram_cfg.get("commands_enabled", False))

        # Core Subsystems
        initial_data_dir = get_data_dir(initial_config, account_name=self.account_name)
        self.auth_audit_logger = audit_logger or AuthAuditLogger(
            initial_data_dir / "telegram-auth-audit.jsonl",
            now_provider=self.now_provider,
        )
        if session_store is not None:
            self.session_store: ConfigSessionStore | None = session_store
        elif self.config_path.exists() and (
            self.config_loader is load_config or isinstance(telegram_cfg.get("operator_auth"), Mapping)
        ):
            self.session_store = ConfigSessionStore(
                self.config_path,
                now_provider=self.now_provider,
                audit_logger=self.auth_audit_logger,
            )
        else:
            self.session_store = None

        self.auth_manager = auth_manager or AuthManager(
            initial_config,
            configured_chat_id=self.configured_chat_id,
            session_store=self.session_store,
            now_provider=self.now_provider,
            audit_logger=self.auth_audit_logger,
        )
        self.owner_manager: OwnerManager | None = (
            OwnerManager(self.session_store) if self.session_store is not None else None
        )
        self.confirmation_manager = confirmation_manager or ConfirmationManager(CONFIRMATION_EXPIRATION_SECONDS)
        # Expose internal confirmation store for 100% test compatibility
        self._confirmations: dict[str, RunConfirmation] = self.confirmation_manager._confirmations

        # Default systemd adapter: Use real adapter unless running in tests or specifically overridden
        if systemd_adapter is not None:
            self.systemd_adapter = systemd_adapter
        else:
            try:
                self.systemd_adapter = SystemdSchedulerAdapter()
            except Exception:
                self.systemd_adapter = MockSystemdAdapter()

        log_path = self.config_path.parent / "daily-streak.log"
        self.log_reader = LogReader(log_path)
        self.backup_manager = BackupManager(initial_config, self.config_path, account_name=self.account_name)

        self.health_checker = HealthChecker(
            initial_config,
            self.config_path,
            self.systemd_adapter,
            account_name=self.account_name,
            controller_pid=os.getpid(),
            staging_read_only=self._staging_read_only,
            production_read_only_pilot=self._production_read_only_pilot,
        )

        self.router = TelegramRouter(
            initial_config,
            self.config_path,
            self.auth_manager,
            self.systemd_adapter,
            self.confirmation_manager,
            self.health_checker,
            self.log_reader,
            self.backup_manager,
            account_name=self.account_name,
            now_provider=self.now_provider,
            execute_send_callback=self._execute_manual_send,
            refresh_streaks_callback=self._execute_streaks_refresh_direct,
        )

    def _get_config(self) -> dict[str, Any]:
        cfg = dict(self.config_loader(self.config_path))
        if self.account_name and "account_name" not in cfg:
            cfg["account_name"] = self.account_name
        cfg["_config_path"] = str(self.config_path.resolve())
        # Refresh router's config reference
        self.router.config = cfg
        self.health_checker.config = cfg
        self.backup_manager.config = cfg
        return cfg

    def get_daemon_service(self) -> DaemonService:
        if self._daemon_service is not None:
            return self._daemon_service
        config = self._get_config()
        return create_daemon_service(
            config,
            self.config_path,
            account_name=self.account_name,
        )

    def is_authorized(self, update: Any) -> bool:
        """Legacy-compatible authorization check."""
        allowed, _, _ = self.auth_manager.is_authorized(update, Role.VIEWER)
        return allowed

    async def _check_permission(
        self,
        update: Any,
        min_role: Role,
        *,
        refresh_session: bool = True,
        action: str | None = None,
    ) -> bool:
        """Validate that the requesting update meets the required minimum role."""
        is_auth_fn = self.auth_manager.is_authorized
        if supports_kwarg(is_auth_fn, "refresh_session"):
            allowed, actual_role, err_msg = is_auth_fn(
                update,
                min_role,
                refresh_session=refresh_session,
                action=action,
            )
        else:
            allowed, actual_role, err_msg = is_auth_fn(update, min_role)
        if not allowed:
            if getattr(update, "callback_query", None):
                try:
                    await update.callback_query.answer(
                        err_msg or "Truy cập không được phép.",
                        show_alert=True,
                    )
                except Exception:
                    pass
            elif getattr(update, "message", None) and err_msg:
                try:
                    await update.message.reply_text(err_msg, parse_mode="Markdown")
                except Exception:
                    pass
            return False
        return True

    def _cleanup_expired_confirmations(self) -> None:
        self.confirmation_manager.cleanup_expired()

    async def _reject_if_pilot_read_only(self, update: Any) -> bool:
        """Enforce server-side read-only pilot policy across every role (including OWNER)."""
        if not self._production_read_only_pilot:
            return False

        alert_text = (
            "Chế độ Production Read-Only Pilot: Thao tác thay đổi hoặc đặc quyền "
            "tạm thời bị khóa để đảm bảo an toàn vận hành."
        )
        msg_text = (
            "🔒 *Chế độ Production Read-Only Pilot:* Thao tác thay đổi hoặc đặc quyền "
            "tạm thời bị khóa để đảm bảo an toàn vận hành."
        )
        if getattr(update, "callback_query", None):
            try:
                await update.callback_query.answer(alert_text, show_alert=True)
            except Exception:
                pass
        elif getattr(update, "message", None):
            try:
                await update.message.reply_text(msg_text, parse_mode="Markdown")
            except Exception:
                pass
        return True

    # -------------------------------------------------------------------------
    # Command Handlers
    # -------------------------------------------------------------------------

    async def handle_start(self, update: Any, context: Any) -> None:
        """Handle /start command: harmless onboarding for Viewers/Operators and v2 controller mode,
        reserving legacy daemon startup strictly for explicit OWNER + injected daemon_service."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER)
        if self._start_onboarding_only or self._daemon_service is None or actual_role < Role.OWNER:
            text, reply_markup = await self.router.render_main_menu(
                role=actual_role,
                pilot_read_only=self._production_read_only_pilot,
            )
            mode_note = " — `READ-ONLY PILOT`" if self._production_read_only_pilot else ""
            welcome_text = (
                f"👋 *Chào mừng! Kết nối thành công (Quyền hạn: `{actual_role.name}`{mode_note}).*\n\n"
                f"{text}"
            )
            if update.message:
                await update.message.reply_text(welcome_text, reply_markup=reply_markup, parse_mode="Markdown")
            return

        service = self.get_daemon_service()
        status = service.get_status()
        if status.get("is_running"):
            pid = status.get("pid")
            pid_text = f" (PID: {pid})" if pid else ""
            if update.message:
                await update.message.reply_text(f"ℹ️ Daemon đã đang hoạt động{pid_text}.")
            return

        try:
            pid = service.start()
            pid_text = f" (PID: {pid})" if pid else ""
            if update.message:
                await update.message.reply_text(f"✅ Đã khởi động daemon scheduler thành công{pid_text}.")
        except Exception as exc:
            logger.exception("Failed to start daemon via Telegram")
            if update.message:
                await update.message.reply_text(f"❌ Không thể khởi động daemon: {exc}")

    async def handle_menu(self, update: Any, context: Any) -> None:
        """Handle /menu command — display Main Menu."""
        if not await self._check_permission(update, Role.VIEWER):
            return
        _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER)
        text, reply_markup = await self.router.render_main_menu(
            role=actual_role,
            pilot_read_only=self._production_read_only_pilot,
        )
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_help(self, update: Any, context: Any) -> None:
        """Handle /help command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        if self._production_read_only_pilot:
            _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER)
            help_text, reply_markup = await self.router.render_help(
                role=actual_role,
                pilot_read_only=True,
            )
            if update.message:
                await update.message.reply_text(help_text, reply_markup=reply_markup, parse_mode="Markdown")
            return

        help_text = (
            "🤖 *Daily Streak Tool — Telegram Remote Controller*\n\n"
            "Danh sách lệnh khả dụng:\n"
            "• `/menu` — Mở Menu tương tác dạng nút bấm\n"
            "• `/help` — Xem hướng dẫn và danh sách lệnh\n"
            "• `/status` — Trạng thái chi tiết (daemon, recipient, lịch gửi)\n"
            "• `/last` — Kết quả lượt gửi gần nhất từ lịch sử\n"
            "• `/run-details <operation_id>` — Chi tiết kết quả & lý do bỏ qua (Operator/Owner)\n"
            "• `/next` — Lịch gửi tự động kế tiếp\n"
            "• `/streaks` — Xem và làm mới trạng thái streak TikTok\n"
            "• `/start` — Khởi động daemon scheduler\n"
            "• `/stop` — Dừng daemon scheduler\n"
            "• `/pause` — Tạm dừng gửi tự động (giữ nguyên daemon)\n"
            "• `/resume` — Tiếp tục gửi tự động (hủy tạm dừng)\n"
            "• `/run` — Kích hoạt một lượt gửi thủ công ngay (xác nhận Inline)\n"
            "• `/cancel-run` — Dừng an toàn lượt gửi đang diễn ra\n"
            "• `/retry @username` — Thử lại cho một recipient bị lỗi\n"
            "• `/failed` — Xem danh sách các recipient bị lỗi\n"
            "• `/logs` — Xem nhật ký hệ thống gần nhất\n"
            "• `/health` — Báo cáo sức khỏe các thành phần hệ thống\n"
            "• `/backup` — Tạo bản sao lưu cấu hình & dữ liệu\n"
            "• `/login <mật_khẩu>` — Xác thực phiên Operator (chat riêng)\n"
            "• `/session` — Xem trạng thái phiên & quyền hạn hiện tại\n"
            "• `/logout` — Đăng xuất phiên Operator hiện tại"
        )
        if update.message:
            await update.message.reply_text(help_text, parse_mode="Markdown")

    async def handle_status(self, update: Any, context: Any) -> None:
        """Handle /status command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        # In v2 systemd-scheduled deployments (no injected legacy daemon_service),
        # delegate to the comprehensive dashboard that reads daily-streak.timer directly.
        if self._daemon_service is None:
            self._get_config()
            text, reply_markup = await self.router.render_dashboard()
            if update.message:
                await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")
            return

        config = self._get_config()
        data_dir = get_data_dir(config, account_name=self.account_name)
        service = self.get_daemon_service()
        status_info = service.get_status()

        schedule = schedule_from_config(config)
        now_dt = self.now_provider()
        local_now = (
            now_dt.astimezone(schedule.timezone)
            if now_dt.tzinfo
            else now_dt.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
        )
        today_date = local_now.date().isoformat()
        daily_state = DailyStateStore(data_dir).load(today_date, str(schedule.timezone))

        from daily_streak.cli import configured_recipients, configured_videos

        recipients = configured_recipients(config)
        total_recipients = len(recipients)
        completed_recipients = sum(
            1
            for r in recipients
            if isinstance(r.get("username"), str) and daily_state.is_completed(r["username"])
        )

        videos = configured_videos(config)
        video_count = len(videos)

        run_lock = RunLock(data_dir)
        send_lock_active = run_lock.is_active()

        daemon_status = status_info.get("status", "Unknown")
        pid = status_info.get("pid")
        pid_text = f" (PID: {pid})" if pid else ""
        backend = status_info.get("backend", "process")
        account_line = f"• *Tài khoản:* `{self.account_name}`\n" if self.account_name else ""

        last_run = status_info.get("last_run")
        if not last_run:
            records = RunHistoryStore(data_dir).load(limit=1)
            last_run = records[-1] if records else None

        last_batch_line = ""
        if isinstance(last_run, dict):
            finished_at = (
                last_run.get("finished_at")
                or last_run.get("completed_at")
                or last_run.get("started_at")
            )
            if finished_at:
                success = last_run.get("success", last_run.get("success_count", 0))
                failed = last_run.get("failed", last_run.get("failed_count", 0))
                last_batch_line = f"\n• *Lượt gần nhất:* `{finished_at}` (thành công: {success}, thất bại: {failed})"

        text = (
            "📊 *Trạng thái Daily Streak Tool*\n\n"
            f"{account_line}"
            f"• *Daemon scheduler:* `{daemon_status}`{pid_text}\n"
            f"• *Backend:* `{backend}`\n"
            f"• *Tiến độ hôm nay ({today_date}):* `{completed_recipients}/{total_recipients}` tài khoản hoàn tất\n"
            f"• *Kho video:* `{video_count}` video cấu hình\n"
            f"• *Lịch tự động:* `{schedule.time_text}` ({schedule.timezone})\n"
            f"• *Lượt tiếp theo:* `{status_info.get('next_run', 'N/A')}`\n"
            f"• *Khóa gửi (`send.lock`):* `{'Đang hoạt động' if send_lock_active else 'Không hoạt động'}`"
            f"{last_batch_line}"
        )
        if update.message:
            await update.message.reply_text(text, parse_mode="Markdown")

    async def handle_last(self, update: Any, context: Any) -> None:
        """Handle /last command showing the latest run record."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        config = self._get_config()
        data_dir = get_data_dir(config, account_name=self.account_name)
        history_store = RunHistoryStore(data_dir)
        records = history_store.load(limit=1)

        if not records:
            if update.message:
                await update.message.reply_text("Chưa có dữ liệu lịch sử chạy nào được ghi nhận.")
            return

        last = records[-1]
        completed_at = (
            last.get("finished_at")
            or last.get("completed_at")
            or last.get("started_at")
            or "N/A"
        )
        duration = last.get("elapsed_seconds")
        if duration is None:
            duration = last.get("duration_seconds")
        duration_text = f"{duration:.1f}s" if isinstance(duration, (int, float)) else "N/A"

        success = last.get("success", last.get("success_count", 0))
        failed = last.get("failed", last.get("failed_count", 0))
        unconfirmed = last.get("unconfirmed", last.get("unconfirmed_count", 0))
        skipped = last.get("skipped", last.get("skipped_count", 0))
        trigger = last.get("trigger", "batch")
        setup_error = last.get("setup_error")
        op_id = str(last.get("operation_id") or "").strip()
        outcome = str(last.get("outcome") or "").strip()

        text = (
            "📋 *Kết quả lượt gửi gần nhất*\n\n"
            f"• *Thời điểm:* `{completed_at}`\n"
            f"• *Loại chạy:* `{trigger}`\n"
            f"• *Thời gian thực thi:* `{duration_text}`\n"
            f"• *Thành công:* `{success}`\n"
            f"• *Thất bại:* `{failed}`\n"
            f"• *Chưa xác nhận:* `{unconfirmed}`\n"
            f"• *Bỏ qua:* `{skipped}`"
        )
        if outcome:
            text += f"\n• *Kết quả tổng thể:* `{sanitize_telegram_code(outcome)}`"
        if op_id:
            text += f"\n• *Operation ID:* `{sanitize_telegram_code(op_id)}`\n• *Chi tiết:* `/run-details {sanitize_telegram_code(op_id)}`"
        if setup_error:
            text += f"\n• *Lỗi khởi chạy:* `{setup_error}`"

        if update.message:
            await update.message.reply_text(text, parse_mode="Markdown")

    async def handle_next(self, update: Any, context: Any) -> None:
        """Handle /next command calculating next scheduled batch."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        config = self._get_config()
        service = self.get_daemon_service()
        is_paused = service.is_paused()

        schedule = schedule_from_config(config)
        now_dt = self.now_provider()
        local_now = (
            now_dt.astimezone(schedule.timezone)
            if now_dt.tzinfo
            else now_dt.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
        )
        next_run_dt = next_run(schedule, local_now)
        diff = next_run_dt - local_now
        total_seconds = max(0, int(diff.total_seconds()))
        hours, remainder = divmod(total_seconds, 3600)
        minutes, _ = divmod(remainder, 60)

        countdown = f"{hours} giờ {minutes} phút" if hours > 0 else f"{minutes} phút"

        paused_notice = ""
        if is_paused:
            paused_notice = "\n\n⚠️ *Lưu ý:* Daemon scheduler đang ở trạng thái *Tạm dừng* (`/pause`). Lượt chạy này sẽ bị bỏ qua trừ khi bạn gõ `/resume`."

        text = (
            "⏰ *Lịch gửi tự động kế tiếp*\n\n"
            f"• *Thời gian:* `{next_run_dt.strftime('%Y-%m-%d %H:%M:%S %Z')}`\n"
            f"• *Đếm ngược:* còn `{countdown}`"
            f"{paused_notice}"
        )
        if update.message:
            await update.message.reply_text(text, parse_mode="Markdown")

    async def handle_health(self, update: Any, context: Any) -> None:
        """Handle /health command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        self._get_config()
        text, reply_markup = await self.router.render_health()
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_version(self, update: Any, context: Any) -> None:
        """Handle /version command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        self._get_config()
        text, reply_markup = await self.router.render_version()
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_history(self, update: Any, context: Any) -> None:
        """Handle /history command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        self._get_config()
        text, reply_markup = await self.router.render_history(page=1)
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_run_details(self, update: Any, context: Any) -> None:
        """Handle /run_details and /run-details <operation_id> (OPERATOR/OWNER only)."""
        if not await self._check_permission(
            update,
            Role.OPERATOR,
            refresh_session=(not self._production_read_only_pilot),
            action="cmd:run_details",
        ):
            return

        config = self._get_config()
        data_dir = get_data_dir(config, account_name=self.account_name)
        store = RunHistoryStore(data_dir)

        op_id = ""
        if getattr(context, "args", None):
            op_id = str(context.args[0]).strip()
        elif getattr(update, "message", None) and getattr(update.message, "text", None):
            parts = str(update.message.text).strip().split(maxsplit=1)
            if len(parts) > 1:
                op_id = parts[1].strip()

        record: dict[str, Any] | None
        if op_id:
            record = store.find_by_operation_id(op_id)
        else:
            recent = store.load(limit=1, strict=False)
            record = recent[-1] if recent else None

        if not record:
            not_found = (
                f"Không tìm thấy lượt chạy với mã `{sanitize_telegram_code(op_id)}`."
                if op_id
                else "Chưa có dữ liệu lịch sử lượt chạy."
            )
            if update.message:
                await update.message.reply_text(not_found, parse_mode="Markdown")
            return

        shown_op_id = str(record.get("operation_id") or "legacy")
        outcome = str(record.get("outcome") or "unknown")
        started_at = str(record.get("started_at") or "?")
        results = record.get("results") if isinstance(record.get("results"), list) else []

        lines = [
            f"📋 *Chi tiết lượt chạy* `{sanitize_telegram_code(shown_op_id)}`",
            f"• Kết quả: `{sanitize_telegram_code(outcome)}`",
            f"• Bắt đầu: `{sanitize_telegram_code(started_at)}`",
            (
                f"• Thành công: `{int(record.get('success', 0) or 0)}` | "
                f"Thất bại: `{int(record.get('failed', 0) or 0)}` | "
                f"Chưa xác nhận: `{int(record.get('unconfirmed', 0) or 0)}` | "
                f"Bỏ qua: `{int(record.get('skipped', 0) or 0)}`"
            ),
            "",
        ]
        for idx, item in enumerate(results[:30], 1):
            if not isinstance(item, dict):
                continue
            uname = str(item.get("username") or item.get("recipient_name") or "unknown").lstrip("@")
            st = str(item.get("status") or "unknown").lower()
            if st == "skipped":
                rk = classify_skip_reason(item).value
                detail = _SKIP_REASON_LABELS_VI.get(rk, _SKIP_REASON_LABELS_VI[SkipReason.UNKNOWN.value])
                lines.append(f"{idx}. `@{sanitize_telegram_code(uname)}` — SKIPPED ({detail})")
            elif st == "success":
                lines.append(f"{idx}. `@{sanitize_telegram_code(uname)}` — SUCCESS")
            elif st == "unconfirmed":
                lines.append(f"{idx}. `@{sanitize_telegram_code(uname)}` — UNCONFIRMED")
            else:
                lines.append(f"{idx}. `@{sanitize_telegram_code(uname)}` — {sanitize_telegram_code(st.upper())}")
        if len(results) > 30:
            lines.append(f"... và `{len(results) - 30}` người nhận khác.")

        if update.message:
            await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def handle_failed(self, update: Any, context: Any) -> None:
        """Handle /failed command (read-only failure inspection)."""
        if not await self._check_permission(update, Role.VIEWER, action="cmd:failed"):
            return

        self._get_config()
        text, reply_markup = await self.router.render_failed()
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_recipients(self, update: Any, context: Any) -> None:
        """Handle /recipients command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        self._get_config()
        text, reply_markup = await self.router.render_recipients(page=1)
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_videos(self, update: Any, context: Any) -> None:
        """Handle /videos command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        self._get_config()
        text, reply_markup = await self.router.render_videos(page=1)
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_streaks(self, update: Any, context: Any) -> None:
        """Handle /streaks command."""
        if not await self._check_permission(update, Role.VIEWER):
            return

        config = self._get_config()
        data_dir = get_data_dir(config, account_name=self.account_name)
        cache = StreakCache(data_dir)
        recipients = config.get("recipients", [])
        if not isinstance(recipients, list) or not recipients:
            if update.message:
                await update.message.reply_text("Không có recipient nào được cấu hình.")
            return

        _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER)
        can_refresh = (actual_role >= Role.OPERATOR) and (not self._production_read_only_pilot)
        text = self._format_streaks_message(recipients, cache, allow_refresh=can_refresh)
        reply_markup = self._build_streaks_keyboard() if can_refresh else back_to_main_keyboard()
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_logs(self, update: Any, context: Any) -> None:
        """Handle /logs command."""
        if not await self._check_permission(
            update, Role.OPERATOR, refresh_session=(not self._production_read_only_pilot), action="cmd:logs"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        text, reply_markup = await self.router.render_logs(page=1)
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_backup(self, update: Any, context: Any) -> None:
        """Handle /backup command."""
        if not await self._check_permission(
            update, Role.OWNER, refresh_session=(not self._production_read_only_pilot), action="cmd:backup"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0
        chat_id = getattr(getattr(update, "effective_chat", None), "id", self.configured_chat_id)
        text, reply_markup = await self.router.render_backup(user_id, chat_id)
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_pause(self, update: Any, context: Any) -> None:
        """Handle /pause command to pause daemon scheduled batches."""
        if not await self._check_permission(
            update, Role.OPERATOR, refresh_session=(not self._production_read_only_pilot), action="cmd:pause"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        service = self.get_daemon_service()
        service.pause(reason="telegram")
        text = (
            "⏸ *Đã tạm dừng các lượt gửi tự động.*\n\n"
            "Các lượt chạy theo lịch trình sẽ tự động bị bỏ qua cho đến khi bạn gõ `/resume`.\n"
            "Tiến trình daemon vẫn duy trì hoạt động."
        )
        if update.message:
            await update.message.reply_text(text, parse_mode="Markdown")

    async def handle_resume(self, update: Any, context: Any) -> None:
        """Handle /resume command to clear pause state."""
        if not await self._check_permission(
            update, Role.OPERATOR, refresh_session=(not self._production_read_only_pilot), action="cmd:resume"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        service = self.get_daemon_service()
        was_paused = service.resume()
        status = service.get_status()
        is_running = status.get("is_running")

        text = "▶️ *Đã tiếp tục gửi tự động (hủy tạm dừng).*\n\n"
        if not was_paused:
            text += "Scheduler trước đó không ở trạng thái tạm dừng.\n"
        else:
            text += "Lịch gửi tự động đã được kích hoạt trở lại.\n"

        if not is_running:
            text += "\n⚠️ *Lưu ý:* Daemon scheduler hiện đang dừng. Bạn có thể gõ `/start` để khởi động lại daemon."

        if update.message:
            await update.message.reply_text(text, parse_mode="Markdown")

    async def handle_stop(self, update: Any, context: Any) -> None:
        """Handle /stop command (stops daemon if configured, else prompts to stop systemd timer)."""
        if not await self._check_permission(update, Role.OWNER, action="cmd:stop"):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        if self._daemon_service is None:
            await self.handle_scheduler_stop(update, context)
            return

        service = self.get_daemon_service()
        status = service.get_status()
        if not status.get("is_running"):
            if update.message:
                await update.message.reply_text("ℹ️ Daemon hiện đang không hoạt động.")
            return

        try:
            service.stop()
            if update.message:
                await update.message.reply_text("🛑 Đã dừng daemon scheduler.")
        except Exception as exc:
            logger.exception("Failed to stop daemon via Telegram")
            if update.message:
                await update.message.reply_text(f"❌ Lỗi khi dừng daemon: {exc}")

    async def handle_scheduler_stop(self, update: Any, context: Any) -> None:
        """Handle /scheduler-stop command to prompt confirmation for stopping systemd timer."""
        if not await self._check_permission(update, Role.OWNER, action="cmd:scheduler_stop"):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0
        chat_id = getattr(getattr(update, "effective_chat", None), "id", self.configured_chat_id)
        conf = self.confirmation_manager.create("stop", user_id, chat_id)
        text = (
            "⚠️ *Xác nhận Dừng Timer Scheduler (`daily-streak.timer`)*\n\n"
            "Thao tác này sẽ tắt việc tự động gửi video hàng ngày theo lịch trình.\n"
            "Các lượt gửi thủ công bằng `/run` vẫn có thể thực hiện được.\n\n"
            "⏳ *Yêu cầu xác nhận sẽ hết hạn sau 60 giây.*"
        )
        if update.message:
            await update.message.reply_text(text, reply_markup=stop_confirm_keyboard(conf.token), parse_mode="Markdown")

    async def handle_scheduler_start(self, update: Any, context: Any) -> None:
        """Handle /scheduler-start command."""
        if not await self._check_permission(
            update, Role.OPERATOR, refresh_session=(not self._production_read_only_pilot), action="cmd:scheduler_start"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        msg = await self.router.execute_start_timer()
        if update.message:
            await update.message.reply_text(msg, parse_mode="Markdown")

    async def handle_run(self, update: Any, context: Any) -> None:
        """Handle /run command: interactive confirmation with 60s expiration."""
        if not await self._check_permission(
            update, Role.OPERATOR, refresh_session=(not self._production_read_only_pilot), action="cmd:run"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0
        chat_id = getattr(getattr(update, "effective_chat", None), "id", self.configured_chat_id)
        msg_id = getattr(update.message, "message_id", None) if update.message else None

        text, reply_markup = await self.router.render_run_preview(user_id, chat_id, message_id=msg_id)
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    async def handle_cancel_run(self, update: Any, context: Any) -> None:
        """Handle /cancel-run command."""
        if not await self._check_permission(
            update, Role.OPERATOR, refresh_session=(not self._production_read_only_pilot), action="cmd:cancel_run"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        msg = await self.router.execute_cancel_run()
        if update.message:
            await update.message.reply_text(msg, parse_mode="Markdown")

    async def handle_retry(self, update: Any, context: Any) -> None:
        """Handle /retry @username command."""
        if not await self._check_permission(
            update, Role.OPERATOR, refresh_session=(not self._production_read_only_pilot), action="cmd:retry"
        ):
            return
        if await self._reject_if_pilot_read_only(update):
            return

        self._get_config()
        args = getattr(context, "args", []) if context else []
        if not args:
            raw_text = update.message.text.strip() if update.message and update.message.text else ""
            parts = raw_text.split()
            if len(parts) > 1:
                args = parts[1:]

        if not args:
            if update.message:
                await update.message.reply_text("ℹ️ Cú pháp lệnh: `/retry @username`", parse_mode="Markdown")
            return

        target_user = args[0].strip()
        user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0
        chat_id = getattr(getattr(update, "effective_chat", None), "id", self.configured_chat_id)
        msg_id = getattr(update.message, "message_id", None) if update.message else None

        text, reply_markup = await self.router.render_retry_preview(target_user, user_id, chat_id, message_id=msg_id)
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

    # -------------------------------------------------------------------------
    # Dynamic Operator Authentication & Session Commands
    # -------------------------------------------------------------------------

    async def handle_login(self, update: Any, context: Any) -> None:
        """Handle /login <password> exclusively in private chat without logging credentials."""
        msg = getattr(update, "message", None)
        effective_chat = getattr(update, "effective_chat", None)
        effective_user = getattr(update, "effective_user", None)

        chat_id = getattr(effective_chat, "id", None) if effective_chat else None
        raw_chat_type = getattr(effective_chat, "type", None) if effective_chat else None
        chat_type = str(raw_chat_type).lower() if isinstance(raw_chat_type, str) else ""

        user_id: int | None = None
        if effective_user is not None:
            raw_uid = getattr(effective_user, "id", None)
            if isinstance(raw_uid, (int, str)) and not isinstance(raw_uid, bool):
                try:
                    user_id = int(raw_uid)
                except (ValueError, TypeError):
                    pass

        # Best-effort immediate removal of the incoming password message
        msg_deleted = False
        delete_fn = getattr(msg, "delete", None) if msg is not None else None
        if callable(delete_fn):
            try:
                res = delete_fn()
                if inspect.isawaitable(res):
                    res = await res
                msg_deleted = res is not False
            except Exception:
                msg_deleted = False

        async def _reply_login(body: str) -> None:
            if msg is not None:
                try:
                    await msg.reply_text(body, parse_mode="Markdown")
                    return
                except Exception as exc:
                    err_low = str(exc).lower()
                    if "not found" not in err_low and "replied" not in err_low:
                        raise
            if effective_chat is not None and callable(getattr(effective_chat, "send_message", None)):
                await effective_chat.send_message(body, parse_mode="Markdown")

        if chat_type != "private":
            if self.auth_audit_logger is not None:
                self.auth_audit_logger.record(
                    "rejected_privileged_op",
                    user_id=user_id,
                    outcome="denied",
                    details={"action": "login_non_private", "password_message_deleted": msg_deleted},
                )
            role = self.auth_manager.get_role(user_id, chat_id, chat_type=chat_type)
            if role >= Role.VIEWER and msg is not None:
                del_note = (
                    "Tin nhắn chứa mật khẩu đã được xóa."
                    if msg_deleted
                    else "Không thể xóa tự động tin nhắn mật khẩu — vui lòng xóa thủ công ngay."
                )
                await _reply_login(
                    "⛔ *Từ chối đăng nhập:* `/login` chỉ được phép thực hiện trong *chat riêng (DM)* với bot.\n"
                    f"_{del_note}_"
                )
            return

        if user_id is None or user_id <= 0:
            return

        if not self.auth_manager.is_login_eligible_user(user_id, chat_id, chat_type):
            if self.auth_audit_logger is not None:
                self.auth_audit_logger.record(
                    "rejected_privileged_op",
                    user_id=user_id,
                    outcome="denied",
                    details={"action": "login_ineligible", "password_message_deleted": msg_deleted},
                )
            return

        if self.session_store is None:
            if msg is not None:
                await _reply_login("⛔ *Xác thực Operator hiện chưa được cấu hình.*")
            return

        args = getattr(context, "args", None) if context else None
        password = ""
        if isinstance(args, (list, tuple)) and len(args) > 0:
            password = " ".join(str(a) for a in args)
        elif msg is not None and isinstance(getattr(msg, "text", None), str):
            parts = msg.text.split(maxsplit=1)
            if len(parts) > 1:
                password = parts[1].strip()

        if not password:
            if msg is not None:
                await _reply_login(
                    "🔐 *Cú pháp:* `/login <mật_khẩu>`\n"
                    "_Chỉ sử dụng trong chat riêng với bot._"
                )
            return

        try:
            result = self.session_store.authenticate(user_id, password)
        except ConfigSessionStoreError:
            if msg is not None:
                await _reply_login(
                    "⛔ *Lỗi cấu hình xác thực:* Không thể xác minh cấu hình phiên. Hệ thống từ chối cấp quyền."
                )
            return

        del_status_line = (
            "• *Tin nhắn mật khẩu:* `Đã xóa tự động`"
            if msg_deleted
            else "• *Tin nhắn mật khẩu:* `Chưa thể xác nhận xóa — vui lòng xóa thủ công`"
        )

        if result.success:
            status = self.session_store.get_session_status(user_id, touch=False)
            idle_str = _format_duration_compact(status.remaining_idle_seconds)
            abs_str = _format_duration_compact(status.remaining_absolute_seconds)
            if msg is not None:
                await _reply_login(
                    "✅ *Xác thực Operator thành công.*\n\n"
                    f"• *Trạng thái phiên:* `ACTIVE (OPERATOR)`\n"
                    f"• *Thời hạn không hoạt động (Idle):* `{idle_str}`\n"
                    f"• *Thời hạn tối đa (Absolute):* `{abs_str}`\n"
                    f"{del_status_line}"
                )
            return

        if result.status == "LOCKED_OUT":
            rem_str = _format_duration_compact(result.remaining_lockout_seconds)
            if msg is not None:
                await _reply_login(
                    f"🔒 *Tạm khóa xác thực* do vượt quá số lần thử sai. Vui lòng thử lại sau `{rem_str}`.\n"
                    f"{del_status_line}"
                )
            return

        if result.status == "DISABLED":
            if msg is not None:
                await _reply_login("⛔ *Xác thực Operator hiện đang tắt.*")
            return

        if msg is not None:
            await _reply_login(
                "❌ *Xác thực thất bại.* Thông tin đăng nhập không hợp lệ.\n"
                f"{del_status_line}"
            )

    async def handle_logout(self, update: Any, context: Any) -> None:
        """Handle /logout command — revoke caller's active Operator session."""
        msg = getattr(update, "message", None)
        effective_chat = getattr(update, "effective_chat", None)
        effective_user = getattr(update, "effective_user", None)
        chat_id = getattr(effective_chat, "id", None) if effective_chat else None
        raw_chat_type = getattr(effective_chat, "type", None) if effective_chat else None
        chat_type = str(raw_chat_type).lower() if isinstance(raw_chat_type, str) else ""

        user_id: int | None = None
        if effective_user is not None:
            raw_uid = getattr(effective_user, "id", None)
            if isinstance(raw_uid, (int, str)) and not isinstance(raw_uid, bool):
                try:
                    user_id = int(raw_uid)
                except (ValueError, TypeError):
                    pass

        role_before = self.auth_manager.get_role(user_id, chat_id, chat_type=chat_type, touch_session=False)
        revoked = False
        if self.session_store is not None and user_id is not None and user_id > 0:
            try:
                revoked = self.session_store.logout(user_id)
            except ConfigSessionStoreError:
                if role_before >= Role.VIEWER and msg is not None:
                    await msg.reply_text("⛔ *Lỗi đọc trạng thái phiên xác thực.*", parse_mode="Markdown")
                return

        if role_before == Role.UNAUTHORIZED and not revoked:
            return

        if msg is not None:
            if revoked:
                role_after = self.auth_manager.get_role(user_id, chat_id, chat_type=chat_type, touch_session=False)
                await msg.reply_text(
                    f"👋 *Đã thu hồi phiên Operator.* Quyền hiện tại: `{role_after.name}`.",
                    parse_mode="Markdown",
                )
            else:
                await msg.reply_text(
                    f"ℹ️ *Không có phiên Operator động nào đang hoạt động.* Quyền hiện tại: `{role_before.name}`.",
                    parse_mode="Markdown",
                )

    async def handle_session(self, update: Any, context: Any) -> None:
        """Handle /session command — display role and session lifetimes without refreshing idle timeout."""
        if not await self._check_permission(update, Role.VIEWER, refresh_session=False, action="cmd:session"):
            return

        msg = getattr(update, "message", None)
        effective_chat = getattr(update, "effective_chat", None)
        effective_user = getattr(update, "effective_user", None)
        chat_id = getattr(effective_chat, "id", None) if effective_chat else None
        raw_chat_type = getattr(effective_chat, "type", None) if effective_chat else None
        chat_type = str(raw_chat_type).lower() if isinstance(raw_chat_type, str) else ""

        user_id: int | None = None
        if effective_user is not None:
            raw_uid = getattr(effective_user, "id", None)
            if isinstance(raw_uid, (int, str)) and not isinstance(raw_uid, bool):
                try:
                    user_id = int(raw_uid)
                except (ValueError, TypeError):
                    pass

        actual_role = self.auth_manager.get_role(user_id, chat_id, chat_type=chat_type, touch_session=False)
        session_lines = [
            "🪪 *Trạng thái phiên & quyền hạn*\n",
            f"• *Quyền hạn hiện tại:* `{actual_role.name}`",
        ]

        if self.session_store is not None and user_id is not None:
            try:
                status = self.session_store.get_session_status(user_id, touch=False)
            except ConfigSessionStoreError:
                if msg is not None:
                    await msg.reply_text("⛔ *Lỗi cấu hình xác thực (fail-closed).*")
                return

            session_lines.append(f"• *Phiên Operator động:* `{status.status}`")
            if status.active:
                idle_str = _format_duration_compact(status.remaining_idle_seconds)
                abs_str = _format_duration_compact(status.remaining_absolute_seconds)
                session_lines.append(f"• *Thời hạn Idle còn lại:* `{idle_str}`")
                session_lines.append(f"• *Thời hạn Absolute còn lại:* `{abs_str}`")
                if status.expiring_soon:
                    session_lines.append("⚠️ *Cảnh báo:* Phiên Operator sắp hết hạn.")
            else:
                session_lines.append("• *Thời hạn Idle còn lại:* `0 giây`")
                session_lines.append("• *Thời hạn Absolute còn lại:* `0 giây`")
        else:
            session_lines.append("• *Phiên Operator động:* `NONE`")

        if msg is not None:
            await msg.reply_text("\n".join(session_lines), parse_mode="Markdown")

    @staticmethod
    def _extract_command_args(update: Any, context: Any) -> list[str]:
        raw_args = getattr(context, "args", None) if context is not None else None
        if isinstance(raw_args, (list, tuple)) and raw_args:
            return [str(arg).strip() for arg in raw_args if str(arg).strip()]
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        text = getattr(msg, "text", None) if msg is not None else None
        if isinstance(text, str) and text.strip():
            parts = text.strip().split()
            if len(parts) > 1:
                return [p.strip() for p in parts[1:] if p.strip()]
        return []

    @staticmethod
    def _parse_numeric_telegram_id(args: Sequence[str]) -> int | None:
        if len(args) != 1:
            return None
        token = str(args[0]).strip()
        if not token.isdigit():
            return None
        uid = int(token)
        return uid if uid > 0 else None

    async def handle_whoami(self, update: Any, context: Any) -> None:
        """Handle /whoami for all users without mutating config or refreshing Operator sessions."""
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        if msg is None:
            return

        effective_chat = getattr(update, "effective_chat", None)
        effective_user = getattr(update, "effective_user", None)
        chat_id = getattr(effective_chat, "id", None) if effective_chat else None
        raw_chat_type = getattr(effective_chat, "type", None) if effective_chat else None
        chat_type = str(raw_chat_type).lower() if isinstance(raw_chat_type, str) else "unknown"

        user_id: int | None = None
        if effective_user is not None:
            raw_uid = getattr(effective_user, "id", None)
            if isinstance(raw_uid, (int, str)) and not isinstance(raw_uid, bool):
                try:
                    parsed = int(raw_uid)
                    if parsed > 0:
                        user_id = parsed
                except (ValueError, TypeError):
                    pass

        role = self.auth_manager.get_role(user_id, chat_id, chat_type=chat_type, touch_session=False)
        uid_text = str(user_id) if user_id is not None else "unknown"
        chat_text = str(chat_id) if chat_id is not None else "unknown"

        lines = [
            "🪪 *Thông tin định danh Telegram*\n",
            f"• *User ID:* `{sanitize_telegram_code(uid_text)}`",
            f"• *Chat ID:* `{sanitize_telegram_code(chat_text)}` (`{sanitize_telegram_code(chat_type)}`)",
            f"• *Quyền hạn hiện tại:* `{role.name}`",
        ]
        if role == Role.UNAUTHORIZED:
            lines.append(
                "\nℹ️ Nếu bạn là người vận hành được cấp mật khẩu, hãy dùng `/login` trong chat riêng với bot. "
                "Quyền Owner đầu tiên chỉ có thể khởi tạo trực tiếp qua CLI `streak auth init-owner`."
            )
        await msg.reply_text("\n".join(lines), parse_mode="Markdown")

    async def handle_owners(self, update: Any, context: Any) -> None:
        """Handle /owners (OWNER only) — list configured Telegram Owner IDs."""
        if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="cmd:owners"):
            return
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        if msg is None:
            return
        if self.owner_manager is None:
            await msg.reply_text("⛔ *Quản lý Owner không khả dụng (lỗi cấu hình).*", parse_mode="Markdown")
            return

        try:
            owners = self.owner_manager.list_owners()
        except ConfigSessionStoreError as exc:
            await msg.reply_text(
                f"⛔ *Không thể đọc danh sách Owner (fail-closed):*\n`{sanitize_telegram_code(exc)}`",
                parse_mode="Markdown",
            )
            return

        caller_id = getattr(getattr(update, "effective_user", None), "id", None)
        lines = [f"👑 *Danh sách Owner hiện tại ({len(owners)})*\n"]
        if not owners:
            lines.append("• _(Chưa có Owner nào được cấu hình)_")
        else:
            for uid in owners:
                tag = " _(bạn)_" if caller_id is not None and str(uid) == str(caller_id) else ""
                lines.append(f"• `{uid}`{tag}")
        await msg.reply_text("\n".join(lines), parse_mode="Markdown")

    async def handle_add_owner(self, update: Any, context: Any) -> None:
        """Handle /add-owner <telegram_user_id> (OWNER only, two-step confirmation)."""
        if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="cmd:add_owner"):
            return
        if await self._reject_if_pilot_read_only(update):
            return
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        if msg is None:
            return
        if self.owner_manager is None:
            await msg.reply_text("⛔ *Quản lý Owner không khả dụng (lỗi cấu hình).*", parse_mode="Markdown")
            return

        args = self._extract_command_args(update, context)
        target_uid = self._parse_numeric_telegram_id(args)
        if target_uid is None:
            await msg.reply_text(
                "ℹ️ *Cú pháp:* `/add-owner <telegram_user_id>`\nVui lòng cung cấp 1 Telegram numeric User ID dương.",
                parse_mode="Markdown",
            )
            return

        try:
            owners = self.owner_manager.list_owners()
        except ConfigSessionStoreError as exc:
            await msg.reply_text(
                f"⛔ *Lỗi cấu hình xác thực (fail-closed):*\n`{sanitize_telegram_code(exc)}`",
                parse_mode="Markdown",
            )
            return

        if target_uid in owners:
            await msg.reply_text(f"ℹ️ Người dùng `{target_uid}` đã là Owner.", parse_mode="Markdown")
            return

        user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0
        chat_id = getattr(getattr(update, "effective_chat", None), "id", self.configured_chat_id)
        conf = self.confirmation_manager.create(
            "add_owner",
            user_id,
            chat_id,
            target=str(target_uid),
            ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
            metadata={"target_user_id": target_uid},
        )
        text = (
            "👑 *Xác nhận thêm Owner mới*\n\n"
            f"• *User ID sẽ thêm:* `{target_uid}`\n"
            f"• *Số Owner hiện tại:* `{len(owners)}`\n\n"
            "⏳ *Yêu cầu xác nhận sẽ hết hạn sau 60 giây.*"
        )
        await msg.reply_text(text, reply_markup=owner_add_confirm_keyboard(conf.token), parse_mode="Markdown")

    async def handle_remove_owner(self, update: Any, context: Any) -> None:
        """Handle /remove-owner <telegram_user_id> (OWNER only, last-Owner protected)."""
        if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="cmd:remove_owner"):
            return
        if await self._reject_if_pilot_read_only(update):
            return
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        if msg is None:
            return
        if self.owner_manager is None:
            await msg.reply_text("⛔ *Quản lý Owner không khả dụng (lỗi cấu hình).*", parse_mode="Markdown")
            return

        args = self._extract_command_args(update, context)
        target_uid = self._parse_numeric_telegram_id(args)
        if target_uid is None:
            await msg.reply_text(
                "ℹ️ *Cú pháp:* `/remove-owner <telegram_user_id>`\nVui lòng cung cấp 1 Telegram numeric User ID dương.",
                parse_mode="Markdown",
            )
            return

        try:
            owners = self.owner_manager.list_owners()
        except ConfigSessionStoreError as exc:
            await msg.reply_text(
                f"⛔ *Lỗi cấu hình xác thực (fail-closed):*\n`{sanitize_telegram_code(exc)}`",
                parse_mode="Markdown",
            )
            return

        if target_uid not in owners:
            await msg.reply_text(f"ℹ️ Người dùng `{target_uid}` hiện không phải là Owner.", parse_mode="Markdown")
            return
        if len(owners) <= 1:
            await msg.reply_text(
                f"⛔ *Không thể gỡ Owner cuối cùng (`{target_uid}`).*\n"
                "Hệ thống yêu cầu giữ lại ít nhất 1 Owner.",
                parse_mode="Markdown",
            )
            return

        user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0
        chat_id = getattr(getattr(update, "effective_chat", None), "id", self.configured_chat_id)
        self_removal = int(user_id) == target_uid
        conf = self.confirmation_manager.create(
            "remove_owner",
            user_id,
            chat_id,
            target=str(target_uid),
            ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
            metadata={"target_user_id": target_uid, "self_removal": self_removal},
        )
        warn_self = (
            "\n⚠️ *Cảnh báo tự gỡ quyền (Self-Removal):* Bạn đang yêu cầu tự gỡ quyền Owner của chính mình. "
            "Mọi phiên Operator (nếu có) cũng sẽ bị thu hồi ngay lập tức.\n"
            if self_removal
            else ""
        )
        text = (
            "⚠️ *Xác nhận gỡ quyền Owner*\n\n"
            f"• *User ID sẽ gỡ:* `{target_uid}`\n"
            f"• *Số Owner còn lại sau khi gỡ:* `{len(owners) - 1}`\n"
            f"{warn_self}\n"
            "⏳ *Yêu cầu xác nhận sẽ hết hạn sau 60 giây.*"
        )
        await msg.reply_text(text, reply_markup=owner_remove_confirm_keyboard(conf.token), parse_mode="Markdown")

    async def handle_video_health(self, update: Any, context: Any) -> None:
        """Handle /video-health (VIEWER read-only, Owner sees two-step reset controls)."""
        if not await self._check_permission(update, Role.VIEWER, refresh_session=False, action="cmd:video_health"):
            return
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        if msg is None:
            return
        _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER, refresh_session=False)
        self._get_config()
        text, markup = await self.router.render_video_health(role=actual_role)
        await msg.reply_text(text, reply_markup=markup, parse_mode="Markdown")

    async def _run_read_only_reconcile(self, cfg: Mapping[str, Any], attempt: Any) -> dict[str, Any]:
        """Run read-only DM delivery verification without triggering any send mutation."""
        if self._unconfirmed_reconciler is None:
            return {
                "outcome": "inconclusive",
                "evidence": "Không có nguồn đối soát DM trực tiếp; giữ nguyên UNCONFIRMED.",
            }
        try:
            res = self._unconfirmed_reconciler(cfg, attempt)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, Mapping):
                return dict(res)
            return {"outcome": "inconclusive", "evidence": "Kết quả đối soát không hợp lệ."}
        except Exception as exc:
            return {"outcome": "inconclusive", "evidence": f"Lỗi đối soát read-only: {exc}"}

    async def handle_unconfirmed(self, update: Any, context: Any) -> None:
        """Handle /unconfirmed [stats | manage | groups | all | <attempt_id> | resolve <attempt_id>]."""
        args = list(getattr(context, "args", None) or [])
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        if msg is None:
            return

        if args and str(args[0]).strip().lower() == "resolve":
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="cmd:unconfirmed_resolve"):
                return
            if len(args) < 2 or not str(args[1]).strip():
                await msg.reply_text("Cú pháp: `/unconfirmed resolve <attempt_id>`", parse_mode="Markdown")
                return
            self._get_config()
            text, markup = await self.router.render_unconfirmed_resolve(str(args[1]).strip())
            await msg.reply_text(text, reply_markup=markup, parse_mode="Markdown")
            return

        if not await self._check_permission(update, Role.VIEWER, refresh_session=False, action="cmd:unconfirmed"):
            return
        _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER, refresh_session=False)
        self._get_config()
        sub = str(args[0]).strip().lower() if args else ""
        if not sub:
            text, markup = await self.router.render_unconfirmed_list(page=1)
        elif sub == "stats":
            text, markup = await self.router.render_unconfirmed_stats()
        elif sub == "manage":
            text, markup = await self.router.render_unconfirmed_manage_menu()
        elif sub == "groups":
            text, markup = await self.router.render_unconfirmed_video_groups()
        elif sub == "all":
            tok: str | None = None
            if actual_role >= Role.OWNER:
                uid, cid = self._extract_user_chat(update)
                from daily_streak.unconfirmed_resolution import BulkScope, select_eligible_unconfirmed_for_scope

                try:
                    _, ids = select_eligible_unconfirmed_for_scope(
                        get_data_dir(self._get_config(), account_name=self.account_name),
                        scope=BulkScope.ALL,
                        strict=True,
                    )
                    if ids:
                        self._invalidate_pending_all_tokens(uid, cid)
                        conf = self.confirmation_manager.create(
                            "unconfirmed_all_preview",
                            uid,
                            cid,
                            target="ALL",
                            ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                            metadata={"scope": "ALL", "attempt_ids": ids},
                        )
                        tok = conf.token
                except Exception:
                    tok = None
            text, markup = await self.router.render_unconfirmed_all_preview(token=tok, role=actual_role)
        else:
            text, markup = await self.router.render_unconfirmed_detail(str(args[0]).strip())
        await msg.reply_text(text, reply_markup=markup, parse_mode="Markdown")

    def _extract_user_chat(self, update: Any) -> tuple[int, str]:
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        uid = int(getattr(user, "id", 0) or 0)
        cid = str(getattr(chat, "id", "") or "").strip()
        return uid, cid

    def _record_retired_prompt(self, prompt_message_id: Any, status: str, owner_id: int, chat_id: str) -> None:
        """Track retired ForceReply prompt IDs (bounded) so late/cancelled replies get explicit feedback."""
        if prompt_message_id is not None:
            try:
                mid = int(prompt_message_id)
                self._retired_phrase_prompts[mid] = (str(status), int(owner_id), str(chat_id).strip())
                if len(self._retired_phrase_prompts) > 200:
                    oldest_key = next(iter(self._retired_phrase_prompts))
                    self._retired_phrase_prompts.pop(oldest_key, None)
            except (TypeError, ValueError):
                pass
        key = (int(owner_id), str(chat_id).strip())
        self._recent_retired_all_by_user_chat[key] = str(status)
        if len(self._recent_retired_all_by_user_chat) > 200:
            oldest_uk = next(iter(self._recent_retired_all_by_user_chat))
            self._recent_retired_all_by_user_chat.pop(oldest_uk, None)

    def _sweep_expired_phrase_prompts(self) -> None:
        """Capture expired phrase-confirmation prompt metadata before cleanup_expired() removes tokens."""
        for tok, conf in list(self._confirmations.items()):
            if conf.action == "unconfirmed_all_close_phrase" and conf.is_expired():
                pmid = conf.metadata.get("prompt_message_id") or conf.message_id
                self._record_retired_prompt(pmid, "expired", conf.user_id, conf.chat_id)
                conf.consumed = True
                self._confirmations.pop(tok, None)

    def _invalidate_pending_all_tokens(self, user_id: int, chat_id: str) -> None:
        """Invalidate older pending ALL tokens strictly for (user_id, chat_id)."""
        clean_cid = str(chat_id).strip()
        for tok, conf in list(self._confirmations.items()):
            if (
                conf.user_id == int(user_id)
                and conf.chat_id == clean_cid
                and conf.action in ("unconfirmed_all_preview", "unconfirmed_all_action", "unconfirmed_all_close_phrase")
            ):
                if conf.action == "unconfirmed_all_close_phrase":
                    pmid = conf.metadata.get("prompt_message_id") or conf.message_id
                    self._record_retired_prompt(pmid, "cancelled", conf.user_id, conf.chat_id)
                conf.consumed = True
                self._confirmations.pop(tok, None)

    async def _execute_bulk_reconcile(
        self,
        *,
        cfg: Mapping[str, Any],
        user_id: int,
        chat_id: str,
        scope: Any,
        video_key: str | None,
        expected_ids: list[str],
    ) -> tuple[bool, str]:
        """Run read-only reconciliation over a locked, revalidated bulk attempt set."""
        import secrets
        from daily_streak.unconfirmed_resolution import (
            BulkScope,
            UnconfirmedResolutionStore,
            UnconfirmedStoreError,
            select_eligible_unconfirmed_for_scope,
        )

        data_dir = get_data_dir(cfg, account_name=self.account_name)
        if RunLock(data_dir).is_active() or self._sender_lock.locked():
            return False, "⚠️ Tiến trình gửi đang hoạt động (`send.lock`). Không thể đối soát hàng loạt lúc này."

        op_id = f"bulk_recon_{secrets.token_hex(4)}"
        expected_sorted = sorted({str(a).strip() for a in expected_ids if str(a).strip()})
        res_store = UnconfirmedResolutionStore(data_dir, now_provider=self.now_provider)

        async with self._bulk_op_lock:
            if RunLock(data_dir).is_active() or self._sender_lock.locked():
                return False, "⚠️ Tiến trình gửi đang hoạt động (`send.lock`). Đã hủy đối soát hàng loạt."
            try:
                attempts, current_sorted = select_eligible_unconfirmed_for_scope(
                    data_dir,
                    scope=scope,
                    video_key=video_key,
                    strict=True,
                )
            except UnconfirmedStoreError as exc:
                return False, f"⛔ Lỗi đọc resolution store (Fail-Closed): `{sanitize_telegram_code(exc)}`"

            if current_sorted != expected_sorted:
                return (
                    False,
                    "⚠️ *Dữ liệu đã thay đổi sau khi xem trước — xác nhận cũ đã bị hủy.*\n\n"
                    f"• Dự kiến: `{len(expected_sorted)}` | Hiện tại: `{len(current_sorted)}`\n"
                    "Vui lòng mở lại preview và xác nhận trên danh sách mới.",
                )

            verified_count = 0
            not_sent_count = 0
            ambiguous_count = 0
            failed_details: list[dict[str, str]] = []
            reconciled_results: list[dict[str, str]] = []

            for att in attempts:
                aid = str(getattr(att, "attempt_id", "")).strip()
                try:
                    recon = await self._run_read_only_reconcile(cfg, att)
                    outcome = str(recon.get("outcome") or "inconclusive").strip().lower()
                    evidence = str(recon.get("evidence") or "")
                    if outcome == "verified":
                        res_store.record_reconciled_verified(att, actor_id=int(user_id), evidence=evidence, reason=f"bulk_reconcile:{op_id}")
                        verified_count += 1
                        reconciled_results.append({"attempt_id": aid, "outcome": "VERIFIED"})
                    elif outcome == "confirmed_not_sent":
                        res_store.record_reconciled_not_sent(att, actor_id=int(user_id), evidence=evidence, reason=f"bulk_reconcile:{op_id}")
                        not_sent_count += 1
                        reconciled_results.append({"attempt_id": aid, "outcome": "CONFIRMED_NOT_SENT"})
                    else:
                        res_store.record_reconciled_inconclusive(att, actor_id=int(user_id), evidence=evidence, reason=f"bulk_reconcile:{op_id}")
                        ambiguous_count += 1
                        reconciled_results.append({"attempt_id": aid, "outcome": "UNCONFIRMED"})
                except Exception as exc:
                    failed_details.append({"attempt_id": aid, "reason": str(exc)})
                    reconciled_results.append({"attempt_id": aid, "outcome": "FAILED"})

            res_store.record_bulk_audit_event(
                operation_id=op_id,
                actor_id=int(user_id),
                chat_id=chat_id,
                action="RECONCILE",
                scope=scope.value if isinstance(scope, BulkScope) else str(scope),
                canonical_video_id=video_key,
                requested_count=len(expected_sorted),
                processed_count=len(reconciled_results),
                reconciled_results=reconciled_results,
                failed_attempts=failed_details,
                confirmation_result="confirmed",
            )

        lines = [
            "🔍 *RECONCILIATION COMPLETE*\n",
            f"• *Operation ID:* `{op_id}`",
            f"• *Checked:* `{len(expected_sorted)}`",
            f"• *Verified delivered:* `{verified_count}`",
            f"• *Verified not sent:* `{not_sent_count}`",
            f"• *Still ambiguous:* `{ambiguous_count}`",
        ]
        if failed_details:
            lines.append(f"• *Failed:* `{len(failed_details)}`")
            for item in failed_details[:5]:
                lines.append(f"  - `{sanitize_telegram_code(item['attempt_id'])}`: `{sanitize_telegram_code(item['reason'][:60])}`")
        lines.append("\nNo automatic retry performed.")
        return True, "\n".join(lines)

    async def _execute_bulk_close(
        self,
        *,
        cfg: Mapping[str, Any],
        user_id: int,
        chat_id: str,
        scope: Any,
        video_key: str | None,
        expected_ids: list[str],
    ) -> tuple[bool, str]:
        """Execute validated bulk CLOSE WITHOUT RETRY under lock with stale-set protection."""
        import secrets
        from daily_streak.schedule import schedule_from_config
        from daily_streak.unconfirmed_resolution import (
            StaleBulkSelectionError,
            UnconfirmedResolutionStore,
            UnconfirmedStoreError,
            select_eligible_unconfirmed_for_scope,
        )

        data_dir = get_data_dir(cfg, account_name=self.account_name)
        if RunLock(data_dir).is_active() or self._sender_lock.locked():
            return False, "⚠️ Tiến trình gửi đang hoạt động (`send.lock`). Không thể đóng hàng loạt lúc này."

        op_id = f"bulk_close_{secrets.token_hex(4)}"
        sched = schedule_from_config(cfg)
        now_dt = self.now_provider()
        local_now = now_dt.astimezone(sched.timezone) if now_dt.tzinfo else now_dt.replace(tzinfo=timezone.utc).astimezone(sched.timezone)
        res_store = UnconfirmedResolutionStore(data_dir, now_provider=self.now_provider)

        async with self._bulk_op_lock:
            if RunLock(data_dir).is_active() or self._sender_lock.locked():
                return False, "⚠️ Tiến trình gửi đang hoạt động (`send.lock`). Đã hủy đóng hàng loạt."
            try:
                report = res_store.bulk_close_without_retry(
                    expected_ids,
                    actor_id=int(user_id),
                    chat_id=chat_id,
                    scope=scope,
                    canonical_video_id=video_key,
                    logical_date=local_now.strftime("%Y-%m-%d"),
                    operation_id=op_id,
                )
            except StaleBulkSelectionError as exc:
                try:
                    _, cur_ids = select_eligible_unconfirmed_for_scope(data_dir, scope=scope, video_key=video_key, strict=True)
                    cur_count = str(len(cur_ids))
                except Exception:
                    cur_count = "unknown"
                return (
                    False,
                    "⚠️ *Dữ liệu đã thay đổi sau khi xem trước — xác nhận cũ đã bị hủy.*\n\n"
                    f"• `{sanitize_telegram_code(exc)}`\n"
                    f"• Số lượng hiện tại: `{cur_count}`\n"
                    "Vui lòng tạo preview mới và xác nhận lại.",
                )
            except UnconfirmedStoreError as exc:
                return False, f"⛔ Lỗi đọc resolution store (Fail-Closed): `{sanitize_telegram_code(exc)}`"

        lines = [
            "🗂 *BULK CLOSE SUMMARY*\n",
            f"• *Operation ID:* `{report.operation_id}`",
            f"• *Requested:* `{report.requested}`",
            f"• *Closed:* `{report.closed}`",
            f"• *Skipped:* `{report.skipped}`",
            f"• *Failed:* `{report.failed}`",
        ]
        if report.skipped_details:
            lines.append("\n*Skipped:*")
            for item in report.skipped_details[:5]:
                lines.append(f"• `{sanitize_telegram_code(item['attempt_id'])}`: `{sanitize_telegram_code(item['reason'][:60])}`")
        if report.failed_details:
            lines.append("\n*Failed:*")
            for item in report.failed_details[:5]:
                lines.append(f"• `{sanitize_telegram_code(item['attempt_id'])}`: `{sanitize_telegram_code(item['reason'][:60])}`")
        lines.extend([
            "\nThe original attempt history has been preserved.",
            "No messages were sent.",
        ])
        return True, "\n".join(lines)

    async def handle_bulk_close_all_phrase(self, update: Any, context: Any) -> None:
        """Handle explicit ForceReply confirmation 'CLOSE ALL <N>' in both groups and private chats."""
        msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
        if msg is None:
            return
        raw_text = str(getattr(msg, "text", "") or "").strip()
        if not raw_text:
            return
        user_id, chat_id = self._extract_user_chat(update)
        if not user_id or not chat_id:
            return

        # Capture expired ForceReply prompts BEFORE cleanup_expired() purges them
        self._sweep_expired_phrase_prompts()
        self.confirmation_manager.cleanup_expired()

        reply_to_msg = getattr(msg, "reply_to_message", None)
        reply_to_id: int | None = None
        if reply_to_msg is not None:
            raw_rid = getattr(reply_to_msg, "message_id", None)
            if raw_rid is not None:
                try:
                    reply_to_id = int(raw_rid)
                except (TypeError, ValueError):
                    reply_to_id = None

        # Path 1: reply targets an active unconfirmed_all_close_phrase prompt message
        if reply_to_id is not None:
            matched_tok: str | None = None
            matched_conf: RunConfirmation | None = None
            for tok, conf in list(self._confirmations.items()):
                if conf.action != "unconfirmed_all_close_phrase":
                    continue
                pmid = conf.metadata.get("prompt_message_id") or conf.message_id
                if pmid is not None and int(pmid) == reply_to_id:
                    matched_tok = tok
                    matched_conf = conf
                    break

            if matched_conf is not None and matched_tok is not None:
                _, role, _ = self.auth_manager.is_authorized(update, Role.OWNER, refresh_session=False)
                if matched_conf.chat_id != chat_id or matched_conf.user_id != user_id or role < Role.OWNER:
                    await msg.reply_text("You are not authorized to confirm this operation.")
                    return
                if matched_conf.is_expired():
                    self._record_retired_prompt(reply_to_id, "expired", matched_conf.user_id, matched_conf.chat_id)
                    matched_conf.consumed = True
                    self._confirmations.pop(matched_tok, None)
                    await msg.reply_text("Confirmation expired.\n\nNo attempts were modified.\nPlease generate a new preview.")
                    return
                expected_phrase = str(matched_conf.metadata.get("expected_phrase") or "")
                if raw_text != expected_phrase:
                    await msg.reply_text(
                        f"Invalid confirmation phrase.\n\nExpected: {expected_phrase}\n\nNo attempts were modified."
                    )
                    return

                valid, consumed_conf, reason = self.confirmation_manager.validate_and_consume(
                    matched_tok, user_id, chat_id, expected_action="unconfirmed_all_close_phrase"
                )
                if not valid or consumed_conf is None:
                    await msg.reply_text(f"Confirmation expired.\n\nNo attempts were modified.\n({reason})")
                    return
                self._record_retired_prompt(reply_to_id, "consumed", user_id, chat_id)
                if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_all_close_dispatch"):
                    return

                from daily_streak.unconfirmed_resolution import BulkScope

                expected_ids = list(consumed_conf.metadata.get("attempt_ids") or [])
                try:
                    _, summary_text = await self._execute_bulk_close(
                        cfg=self._get_config(),
                        user_id=user_id,
                        chat_id=chat_id,
                        scope=BulkScope.ALL,
                        video_key=None,
                        expected_ids=expected_ids,
                    )
                except Exception as exc:
                    logger.error(
                        "Unexpected error during CLOSE ALL execution (chat_id=%s, user_id=%s, count=%d): %s",
                        chat_id,
                        user_id,
                        len(expected_ids),
                        exc,
                    )
                    await msg.reply_text("❌ Bulk close failed due to an unexpected internal error. No retry was performed.")
                    return
                await msg.reply_text(summary_text, parse_mode="Markdown")
                return

            # Path 2: reply targets a retired (cancelled / expired / consumed) prompt message
            retired = self._retired_phrase_prompts.get(reply_to_id)
            if retired is not None:
                ret_status, owner_id, orig_chat_id = retired
                _, role, _ = self.auth_manager.is_authorized(update, Role.OWNER, refresh_session=False)
                if user_id != owner_id or chat_id != orig_chat_id or role < Role.OWNER:
                    await msg.reply_text("You are not authorized to confirm this operation.")
                    return
                if ret_status == "cancelled":
                    await msg.reply_text(
                        "This operation was already cancelled.\n\nNo attempts were modified.\nPlease generate a new preview."
                    )
                else:
                    await msg.reply_text(
                        "Confirmation expired.\n\nNo attempts were modified.\nPlease generate a new preview."
                    )
                return

        # Path 3: non-reply CLOSE ALL text guidance (never silently ignore expected Owner confirmation attempts)
        if raw_text.upper().startswith("CLOSE ALL"):
            has_active_for_user_chat = any(
                conf.action == "unconfirmed_all_close_phrase"
                and not conf.consumed
                and not conf.is_expired()
                and conf.user_id == user_id
                and conf.chat_id == chat_id
                for conf in self._confirmations.values()
            )
            if has_active_for_user_chat:
                await msg.reply_text("Please reply directly to the FINAL CONFIRMATION message.")
                return
            recent_state = self._recent_retired_all_by_user_chat.get((user_id, chat_id))
            if recent_state == "cancelled":
                await msg.reply_text(
                    "This operation was already cancelled.\n\nNo attempts were modified.\nPlease generate a new preview."
                )
                return
            if recent_state == "expired":
                await msg.reply_text("Confirmation expired.\n\nNo attempts were modified.\nPlease generate a new preview.")
                return

        # Path 4: ordinary unrelated text message — return silently without interfering with other handlers
        return

    # -------------------------------------------------------------------------
    # Callback Query Router
    # -------------------------------------------------------------------------

    async def handle_callback(self, update: Any, context: Any) -> None:
        """Handle inline button callback queries."""
        query = update.callback_query
        if not query:
            return

        # Universal server-side RBAC entry gate: reject UNAUTHORIZED without refreshing session
        if not await self._check_permission(update, Role.VIEWER, refresh_session=False, action="callback_entry"):
            return
        _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER, refresh_session=False)

        data = str(query.data or "").strip()
        user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0
        chat_id = getattr(getattr(update, "effective_chat", None), "id", self.configured_chat_id)

        # 1. Streaks Refresh (privileged: triggers external TikTok API/ADB query & updates StreakCache)
        if data == "streaks_refresh":
            if not await self._check_permission(update, Role.OPERATOR, refresh_session=False, action="streaks_refresh"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            if self._streaks_refresh_lock.locked():
                await query.answer("Đang trong quá trình làm mới streak, vui lòng đợi...", show_alert=True)
                return

            config = self._get_config()
            data_dir = get_data_dir(config, account_name=self.account_name)
            from daily_streak.lock import StreakLock

            streak_lock = StreakLock(data_dir)
            if streak_lock.is_active():
                await query.answer("Tiến trình làm mới streak khác đang chạy (`streak.lock`)!", show_alert=True)
                return

            if not await self._check_permission(update, Role.OPERATOR, refresh_session=True, action="streaks_refresh_dispatch"):
                return
            await query.answer("Đang làm mới dữ liệu streak từ TikTok...")
            asyncio.create_task(self._execute_streaks_refresh(query))
            return

        # 2. Run Confirm / Cancel
        if data.startswith("run_confirm:") or data.startswith("run_cancel:"):
            if not await self._check_permission(update, Role.OPERATOR, refresh_session=False, action="run_callback"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            action, token = data.split(":", 1)

            if action == "run_cancel":
                conf = self._confirmations.get(token)
                if not conf or conf.consumed or conf.is_expired():
                    await query.answer("Yêu cầu đã hết hạn hoặc đã được xử lý.", show_alert=True)
                    try:
                        await query.edit_message_text(
                            "⚠️ *Yêu cầu chạy thủ công đã hết hạn hoặc không còn hiệu lực.*",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass
                    return

                cancelled, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not cancelled:
                    await query.answer(cancel_msg, show_alert=True)
                    return

                if not await self._check_permission(update, Role.OPERATOR, refresh_session=True, action="run_cancel"):
                    return
                await query.answer("Đã hủy.")
                try:
                    await query.edit_message_text("❌ *Đã hủy lệnh gửi link TikTok.*", parse_mode="Markdown")
                except Exception:
                    pass
                return

            # action == "run_confirm"
            valid, conf_ret, reason = self.confirmation_manager.validate_and_consume(token, user_id, chat_id, expected_action="run")
            if not valid:
                await query.answer(reason or "Yêu cầu đã hết hạn hoặc đã được xử lý.", show_alert=True)
                return

            config = self._get_config()
            data_dir = get_data_dir(config, account_name=self.account_name)
            run_lock = RunLock(data_dir)

            if self._sender_lock.locked() or run_lock.is_active():
                await query.answer("Tiến trình gửi đang bận!", show_alert=True)
                try:
                    await query.edit_message_text(
                        "⚠️ *Không thể thực hiện:* Một tiến trình gửi link khác đang hoạt động (`send.lock`).",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            pause_store = PauseStore(data_dir)
            if pause_store.is_paused():
                await query.answer("Hệ thống đang tạm dừng!", show_alert=True)
                try:
                    await query.edit_message_text(
                        "⏸ *Không thể thực hiện:* Hệ thống đang ở trạng thái Tạm dừng (`/pause`).",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            # Pre-side-effect revalidation & idle renewal right before dispatching sender
            if not await self._check_permission(update, Role.OPERATOR, refresh_session=True, action="run_confirm_dispatch"):
                return

            await query.answer("Đang bắt đầu lượt gửi link...")
            try:
                await query.edit_message_text(
                    "⏳ *Đang tiến hành gửi link TikTok hôm nay...*\nKết quả sẽ được cập nhật ngay khi hoàn tất.",
                    parse_mode="Markdown",
                )
            except Exception:
                pass

            target_chat_id = query.message.chat_id if query.message else chat_id
            asyncio.create_task(self._execute_manual_send(target_chat_id))
            return

        # 3. Navigation Menus & Other v2 Callbacks
        if data.startswith("menu:"):
            screen = data.split(":", 1)[1]
            # Validate known screen names before role dispatch to reject forged menu:* payloads
            base_screen = screen.split(":", 1)[0] if ":" in screen else screen
            valid_paginated_menus = ("recipients", "videos", "history", "logs")
            valid_single_menus = (
                "main",
                "dashboard",
                "scheduler",
                "run_preview",
                "recipients",
                "videos",
                "failed",
                "history",
                "logs",
                "health",
                "backup",
                "version",
                "help",
                "stop_preview",
            )
            page = 1
            if ":" in screen:
                if base_screen not in valid_paginated_menus:
                    await query.answer("Thao tác không hợp lệ hoặc không được hỗ trợ.", show_alert=True)
                    return
                page_str = screen.split(":", 1)[1]
                if not page_str.isdigit() or int(page_str) <= 0:
                    await query.answer("Thao tác không hợp lệ hoặc không được hỗ trợ.", show_alert=True)
                    return
                page = int(page_str)
            elif screen not in valid_single_menus:
                await query.answer("Thao tác không hợp lệ hoặc không được hỗ trợ.", show_alert=True)
                return

            # Server-side role enforcement per menu destination
            if base_screen in ("run_preview", "logs", "scheduler"):
                req_role = Role.OPERATOR
            elif base_screen in ("stop_preview", "backup"):
                req_role = Role.OWNER
            else:
                req_role = Role.VIEWER

            if not await self._check_permission(
                update,
                req_role,
                refresh_session=(not self._production_read_only_pilot),
                action=f"menu:{base_screen}",
            ):
                return
            if req_role > Role.VIEWER and await self._reject_if_pilot_read_only(update):
                return
            _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER, refresh_session=False)

            await query.answer()
            if screen == "main":
                text, markup = await self.router.render_main_menu(
                    role=actual_role,
                    pilot_read_only=self._production_read_only_pilot,
                )
            elif screen == "dashboard":
                text, markup = await self.router.render_dashboard()
            elif screen == "scheduler":
                text, markup = await self.router.render_scheduler(role=actual_role)
            elif screen == "run_preview":
                text, markup = await self.router.render_run_preview(user_id, chat_id)
            elif base_screen == "recipients":
                text, markup = await self.router.render_recipients(page=page)
            elif base_screen == "videos":
                text, markup = await self.router.render_videos(page=page)
            elif screen == "failed":
                text, markup = await self.router.render_failed()
            elif base_screen == "history":
                text, markup = await self.router.render_history(page=page)
            elif base_screen == "logs":
                text, markup = await self.router.render_logs(page=page)
            elif screen == "health":
                text, markup = await self.router.render_health()
            elif screen == "backup":
                text, markup = await self.router.render_backup(user_id, chat_id)
            elif screen == "version":
                text, markup = await self.router.render_version()
            elif screen == "help":
                text, markup = await self.router.render_help(
                    role=actual_role,
                    pilot_read_only=self._production_read_only_pilot,
                )
            elif screen == "stop_preview":
                conf_new = self.confirmation_manager.create("stop", user_id, chat_id)
                text = "⚠️ *Xác nhận Dừng Timer Scheduler (`daily-streak.timer`)*"
                markup = stop_confirm_keyboard(conf_new.token)
            else:
                await query.answer("Thao tác không hợp lệ hoặc không được hỗ trợ.", show_alert=True)
                return

            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    logger.warning("Failed to edit menu message: %s", exc)
            return

        # 4. Pagination
        if data.startswith("page:"):
            parts = data.split(":")
            if len(parts) != 3 or parts[1] not in ("recipients", "videos", "history", "logs") or not parts[2].isdigit() or int(parts[2]) <= 0:
                await query.answer("Thao tác không hợp lệ hoặc không được hỗ trợ.", show_alert=True)
                return
            prefix = parts[1]
            req_role = Role.OPERATOR if prefix == "logs" else Role.VIEWER
            if not await self._check_permission(
                update,
                req_role,
                refresh_session=(not self._production_read_only_pilot),
                action=f"page:{prefix}",
            ):
                return
            if req_role > Role.VIEWER and await self._reject_if_pilot_read_only(update):
                return
            page = int(parts[2])
            await query.answer()
            if prefix == "recipients":
                text, markup = await self.router.render_recipients(page=page)
            elif prefix == "videos":
                text, markup = await self.router.render_videos(page=page)
            elif prefix == "history":
                text, markup = await self.router.render_history(page=page)
            else:
                text, markup = await self.router.render_logs(page=page)

            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    logger.warning("Failed to paginate message: %s", exc)
            return

        # 5. Retry Confirm / Cancel
        if data.startswith("retry_confirm:") or data.startswith("retry_cancel:"):
            if not await self._check_permission(update, Role.OPERATOR, refresh_session=False, action="retry_callback"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            action, token = data.split(":", 1)
            if action == "retry_cancel":
                conf = self._confirmations.get(token)
                if not conf or conf.consumed or conf.is_expired():
                    await query.answer("Yêu cầu đã hết hạn hoặc đã được xử lý.", show_alert=True)
                    return

                cancelled, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not cancelled:
                    await query.answer(cancel_msg, show_alert=True)
                    return

                if not await self._check_permission(update, Role.OPERATOR, refresh_session=True, action="retry_cancel"):
                    return
                await query.answer("Đã hủy.")
                try:
                    await query.edit_message_text("❌ *Đã hủy lệnh thử lại.*", reply_markup=back_to_main_keyboard(), parse_mode="Markdown")
                except Exception:
                    pass
                return

            valid, conf_ret, reason = self.confirmation_manager.validate_and_consume(token, user_id, chat_id, expected_action="retry")
            if not valid or not conf_ret or not conf_ret.target:
                await query.answer(reason or "Yêu cầu không hợp lệ.", show_alert=True)
                return

            expected_uid_raw = conf_ret.metadata.get("expected_uid") if isinstance(conf_ret.metadata, Mapping) else None
            expected_uid = str(expected_uid_raw).strip() if expected_uid_raw is not None else ""
            if not expected_uid or not expected_uid.isdigit() or int(expected_uid) <= 0:
                await query.answer("Xác nhận thiếu UID hợp lệ!", show_alert=True)
                try:
                    await query.edit_message_text(
                        "⛔ *Từ chối thử lại:* Token xác nhận thiếu định danh UID hợp lệ.",
                        reply_markup=back_to_main_keyboard(),
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            if self._sender_lock.locked():
                await query.answer("Tiến trình gửi đang bận!", show_alert=True)
                try:
                    await query.edit_message_text(
                        "⚠️ *Không thể thử lại lúc này:* Tiến trình gửi khác đang hoạt động.",
                        reply_markup=back_to_main_keyboard(),
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            target_recipient = conf_ret.target

            # Reload fresh configuration before callback-time TOCTOU & UID-binding check
            self._get_config()
            eligible, err_msg, matched_rec, _ = self.router.check_retry_eligibility(
                target_recipient,
                expected_uid=expected_uid,
            )
            if not eligible or not matched_rec:
                await query.answer("Yêu cầu thử lại không còn hợp lệ!", show_alert=True)
                try:
                    await query.edit_message_text(f"{err_msg}", reply_markup=back_to_main_keyboard(), parse_mode="Markdown")
                except Exception:
                    pass
                return

            resolved_target = str(matched_rec.get("username") or target_recipient).strip().lstrip("@")

            if not await self._check_permission(update, Role.OPERATOR, refresh_session=True, action="retry_confirm_dispatch"):
                return

            await query.answer(f"Đang thử lại gửi cho @{resolved_target}...")
            try:
                await query.edit_message_text(
                    f"⏳ *Đang tiến hành gửi lại cho @{escape_telegram_markdown(resolved_target)}...*",
                    parse_mode="Markdown",
                )
            except Exception:
                pass

            target_chat_id = query.message.chat_id if query.message else chat_id
            asyncio.create_task(
                self._execute_manual_send(
                    target_chat_id,
                    target_recipient=resolved_target,
                    expected_recipient_uid=expected_uid,
                )
            )
            return

        # 6. Scheduler Inline Actions (Start / Pause / Resume) & Stop Confirm / Cancel
        if data in ("scheduler_start", "scheduler_pause", "scheduler_resume"):
            if not await self._check_permission(update, Role.OPERATOR, refresh_session=False, action=data):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            self._get_config()
            if not await self._check_permission(update, Role.OPERATOR, refresh_session=True, action=f"{data}_dispatch"):
                return
            _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER, refresh_session=False)
            try:
                if data == "scheduler_start":
                    action_msg = await self.router.execute_start_timer()
                    failed = action_msg.lstrip().startswith("❌")
                    toast = "Không thể bật timer!" if failed else "Đã bật timer tự động."
                elif data == "scheduler_pause":
                    action_msg = await self.router.execute_pause()
                    failed = action_msg.lstrip().startswith("❌")
                    toast = "Không thể tạm dừng!" if failed else "Đã tạm dừng gửi tự động."
                else:
                    action_msg = await self.router.execute_resume()
                    failed = action_msg.lstrip().startswith("❌")
                    toast = "Không thể tiếp tục!" if failed else "Đã tiếp tục gửi tự động."
            except Exception as exc:
                logger.exception("Failed executing scheduler callback %s", data)
                await query.answer(f"Lỗi thực thi: {exc}", show_alert=True)
                try:
                    text, markup = await self.router.render_scheduler(role=actual_role)
                    await query.edit_message_text(
                        f"❌ *Lỗi thao tác scheduler:* `{exc}`\n\n{text}",
                        reply_markup=markup,
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            if failed:
                await query.answer(toast, show_alert=True)
            else:
                await query.answer(toast)

            try:
                text, markup = await self.router.render_scheduler(role=actual_role)
                await query.edit_message_text(f"{action_msg}\n\n{text}", reply_markup=markup, parse_mode="Markdown")
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    logger.warning("Failed to edit scheduler message: %s", exc)
            return

        if data.startswith("stop_confirm:") or data.startswith("stop_cancel:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="stop_callback"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            self._get_config()
            action, token = data.split(":", 1)
            if action == "stop_cancel":
                conf = self._confirmations.get(token)
                if not conf or conf.consumed or conf.is_expired():
                    await query.answer("Yêu cầu đã hết hạn hoặc đã được xử lý.", show_alert=True)
                    return

                cancelled, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not cancelled:
                    await query.answer(cancel_msg, show_alert=True)
                    return

                await query.answer("Đã hủy.")
                text, markup = await self.router.render_scheduler()
                try:
                    await query.edit_message_text(f"❌ *Đã hủy dừng timer.*\n\n{text}", reply_markup=markup, parse_mode="Markdown")
                except Exception:
                    pass
                return

            valid, _, reason = self.confirmation_manager.validate_and_consume(token, user_id, chat_id, expected_action="stop")
            if not valid:
                await query.answer(reason, show_alert=True)
                return

            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="stop_confirm_dispatch"):
                return

            try:
                msg = await self.router.execute_stop_timer()
            except Exception as exc:
                logger.exception("Failed stopping timer from callback")
                await query.answer(f"Lỗi dừng timer: {exc}", show_alert=True)
                return

            if msg.lstrip().startswith("❌"):
                await query.answer("Không thể dừng timer!", show_alert=True)
            else:
                await query.answer("Đã dừng timer tự động.")
            text, markup = await self.router.render_scheduler()
            try:
                await query.edit_message_text(f"{msg}\n\n{text}", reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        # 7. Backup Confirm
        if data.startswith("backup_confirm:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="backup_callback"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            token = data.split(":", 1)[1]
            valid, _, reason = self.confirmation_manager.validate_and_consume(token, user_id, chat_id, expected_action="backup")
            if not valid:
                await query.answer(reason, show_alert=True)
                return

            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="backup_confirm_dispatch"):
                return

            await query.answer("Đang tạo bản sao lưu...")
            msg = await self.router.execute_backup_now()
            try:
                await query.edit_message_text(msg, reply_markup=back_to_main_keyboard(), parse_mode="Markdown")
            except Exception:
                pass
            return

        # 8. Owner Add / Remove Two-Step Confirmation
        if data.startswith(("owner_add_confirm:", "owner_add_cancel:", "owner_remove_confirm:", "owner_remove_cancel:")):
            action, token = data.split(":", 1)
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action=action):
                return
            expected_action = "add_owner" if action.startswith("owner_add_") else "remove_owner"
            if action in ("owner_add_cancel", "owner_remove_cancel"):
                conf = self._confirmations.get(token)
                if not conf or conf.consumed or conf.is_expired() or conf.action != expected_action:
                    await query.answer("Yêu cầu đã hết hạn hoặc không tồn tại.", show_alert=True)
                    return

                cancelled, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not cancelled:
                    await query.answer(cancel_msg, show_alert=True)
                    return

                await query.answer("Đã hủy.")
                label = "thêm Owner" if expected_action == "add_owner" else "gỡ Owner"
                try:
                    await query.edit_message_text(f"❌ *Đã hủy thao tác {label}.*", parse_mode="Markdown")
                except Exception:
                    pass
                return

            if await self._reject_if_pilot_read_only(update):
                return
            if self.owner_manager is None:
                await query.answer("Quản lý Owner không khả dụng.", show_alert=True)
                return

            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token,
                user_id,
                chat_id,
                expected_action=expected_action,
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return

            # Revalidate Owner role right before mutating config
            if not await self._check_permission(
                update, Role.OWNER, refresh_session=False, action=f"{action}_dispatch"
            ):
                return

            raw_target = conf.metadata.get("target_user_id") if conf.metadata else None
            if raw_target is None:
                raw_target = conf.target

            try:
                if expected_action == "add_owner":
                    res = self.owner_manager.add_owner(raw_target, actor_user_id=int(user_id))
                else:
                    res = self.owner_manager.remove_owner(raw_target, actor_user_id=int(user_id))
            except ConfigSessionStoreError as exc:
                await query.answer(f"Lỗi cấu hình: {exc}", show_alert=True)
                try:
                    await query.edit_message_text(
                        f"⛔ *Không thể cập nhật Owner (fail-closed):*\n`{sanitize_telegram_code(exc)}`",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            # Trigger immediate allowlist synchronization in AuthManager
            self.auth_manager.get_role(user_id, chat_id, touch_session=False)

            if not res.success:
                await query.answer(res.error or "Thao tác bị từ chối.", show_alert=True)
                try:
                    await query.edit_message_text(
                        f"⚠️ *Thao tác bị từ chối:* {escape_telegram_markdown(res.error or res.status)}",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            await query.answer("Đã cập nhật danh sách Owner.")
            owners_list = ", ".join(f"`{uid}`" for uid in res.owners)
            if expected_action == "add_owner":
                summary = (
                    "✅ *Đã thêm Owner thành công*\n\n"
                    f"• *Owner vừa thêm:* `{res.target_user_id}`\n"
                    f"• *Danh sách Owner hiện tại ({len(res.owners)}):* {owners_list}"
                )
            else:
                notes: list[str] = []
                if res.self_removal:
                    notes.append("• *Lưu ý:* Bạn đã tự gỡ quyền Owner của chính mình.")
                if res.operator_session_revoked:
                    notes.append("• *Phiên Operator liên quan:* Đã thu hồi.")
                note_block = ("\n" + "\n".join(notes)) if notes else ""
                summary = (
                    "✅ *Đã gỡ Owner thành công*\n\n"
                    f"• *Owner vừa gỡ:* `{res.target_user_id}`\n"
                    f"• *Danh sách Owner còn lại ({len(res.owners)}):* {owners_list}"
                    f"{note_block}"
                )
            try:
                await query.edit_message_text(summary, parse_mode="Markdown")
            except Exception:
                pass
            return

        # 9. Video Health Owner-only Two-Step Reset
        if data.startswith("video_health_reset_preview:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="video_health_reset_preview"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            canonical_id = data.split(":", 1)[1].strip()
            if not canonical_id:
                await query.answer("Video ID không hợp lệ.", show_alert=True)
                return
            conf = self.confirmation_manager.create(
                "video_health_reset",
                user_id,
                chat_id,
                target=canonical_id,
                ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                metadata={"canonical_video_id": canonical_id},
            )
            await query.answer("Vui lòng xác nhận reset trạng thái video.")
            text = (
                "♻️ *Xác nhận Reset Trạng thái Video Health*\n\n"
                f"• *Canonical Video ID:* `{sanitize_telegram_code(canonical_id)}`\n"
                "• Thao tác này sẽ đưa video về trạng thái `HEALTHY` và xóa bộ đếm lỗi.\n\n"
                "⏳ *Yêu cầu xác nhận sẽ hết hạn sau 60 giây.*"
            )
            try:
                await query.edit_message_text(
                    text,
                    reply_markup=video_health_reset_confirm_keyboard(conf.token),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data.startswith(("video_health_reset_confirm:", "video_health_reset_cancel:")):
            action, token = data.split(":", 1)
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action=action):
                return
            if action == "video_health_reset_cancel":
                conf = self._confirmations.get(token)
                if not conf or conf.consumed or conf.is_expired() or conf.action != "video_health_reset":
                    await query.answer("Yêu cầu đã hết hạn hoặc không tồn tại.", show_alert=True)
                    return
                cancelled, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not cancelled:
                    await query.answer(cancel_msg, show_alert=True)
                    return
                await query.answer("Đã hủy.")
                try:
                    await query.edit_message_text("❌ *Đã hủy thao tác reset Video Health.*", parse_mode="Markdown")
                except Exception:
                    pass
                return

            if await self._reject_if_pilot_read_only(update):
                return
            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token,
                user_id,
                chat_id,
                expected_action="video_health_reset",
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="video_health_reset_dispatch"):
                return
            canonical_id = str(conf.metadata.get("canonical_video_id") or conf.target or "").strip()
            from daily_streak.video_health import VideoHealthManager, VideoHealthStoreError

            try:
                cfg = self._get_config()
                VideoHealthManager(get_data_dir(cfg, account_name=self.account_name), now_provider=self.now_provider).owner_reset_video(
                    canonical_id, actor_user_id=int(user_id)
                )
            except VideoHealthStoreError as exc:
                await query.answer(f"Lỗi video-health store: {exc}", show_alert=True)
                return

            await query.answer("Đã reset trạng thái video về HEALTHY.")
            text, markup = await self.router.render_video_health(role=Role.OWNER)
            try:
                await query.edit_message_text(
                    f"✅ *Đã reset video `{sanitize_telegram_code(canonical_id)}` về `HEALTHY`.*\n\n{text}",
                    reply_markup=markup,
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        # 10. UNCONFIRMED Management Callbacks (Read-only pagination for Viewer+, Resolution strictly Owner-only)
        if data.startswith("unconf_page:"):
            try:
                page = int(data.split(":", 1)[1])
            except ValueError:
                await query.answer("Trang không hợp lệ.", show_alert=True)
                return
            self._get_config()
            text, markup = await self.router.render_unconfirmed_list(page=page)
            await query.answer()
            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_reconcile:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_reconcile"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            attempt_id = data.split(":", 1)[1].strip()
            cfg = self._get_config()
            data_dir = get_data_dir(cfg, account_name=self.account_name)
            from daily_streak.live_observer import AttemptStore
            from daily_streak.unconfirmed_resolution import UnconfirmedResolutionStore, UnconfirmedStoreError

            att = AttemptStore(data_dir).load(attempt_id)
            if att is None:
                await query.answer("Không tìm thấy attempt.", show_alert=True)
                return
            recon = await self._run_read_only_reconcile(cfg, att)
            outcome = str(recon.get("outcome") or "inconclusive").strip().lower()
            evidence = str(recon.get("evidence") or "")
            res_store = UnconfirmedResolutionStore(data_dir, now_provider=self.now_provider)
            try:
                if outcome == "verified":
                    res_store.record_reconciled_verified(att, actor_id=int(user_id), evidence=evidence)
                    note = f"✅ Đã xác minh VERIFIED: {evidence}"
                elif outcome == "confirmed_not_sent":
                    res_store.record_reconciled_not_sent(att, actor_id=int(user_id), evidence=evidence)
                    note = f"📭 Đã xác minh CONFIRMED_NOT_SENT: {evidence}"
                else:
                    res_store.record_reconciled_inconclusive(att, actor_id=int(user_id), evidence=evidence)
                    note = f"⚠️ Kết quả đối soát chưa đủ kết luận — giữ nguyên UNCONFIRMED ({evidence})"
            except UnconfirmedStoreError as exc:
                await query.answer(f"Lỗi resolution store (fail-closed): {exc}", show_alert=True)
                return
            await query.answer("Đã hoàn tất đối soát read-only.")
            text, markup = await self.router.render_unconfirmed_detail(attempt_id, reconciliation_note=note)
            try:
                await query.edit_message_text(f"{note}\n\n{text}", reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_close_preview:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_close_preview"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            attempt_id = data.split(":", 1)[1].strip()
            cfg = self._get_config()
            data_dir = get_data_dir(cfg, account_name=self.account_name)
            from daily_streak.live_observer import AttemptStore

            att = AttemptStore(data_dir).load(attempt_id)
            if att is None:
                await query.answer("Không tìm thấy attempt.", show_alert=True)
                return
            conf = self.confirmation_manager.create(
                "unconfirmed_close",
                user_id,
                chat_id,
                target=attempt_id,
                ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                metadata={
                    "attempt_id": attempt_id,
                    "recipient_uid": str(att.recipient_uid or "").strip(),
                },
            )
            await query.answer("Vui lòng xác nhận đóng hold UNCONFIRMED.")
            text = (
                "🗂 *Xác nhận ĐÓNG Hold (CLOSE WITHOUT RETRY)*\n\n"
                f"• *Attempt:* `{sanitize_telegram_code(attempt_id)}`\n"
                f"• *Recipient:* `@{sanitize_telegram_code(str(att.recipient_username or 'unknown'))}` (UID: `{sanitize_telegram_code(str(att.recipient_uid or 'N/A'))}`)\n"
                "• Ghi nhận disposition `MANUALLY_CLOSED_UNKNOWN`.\n"
                "• Bản ghi gốc `UNCONFIRMED` vẫn được lưu vĩnh viễn.\n"
                "• Không tạo quyền retry và không gửi lại trong chu kỳ hôm nay.\n\n"
                "⏳ *Hết hạn sau 60 giây.*"
            )
            try:
                await query.edit_message_text(text, reply_markup=unconfirmed_confirm_keyboard("unconf_close", conf.token), parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith(("unconf_close_confirm:", "unconf_close_cancel:")):
            action, token = data.split(":", 1)
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action=action):
                return
            if action == "unconf_close_cancel":
                conf = self._confirmations.get(token)
                if not conf or conf.consumed or conf.is_expired() or conf.action != "unconfirmed_close":
                    await query.answer("Yêu cầu đã hết hạn hoặc không tồn tại.", show_alert=True)
                    return
                ok, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not ok:
                    await query.answer(cancel_msg, show_alert=True)
                    return
                await query.answer("Đã hủy.")
                try:
                    await query.edit_message_text("❌ *Đã hủy thao tác đóng hold UNCONFIRMED.*", parse_mode="Markdown")
                except Exception:
                    pass
                return
            if await self._reject_if_pilot_read_only(update):
                return
            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token, user_id, chat_id, expected_action="unconfirmed_close"
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_close_dispatch"):
                return
            cfg = self._get_config()
            data_dir = get_data_dir(cfg, account_name=self.account_name)
            if RunLock(data_dir).is_active() or self._sender_lock.locked():
                await query.answer("Không thể đóng khi tiến trình gửi đang chạy (send.lock).", show_alert=True)
                return
            from daily_streak.live_observer import AttemptStore
            from daily_streak.schedule import schedule_from_config
            from daily_streak.unconfirmed_resolution import UnconfirmedResolutionStore, UnconfirmedStoreError

            attempt_id = str(conf.metadata.get("attempt_id") or conf.target or "").strip()
            att = AttemptStore(data_dir).load(attempt_id)
            if att is None:
                await query.answer("Không tìm thấy attempt.", show_alert=True)
                return
            sched = schedule_from_config(cfg)
            now_dt = self.now_provider()
            local_now = now_dt.astimezone(sched.timezone) if now_dt.tzinfo else now_dt.replace(tzinfo=timezone.utc).astimezone(sched.timezone)
            try:
                UnconfirmedResolutionStore(data_dir, now_provider=self.now_provider).close_without_retry(
                    att,
                    actor_id=int(user_id),
                    logical_date=local_now.strftime("%Y-%m-%d"),
                    reason="owner_closed_without_retry",
                )
            except (UnconfirmedStoreError, ValueError) as exc:
                await query.answer(f"Từ chối đóng hold: {exc}", show_alert=True)
                return
            await query.answer("Đã đóng hold (MANUALLY_CLOSED_UNKNOWN).")
            text, markup = await self.router.render_unconfirmed_detail(attempt_id)
            try:
                await query.edit_message_text(f"🗂 *Đã đóng hold (`MANUALLY_CLOSED_UNKNOWN`).*\n\n{text}", reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_retry_preview:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_retry_preview"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            attempt_id = data.split(":", 1)[1].strip()
            cfg = self._get_config()
            data_dir = get_data_dir(cfg, account_name=self.account_name)
            from daily_streak.live_observer import AttemptStore
            from daily_streak.unconfirmed_resolution import (
                RESOLVED_DISPOSITIONS,
                UnconfirmedResolutionStore,
                UnconfirmedStoreError,
            )

            att = AttemptStore(data_dir).load(attempt_id)
            if att is None:
                await query.answer("Không tìm thấy attempt.", show_alert=True)
                return
            try:
                existing = UnconfirmedResolutionStore(data_dir, now_provider=self.now_provider).get(attempt_id, strict=True)
            except UnconfirmedStoreError as exc:
                await query.answer(f"Lỗi resolution store (fail-closed): {exc}", show_alert=True)
                return
            if existing and (existing.disposition in RESOLVED_DISPOSITIONS or existing.retry_auth_consumed):
                await query.answer("Attempt đã xử lý hoặc đã sử dụng quyền retry 1 lần.", show_alert=True)
                return
            rec_uid = str(att.recipient_uid or "").strip()
            if not rec_uid.isdigit() or int(rec_uid) <= 0:
                await query.answer("Attempt thiếu UID số hợp lệ; từ chối cấp quyền retry.", show_alert=True)
                return
            conf = self.confirmation_manager.create(
                "unconfirmed_retry",
                user_id,
                chat_id,
                target=attempt_id,
                ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                metadata={
                    "attempt_id": attempt_id,
                    "recipient_uid": str(int(rec_uid)),
                    "recipient_username": str(att.recipient_username or "").strip(),
                },
            )
            await query.answer("Đọc kỹ cảnh báo gửi trùng trước khi xác nhận.")
            text = (
                "⚠️ *CẢNH BÁO GỬI TRÙNG (DUPLICATE-DELIVERY WARNING)*\n\n"
                f"• *Attempt gốc:* `{sanitize_telegram_code(attempt_id)}` (`UNCONFIRMED`)\n"
                f"• *Recipient:* `@{sanitize_telegram_code(str(att.recipient_username or 'unknown'))}` (UID: `{sanitize_telegram_code(str(int(rec_uid)))}`)\n"
                "• Tin nhắn trước đó **có thể đã được gửi tới TikTok**.\n"
                "• Hệ thống sẽ đối soát lại 1 lần ngay trước khi gửi; nếu có bằng chứng đã gửi sẽ tự hủy retry.\n"
                "• Chỉ được phép **ĐÚNG 1 LẦN** retry liên kết attempt gốc; nếu lại `UNCONFIRMED`, sẽ không retry tự động.\n\n"
                "⏳ *Token xác nhận dùng 1 lần, hết hạn sau 60 giây.*"
            )
            try:
                await query.edit_message_text(text, reply_markup=unconfirmed_confirm_keyboard("unconf_retry", conf.token), parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith(("unconf_retry_confirm:", "unconf_retry_cancel:")):
            action, token = data.split(":", 1)
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action=action):
                return
            if action == "unconf_retry_cancel":
                conf = self._confirmations.get(token)
                if not conf or conf.consumed or conf.is_expired() or conf.action != "unconfirmed_retry":
                    await query.answer("Yêu cầu đã hết hạn hoặc không tồn tại.", show_alert=True)
                    return
                ok, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not ok:
                    await query.answer(cancel_msg, show_alert=True)
                    return
                await query.answer("Đã hủy.")
                try:
                    await query.edit_message_text("❌ *Đã hủy cấp quyền retry 1 lần.*", parse_mode="Markdown")
                except Exception:
                    pass
                return
            if await self._reject_if_pilot_read_only(update):
                return
            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token, user_id, chat_id, expected_action="unconfirmed_retry"
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_retry_dispatch"):
                return

            attempt_id = str(conf.metadata.get("attempt_id") or conf.target or "").strip()
            bound_uid = str(conf.metadata.get("recipient_uid") or "").strip()
            bound_user = str(conf.metadata.get("recipient_username") or "").strip()
            cfg = self._get_config()
            data_dir = get_data_dir(cfg, account_name=self.account_name)
            if RunLock(data_dir).is_active() or self._sender_lock.locked():
                await query.answer("Tiến trình gửi khác đang chạy (send.lock); từ chối retry.", show_alert=True)
                return
            if PauseStore(data_dir).is_paused():
                await query.answer("Hệ thống đang tạm dừng (/pause); từ chối retry.", show_alert=True)
                return

            from daily_streak.live_observer import AttemptStore
            from daily_streak.unconfirmed_resolution import UnconfirmedResolutionStore, UnconfirmedStoreError

            att_store = AttemptStore(data_dir)
            att = att_store.load(attempt_id)
            if att is None or str(att.recipient_uid or "").strip() != bound_uid:
                await query.answer("Attempt không khớp UID đã khóa; từ chối retry.", show_alert=True)
                return

            # Mandatory pre-dispatch read-only reconciliation
            recon = await self._run_read_only_reconcile(cfg, att)
            res_store = UnconfirmedResolutionStore(data_dir, now_provider=self.now_provider)
            if str(recon.get("outcome") or "").strip().lower() == "verified":
                evidence = str(recon.get("evidence") or "positive_dm_evidence")
                try:
                    res_store.record_reconciled_verified(att, actor_id=int(user_id), evidence=evidence, reason="pre_retry_reconcile_aborted_retry")
                except UnconfirmedStoreError as exc:
                    await query.answer(f"Lỗi resolution store: {exc}", show_alert=True)
                    return
                await query.answer("Phát hiện đã gửi! Tự động hủy retry và đánh dấu VERIFIED.")
                text, markup = await self.router.render_unconfirmed_detail(attempt_id, reconciliation_note=f"ABORTED RETRY — VERIFIED: {evidence}")
                try:
                    await query.edit_message_text(f"✅ *Đã hủy retry vì tìm thấy bằng chứng đã gửi (`VERIFIED`).*\n\n{text}", reply_markup=markup, parse_mode="Markdown")
                except Exception:
                    pass
                return

            if self._sender_lock.locked():
                await query.answer("Sender lock đang bận.", show_alert=True)
                return

            async with self._sender_lock:
                if RunLock(data_dir).is_active() or PauseStore(data_dir).is_paused():
                    await query.answer("Trạng thái khóa/pause thay đổi; từ chối retry.", show_alert=True)
                    return
                try:
                    res_store.authorize_and_consume_one_retry(att, actor_id=int(user_id), reason="owner_authorized_single_retry")
                except (UnconfirmedStoreError, ValueError) as exc:
                    await query.answer(f"Từ chối retry: {exc}", show_alert=True)
                    return

                await query.answer("Đã xác nhận! Đang thực hiện đúng 1 lần retry...")
                prior_ids = {a.attempt_id for a in att_store.load_all()}
                cancel_tok = ThreadSafeCancellationToken()
                self.router.active_cancellation_token = cancel_tok
                try:
                    sender = self.sender_factory(
                        cfg,
                        config_path=self.config_path,
                        config_loader=self.config_loader,
                        account_name=self.account_name,
                        now_provider=self.now_provider,
                    )
                    summary = await sender.send_daily_links(
                        force=True,
                        override_unresolved=True,
                        target_recipient=bound_user,
                        cancellation_token=cancel_tok,
                        expected_recipient_uid=bound_uid,
                        retry_mode=False,
                        linked_attempt_id=attempt_id,
                    )
                except Exception as exc:
                    try:
                        await query.edit_message_text(
                            f"❌ *Retry 1 lần cho `{sanitize_telegram_code(attempt_id)}` gặp lỗi:*\n`{sanitize_telegram_code(exc)}`\n"
                            "_(Quyền retry đã được tiêu thụ; không tự động retry lại.)_",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass
                    return
                finally:
                    self.router.active_cancellation_token = None

                new_atts = [a for a in att_store.load_all() if a.attempt_id not in prior_ids]
                new_aid = new_atts[-1].attempt_id if new_atts else ""
                result_status = summary.results[0].status.value if summary.results else (summary.setup_error or "unknown")
                if new_aid:
                    try:
                        res_store.link_retry_attempt(attempt_id, new_aid, new_status=str(result_status), actor_id=int(user_id))
                    except Exception:
                        pass
                try:
                    await query.edit_message_text(
                        f"🔁 *Kết quả Retry 1 lần cho `{sanitize_telegram_code(attempt_id)}`*\n\n"
                        f"• *Trạng thái mới:* `{sanitize_telegram_code(str(result_status))}`\n"
                        f"• *Attempt mới liên kết:* `{sanitize_telegram_code(new_aid or 'N/A')}`\n"
                        "• *Bản ghi gốc:* giữ nguyên `UNCONFIRMED`.\n"
                        "• *Quyền retry:* `ĐÃ SỬ DỤNG` (không tự động retry tiếp nếu lại `UNCONFIRMED`).",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
            return

        # 11. V2.6 Bulk UNCONFIRMED Management Callbacks (Grouping + ALL)
        if data == "unconf_manage":
            self._get_config()
            text, markup = await self.router.render_unconfirmed_manage_menu()
            await query.answer()
            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data == "unconf_groups":
            self._get_config()
            text, markup = await self.router.render_unconfirmed_video_groups()
            await query.answer()
            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_grp:"):
            gkey = data.split(":", 1)[1].strip()
            _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER, refresh_session=False)
            self._get_config()
            text, markup = await self.router.render_unconfirmed_group_detail(gkey, role=actual_role)
            await query.answer()
            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_grp_view:"):
            rest = data.split(":", 1)[1]
            if ":" in rest:
                gkey, page_str = rest.rsplit(":", 1)
                try:
                    page = int(page_str)
                except ValueError:
                    page = 1
            else:
                gkey, page = rest, 1
            self._get_config()
            text, markup = await self.router.render_unconfirmed_group_attempts(gkey.strip(), page=page)
            await query.answer()
            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data == "unconf_all_preview":
            _, actual_role, _ = self.auth_manager.is_authorized(update, Role.VIEWER, refresh_session=False)
            cfg = self._get_config()
            tok = None
            if actual_role >= Role.OWNER:
                from daily_streak.unconfirmed_resolution import BulkScope, UnconfirmedStoreError, select_eligible_unconfirmed_for_scope

                try:
                    _, ids = select_eligible_unconfirmed_for_scope(
                        get_data_dir(cfg, account_name=self.account_name),
                        scope=BulkScope.ALL,
                        strict=True,
                    )
                    if ids:
                        self._invalidate_pending_all_tokens(user_id, chat_id)
                        conf = self.confirmation_manager.create(
                            "unconfirmed_all_preview",
                            user_id,
                            chat_id,
                            target="ALL",
                            ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                            metadata={"scope": "ALL", "attempt_ids": ids},
                        )
                        tok = conf.token
                except UnconfirmedStoreError:
                    tok = None
            text, markup = await self.router.render_unconfirmed_all_preview(token=tok, role=actual_role)
            await query.answer()
            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_grp_reconcile_preview:") or data.startswith("unconf_grp_close_preview:"):
            is_close = data.startswith("unconf_grp_close_preview:")
            perm_action = "unconf_grp_close_preview" if is_close else "unconf_grp_reconcile_preview"
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action=perm_action):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            gkey = data.split(":", 1)[1].strip()
            cfg = self._get_config()
            data_dir = get_data_dir(cfg, account_name=self.account_name)
            from daily_streak.unconfirmed_resolution import BulkScope, UnconfirmedStoreError, select_eligible_unconfirmed_for_scope

            try:
                _, ids = select_eligible_unconfirmed_for_scope(data_dir, scope=BulkScope.VIDEO_GROUP, video_key=gkey, strict=True)
            except UnconfirmedStoreError as exc:
                await query.answer(f"Lỗi store (fail-closed): {exc}", show_alert=True)
                return
            if not ids:
                await query.answer("Nhóm video không còn attempt UNCONFIRMED nào.", show_alert=True)
                return
            conf_action = "unconfirmed_group_close" if is_close else "unconfirmed_group_reconcile"
            prefix = "unconf_grp_close" if is_close else "unconf_grp_reconcile"
            conf = self.confirmation_manager.create(
                conf_action,
                user_id,
                chat_id,
                target=gkey,
                ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                metadata={"scope": "VIDEO_GROUP", "video_key": gkey, "attempt_ids": ids},
            )
            title = "CLOSE WITHOUT RETRY — GROUP" if is_close else "RECONCILE GROUP"
            extra = (
                "• Ghi nhận `MANUALLY_CLOSED_UNKNOWN` (bảo toàn lịch sử gốc `UNCONFIRMED`).\n• Không gửi lại và không cấp quyền retry.\n"
                if is_close
                else "• Đối soát read-only từng attempt; kết quả mơ hồ giữ nguyên `UNCONFIRMED`.\n• Không tự động retry.\n"
            )
            await query.answer("Vui lòng xác nhận thao tác nhóm video.")
            try:
                await query.edit_message_text(
                    f"⚠️ *Xác nhận {title}*\n\n"
                    f"• *Nhóm video:* `{sanitize_telegram_code(gkey)}`\n"
                    f"• *Số attempt:* `{len(ids)}`\n"
                    f"{extra}\n"
                    "⏳ *Token dùng 1 lần, hết hạn sau 60 giây.*",
                    reply_markup=unconfirmed_bulk_confirm_keyboard(prefix, conf.token),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data.startswith((
            "unconf_grp_reconcile_confirm:",
            "unconf_grp_reconcile_cancel:",
            "unconf_grp_close_confirm:",
            "unconf_grp_close_cancel:",
        )):
            action, token = data.split(":", 1)
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action=action):
                return
            is_close = action.startswith("unconf_grp_close_")
            expected_action = "unconfirmed_group_close" if is_close else "unconfirmed_group_reconcile"
            if action.endswith("_cancel"):
                conf = self._confirmations.get(token)
                if conf is not None and (conf.user_id != user_id or conf.chat_id != chat_id):
                    await query.answer("You are not authorized to cancel this operation.", show_alert=True)
                    return
                if conf is None or conf.consumed or conf.is_expired() or conf.action != expected_action:
                    await query.answer("Operation already cancelled or expired.")
                    try:
                        await query.edit_message_text(
                            "❌ *CANCELLED*\n\nThis confirmation was already cancelled or expired.\nNo UNCONFIRMED attempts were modified.",
                            reply_markup=None,
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass
                    return
                ok, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
                if not ok:
                    await query.answer(cancel_msg, show_alert=True)
                    return
                await query.answer("Operation cancelled.")
                try:
                    await query.edit_message_text(
                        "❌ *CANCELLED*\n\nThe pending operation has been cancelled.\nConfirmation token invalidated.\nNo UNCONFIRMED attempts were modified.",
                        reply_markup=None,
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return
            if await self._reject_if_pilot_read_only(update):
                return
            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token, user_id, chat_id, expected_action=expected_action
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action=f"{action}_dispatch"):
                return
            from daily_streak.unconfirmed_resolution import BulkScope

            gkey = str(conf.metadata.get("video_key") or conf.target or "").strip()
            expected_ids = list(conf.metadata.get("attempt_ids") or [])
            cfg = self._get_config()
            if is_close:
                ok, summary_text = await self._execute_bulk_close(
                    cfg=cfg, user_id=user_id, chat_id=chat_id, scope=BulkScope.VIDEO_GROUP, video_key=gkey, expected_ids=expected_ids
                )
            else:
                ok, summary_text = await self._execute_bulk_reconcile(
                    cfg=cfg, user_id=user_id, chat_id=chat_id, scope=BulkScope.VIDEO_GROUP, video_key=gkey, expected_ids=expected_ids
                )
            await query.answer("Hoàn tất." if ok else "Đã hủy do thay đổi hoặc khóa bận.", show_alert=(not ok))
            try:
                await query.edit_message_text(summary_text, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_all_cancel:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_all_cancel"):
                return
            token = data.split(":", 1)[1].strip()
            self._sweep_expired_phrase_prompts()
            conf = self._confirmations.get(token)
            if conf is not None and (conf.user_id != user_id or conf.chat_id != chat_id):
                await query.answer("You are not authorized to cancel this operation.", show_alert=True)
                return
            if conf is None or conf.consumed or conf.is_expired() or conf.action not in (
                "unconfirmed_all_preview",
                "unconfirmed_all_action",
                "unconfirmed_all_close_phrase",
            ):
                await query.answer("Operation already cancelled or expired.")
                try:
                    await query.edit_message_text(
                        "❌ *CANCELLED*\n\nThis confirmation was already cancelled or expired.\nNo UNCONFIRMED attempts were modified.",
                        reply_markup=None,
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return
            pmid = conf.metadata.get("prompt_message_id") or conf.message_id
            ok, cancel_msg = self.confirmation_manager.cancel(token, user_id, chat_id)
            if not ok:
                await query.answer(cancel_msg, show_alert=True)
                return
            if conf.action == "unconfirmed_all_close_phrase":
                self._record_retired_prompt(pmid, "cancelled", user_id, chat_id)
            else:
                self._recent_retired_all_by_user_chat[(user_id, chat_id)] = "cancelled"
            await query.answer("Operation cancelled.")
            try:
                await query.edit_message_text(
                    "❌ *CANCELLED*\n\nThe pending operation has been cancelled.\nConfirmation token invalidated.\nNo UNCONFIRMED attempts were modified.",
                    reply_markup=None,
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data.startswith("unconf_all_continue:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_all_continue"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            token = data.split(":", 1)[1].strip()
            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token, user_id, chat_id, expected_action="unconfirmed_all_preview"
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return
            from daily_streak.unconfirmed_resolution import BulkScope, UnconfirmedStoreError, select_eligible_unconfirmed_for_scope

            cfg = self._get_config()
            try:
                _, current_ids = select_eligible_unconfirmed_for_scope(
                    get_data_dir(cfg, account_name=self.account_name),
                    scope=BulkScope.ALL,
                    strict=True,
                )
            except UnconfirmedStoreError as exc:
                await query.answer(f"Lỗi store (fail-closed): {exc}", show_alert=True)
                return
            prev_ids = sorted(conf.metadata.get("attempt_ids") or [])
            if current_ids != prev_ids:
                await query.answer("Dữ liệu đã thay đổi sau khi preview! Vui lòng mở lại.", show_alert=True)
                return
            action_conf = self.confirmation_manager.create(
                "unconfirmed_all_action",
                user_id,
                chat_id,
                target="ALL",
                ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                metadata={"scope": "ALL", "attempt_ids": current_ids},
            )
            await query.answer("Chọn hành động ALL.")
            try:
                await query.edit_message_text(
                    f"⚙️ *SELECT BULK ACTION* (`{len(current_ids)}` UNCONFIRMED attempts across ALL pages)\n\n"
                    "• Không có tùy chọn `AUTHORIZE ONE RETRY — ALL`.\n"
                    "• Token xác nhận hết hạn sau 60 giây.",
                    reply_markup=unconfirmed_all_actions_keyboard(action_conf.token),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data.startswith("unconf_all_reconcile_confirm:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_all_reconcile_confirm"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            token = data.split(":", 1)[1].strip()
            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token, user_id, chat_id, expected_action="unconfirmed_all_action"
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_all_reconcile_dispatch"):
                return
            from daily_streak.unconfirmed_resolution import BulkScope

            expected_ids = list(conf.metadata.get("attempt_ids") or [])
            ok, summary_text = await self._execute_bulk_reconcile(
                cfg=self._get_config(), user_id=user_id, chat_id=chat_id, scope=BulkScope.ALL, video_key=None, expected_ids=expected_ids
            )
            await query.answer("Hoàn tất." if ok else "Đã hủy do thay đổi hoặc khóa bận.", show_alert=(not ok))
            try:
                await query.edit_message_text(summary_text, parse_mode="Markdown")
            except Exception:
                pass
            return

        if data.startswith("unconf_all_close_phrase:"):
            if not await self._check_permission(update, Role.OWNER, refresh_session=False, action="unconf_all_close_phrase"):
                return
            if await self._reject_if_pilot_read_only(update):
                return
            token = data.split(":", 1)[1].strip()
            valid, conf, reason = self.confirmation_manager.validate_and_consume(
                token, user_id, chat_id, expected_action="unconfirmed_all_action"
            )
            if not valid or conf is None:
                await query.answer(reason, show_alert=True)
                return
            from daily_streak.unconfirmed_resolution import BulkScope, UnconfirmedStoreError, select_eligible_unconfirmed_for_scope

            cfg = self._get_config()
            try:
                _, current_ids = select_eligible_unconfirmed_for_scope(
                    get_data_dir(cfg, account_name=self.account_name),
                    scope=BulkScope.ALL,
                    strict=True,
                )
            except UnconfirmedStoreError as exc:
                await query.answer(f"Lỗi store (fail-closed): {exc}", show_alert=True)
                return
            prev_ids = sorted(conf.metadata.get("attempt_ids") or [])
            if current_ids != prev_ids:
                await query.answer("Dữ liệu đã thay đổi sau khi preview! Vui lòng mở lại.", show_alert=True)
                return
            phrase = f"CLOSE ALL {len(current_ids)}"
            self._invalidate_pending_all_tokens(user_id, chat_id)
            phrase_conf = self.confirmation_manager.create(
                "unconfirmed_all_close_phrase",
                user_id,
                chat_id,
                target="ALL",
                ttl_seconds=CONFIRMATION_EXPIRATION_SECONDS,
                metadata={
                    "scope": "ALL",
                    "attempt_ids": current_ids,
                    "expected_count": len(current_ids),
                    "expected_phrase": phrase,
                },
            )
            await query.answer("Reply directly to the confirmation prompt.")
            try:
                await query.edit_message_text(
                    f"⚠️ *FINAL CONFIRMATION — CLOSE ALL UNCONFIRMED*\n\n"
                    f"Affected attempts: `{len(current_ids)}`\n\n"
                    f"Reply directly to the prompt below with:\n\n`{phrase}`\n\n"
                    "Or tap *CANCEL OPERATION* below.\n"
                    "⏳ *Expires in 60 seconds.*",
                    reply_markup=unconfirmed_all_final_cancel_keyboard(phrase_conf.token),
                    parse_mode="Markdown",
                )
            except Exception:
                pass

            force_reply_markup: Any = None
            try:
                from telegram import ForceReply

                force_reply_markup = ForceReply(selective=True, input_field_placeholder=phrase)
            except Exception:
                force_reply_markup = None

            sent_prompt: Any = None
            prompt_text = (
                f"⚠️ *FINAL CONFIRMATION — CLOSE ALL UNCONFIRMED*\n\n"
                f"Affected attempts: `{len(current_ids)}`\n\n"
                f"Reply directly to this message with:\n\n`{phrase}`\n\n"
                "• Original `UNCONFIRMED` history will be preserved.\n"
                "• No messages will be sent and no retry authorization will be created.\n"
                "⏳ *Expires in 60 seconds.*"
            )
            reply_fn = getattr(query.message, "reply_text", None)
            if callable(reply_fn):
                try:
                    sent_prompt = await reply_fn(
                        prompt_text,
                        reply_markup=force_reply_markup,
                        parse_mode="Markdown",
                    )
                except Exception as exc:
                    logger.error("Failed to send ForceReply CLOSE ALL prompt: %s", exc)
            prompt_msg_id = getattr(sent_prompt, "message_id", None)
            if prompt_msg_id is not None:
                try:
                    phrase_conf.message_id = int(prompt_msg_id)
                    phrase_conf.metadata["prompt_message_id"] = int(prompt_msg_id)
                except (TypeError, ValueError):
                    pass
            return

        if data == "noop":
            await query.answer()
            return

        await query.answer("Thao tác không hợp lệ hoặc không được hỗ trợ.", show_alert=True)

    # -------------------------------------------------------------------------
    # Execution Helpers
    # -------------------------------------------------------------------------

    async def _send_telegram_message(
        self,
        chat_id: int | str,
        text: str,
        *,
        parse_mode: str | None = "Markdown",
    ) -> None:
        """Send an outbound Telegram notification and cleanly shut down transient HTTP clients."""
        from telegram import Bot

        bot = Bot(token=self.bot_token)
        aenter = getattr(type(bot), "__aenter__", None)
        if isinstance(getattr(bot, "_request", None), tuple) and inspect.iscoroutinefunction(aenter):
            try:
                async with bot as managed_bot:
                    await managed_bot.send_message(chat_id=chat_id, text=text, parse_mode=parse_mode)
            finally:
                reqs = getattr(bot, "_request", None)
                if isinstance(reqs, tuple):
                    for req in reqs:
                        shutdown_req = getattr(req, "shutdown", None)
                        if callable(shutdown_req):
                            res = shutdown_req()
                            if inspect.isawaitable(res):
                                await res
            return

        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode=parse_mode)
        finally:
            shutdown_bot = getattr(bot, "shutdown", None)
            if callable(shutdown_bot):
                res = shutdown_bot()
                if inspect.isawaitable(res):
                    await res

    async def _execute_manual_send(
        self,
        chat_id: int | str | None,
        target_recipient: str | None = None,
        cancellation_token: Any | None = None,
        expected_recipient_uid: str | int | None = None,
    ) -> None:
        """Execute sender in the background safely with lock coordination."""
        if self._production_read_only_pilot:
            raise RuntimeError("Sender execution is hard-disabled in production read-only pilot mode.")
        target_chat_id = chat_id or self.configured_chat_id
        if self._sender_lock.locked():
            logger.warning("Manual send skipped because another in-process send is active.")
            return

        token = (
            cancellation_token
            if isinstance(cancellation_token, ThreadSafeCancellationToken)
            else ThreadSafeCancellationToken(cancellation_token)
        )

        async with self._sender_lock:
            self.router.active_cancellation_token = token
            try:
                config = self._get_config()
                dispatch_target = target_recipient
                bound_uid: str | None = (
                    str(expected_recipient_uid).strip() if expected_recipient_uid is not None else None
                )
                if target_recipient:
                    # Pre-sender eligibility gate: re-verify live state & expected UID inside sender lock
                    eligible, reason, matched_rec, _ = self.router.check_retry_eligibility(
                        target_recipient,
                        expected_uid=bound_uid,
                    )
                    if not eligible or not matched_rec:
                        logger.warning(
                            "Aborting retry send for @%s: eligibility invalidated before execution (%s)",
                            target_recipient,
                            reason,
                        )
                        clean_rej_target = str(target_recipient).strip().lstrip("@")
                        await self._send_telegram_message(
                            chat_id=target_chat_id,
                            text=f"⛔ *Từ chối gửi lại cho @{escape_telegram_markdown(clean_rej_target)}:*\n{reason}",
                            parse_mode="Markdown",
                        )
                        return
                    dispatch_target = str(matched_rec.get("username") or target_recipient).strip().lstrip("@")
                    if bound_uid is None:
                        raw_u = matched_rec.get("uid") or matched_rec.get("recipient_uid") or matched_rec.get("user_id")
                        if raw_u is not None and str(raw_u).strip().isdigit():
                            bound_uid = str(int(str(raw_u).strip()))

                factory_kwargs: dict[str, Any] = {}
                if supports_kwarg(self.sender_factory, "config_path"):
                    factory_kwargs["config_path"] = self.config_path
                if supports_kwarg(self.sender_factory, "config_loader"):
                    factory_kwargs["config_loader"] = self.config_loader
                sender = self.sender_factory(config, **factory_kwargs)

                # Invoke sender with kwargs if supported
                if supports_kwarg(sender.send_daily_links, "target_recipient"):
                    send_kwargs: dict[str, Any] = {
                        "target_recipient": dispatch_target,
                        "cancellation_token": token,
                    }
                    if dispatch_target:
                        if supports_kwarg(sender.send_daily_links, "retry_mode"):
                            send_kwargs["retry_mode"] = True
                        if bound_uid is not None and supports_kwarg(sender.send_daily_links, "expected_recipient_uid"):
                            send_kwargs["expected_recipient_uid"] = bound_uid
                    summary: RunSummary = await sender.send_daily_links(**send_kwargs)
                else:
                    summary = await sender.send_daily_links()

                msg = format_manual_run_notification(summary, target_recipient=dispatch_target)

                await self._send_telegram_message(chat_id=target_chat_id, text=msg, parse_mode="Markdown")
            except RunLockedError as exc:
                logger.warning("Manual send blocked by active RunLock: %s", exc)
                try:
                    await self._send_telegram_message(
                        chat_id=target_chat_id,
                        text="⚠️ *Không thể gửi lúc này:* Tiến trình gửi khác đang hoạt động (`send.lock`).",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
            except Exception as exc:
                logger.exception("Error executing manual send from Telegram callback")
                try:
                    await self._send_telegram_message(
                        chat_id=target_chat_id,
                        text=f"❌ *Lỗi khi thực hiện gửi link:*\n`{sanitize_telegram_code(exc)}`",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
            finally:
                self.router.active_cancellation_token = None

    def _build_streaks_keyboard(self) -> Any:
        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        except ImportError:
            class InlineKeyboardButton:  # type: ignore[no-redef]
                def __init__(self, text: str, callback_data: str) -> None:
                    self.text = text
                    self.callback_data = callback_data

            class InlineKeyboardMarkup:  # type: ignore[no-redef]
                def __init__(self, inline_keyboard: list[Any]) -> None:
                    self.inline_keyboard = inline_keyboard

        keyboard = [
            [InlineKeyboardButton("↻ Làm mới streak", callback_data="streaks_refresh")]
        ]
        return InlineKeyboardMarkup(keyboard)

    def _format_streaks_message(
        self,
        recipients: Sequence[Mapping[str, Any]],
        cache: Any,
        *,
        error_notice: str | None = None,
        allow_refresh: bool = True,
    ) -> str:
        """Format streak status for recipients."""
        lines = ["🔥 *Trạng thái Streak TikTok*\n"]
        latest_success_dt: datetime | None = None

        for r in recipients:
            if not isinstance(r, Mapping):
                continue
            name = str(r.get("name") or "")
            username = str(r.get("username") or "")
            record = cache.get(username) if username else None
            disp = format_streak_display(record)
            target = f"{name} (@{username})" if username else f"{name} (unresolved)"
            time_tag = ""
            if record and record.updated_at:
                try:
                    dt = datetime.fromisoformat(record.updated_at)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if latest_success_dt is None or dt > latest_success_dt:
                        latest_success_dt = dt
                    time_tag = f" `({dt.strftime('%H:%M %d/%m')})`"
                except Exception:
                    pass
            lines.append(f"• *{escape_telegram_markdown(target)}*: {disp}{time_tag}")

        lines.append("")
        if latest_success_dt is not None:
            time_str = latest_success_dt.strftime("%H:%M:%S %d/%m/%Y")
            lines.append(f"• *Lần làm mới gần nhất:* `{time_str}`")
        else:
            lines.append("• *Lần làm mới gần nhất:* `Chưa có dữ liệu`")

        if error_notice:
            lines.append(f"\n⚠️ *Lỗi làm mới:* {error_notice}\n_(Dữ liệu hiển thị phía trên vẫn là bản cache gần nhất)_")
        elif allow_refresh:
            lines.append("\n_Nhấn nút bên dưới để làm mới trực tiếp từ TikTok API._")

        return "\n".join(lines)

    @staticmethod
    def _sanitize_streak_error(exc: Exception) -> str:
        """Produce a safe, operator-friendly error message without leaking secrets."""
        from daily_streak.lock import StreakLockedError

        if isinstance(exc, StreakLockedError):
            return "Một tiến trình khác đang cập nhật streak (`streak.lock`). Vui lòng thử lại sau."

        err_str = str(exc).lower()
        if "401" in err_str or "login" in err_str or "cookie" in err_str or "auth" in err_str:
            return "Phiên đăng nhập TikTok (cookie) không hợp lệ hoặc đã hết hạn."
        if "429" in err_str or "rate limit" in err_str or "too many" in err_str:
            return "TikTok giới hạn tần suất yêu cầu (rate limit). Vui lòng đợi một lát."
        if "timeout" in err_str or "connect" in err_str or "network" in err_str:
            return "Lỗi kết nối mạng khi tải dữ liệu từ TikTok."
        if "protobuf" in err_str or "decode" in err_str or "parse" in err_str:
            return "Không thể phân tích dữ liệu phản hồi từ TikTok."
        return f"Lỗi không xác định ({type(exc).__name__})."

    async def _execute_streaks_refresh_direct(self) -> None:
        """Helper to invoke streak refresher."""
        if self._production_read_only_pilot:
            raise RuntimeError("Live streak refresh is hard-disabled in production read-only pilot mode.")
        config = self._get_config()
        recipients = config.get("recipients", [])
        if self._streak_refresher is not None:
            if supports_kwarg(self._streak_refresher, "force"):
                res = self._streak_refresher(config, recipients, force=True)
            else:
                res = self._streak_refresher(config, recipients)
            if asyncio.iscoroutine(res):
                await res
        else:
            from daily_streak.recipient_actions import refresh_streaks
            await refresh_streaks(config, recipients, force=True)

    async def _execute_streaks_refresh(self, query: Any) -> None:
        """Background handler for streaks_refresh callback."""
        if self._production_read_only_pilot:
            raise RuntimeError("Live streak refresh is hard-disabled in production read-only pilot mode.")
        if self._streaks_refresh_lock.locked():
            return

        async with self._streaks_refresh_lock:
            config = self._get_config()
            data_dir = get_data_dir(config, account_name=self.account_name)
            recipients = config.get("recipients", [])
            cache = StreakCache(data_dir)
            error_notice: str | None = None

            try:
                if self._streak_refresher is not None:
                    if supports_kwarg(self._streak_refresher, "force"):
                        res = self._streak_refresher(config, recipients, force=True)
                    else:
                        res = self._streak_refresher(config, recipients)
                    if asyncio.iscoroutine(res):
                        await res
                else:
                    from daily_streak.recipient_actions import refresh_streaks
                    await refresh_streaks(config, recipients, force=True)
                cache = StreakCache(data_dir)
            except Exception as exc:
                logger.warning("Streak refresh failed via Telegram: %s", exc)
                error_notice = self._sanitize_streak_error(exc)

            if isinstance(recipients, list):
                updated_text = self._format_streaks_message(recipients, cache, error_notice=error_notice)
                reply_markup = self._build_streaks_keyboard()
                try:
                    await query.edit_message_text(
                        updated_text,
                        reply_markup=reply_markup,
                        parse_mode="Markdown",
                    )
                except Exception as exc:
                    if "message is not modified" not in str(exc).lower():
                        logger.warning("Failed to edit streak message: %s", exc)

    # -------------------------------------------------------------------------
    # Application & Polling Lifecycle
    # -------------------------------------------------------------------------

    def build_application(self) -> Any:
        """Build and configure the python-telegram-bot Application."""
        try:
            from telegram.ext import (
                ApplicationBuilder,
                CallbackQueryHandler,
                CommandHandler,
                ContextTypes,
                MessageHandler,
                filters,
            )
        except ImportError as exc:
            raise TelegramExtraRequiredError(
                "python-telegram-bot is required to run the Telegram remote controller.\n"
                "Install it using: pip install -e '.[telegram]'"
            ) from exc

        if not self.bot_token:
            raise ValueError("telegram.bot_token must be configured in config.json")
        if not self.configured_chat_id:
            raise ValueError("telegram.chat_id must be configured in config.json")

        app = ApplicationBuilder().token(self.bot_token).build()

        # Commands
        app.add_handler(CommandHandler(["start"], self.handle_start))
        app.add_handler(CommandHandler(["menu"], self.handle_menu))
        app.add_handler(CommandHandler(["help"], self.handle_help))
        app.add_handler(CommandHandler(["status", "dashboard"], self.handle_status))
        app.add_handler(CommandHandler(["health"], self.handle_health))
        app.add_handler(CommandHandler(["version"], self.handle_version))
        app.add_handler(CommandHandler(["next"], self.handle_next))
        app.add_handler(CommandHandler(["last"], self.handle_last))
        app.add_handler(CommandHandler(["history"], self.handle_history))
        app.add_handler(CommandHandler(["run_details"], self.handle_run_details))
        app.add_handler(CommandHandler(["failed"], self.handle_failed))
        app.add_handler(CommandHandler(["recipients"], self.handle_recipients))
        app.add_handler(CommandHandler(["videos"], self.handle_videos))
        app.add_handler(CommandHandler(["video_health"], self.handle_video_health))
        app.add_handler(CommandHandler(["unconfirmed"], self.handle_unconfirmed))
        app.add_handler(CommandHandler(["streaks"], self.handle_streaks))
        app.add_handler(CommandHandler(["logs"], self.handle_logs))
        app.add_handler(CommandHandler(["backup"], self.handle_backup))
        app.add_handler(CommandHandler(["pause"], self.handle_pause))
        app.add_handler(CommandHandler(["resume"], self.handle_resume))
        app.add_handler(CommandHandler(["stop"], self.handle_stop))
        app.add_handler(CommandHandler(["scheduler_start", "start_scheduler"], self.handle_scheduler_start))
        app.add_handler(CommandHandler(["scheduler_stop", "stop_scheduler"], self.handle_scheduler_stop))
        app.add_handler(CommandHandler(["run"], self.handle_run))
        app.add_handler(CommandHandler(["cancel_run"], self.handle_cancel_run))
        app.add_handler(CommandHandler(["retry"], self.handle_retry))
        app.add_handler(CommandHandler(["login"], self.handle_login))
        app.add_handler(CommandHandler(["logout"], self.handle_logout))
        app.add_handler(CommandHandler(["session"], self.handle_session))
        app.add_handler(CommandHandler(["whoami"], self.handle_whoami))
        app.add_handler(CommandHandler(["owners"], self.handle_owners))
        app.add_handler(CommandHandler(["add_owner"], self.handle_add_owner))
        app.add_handler(CommandHandler(["remove_owner"], self.handle_remove_owner))

        # Fallback message handlers for hyphenated command variants
        try:
            app.add_handler(MessageHandler(filters.Regex(r"^/scheduler-start"), self.handle_scheduler_start))
            app.add_handler(MessageHandler(filters.Regex(r"^/scheduler-stop"), self.handle_scheduler_stop))
            app.add_handler(MessageHandler(filters.Regex(r"^/cancel-run"), self.handle_cancel_run))
            app.add_handler(MessageHandler(filters.Regex(r"^/add-owner(?:@\S+)?(?:\s|$)"), self.handle_add_owner))
            app.add_handler(MessageHandler(filters.Regex(r"^/remove-owner(?:@\S+)?(?:\s|$)"), self.handle_remove_owner))
            app.add_handler(MessageHandler(filters.Regex(r"^/video-health(?:@\S+)?(?:\s|$)"), self.handle_video_health))
            app.add_handler(MessageHandler(filters.Regex(r"^/run-details(?:@\S+)?(?:\s|$)"), self.handle_run_details))
            app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_bulk_close_all_phrase))
        except Exception:
            pass

        # Callbacks
        app.add_handler(CallbackQueryHandler(self.handle_callback))

        async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
            if update is None:
                self.health_checker.poll_error_count += 1
            logger.error("Exception while handling Telegram update: %s", context.error, exc_info=context.error)

        app.add_error_handler(error_handler)
        return app

    async def run_forever(self, *, stop_event: asyncio.Event | None = None) -> None:
        """Run the controller long-polling loop with single-instance lock and heartbeat."""
        stop_event = stop_event or asyncio.Event()
        remove_handlers = _install_stop_handlers(stop_event)

        # Single-instance lock
        data_dir = get_data_dir(self._get_config(), account_name=self.account_name)
        data_dir.mkdir(parents=True, exist_ok=True)
        controller_lock = ControllerLock(data_dir)
        controller_lock.acquire()
        heartbeat_file = data_dir / "telegram-heartbeat.json"

        app: Any = None
        hb_task: asyncio.Task[None] | None = None
        try:
            app = self.build_application()
            await app.initialize()
            await app.start()
            if app.updater:
                await app.updater.start_polling(allowed_updates=["message", "callback_query"])
            logger.info("Telegram remote controller v2 started polling (chat_id=%s)", self.configured_chat_id)

            # Heartbeat task
            async def _heartbeat_loop() -> None:
                while not stop_event.is_set():
                    try:
                        hb_data = {
                            "pid": os.getpid(),
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "uptime_seconds": time.time() - self.health_checker.controller_start_time,
                        }
                        heartbeat_file.write_text(json.dumps(hb_data), encoding="utf-8")
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=30.0)
                    except asyncio.TimeoutError:
                        pass

            hb_task = asyncio.create_task(_heartbeat_loop())
            await stop_event.wait()
        finally:
            logger.info("Stopping Telegram remote controller v2...")
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
            if app is not None:
                if app.updater and getattr(app.updater, "running", False):
                    await app.updater.stop()
                if getattr(app, "running", False):
                    await app.stop()
                await app.shutdown()
            remove_handlers()
            controller_lock.release()
            logger.info("Telegram remote controller v2 stopped.")


def _install_stop_handlers(stop_event: asyncio.Event) -> Callable[[], None]:
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    handlers: list[tuple[signal.Signals, Any]] = []

    def _signal_handler() -> None:
        logger.info("Received termination signal; shutting down Telegram controller.")
        stop_event.set()

    for sig in signals:
        try:
            loop.add_signal_handler(sig, _signal_handler)
            handlers.append((sig, None))
        except (NotImplementedError, RuntimeError):
            previous = signal.signal(sig, lambda *_: _signal_handler())
            handlers.append((sig, previous))

    def _remove() -> None:
        for sig, previous in handlers:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):
                signal.signal(sig, previous or signal.SIG_DFL)

    return _remove
