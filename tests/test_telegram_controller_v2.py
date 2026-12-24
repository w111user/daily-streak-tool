"""Dedicated test suite for Telegram Controller v2: Hybrid Full Control Center."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
from tempfile import TemporaryDirectory
import time
from typing import Any, Mapping
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

if "telegram" not in sys.modules:
    sys.modules["telegram"] = MagicMock()
if "telegram.ext" not in sys.modules:
    sys.modules["telegram.ext"] = MagicMock()

from daily_streak.config import load_config, save_config
from daily_streak.history import RunHistoryStore
from daily_streak.lock import RunLock
from daily_streak.models import DeliveryStatus, RecipientResult, RecipientStatus, RunSummary
from daily_streak.paths import get_data_dir
from daily_streak.state import DailyStateStore, PauseStore
from daily_streak.telegram import (
    AuthManager,
    BackupManager,
    ConfirmationManager,
    ControllerLock,
    HealthChecker,
    LogReader,
    MockSystemdAdapter,
    Role,
    SystemdSchedulerAdapter,
    TelegramControllerV2,
    redact_secrets,
)


def _controller_lock_barrier_worker(lock_dir_str: str, barrier: Any, queue: Any) -> None:
    """Worker process for testing ControllerLock mutual exclusion under concurrency."""
    try:
        barrier.wait(timeout=5.0)
        lock = ControllerLock(lock_dir_str)
        lock.acquire()
        queue.put(("acquired", os.getpid()))
        time.sleep(0.15)
        lock.release()
    except Exception as exc:
        queue.put(("error", f"{type(exc).__name__}: {exc}"))


def sample_v2_config(data_dir: Path) -> dict[str, Any]:
    return {
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh", "run_on_start": False},
        "data_dir": str(data_dir),
        "recipients": [
            {
                "name": "Alice User",
                "username": "alice",
                "uid": "1111111111111111111",
                "recipient_uid": "1111111111111111111",
            },
            {
                "name": "Bob User",
                "username": "bob",
                "uid": "2222222222222222222",
                "recipient_uid": "2222222222222222222",
            },
        ],
        "videos": [
            "https://vt.tiktok.com/VIDEO1/",
            "https://vt.tiktok.com/VIDEO2/",
            "https://vt.tiktok.com/VIDEO3/",
            "https://vt.tiktok.com/VIDEO4/",
            "https://vt.tiktok.com/VIDEO5/",
            "https://vt.tiktok.com/VIDEO6/",
        ],
        "telegram": {
            "enabled": True,
            "bot_token": "123456:FAKE_TOKEN_V2_XYZ",
            "chat_id": "123456789",
            "commands_enabled": True,
            "authorized_users": {
                "owners": [1001],
                "operators": [2001],
                "viewers": [3001],
            },
        },
    }


class FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class FakeChat:
    def __init__(self, chat_id: str | int = "123456789") -> None:
        self.id = chat_id


class FakeMessage:
    def __init__(self, text: str = "", chat_id: str | int = "123456789", message_id: int = 1) -> None:
        self.text = text
        self.chat_id = chat_id
        self.message_id = message_id
        self.reply_text = AsyncMock()


class FakeUpdateV2:
    def __init__(
        self,
        *,
        chat_id: str | int = "123456789",
        user_id: int = 1001,
        text: str = "",
        message_id: int = 1,
    ) -> None:
        self.effective_chat = FakeChat(chat_id)
        self.effective_user = FakeUser(user_id)
        self.message = FakeMessage(text=text, chat_id=chat_id, message_id=message_id)
        self.callback_query = None


class FakeCallbackUpdateV2:
    def __init__(
        self,
        *,
        chat_id: str | int = "123456789",
        user_id: int = 1001,
        data: str = "",
    ) -> None:
        self.effective_chat = FakeChat(chat_id)
        self.effective_user = FakeUser(user_id)
        self.message = None
        self.callback_query = MagicMock()
        self.callback_query.data = data
        self.callback_query.message = FakeMessage(chat_id=chat_id, message_id=42)
        self.callback_query.answer = AsyncMock()
        self.callback_query.edit_message_text = AsyncMock()


class TelegramControllerV2Tests(unittest.TestCase):
    """Full workflow and unit test suite for Telegram Controller v2."""

    def test_auth_manager_role_hierarchy_and_allowlists(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir)
            cfg = sample_v2_config(data_dir)
            auth = AuthManager(cfg)

            # Owner check
            self.assertEqual(auth.get_role(1001, "123456789"), Role.OWNER)
            # Operator check
            self.assertEqual(auth.get_role(2001, "123456789"), Role.OPERATOR)
            # Viewer check
            self.assertEqual(auth.get_role(3001, "123456789"), Role.VIEWER)
            # Unlisted user in valid chat
            self.assertEqual(auth.get_role(9999, "123456789"), Role.UNAUTHORIZED)
            # Owner in wrong chat
            self.assertEqual(auth.get_role(1001, "999999999"), Role.UNAUTHORIZED)
            # No user id
            self.assertEqual(auth.get_role(None, "123456789"), Role.UNAUTHORIZED)

    def test_auth_manager_permission_checks(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir)
            cfg = sample_v2_config(data_dir)
            auth = AuthManager(cfg)

            owner_up = FakeUpdateV2(user_id=1001)
            op_up = FakeUpdateV2(user_id=2001)
            viewer_up = FakeUpdateV2(user_id=3001)
            unauth_up = FakeUpdateV2(user_id=9999)

            # Viewer permission
            self.assertTrue(auth.is_authorized(viewer_up, Role.VIEWER)[0])
            self.assertTrue(auth.is_authorized(op_up, Role.VIEWER)[0])
            self.assertTrue(auth.is_authorized(owner_up, Role.VIEWER)[0])
            self.assertFalse(auth.is_authorized(unauth_up, Role.VIEWER)[0])

            # Operator permission
            self.assertFalse(auth.is_authorized(viewer_up, Role.OPERATOR)[0])
            self.assertTrue(auth.is_authorized(op_up, Role.OPERATOR)[0])
            self.assertTrue(auth.is_authorized(owner_up, Role.OPERATOR)[0])

            # Owner permission
            self.assertFalse(auth.is_authorized(viewer_up, Role.OWNER)[0])
            self.assertFalse(auth.is_authorized(op_up, Role.OWNER)[0])
            self.assertTrue(auth.is_authorized(owner_up, Role.OWNER)[0])

    def test_confirmation_manager_lifecycle_expiration_and_replay_protection(self) -> None:
        mgr = ConfirmationManager(default_ttl_seconds=1.0)

        # Create
        conf = mgr.create("run", user_id=1001, chat_id="123456789", message_id=10)
        self.assertEqual(conf.action, "run")
        self.assertFalse(conf.is_expired())

        # Wrong user cannot consume
        valid, _, err = mgr.validate_and_consume(conf.token, user_id=2001, chat_id="123456789")
        self.assertFalse(valid)
        self.assertIn("Chỉ người khởi tạo", err)

        # Wrong chat cannot consume
        valid, _, err = mgr.validate_and_consume(conf.token, user_id=1001, chat_id="999999999")
        self.assertFalse(valid)
        self.assertIn("phiên trò chuyện", err)

        # Valid consumption
        valid, c_rec, msg = mgr.validate_and_consume(conf.token, user_id=1001, chat_id="123456789")
        self.assertTrue(valid)
        self.assertTrue(c_rec.consumed)

        # Replay attempt fails
        valid2, _, err2 = mgr.validate_and_consume(conf.token, user_id=1001, chat_id="123456789")
        self.assertFalse(valid2)

        # Expiration test
        conf_exp = mgr.create("run", user_id=1001, chat_id="123456789", ttl_seconds=0.01)
        time.sleep(0.02)
        valid_exp, _, err_exp = mgr.validate_and_consume(conf_exp.token, user_id=1001, chat_id="123456789")
        self.assertFalse(valid_exp)
        self.assertTrue("hết hạn" in err_exp or "quá hạn" in err_exp)

    def test_systemd_adapter_allowlist_and_mock(self) -> None:
        # Invalid unit rejected
        with self.assertRaises(ValueError):
            SystemdSchedulerAdapter(timer_unit="evil-service.service")

        # Mock adapter
        mock_adapter = MockSystemdAdapter(timer_active=False)
        st = asyncio.run(mock_adapter.get_timer_status())
        self.assertFalse(st["is_active"])

        # Start timer
        ok, msg = asyncio.run(mock_adapter.start_timer())
        self.assertTrue(ok)
        st_after = asyncio.run(mock_adapter.get_timer_status())
        self.assertTrue(st_after["is_active"])

        # Stop timer
        ok_stop, _ = asyncio.run(mock_adapter.stop_timer())
        self.assertTrue(ok_stop)
        st_stopped = asyncio.run(mock_adapter.get_timer_status())
        self.assertFalse(st_stopped["is_active"])

    def test_secret_redaction_in_logs(self) -> None:
        synth_session = "".join(["abcd1234", "efgh5678"])
        synth_ttwid = "_".join(["secret", "ttwid", "val", "999"])
        synth_device_id = "".join(["76563718", "27538658836"])
        synth_bot_tok = ":".join(["123456789", "AA" + "Fake" + "Secret" + "1234567890" + "AbCdEfGhIj"])
        synth_bearer = "".join(["ABCdefGHI", "jklMNOpqrs", "TUVwxyz123456"])
        raw_log = (
            f"2026-11-23 00:00:01 INFO Sending with cookies: sessionid={synth_session}; ttwid={synth_ttwid}\n"
            f"2026-11-23 00:00:02 INFO Using device_id={synth_device_id} and bot {synth_bot_tok}\n"
            f"2026-11-23 00:00:03 INFO Authorization: Bearer {synth_bearer}"
        )
        redacted = redact_secrets(raw_log)
        self.assertNotIn(synth_session, redacted)
        self.assertNotIn(synth_ttwid, redacted)
        self.assertNotIn(synth_device_id, redacted)
        self.assertNotIn(synth_bearer, redacted)
        self.assertNotIn(synth_bot_tok, redacted)
        self.assertIn("[REDACTED_SESSION]", redacted)
        self.assertIn("[REDACTED_TTWID]", redacted)
        self.assertIn("[REDACTED_DEVICE_ID]", redacted)
        self.assertIn("[REDACTED_BOT_TOKEN]", redacted)

    def test_backup_manager_creation_sha256_and_pruning(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            backup_mgr = BackupManager(cfg, cfg_path, backup_dir=Path(tmp_dir) / "backups")
            res1 = backup_mgr.create_backup(retention_count=2)
            self.assertTrue(Path(res1["path"]).is_file())
            self.assertEqual(len(res1["sha256"]), 64)

            # Permission check: 0o600
            file_mode = oct(Path(res1["path"]).stat().st_mode & 0o777)
            self.assertEqual(file_mode, "0o600")

            # Create second and third backups to test retention
            time.sleep(0.01)
            backup_mgr.create_backup(retention_count=2)
            time.sleep(0.01)
            backup_mgr.create_backup(retention_count=2)

            backups = backup_mgr.list_backups()
            self.assertEqual(len(backups), 2)

    def test_health_checker_diagnostics(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cookie_path = Path(tmp_dir) / "cookies.json"
            cookie_path.write_text(json.dumps([{"name": "sessionid", "value": "test"}]), encoding="utf-8")

            cfg = sample_v2_config(data_dir)
            cfg["cookie_file"] = str(cookie_path)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter(timer_active=True, service_active=False)
            checker = HealthChecker(cfg, cfg_path, mock_adapter)

            report = asyncio.run(checker.check())
            self.assertIn(report.overall_status, ("healthy", "degraded"))
            names = [c.name for c in report.components]
            self.assertIn("Controller Process", names)
            self.assertIn("Systemd Timer", names)
            self.assertIn("TikTok Session Cookies", names)
            self.assertIn("Data Directory", names)

    def test_menu_and_navigation_callbacks(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # 1. /menu command
            menu_up = FakeUpdateV2(user_id=1001, text="/menu")
            asyncio.run(controller.handle_menu(menu_up, None))
            menu_up.message.reply_text.assert_called_once()
            args, _ = menu_up.message.reply_text.call_args
            self.assertIn("Telegram Control Center v2", args[0])

            # 2. Callback menu:dashboard
            cb_dash = FakeCallbackUpdateV2(user_id=1001, data="menu:dashboard")
            asyncio.run(controller.handle_callback(cb_dash, None))
            cb_dash.callback_query.edit_message_text.assert_called_once()
            self.assertIn("Bảng điều khiển", cb_dash.callback_query.edit_message_text.call_args[0][0])

            # 3. Callback menu:scheduler
            cb_sched = FakeCallbackUpdateV2(user_id=1001, data="menu:scheduler")
            asyncio.run(controller.handle_callback(cb_sched, None))
            cb_sched.callback_query.edit_message_text.assert_called_once()
            self.assertIn("Quản lý Scheduler", cb_sched.callback_query.edit_message_text.call_args[0][0])

            # 4. Callback menu:health
            cb_health = FakeCallbackUpdateV2(user_id=1001, data="menu:health")
            asyncio.run(controller.handle_callback(cb_health, None))
            self.assertIn("Báo cáo Sức khỏe", cb_health.callback_query.edit_message_text.call_args[0][0])

            # 5. Callback menu:version
            cb_ver = FakeCallbackUpdateV2(user_id=1001, data="menu:version")
            asyncio.run(controller.handle_callback(cb_ver, None))
            self.assertIn("Thông tin Phiên bản", cb_ver.callback_query.edit_message_text.call_args[0][0])

    def test_recipients_and_videos_pagination(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # /recipients
            rec_up = FakeUpdateV2(user_id=1001, text="/recipients")
            asyncio.run(controller.handle_recipients(rec_up, None))
            rec_text = rec_up.message.reply_text.call_args[0][0]
            self.assertIn("Alice User", rec_text)
            self.assertIn("Bob User", rec_text)

            # /videos pagination page 1
            vid_up = FakeUpdateV2(user_id=1001, text="/videos")
            asyncio.run(controller.handle_videos(vid_up, None))
            vid_text = vid_up.message.reply_text.call_args[0][0]
            self.assertIn("Kho Video TikTok (Trang 1/2)", vid_text)

            # page:videos:2 callback
            cb_page2 = FakeCallbackUpdateV2(user_id=1001, data="page:videos:2")
            asyncio.run(controller.handle_callback(cb_page2, None))
            cb_page2_text = cb_page2.callback_query.edit_message_text.call_args[0][0]
            self.assertIn("Kho Video TikTok (Trang 2/2)", cb_page2_text)

    def test_failed_deliveries_view_and_classification(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            # Append sample failed runs
            history = RunHistoryStore(data_dir)
            summary = RunSummary()
            summary.add_result(RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Network preflight timeout",
                send_action_reached=False,
            ))
            summary.add_result(RecipientResult(
                recipient_name="Bob",
                username="bob",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.UNCONFIRMED,
                error_message="Inner IM send packet dropped",
                send_action_reached=True,
            ))
            history.append(summary)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            fail_up = FakeUpdateV2(user_id=1001, text="/failed")
            asyncio.run(controller.handle_failed(fail_up, None))
            fail_text = fail_up.message.reply_text.call_args[0][0]
            self.assertIn("Chắc chắn chưa gửi (Confirmed Not Sent)", fail_text)
            self.assertIn("Chưa xác nhận (Unconfirmed)", fail_text)
            self.assertIn("@alice", fail_text)
            self.assertIn("@bob", fail_text)

    def test_manual_retry_eligible_vs_ineligible(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            history = RunHistoryStore(data_dir)
            summary = RunSummary()
            # Alice: confirmed_not_sent (eligible)
            summary.add_result(RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Timeout probe",
                send_action_reached=False,
            ))
            # Bob: unconfirmed (strictly ineligible)
            summary.add_result(RecipientResult(
                recipient_name="Bob",
                username="bob",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.UNCONFIRMED,
                error_message="No ACK received",
                send_action_reached=True,
            ))
            history.append(summary)

            mock_adapter = MockSystemdAdapter()
            mock_sender = MagicMock()
            mock_sender.send_daily_links = AsyncMock(return_value=RunSummary())
            mock_sender_factory = MagicMock(return_value=mock_sender)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                sender_factory=mock_sender_factory,
                systemd_adapter=mock_adapter,
            )

            # 1. Attempt retry on Bob (unconfirmed) -> Must be rejected!
            retry_bob = FakeUpdateV2(user_id=1001, text="/retry @bob")
            ctx_bob = MagicMock()
            ctx_bob.args = ["@bob"]
            asyncio.run(controller.handle_retry(retry_bob, ctx_bob))
            bob_text = retry_bob.message.reply_text.call_args[0][0]
            self.assertIn("Từ chối thử lại", bob_text)
            self.assertIn("Chưa xác nhận", bob_text)

            # 2. Attempt retry on Alice (confirmed_not_sent) -> Preview generated with token!
            retry_alice = FakeUpdateV2(user_id=1001, text="/retry @alice")
            ctx_alice = MagicMock()
            ctx_alice.args = ["@alice"]
            asyncio.run(controller.handle_retry(retry_alice, ctx_alice))
            alice_text = retry_alice.message.reply_text.call_args[0][0]
            self.assertIn("Xác nhận thử lại gửi tin nhắn cho @alice", alice_text)

            # Verify confirmation token was created with target=alice
            self.assertEqual(len(controller._confirmations), 1)
            token = list(controller._confirmations.keys())[0]
            self.assertEqual(controller._confirmations[token].target, "alice")

            # 3. Confirm callback execution
            cb_confirm = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{token}")
            with patch("telegram.Bot") as mock_bot:
                mock_bot.return_value.send_message = AsyncMock()
                asyncio.run(controller.handle_callback(cb_confirm, None))
                # Let background task run
                asyncio.run(asyncio.sleep(0.01))

            cb_confirm.callback_query.answer.assert_called_with("Đang thử lại gửi cho @alice...")
            self.assertEqual(len(controller._confirmations), 0)

    def test_cancellation_flow(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # Idle cancellation returns informative message
            cancel_up = FakeUpdateV2(user_id=1001, text="/cancel-run")
            asyncio.run(controller.handle_cancel_run(cancel_up, None))
            self.assertIn("không có lượt gửi link nào", cancel_up.message.reply_text.call_args[0][0])

            # In-flight active cancellation sets token
            controller.router.active_cancellation_token = asyncio.Event()
            cancel_up2 = FakeUpdateV2(user_id=1001, text="/cancel-run")
            asyncio.run(controller.handle_cancel_run(cancel_up2, None))
            self.assertIn("Đã gửi yêu cầu hủy", cancel_up2.message.reply_text.call_args[0][0])
            self.assertTrue(controller.router.active_cancellation_token.is_set())

    def test_scheduler_systemd_start_and_stop_confirmations(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter(timer_active=True)
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # /stop prompts for confirmation
            stop_up = FakeUpdateV2(user_id=1001, text="/stop")
            asyncio.run(controller.handle_stop(stop_up, None))
            self.assertIn("Xác nhận Dừng Timer", stop_up.message.reply_text.call_args[0][0])
            self.assertEqual(len(controller._confirmations), 1)
            token = list(controller._confirmations.keys())[0]

            # Confirm stop
            cb_stop = FakeCallbackUpdateV2(user_id=1001, data=f"stop_confirm:{token}")
            asyncio.run(controller.handle_callback(cb_stop, None))
            self.assertFalse(mock_adapter.timer_active)

            # /scheduler-start
            start_up = FakeUpdateV2(user_id=1001, text="/scheduler-start")
            asyncio.run(controller.handle_scheduler_start(start_up, None))
            self.assertTrue(mock_adapter.timer_active)
            self.assertIn("Đã bật `daily-streak.timer`", start_up.message.reply_text.call_args[0][0])

    def test_single_instance_controller_lock_and_heartbeat(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # Simulate existing running controller lock
            lock_file = data_dir / "telegram-controller.lock"
            lock_file.write_text(str(os.getpid()), encoding="utf-8")
            self.assertTrue(lock_file.is_file())

    def test_auth_manager_default_deny_when_chat_id_empty(self) -> None:
        cfg = {"telegram": {"bot_token": "token", "chat_id": ""}}
        auth = AuthManager(cfg)
        self.assertEqual(auth.get_role(1001, "123456789"), Role.UNAUTHORIZED)
        self.assertEqual(auth.get_role(1001, ""), Role.UNAUTHORIZED)
        self.assertEqual(auth.get_role(None, None), Role.UNAUTHORIZED)

    def test_auth_manager_group_chat_requires_explicit_allowlist(self) -> None:
        cfg = {"telegram": {"bot_token": "token", "chat_id": "-100123456789"}}
        auth = AuthManager(cfg)
        # Without allowlists in group chat, users only get VIEWER, not OWNER
        self.assertEqual(auth.get_role(1001, "-100123456789"), Role.VIEWER)

        # With explicit owner allowlist, owner gets OWNER
        cfg_owner = {
            "telegram": {
                "bot_token": "token",
                "chat_id": "-100123456789",
                "authorized_users": {"owners": [1001]},
            }
        }
        auth_owner = AuthManager(cfg_owner)
        self.assertEqual(auth_owner.get_role(1001, "-100123456789"), Role.OWNER)
        self.assertEqual(auth_owner.get_role(9999, "-100123456789"), Role.UNAUTHORIZED)

    def test_auth_manager_private_chat_mismatched_user_id(self) -> None:
        cfg = {"telegram": {"bot_token": "token", "chat_id": "123456789"}}
        auth = AuthManager(cfg)
        # Matching user_id in private chat gets OWNER
        self.assertEqual(auth.get_role(123456789, "123456789"), Role.OWNER)
        # Mismatched user_id gets UNAUTHORIZED
        self.assertEqual(auth.get_role(999999999, "123456789"), Role.UNAUTHORIZED)

    def test_command_and_callback_role_enforcement(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # Viewer (3001) attempting Owner commands: /pause, /stop, /retry
            viewer_pause = FakeUpdateV2(user_id=3001, text="/pause")
            asyncio.run(controller.handle_pause(viewer_pause, None))
            self.assertIn("Quyền không đủ", viewer_pause.message.reply_text.call_args[0][0])
            self.assertFalse(PauseStore(data_dir).is_paused())

            viewer_stop = FakeUpdateV2(user_id=3001, text="/stop")
            asyncio.run(controller.handle_stop(viewer_stop, None))
            self.assertIn("Quyền không đủ", viewer_stop.message.reply_text.call_args[0][0])

            viewer_retry = FakeUpdateV2(user_id=3001, text="/retry @alice")
            asyncio.run(controller.handle_retry(viewer_retry, None))
            self.assertIn("Quyền không đủ", viewer_retry.message.reply_text.call_args[0][0])

            # Viewer (3001) attempting Operator commands: /run, /failed, /logs
            viewer_run = FakeUpdateV2(user_id=3001, text="/run")
            asyncio.run(controller.handle_run(viewer_run, None))
            self.assertIn("Quyền không đủ", viewer_run.message.reply_text.call_args[0][0])

            # Viewer clicking Operator callback: menu:run_preview
            viewer_cb_run = FakeCallbackUpdateV2(user_id=3001, data="menu:run_preview")
            asyncio.run(controller.handle_callback(viewer_cb_run, None))
            self.assertIn("Quyền không đủ", viewer_cb_run.callback_query.answer.call_args[0][0])

            # Operator (2001) attempting Owner-only command: /stop, /backup -> rejected
            op_stop = FakeUpdateV2(user_id=2001, text="/stop")
            asyncio.run(controller.handle_stop(op_stop, None))
            self.assertIn("Quyền không đủ", op_stop.message.reply_text.call_args[0][0])

            op_backup = FakeUpdateV2(user_id=2001, text="/backup")
            asyncio.run(controller.handle_backup(op_backup, None))
            self.assertIn("Quyền không đủ", op_backup.message.reply_text.call_args[0][0])

            # Operator (2001) attempting /pause and /run -> allowed
            op_pause = FakeUpdateV2(user_id=2001, text="/pause")
            asyncio.run(controller.handle_pause(op_pause, None))
            self.assertIn("tạm dừng", op_pause.message.reply_text.call_args[0][0])
            asyncio.run(controller.handle_resume(FakeUpdateV2(user_id=2001, text="/resume"), None))

            op_run = FakeUpdateV2(user_id=2001, text="/run")
            asyncio.run(controller.handle_run(op_run, None))
            self.assertIn("Xác nhận khởi chạy", op_run.message.reply_text.call_args[0][0])

    def test_run_confirm_rejects_cross_user_confirmation(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["telegram"]["authorized_users"]["operators"] = [2001, 2002]
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # Operator A (2001) generates run preview
            op_a_run = FakeUpdateV2(user_id=2001, text="/run")
            asyncio.run(controller.handle_run(op_a_run, None))
            token = list(controller._confirmations.keys())[0]

            # Operator B (2002) attempts to confirm Operator A's token -> rejected
            op_b_cb = FakeCallbackUpdateV2(user_id=2002, data=f"run_confirm:{token}")
            asyncio.run(controller.handle_callback(op_b_cb, None))
            self.assertIn("Chỉ người khởi tạo", op_b_cb.callback_query.answer.call_args[0][0])
            self.assertIn(token, controller._confirmations)

            # Operator A confirms -> accepted
            op_a_cb = FakeCallbackUpdateV2(user_id=2001, data=f"run_confirm:{token}")
            asyncio.run(controller.handle_callback(op_a_cb, None))
            self.assertNotIn(token, controller._confirmations)

    def test_stale_lock_detection_raises_on_active_pid(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            active_holder = ControllerLock(data_dir)
            active_holder.acquire()
            try:
                controller = TelegramControllerV2(
                    cfg_path,
                    config_loader=lambda _: cfg,
                    systemd_adapter=MockSystemdAdapter(),
                )

                # Simulate another process trying to run while kernel flock is held
                with patch("os.getpid", return_value=os.getpid() + 1):
                    with self.assertRaises(RuntimeError) as ctx:
                        asyncio.run(controller.run_forever())
                    self.assertIn("Another Telegram controller is already running with PID", str(ctx.exception))
            finally:
                active_holder.release()

    def test_retry_invariant_1_run_lock_active_rejected(self) -> None:
        """Invariant 1: Retry must be rejected when RunLock is active."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())

            run_lock = RunLock(data_dir)
            run_lock.acquire()
            try:
                up = FakeUpdateV2(user_id=1001, text="/retry @bob")
                asyncio.run(controller.handle_retry(up, None))
                self.assertIn("send.lock", up.message.reply_text.call_args[0][0])
            finally:
                run_lock.release()

    def test_retry_invariant_2_pause_store_active_rejected(self) -> None:
        """Invariant 2: Retry must be rejected when PauseStore is paused."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())

            PauseStore(data_dir).pause(reason="audit_test")
            up = FakeUpdateV2(user_id=1001, text="/retry @bob")
            asyncio.run(controller.handle_retry(up, None))
            self.assertIn("Tạm dừng", up.message.reply_text.call_args[0][0])

    def test_retry_invariant_3_missing_or_invalid_numeric_uid_rejected(self) -> None:
        """Invariant 3: Retry must be rejected when recipient is missing from config or has non-numeric UID."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["recipients"].append({
                "name": "Invalid UID User",
                "username": "bad_uid",
                "uid": "non_numeric_uid",
            })
            save_config(cfg, cfg_path)
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())

            # 3a. Recipient not in config
            up_missing = FakeUpdateV2(user_id=1001, text="/retry @unknown_user")
            asyncio.run(controller.handle_retry(up_missing, None))
            self.assertIn("Không tìm thấy recipient", up_missing.message.reply_text.call_args[0][0])

            # 3b. Non-numeric UID
            up_bad_uid = FakeUpdateV2(user_id=1001, text="/retry @bad_uid")
            asyncio.run(controller.handle_retry(up_bad_uid, None))
            self.assertIn("UID không hợp lệ", up_bad_uid.message.reply_text.call_args[0][0])

    def test_retry_invariant_4_daily_idempotency_completed_today_rejected(self) -> None:
        """Invariant 4: Retry must be rejected if recipient is already recorded as success in DailyState today."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())

            from zoneinfo import ZoneInfo
            schedule = "Asia/Ho_Chi_Minh"
            now_dt = datetime.now(ZoneInfo(schedule))
            today_date = now_dt.date().isoformat()
            state_store = DailyStateStore(data_dir)
            daily_state = state_store.load(today_date, schedule)
            state_store.record_success(daily_state, "alice", "https://vt.tiktok.com/VIDEO1/", now_dt)

            up_completed = FakeUpdateV2(user_id=1001, text="/retry @alice")
            asyncio.run(controller.handle_retry(up_completed, None))
            self.assertIn("đã được gửi thành công trong ngày hôm nay", up_completed.message.reply_text.call_args[0][0])

    def test_retry_invariant_5_server_message_id_present_rejected(self) -> None:
        """Invariant 5: Retry must be rejected if server_message_id was recorded (message delivered on server)."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())

            now_dt = datetime.now(timezone.utc)
            history_file = data_dir / "history.jsonl"
            record_smid = {
                "started_at": now_dt.isoformat(),
                "results": [{
                    "recipient_name": "Bob User",
                    "username": "bob",
                    "status": "failed",
                    "delivery_status": "confirmed_not_sent",
                    "server_message_id": 9988776655,
                }]
            }
            history_file.write_text(json.dumps(record_smid) + "\n", encoding="utf-8")

            up_smid = FakeUpdateV2(user_id=1001, text="/retry @bob")
            asyncio.run(controller.handle_retry(up_smid, None))
            self.assertIn("server_message_id", up_smid.message.reply_text.call_args[0][0])

    def test_retry_invariant_6_unconfirmed_status_rejected(self) -> None:
        """Invariant 6: Retry must be rejected if latest delivery_status or status is unconfirmed."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())

            now_dt = datetime.now(timezone.utc)
            history_file = data_dir / "history.jsonl"
            record_unconfirmed = {
                "started_at": now_dt.isoformat(),
                "results": [{
                    "recipient_name": "Bob User",
                    "username": "bob",
                    "status": "unconfirmed",
                    "delivery_status": "unconfirmed",
                }]
            }
            history_file.write_text(json.dumps(record_unconfirmed) + "\n", encoding="utf-8")

            up_unconfirmed = FakeUpdateV2(user_id=1001, text="/retry @bob")
            asyncio.run(controller.handle_retry(up_unconfirmed, None))
            self.assertIn("Chưa xác nhận (unconfirmed)", up_unconfirmed.message.reply_text.call_args[0][0])

    def test_retry_invariant_7_failed_without_confirmed_not_sent_rejected_and_eligible_allowed(self) -> None:
        """Invariant 7: Retry must reject generic failed (where delivery_status != confirmed_not_sent) and allow only confirmed_not_sent."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())

            now_dt = datetime.now(timezone.utc)
            history_file = data_dir / "history.jsonl"

            # 7a: Generic status=failed with delivery_status=None -> MUST BE REJECTED!
            record_generic_failed = {
                "started_at": now_dt.isoformat(),
                "results": [{
                    "recipient_name": "Bob User",
                    "username": "bob",
                    "status": "failed",
                    "delivery_status": None,
                }]
            }
            history_file.write_text(json.dumps(record_generic_failed) + "\n", encoding="utf-8")
            up_gen_fail = FakeUpdateV2(user_id=1001, text="/retry @bob")
            asyncio.run(controller.handle_retry(up_gen_fail, None))
            self.assertIn("không ở trạng thái an toàn để gửi lại", up_gen_fail.message.reply_text.call_args[0][0])

            # 7b: Status=failed with delivery_status="failed" -> MUST BE REJECTED!
            record_st_failed = {
                "started_at": now_dt.isoformat(),
                "results": [{
                    "recipient_name": "Bob User",
                    "username": "bob",
                    "status": "failed",
                    "delivery_status": "failed",
                }]
            }
            history_file.write_text(json.dumps(record_st_failed) + "\n", encoding="utf-8")
            up_st_fail = FakeUpdateV2(user_id=1001, text="/retry @bob")
            asyncio.run(controller.handle_retry(up_st_fail, None))
            self.assertIn("không ở trạng thái an toàn để gửi lại", up_st_fail.message.reply_text.call_args[0][0])

            # 7c: Verified delivery_status="confirmed_not_sent" -> MUST BE ALLOWED!
            record_eligible = {
                "started_at": now_dt.isoformat(),
                "results": [{
                    "recipient_name": "Bob User",
                    "username": "bob",
                    "status": "failed",
                    "delivery_status": "confirmed_not_sent",
                    "error_message": "Element not found before timeout",
                }]
            }
            history_file.write_text(json.dumps(record_eligible) + "\n", encoding="utf-8")
            up_eligible = FakeUpdateV2(user_id=1001, text="/retry @bob")
            asyncio.run(controller.handle_retry(up_eligible, None))
            self.assertIn("Xác nhận thử lại gửi tin nhắn cho @bob", up_eligible.message.reply_text.call_args[0][0])
            self.assertEqual(len(controller._confirmations), 1)

    def test_cross_component_integration_and_boundary_cancellation(self) -> None:
        """Integration test between Controller, PauseStore, RunLock, StateStore, HistoryStore, and Sender."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter()
            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=mock_adapter)
            ctrl_data_dir = get_data_dir(controller._get_config())
            self.assertEqual(ctrl_data_dir, data_dir)

            # Test coordination of PauseStore
            pause_store = PauseStore(data_dir)
            self.assertFalse(pause_store.is_paused())
            PauseStore(ctrl_data_dir).pause(reason="cross_component_test")
            self.assertTrue(pause_store.is_paused())
            self.assertTrue(PauseStore(ctrl_data_dir).is_paused())
            PauseStore(ctrl_data_dir).resume()
            self.assertFalse(pause_store.is_paused())

            # Test coordination of RunLock
            run_lock = RunLock(data_dir)
            self.assertFalse(run_lock.is_active())
            run_lock.acquire()
            try:
                self.assertTrue(run_lock.is_active())
                self.assertTrue(RunLock(ctrl_data_dir).is_active())
            finally:
                run_lock.release()
            self.assertFalse(run_lock.is_active())

            # Test recipient-boundary cancellation without ambiguous state
            cancel_token = asyncio.Event()
            processed_recipients: list[str] = []

            class MockBoundarySender:
                def __init__(self, c: dict[str, Any], **kw: Any) -> None:
                    self.config = c
                async def send_daily_links(self, target_recipient: str | None = None, cancellation_token: Any = None) -> RunSummary:
                    summary = RunSummary()
                    recs = self.config.get("recipients", [])
                    for r in recs:
                        if cancellation_token and cancellation_token.is_set():
                            break
                        processed_recipients.append(r["username"])
                        summary.add_result(RecipientResult(
                            recipient_name=r["name"],
                            username=r["username"],
                            status=RecipientStatus.SUCCESS,
                            delivery_status=DeliveryStatus.VERIFIED,
                        ))
                        if cancellation_token:
                            cancellation_token.set()
                    return summary

            controller.sender_factory = MockBoundarySender
            with patch("telegram.Bot") as mock_bot:
                mock_bot.return_value.send_message = AsyncMock()
                asyncio.run(controller._execute_manual_send("12345", cancellation_token=cancel_token))

            self.assertEqual(processed_recipients, ["alice"])
            self.assertTrue(cancel_token.is_set())

    def test_telegram_runtime_lifecycle_and_lock_cleanup(self) -> None:
        """Audit runtime lifecycle: startup, heartbeat, stop event, and lock file cleanup."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            controller = TelegramControllerV2(cfg_path, config_loader=lambda _: cfg, systemd_adapter=MockSystemdAdapter())
            lock_file = data_dir / "telegram-controller.lock"
            hb_file = data_dir / "telegram-heartbeat.json"

            mock_app = MagicMock()
            mock_app.initialize = AsyncMock()
            mock_app.start = AsyncMock()
            mock_app.stop = AsyncMock()
            mock_app.shutdown = AsyncMock()
            mock_app.updater = MagicMock()
            mock_app.updater.start_polling = AsyncMock()
            mock_app.updater.stop = AsyncMock()
            mock_app.running = True

            async def run_with_stop():
                stop_event = asyncio.Event()
                task = asyncio.create_task(controller.run_forever(stop_event=stop_event))
                await asyncio.sleep(0.05)
                self.assertTrue(lock_file.is_file())
                lock_meta = json.loads(lock_file.read_text().strip())
                self.assertEqual(lock_meta["pid"], os.getpid())
                self.assertTrue(bool(lock_meta.get("token")))
                self.assertTrue(hb_file.is_file())
                stop_event.set()
                await task

            with patch.object(controller, "build_application", return_value=mock_app):
                asyncio.run(run_with_stop())

            # Persistent lock file remains on disk while kernel lock is cleanly released
            self.assertTrue(lock_file.is_file())
            mock_app.stop.assert_awaited_once()
            mock_app.shutdown.assert_awaited_once()

            # Stale metadata in persistent lock file does not block subsequent runs
            lock_file.write_text("99999999", encoding="utf-8")
            with patch.object(controller, "build_application", return_value=mock_app):
                asyncio.run(run_with_stop())
            self.assertTrue(lock_file.is_file())

    def test_secret_redaction_comprehensive_patterns(self) -> None:
        # Build synthetic credential-shaped inputs at runtime so static secret scanners do not trigger.
        synth_session = "_".join(["my", "secret", "session", "token", "12345"])
        synth_ttwid = "_".join(["my", "secret", "ttwid", "token", "67890"])
        synth_bot_tok = ":".join(["1234567890", "AA" + "Fake" + "Synthetic" + "TestToken" + "1234567890"])
        synth_device_id = "".join(["72918274", "918273645"])
        synth_bearer = "_".join(["secret", "bearer", "token", "abc"])
        synth_csrf = "_".join(["csrf", "secret", "123"])
        synth_guard = "_".join(["guard", "secret", "456"])
        synth_ms = "_".join(["mstoken", "secret", "789"])
        raw_log = (
            f"sessionid={synth_session}; "
            f"ttwid={synth_ttwid}; "
            f"bot_token='{synth_bot_tok}' "
            f"device_id: {synth_device_id} "
            f"Authorization: Bearer {synth_bearer} "
            f"passport_csrf_token={synth_csrf} "
            f"sid_guard={synth_guard} "
            f"msToken={synth_ms}"
        )
        redacted = redact_secrets(raw_log)
        self.assertNotIn(synth_session, redacted)
        self.assertNotIn(synth_ttwid, redacted)
        self.assertNotIn(synth_bot_tok, redacted)
        self.assertNotIn(synth_device_id, redacted)
        self.assertNotIn(synth_bearer, redacted)
        self.assertNotIn(synth_csrf, redacted)
        self.assertNotIn(synth_guard, redacted)
        self.assertNotIn(synth_ms, redacted)
        self.assertIn("[REDACTED_SESSION]", redacted)
        self.assertIn("[REDACTED_TTWID]", redacted)
        self.assertIn("[REDACTED_BOT_TOKEN]", redacted)

    def test_backup_pruning_floor_preserves_latest(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            backup_mgr = BackupManager(cfg, cfg_path)
            for _ in range(3):
                backup_mgr.create_backup()

            self.assertEqual(len(backup_mgr.list_backups()), 3)

            # prune with keep=0 must preserve 1 backup minimum
            pruned = backup_mgr.prune_backups(keep=0)
            self.assertEqual(pruned, 2)
            self.assertEqual(len(backup_mgr.list_backups()), 1)

            # prune with negative keep must preserve 1 backup minimum
            pruned_neg = backup_mgr.prune_backups(keep=-5)
            self.assertEqual(pruned_neg, 0)
            self.assertEqual(len(backup_mgr.list_backups()), 1)

    def test_health_checker_heartbeat_telemetry(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            checker = HealthChecker(cfg, cfg_path, MockSystemdAdapter(), account_name=None)

            # Write fresh heartbeat
            hb_file = data_dir / "telegram-heartbeat.json"
            hb_file.write_text(json.dumps({
                "pid": os.getpid(),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "uptime_seconds": 120,
            }), encoding="utf-8")

            report = asyncio.run(checker.check())
            hb_comp = next((c for c in report.components if c.name == "Heartbeat Telemetry"), None)
            self.assertIsNotNone(hb_comp)
            self.assertEqual(hb_comp.status, "healthy")

    def test_controller_lock_multiprocessing_barrier_mutual_exclusion(self) -> None:
        """Verify ControllerLock mutual exclusion with 2 concurrent processes via barrier."""
        ctx = multiprocessing.get_context("spawn")
        with TemporaryDirectory() as tmp_dir:
            lock_dir = Path(tmp_dir) / "data"
            lock_dir.mkdir(parents=True)
            barrier = ctx.Barrier(2)
            queue = ctx.Queue()

            p1 = ctx.Process(target=_controller_lock_barrier_worker, args=(str(lock_dir), barrier, queue))
            p2 = ctx.Process(target=_controller_lock_barrier_worker, args=(str(lock_dir), barrier, queue))

            p1.start()
            p2.start()

            results: list[tuple[str, Any]] = []
            for _ in range(2):
                results.append(queue.get(timeout=10.0))

            p1.join(timeout=5.0)
            p2.join(timeout=5.0)

            statuses = [r[0] for r in results]
            self.assertIn("acquired", statuses)
            self.assertIn("error", statuses)
            err_msg = next(r[1] for r in results if r[0] == "error")
            self.assertIn("Another Telegram controller is already running", err_msg)

    def test_controller_lock_stale_pid_recovery(self) -> None:
        """Verify ControllerLock safely removes stale locks belonging to dead PIDs."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            lock_file = data_dir / "telegram-controller.lock"

            # Write a non-existent PID (e.g. 9999999)
            dead_pid = 9999999
            lock_file.write_text(f"{dead_pid}\n", encoding="utf-8")
            self.assertTrue(lock_file.is_file())

            lock = ControllerLock(data_dir)
            lock.acquire()

            self.assertTrue(lock.is_acquired)
            self.assertTrue(lock_file.is_file())
            lock_meta = json.loads(lock_file.read_text(encoding="utf-8").strip())
            self.assertEqual(lock_meta["pid"], os.getpid())
            self.assertTrue(bool(lock_meta.get("token")))

            lock.release()
            self.assertTrue(lock_file.is_file())
            recheck = ControllerLock(data_dir)
            recheck.acquire()
            recheck.release()

    def test_controller_lock_ownership_verified_release(self) -> None:
        """Verify ControllerLock does not delete a lock file owned by a different PID."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            lock_file = data_dir / "telegram-controller.lock"

            lock_a = ControllerLock(data_dir, pid=11111)
            lock_a.acquire()
            self.assertTrue(lock_a.is_acquired)
            lock_a_meta = json.loads(lock_file.read_text(encoding="utf-8").strip())
            self.assertEqual(lock_a_meta["pid"], 11111)

            # Simulate another process having taken over or written its PID
            lock_file.write_text("22222\n", encoding="utf-8")

            # lock_a attempts release: must NOT delete lock file because PID 11111 != 22222
            lock_a.release()
            self.assertTrue(lock_file.is_file())
            self.assertEqual(int(lock_file.read_text(encoding="utf-8").strip()), 22222)

    def test_controller_lock_same_pid_two_instances_rejected(self) -> None:
        """Verify two ControllerLock instances created by the same PID are mutually exclusive."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            lock_file = data_dir / "telegram-controller.lock"

            lock1 = ControllerLock(data_dir)
            lock1.acquire()
            self.assertTrue(lock1.is_acquired)
            token1 = lock1._token
            self.assertIsNotNone(token1)

            # Second instance with same PID must be rejected
            lock2 = ControllerLock(data_dir)
            with self.assertRaises(RuntimeError) as ctx:
                lock2.acquire()
            self.assertIn("Another Telegram controller is already running with PID", str(ctx.exception))
            self.assertFalse(lock2.is_acquired)
            self.assertIsNone(lock2._token)

            # Releasing unacquired lock2 must not remove lock1's lock file
            lock2.release()
            self.assertTrue(lock_file.is_file())
            current_meta = json.loads(lock_file.read_text(encoding="utf-8").strip())
            self.assertEqual(current_meta["token"], token1)

            # lock1 can successfully release its own lock without unlinking persistent file
            inode_before = lock_file.stat().st_ino
            lock1.release()
            self.assertTrue(lock_file.is_file())
            self.assertEqual(lock_file.stat().st_ino, inode_before)
            lock2.acquire()
            lock2.release()

    def test_controller_lock_replacement_metadata_preserves_lock(self) -> None:
        """Verify release never removes a lock whose metadata was replaced before release."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            lock_file = data_dir / "telegram-controller.lock"

            lock = ControllerLock(data_dir)
            lock.acquire()
            self.assertTrue(lock.is_acquired)

            # Case 1: Same PID, but different token (e.g. subsequent acquisition after crash)
            other_meta = json.dumps({"pid": os.getpid(), "token": "foreign_token_999"})
            lock_file.write_text(other_meta, encoding="utf-8")

            lock.release()
            self.assertTrue(lock_file.is_file())
            self.assertEqual(lock_file.read_text(encoding="utf-8"), other_meta)

            # Case 2: Different PID and different token
            diff_pid_meta = json.dumps({"pid": os.getpid() + 500, "token": "diff_token_888"})
            lock_file.write_text(diff_pid_meta, encoding="utf-8")

            lock.release()
            self.assertTrue(lock_file.is_file())
            self.assertEqual(lock_file.read_text(encoding="utf-8"), diff_pid_meta)

    def test_controller_lock_failed_acquisition_cannot_release(self) -> None:
        """Ensure failed acquisition cannot accidentally release another instance's lock."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            lock_file = data_dir / "telegram-controller.lock"

            # Pre-create valid lock on disk
            legit_meta = json.dumps({"pid": os.getpid(), "token": "legit_token_123"})
            lock_file.write_text(legit_meta, encoding="utf-8")

            unacquired_lock = ControllerLock(data_dir)
            self.assertFalse(unacquired_lock.is_acquired)

            # Call release without acquiring: must do nothing and preserve file
            unacquired_lock.release()
            self.assertTrue(lock_file.is_file())
            self.assertEqual(lock_file.read_text(encoding="utf-8"), legit_meta)

    def test_retry_confirmation_toctou_prevention(self) -> None:
        """Verify TOCTOU revalidation catches state mutations between preview and confirmation."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            history = RunHistoryStore(data_dir)
            summary = RunSummary()
            summary.add_result(RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Network glitch",
                send_action_reached=False,
            ))
            history.append(summary)

            mock_sender = MagicMock()
            mock_sender.send_daily_links = AsyncMock(return_value=RunSummary())
            mock_sender_factory = MagicMock(return_value=mock_sender)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                sender_factory=mock_sender_factory,
                systemd_adapter=MockSystemdAdapter(),
            )

            # --- TOCTOU Case A: RunLock acquired between preview and confirmation ---
            retry_req = FakeUpdateV2(user_id=1001, text="/retry @alice")
            ctx = MagicMock()
            ctx.args = ["@alice"]
            asyncio.run(controller.handle_retry(retry_req, ctx))

            # Find generated token
            token = list(controller.confirmation_manager._confirmations.keys())[-1]

            # Simulate RunLock acquired in background before confirmation click
            run_lock = RunLock(data_dir)
            run_lock.acquire()
            try:
                cb_update = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{token}")
                asyncio.run(controller.handle_callback(cb_update, MagicMock()))
                cb_update.callback_query.answer.assert_called_with("Yêu cầu thử lại không còn hợp lệ!", show_alert=True)
                mock_sender.send_daily_links.assert_not_called()
            finally:
                run_lock.release()

            # --- TOCTOU Case B: System paused between preview and confirmation ---
            asyncio.run(controller.handle_retry(retry_req, ctx))
            token_b = list(controller.confirmation_manager._confirmations.keys())[-1]

            pause_store = PauseStore(data_dir)
            pause_store.pause(reason="test_admin")
            try:
                cb_update_b = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{token_b}")
                asyncio.run(controller.handle_callback(cb_update_b, MagicMock()))
                cb_update_b.callback_query.answer.assert_called_with("Yêu cầu thử lại không còn hợp lệ!", show_alert=True)
                mock_sender.send_daily_links.assert_not_called()
            finally:
                pause_store.resume()

            # --- TOCTOU Case C: Recipient completed today between preview and confirmation ---
            asyncio.run(controller.handle_retry(retry_req, ctx))
            token_c = list(controller.confirmation_manager._confirmations.keys())[-1]

            from zoneinfo import ZoneInfo
            today_date = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date().isoformat()
            state_store = DailyStateStore(data_dir)
            daily_state = state_store.load(today_date, "Asia/Ho_Chi_Minh")
            state_store.record_success(daily_state, "alice", "video.mp4", datetime.now(timezone.utc))

            cb_update_c = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{token_c}")
            asyncio.run(controller.handle_callback(cb_update_c, MagicMock()))
            cb_update_c.callback_query.answer.assert_called_with("Yêu cầu thử lại không còn hợp lệ!", show_alert=True)
            mock_sender.send_daily_links.assert_not_called()

    def test_retry_dispatch_race_scenarios_a_through_e(self) -> None:
        """Verify pre-execution gate in _execute_manual_send prevents send in Scenarios A-E."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            history = RunHistoryStore(data_dir)
            summary = RunSummary()
            summary.add_result(RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Network glitch",
                send_action_reached=False,
            ))
            history.append(summary)

            mock_sender = MagicMock()
            mock_sender.send_daily_links = AsyncMock(return_value=RunSummary())
            mock_sender_factory = MagicMock(return_value=mock_sender)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                sender_factory=mock_sender_factory,
                systemd_adapter=MockSystemdAdapter(),
            )

            with patch("telegram.Bot") as mock_bot_cls:
                mock_bot = MagicMock()
                mock_bot.send_message = AsyncMock()
                mock_bot_cls.return_value = mock_bot

                # Scenario A: RunLock acquired before execution
                run_lock = RunLock(data_dir)
                run_lock.acquire()
                try:
                    asyncio.run(controller._execute_manual_send(chat_id="123456789", target_recipient="alice"))
                    mock_sender.send_daily_links.assert_not_called()
                    mock_bot.send_message.assert_called()
                    self.assertIn("send.lock", mock_bot.send_message.call_args[1]["text"])
                finally:
                    run_lock.release()

                # Scenario B: PauseStore changed to paused before execution
                pause_store = PauseStore(data_dir)
                pause_store.pause(reason="operator_halt")
                mock_sender.send_daily_links.reset_mock()
                mock_bot.send_message.reset_mock()
                try:
                    asyncio.run(controller._execute_manual_send(chat_id="123456789", target_recipient="alice"))
                    mock_sender.send_daily_links.assert_not_called()
                    mock_bot.send_message.assert_called()
                    self.assertIn("/pause", mock_bot.send_message.call_args[1]["text"])
                finally:
                    pause_store.resume()

                # Scenario C: DailyStateStore records recipient completion before execution
                from zoneinfo import ZoneInfo
                today_date = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date().isoformat()
                state_store = DailyStateStore(data_dir)
                daily_state = state_store.load(today_date, "Asia/Ho_Chi_Minh")
                state_store.record_success(daily_state, "alice", "video.mp4", datetime.now(timezone.utc))
                mock_sender.send_daily_links.reset_mock()
                mock_bot.send_message.reset_mock()

                asyncio.run(controller._execute_manual_send(chat_id="123456789", target_recipient="alice"))
                mock_sender.send_daily_links.assert_not_called()
                mock_bot.send_message.assert_called()
                self.assertIn("đã được gửi thành công", mock_bot.send_message.call_args[1]["text"])

                # Reset daily state for scenario D
                (data_dir / "daily-state.json").unlink(missing_ok=True)

                # Scenario D: History records a server_message_id before execution
                history_file = data_dir / "history.jsonl"
                record_smid = {
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "results": [{
                        "recipient_name": "Alice",
                        "username": "alice",
                        "status": "success",
                        "delivery_status": "verified",
                        "server_message_id": 74928172938475,
                    }]
                }
                history_file.write_text(json.dumps(record_smid) + "\n", encoding="utf-8")
                mock_sender.send_daily_links.reset_mock()
                mock_bot.send_message.reset_mock()

                asyncio.run(controller._execute_manual_send(chat_id="123456789", target_recipient="alice"))
                mock_sender.send_daily_links.assert_not_called()
                mock_bot.send_message.assert_called()
                self.assertIn("server_message_id", mock_bot.send_message.call_args[1]["text"])

                # Scenario E: Recipient UID or configuration changes before execution
                # Re-add confirmed_not_sent history record
                record_cns = {
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "results": [{
                        "recipient_name": "Alice",
                        "username": "alice",
                        "status": "failed",
                        "delivery_status": "confirmed_not_sent",
                        "error_message": "Network glitch",
                        "send_action_reached": False,
                    }]
                }
                history_file.write_text(json.dumps(record_cns) + "\n", encoding="utf-8")
                cfg_no_alice = sample_v2_config(data_dir)
                cfg_no_alice["recipients"] = [r for r in cfg_no_alice["recipients"] if r["username"] != "alice"]
                controller.config_loader = lambda _: cfg_no_alice
                mock_sender.send_daily_links.reset_mock()
                mock_bot.send_message.reset_mock()

                asyncio.run(controller._execute_manual_send(chat_id="123456789", target_recipient="alice"))
                mock_sender.send_daily_links.assert_not_called()
                mock_bot.send_message.assert_called()
                self.assertIn("Không tìm thấy recipient", mock_bot.send_message.call_args[1]["text"])

    def test_retry_dispatch_race_scenario_submillisecond_runlock_collision(self) -> None:
        """Verify RunLockedError raised during send_daily_links is caught gracefully."""
        from daily_streak.lock import RunLockedError

        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            history = RunHistoryStore(data_dir)
            summary = RunSummary()
            summary.add_result(RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Network glitch",
                send_action_reached=False,
            ))
            history.append(summary)

            mock_sender = MagicMock()
            mock_sender.send_daily_links = AsyncMock(side_effect=RunLockedError("Simulated concurrent batch lock"))
            mock_sender_factory = MagicMock(return_value=mock_sender)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                sender_factory=mock_sender_factory,
                systemd_adapter=MockSystemdAdapter(),
            )

            with patch("telegram.Bot") as mock_bot_cls:
                mock_bot = MagicMock()
                mock_bot.send_message = AsyncMock()
                mock_bot_cls.return_value = mock_bot

                asyncio.run(controller._execute_manual_send(chat_id="123456789", target_recipient="alice"))
                mock_sender.send_daily_links.assert_called_once()
                mock_bot.send_message.assert_called()
                self.assertIn("send.lock", mock_bot.send_message.call_args[1]["text"])

    def test_systemd_scheduler_adapter_allowlist_and_subproc_safety(self) -> None:
        """Verify SystemdSchedulerAdapter strict allowlists, shell=False, timeouts, and read-back."""
        # 1. Allowlist enforcement
        with self.assertRaises(ValueError) as ctx:
            SystemdSchedulerAdapter(timer_unit="malicious.timer")
        self.assertIn("not in the systemd allowlist", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            SystemdSchedulerAdapter(service_unit="unauthorized.service")
        self.assertIn("not in the systemd allowlist", str(ctx.exception))

        adapter = SystemdSchedulerAdapter(timeout_seconds=0.5)

        # 2. Verify _run_systemctl executes create_subprocess_exec with fixed list and no shell
        mock_proc = MagicMock()
        mock_proc.communicate = AsyncMock(return_value=(b"active\n", b""))
        mock_proc.returncode = 0

        with patch("shutil.which", return_value="/usr/bin/systemctl"):
            with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)) as mock_exec:
                ret, out, err = asyncio.run(adapter._run_systemctl(["is-active", "daily-streak.timer"]))
                self.assertEqual(ret, 0)
                self.assertEqual(out, "active")
                mock_exec.assert_called_once_with(
                    "/usr/bin/systemctl",
                    "--user",
                    "is-active",
                    "daily-streak.timer",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

        # 3. Timeout handling
        async def mock_timeout():
            raise asyncio.TimeoutError()

        mock_proc_timeout = MagicMock()
        mock_proc_timeout.communicate = AsyncMock(side_effect=mock_timeout)
        with patch("shutil.which", return_value="/usr/bin/systemctl"):
            with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc_timeout)):
                ret, out, err = asyncio.run(adapter._run_systemctl(["show", "daily-streak.timer"]))
                self.assertEqual(ret, -1)
                self.assertIn("timed out after", err)

        # 4. Non-zero exit code on start_timer
        with patch.object(adapter, "_run_systemctl", AsyncMock(return_value=(1, "", "Unit not found"))):
            ok, msg = asyncio.run(adapter.start_timer())
            self.assertFalse(ok)
            self.assertIn("Failed to start daily-streak.timer", msg)

        # 5. Read-back verification mismatch on start_timer (systemctl start ret=0, but is_active=False)
        async def fake_start_run(args: list[str]):
            if args[0] == "start":
                return 0, "", ""
            if args[0] == "is-active":
                return 1, "inactive", ""
            if args[0] == "is-enabled":
                return 0, "enabled", ""
            return 0, "", ""

        with patch.object(adapter, "_run_systemctl", AsyncMock(side_effect=fake_start_run)):
            ok, msg = asyncio.run(adapter.start_timer())
            self.assertFalse(ok)
            self.assertIn("started but is not reporting active state", msg)

        # 6. Read-back verification mismatch on stop_timer (systemctl stop ret=0, but is_active=True)
        async def fake_stop_run(args: list[str]):
            if args[0] == "stop":
                return 0, "", ""
            if args[0] == "is-active":
                return 0, "active", ""
            if args[0] == "is-enabled":
                return 0, "enabled", ""
            return 0, "", ""

        with patch.object(adapter, "_run_systemctl", AsyncMock(side_effect=fake_stop_run)):
            ok, msg = asyncio.run(adapter.stop_timer())
            self.assertFalse(ok)
            self.assertIn("stopped but is still reporting active state", msg)

    def test_rust_tiktok_adapter_integration_invariants(self) -> None:
        """Verify RustTikTokAdapter data_dir sharing, PauseStore, RunLock, and cancellation."""
        from daily_streak.rust_adapter import RustTikTokAdapter
        from threading import Event

        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["tiktok"] = {"cookies_path": str(Path(tmp_dir) / "cookies.json"), "device_id": "72918273645"}
            save_config(cfg, cfg_path)

            cookies_file = Path(tmp_dir) / "cookies.json"
            cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "test_session_id", "domain": ".tiktok.com"}]), encoding="utf-8")

            adapter = RustTikTokAdapter(cfg, config_path=cfg_path)
            self.assertEqual(adapter.data_dir, data_dir)
            self.assertIsInstance(adapter.run_lock, RunLock)

            # Invariant: PauseStore active halts execution immediately
            pause_store = PauseStore(data_dir)
            pause_store.pause(reason="admin")

            summary = asyncio.run(adapter.send_daily_links())
            self.assertIn("Batch execution paused by operator", summary.setup_error or "")

            # Unpause
            pause_store.resume()

            # Invariant: Cancellation token halts execution at recipient boundary
            cancel_token = Event()
            cancel_token.set()

            # Mock client and session resolution
            mock_client = MagicMock()
            mock_client.send_command.return_value = {"username": "tester", "user_id": "99999"}
            adapter._get_engine_client = MagicMock(return_value=mock_client)
            adapter.session_resolution = MagicMock(is_authenticated=True, error=None, device_id="72918273645")

            summary_cancelled = asyncio.run(adapter.send_daily_links(cancellation_token=cancel_token))
            # Halts at boundary, so recipients were not processed
            self.assertEqual(len(summary_cancelled.results), 0)

    def test_f01_scheduler_inline_callbacks_start_pause_resume_and_errors(self) -> None:
        """F-01: Verify scheduler_start, scheduler_pause, and scheduler_resume callbacks, RBAC, UI refresh, and errors."""
        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            mock_adapter = MockSystemdAdapter(timer_active=False)
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=mock_adapter,
            )

            # 1. Unauthorized / insufficient role (Viewer=3001, Unauthorized=9999) rejected on all 3 callbacks
            # and Operator=2001 rejected on Owner-only menu:stop_preview / stop_confirm
            for cb_name in ("scheduler_start", "scheduler_pause", "scheduler_resume"):
                for uid in (3001, 9999):
                    cb_unauth = FakeCallbackUpdateV2(user_id=uid, data=cb_name)
                    asyncio.run(controller.handle_callback(cb_unauth, None))
                    cb_unauth.callback_query.edit_message_text.assert_not_called()
            cb_op_stop = FakeCallbackUpdateV2(user_id=2001, data="menu:stop_preview")
            asyncio.run(controller.handle_callback(cb_op_stop, None))
            cb_op_stop.callback_query.edit_message_text.assert_not_called()
            self.assertFalse(mock_adapter.timer_active)
            self.assertFalse(PauseStore(data_dir).is_paused())

            # 2. Owner (1001) clicks scheduler_start -> starts timer, answers toast, refreshes scheduler view
            cb_start = FakeCallbackUpdateV2(user_id=1001, data="scheduler_start")
            asyncio.run(controller.handle_callback(cb_start, None))
            self.assertTrue(mock_adapter.timer_active)
            self.assertIn("start_timer", mock_adapter.calls)
            cb_start.callback_query.answer.assert_called_once_with("Đã bật timer tự động.")
            cb_start.callback_query.edit_message_text.assert_called_once()
            start_rendered = cb_start.callback_query.edit_message_text.call_args[0][0]
            self.assertIn("Đã bật `daily-streak.timer` thành công", start_rendered)
            self.assertIn("Đang bật (Active)", start_rendered)

            # 3. Owner clicks scheduler_pause -> writes daemon-pause.json, answers toast, refreshes scheduler view
            cb_pause = FakeCallbackUpdateV2(user_id=1001, data="scheduler_pause")
            asyncio.run(controller.handle_callback(cb_pause, None))
            self.assertTrue(PauseStore(data_dir).is_paused())
            cb_pause.callback_query.answer.assert_called_once_with("Đã tạm dừng gửi tự động.")
            pause_rendered = cb_pause.callback_query.edit_message_text.call_args[0][0]
            self.assertIn("Đã kích hoạt tạm dừng", pause_rendered)
            self.assertIn("TẠM DỪNG (PAUSED)", pause_rendered)

            # 4. Owner clicks scheduler_resume -> clears daemon-pause.json, answers toast, refreshes scheduler view
            cb_resume = FakeCallbackUpdateV2(user_id=1001, data="scheduler_resume")
            asyncio.run(controller.handle_callback(cb_resume, None))
            self.assertFalse(PauseStore(data_dir).is_paused())
            cb_resume.callback_query.answer.assert_called_once_with("Đã tiếp tục gửi tự động.")
            resume_rendered = cb_resume.callback_query.edit_message_text.call_args[0][0]
            self.assertIn("Đã tiếp tục gửi tự động", resume_rendered)
            self.assertIn("Bình thường", resume_rendered)

            # 5. Stop timer from scheduler menu still requires 2-step confirmation (menu:stop_preview -> stop_confirm:<token>)
            cb_stop_prev = FakeCallbackUpdateV2(user_id=1001, data="menu:stop_preview")
            asyncio.run(controller.handle_callback(cb_stop_prev, None))
            self.assertTrue(mock_adapter.timer_active)  # Not stopped until confirmed!
            stop_token = list(controller._confirmations.keys())[-1]
            cb_stop_confirm = FakeCallbackUpdateV2(user_id=1001, data=f"stop_confirm:{stop_token}")
            asyncio.run(controller.handle_callback(cb_stop_confirm, None))
            self.assertFalse(mock_adapter.timer_active)

            # 6. Error handling: start_timer returns (False, reason) -> surfaces alert without falsely reporting success
            with patch.object(mock_adapter, "start_timer", AsyncMock(return_value=(False, "Unit masked"))):
                cb_fail = FakeCallbackUpdateV2(user_id=1001, data="scheduler_start")
                asyncio.run(controller.handle_callback(cb_fail, None))
                cb_fail.callback_query.answer.assert_called_once_with("Không thể bật timer!", show_alert=True)
                fail_rendered = cb_fail.callback_query.edit_message_text.call_args[0][0]
                self.assertIn("Không thể bật timer", fail_rendered)
                self.assertNotIn("thành công", fail_rendered)

            # 7. Exception handling: execute_pause raises OSError -> surfaces error alert cleanly
            with patch.object(controller.router, "execute_pause", AsyncMock(side_effect=OSError("Read-only filesystem"))):
                cb_exc = FakeCallbackUpdateV2(user_id=1001, data="scheduler_pause")
                asyncio.run(controller.handle_callback(cb_exc, None))
                cb_exc.callback_query.answer.assert_called_once()
                self.assertTrue(cb_exc.callback_query.answer.call_args[1].get("show_alert"))
                self.assertIn("Read-only filesystem", cb_exc.callback_query.answer.call_args[0][0])

    def test_f02_retry_eligibility_strict_status_attempt_store_reconciliation_and_fail_closed(self) -> None:
        """F-02: Verify strict failed+confirmed_not_sent, AttemptStore checks, reconciliation, and fail-closed errors."""
        from daily_streak.live_observer import AttemptState, AttemptStore
        from zoneinfo import ZoneInfo

        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            fixed_now = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)
            today_local = fixed_now.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date().isoformat()
            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                now_provider=lambda: fixed_now,
                systemd_adapter=MockSystemdAdapter(),
            )
            history_store = RunHistoryStore(data_dir)
            attempt_store = AttemptStore(data_dir)

            # 1. Genuine failed + confirmed_not_sent -> eligible
            s_ok = RunSummary(started_at=fixed_now, finished_at=fixed_now)
            s_ok.add_result(RecipientResult(
                recipient_name="Alice User",
                username="alice",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Timeout before send",
                send_action_reached=False,
            ))
            history_store.append(s_ok)
            eligible, reason, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertTrue(eligible, f"Expected eligible, got: {reason}")

            # 2. skipped + confirmed_not_sent -> REJECTED
            s_skip = RunSummary(started_at=fixed_now, finished_at=fixed_now)
            s_skip.add_result(RecipientResult(
                recipient_name="Bob User",
                username="bob",
                status=RecipientStatus.SKIPPED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Skipped in dry-run or prior rule",
                send_action_reached=False,
            ))
            history_store.append(s_skip)
            eligible_skip, reason_skip, _, _ = controller.router.check_retry_eligibility("bob")
            self.assertFalse(eligible_skip)
            self.assertIn("status=failed", reason_skip)

            # 3. UNCONFIRMED recipient followed by a later SKIPPED + confirmed_not_sent -> STILL REJECTED
            s_unconf = RunSummary(started_at=fixed_now, finished_at=fixed_now)
            s_unconf.add_result(RecipientResult(
                recipient_name="Bob User",
                username="bob",
                status=RecipientStatus.UNCONFIRMED,
                delivery_status=DeliveryStatus.UNCONFIRMED,
                error_message="Socket closed mid-send",
                send_action_reached=True,
            ))
            history_store.append(s_unconf)
            s_skip_after_unconf = RunSummary(started_at=fixed_now, finished_at=fixed_now)
            s_skip_after_unconf.add_result(RecipientResult(
                recipient_name="Bob User",
                username="bob",
                status=RecipientStatus.SKIPPED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Prior submission for @bob is unresolved (unconfirmed)",
                send_action_reached=False,
            ))
            history_store.append(s_skip_after_unconf)
            eligible_u_skip, reason_u_skip, _, _ = controller.router.check_retry_eligibility("bob")
            self.assertFalse(eligible_u_skip)
            self.assertIn("Chưa xác nhận", reason_u_skip)

            # 4. ACKNOWLEDGED_UNCONFIRMED (in AttemptStore on otherwise eligible Alice) -> REJECTED
            att_ack = AttemptState(
                attempt_id="ack_001",
                recipient_username="alice",
                recipient_name="Alice User",
                recipient_uid="1111111111111111111",
                sender_account="tester",
                selected_video_url="https://vt.tiktok.com/VIDEO1/",
                canonical_video_id="12345",
                started_at=fixed_now.isoformat(),
                finished_at=fixed_now.isoformat(),
                status="ACKNOWLEDGED_UNCONFIRMED",
                phase="COMPLETED",
                send_action_reached=True,
                terminal_delivery_status="acknowledged_unconfirmed",
            )
            attempt_store.save(att_ack)
            el_ack, r_ack, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_ack)
            self.assertIn("Chưa xác nhận", r_ack)
            for f in data_dir.glob("observer_attempt_*.json"):
                f.unlink()
            (data_dir / "latest_observer_attempt.json").unlink(missing_ok=True)

            # 5. IN_PROGRESS attempt in AttemptStore -> REJECTED
            att_inprog = AttemptState(
                attempt_id="inprog_001",
                recipient_username="alice",
                recipient_name="Alice User",
                recipient_uid="1111111111111111111",
                sender_account="tester",
                selected_video_url="https://vt.tiktok.com/VIDEO1/",
                canonical_video_id="12345",
                started_at=fixed_now.isoformat(),
                status="IN_PROGRESS",
                phase="MUTATION",
                send_action_reached=False,
                terminal_delivery_status="confirmed_not_sent",
            )
            attempt_store.save(att_inprog)
            el_ip, r_ip, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_ip)
            self.assertIn("IN_PROGRESS", r_ip)
            for f in data_dir.glob("observer_attempt_*.json"):
                f.unlink()
            (data_dir / "latest_observer_attempt.json").unlink(missing_ok=True)

            # 6. Valid server_message_id in AttemptStore -> REJECTED
            att_smid = AttemptState(
                attempt_id="smid_001",
                recipient_username="alice",
                recipient_name="Alice User",
                recipient_uid="1111111111111111111",
                sender_account="tester",
                selected_video_url="https://vt.tiktok.com/VIDEO1/",
                canonical_video_id="12345",
                started_at=fixed_now.isoformat(),
                finished_at=fixed_now.isoformat(),
                status="CONFIRMED_NOT_SENT",
                phase="COMPLETED",
                send_action_reached=False,
                terminal_delivery_status="confirmed_not_sent",
                server_message_id="7499911122233344455",
            )
            attempt_store.save(att_smid)
            el_smid, r_smid, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_smid)
            self.assertIn("server_message_id", r_smid)
            self.assertIn("7499911122233344455", r_smid)
            for f in data_dir.glob("observer_attempt_*.json"):
                f.unlink()
            (data_dir / "latest_observer_attempt.json").unlink(missing_ok=True)

            # 7. Verified delivery found during state reconciliation (daily-state.json absent, AttemptStore verified today) -> REJECTED
            self.assertFalse((data_dir / "daily-state.json").exists())
            att_ver = AttemptState(
                attempt_id="ver_001",
                recipient_username="alice",
                recipient_name="Alice User",
                recipient_uid="1111111111111111111",
                sender_account="tester",
                selected_video_url="https://vt.tiktok.com/VIDEO1/",
                canonical_video_id="12345",
                started_at=fixed_now.isoformat(),
                finished_at=fixed_now.isoformat(),
                status="VERIFIED",
                phase="COMPLETED",
                send_action_reached=True,
                terminal_delivery_status="verified",
            )
            attempt_store.save(att_ver)
            el_rec, r_rec, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_rec)
            self.assertIn(today_local, r_rec)
            for f in data_dir.glob("observer_attempt_*.json"):
                f.unlink()
            (data_dir / "latest_observer_attempt.json").unlink(missing_ok=True)

            # 8. Missing, malformed, or unreadable authoritative state -> FAIL CLOSED
            # 8a: Malformed daily-state.json
            (data_dir / "daily-state.json").write_text("{corrupt_json", encoding="utf-8")
            el_bad_ds, r_bad_ds, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_bad_ds)
            self.assertIn("Fail-Closed", r_bad_ds)
            (data_dir / "daily-state.json").unlink()

            # 8b: Malformed daemon-pause.json
            (data_dir / "daemon-pause.json").write_text("not-json", encoding="utf-8")
            el_bad_ps, r_bad_ps, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_bad_ps)
            self.assertIn("Fail-Closed", r_bad_ps)
            (data_dir / "daemon-pause.json").unlink()

            # 8c: Malformed observer_attempt file
            (data_dir / "observer_attempt_corrupt.json").write_text("{bad", encoding="utf-8")
            el_bad_att, r_bad_att, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_bad_att)
            self.assertIn("Fail-Closed", r_bad_att)
            (data_dir / "observer_attempt_corrupt.json").unlink()

            # 8d: Malformed history.jsonl line
            orig_hist = (data_dir / "history.jsonl").read_text(encoding="utf-8")
            (data_dir / "history.jsonl").write_text(orig_hist + "{corrupt_line\n", encoding="utf-8")
            el_bad_hist, r_bad_hist, _, _ = controller.router.check_retry_eligibility("alice")
            self.assertFalse(el_bad_hist)
            self.assertIn("Fail-Closed", r_bad_hist)
            (data_dir / "history.jsonl").write_text(orig_hist, encoding="utf-8")

            # 8e: Missing data_dir altogether
            cfg_missing_dir = sample_v2_config(Path(tmp_dir) / "nonexistent_data_dir")
            ctrl_missing = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg_missing_dir,
                now_provider=lambda: fixed_now,
                systemd_adapter=MockSystemdAdapter(),
            )
            el_miss, r_miss, _, _ = ctrl_missing.router.check_retry_eligibility("alice")
            self.assertFalse(el_miss)
            self.assertIn("Fail-Closed", r_miss)

    def test_f02_failed_view_excludes_completed_and_skipped_and_preserves_unconfirmed_holds(self) -> None:
        """F-02: Verify /failed never mislabels completed or skipped recipients as retryable confirmed_not_sent."""
        from zoneinfo import ZoneInfo

        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["recipients"].append({
                "name": "Charlie User",
                "username": "charlie",
                "uid": "3333333333333333333",
                "recipient_uid": "3333333333333333333",
            })
            cfg["recipients"].append({
                "name": "Dave User",
                "username": "dave",
                "uid": "4444444444444444444",
                "recipient_uid": "4444444444444444444",
            })
            save_config(cfg, cfg_path)

            fixed_now = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
            today_local = fixed_now.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date().isoformat()

            state_store = DailyStateStore(data_dir)
            d_state = state_store.load(today_local, "Asia/Ho_Chi_Minh")
            state_store.record_success(d_state, "alice", "https://vt.tiktok.com/VIDEO1/", fixed_now)

            history = RunHistoryStore(data_dir)
            # Run 1: alice=SUCCESS, bob=UNCONFIRMED, charlie=FAILED(confirmed_not_sent), dave=SKIPPED(dry_run)
            run1 = RunSummary(started_at=fixed_now, finished_at=fixed_now)
            run1.add_result(RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.SUCCESS,
                delivery_status=DeliveryStatus.VERIFIED,
            ))
            run1.add_result(RecipientResult(
                recipient_name="Bob",
                username="bob",
                status=RecipientStatus.UNCONFIRMED,
                delivery_status=DeliveryStatus.UNCONFIRMED,
                error_message="Ambiguous ACK timeout",
                send_action_reached=True,
            ))
            run1.add_result(RecipientResult(
                recipient_name="Charlie",
                username="charlie",
                status=RecipientStatus.FAILED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Pre-send profile check failed",
                send_action_reached=False,
            ))
            run1.add_result(RecipientResult(
                recipient_name="Dave",
                username="dave",
                status=RecipientStatus.SKIPPED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Dry run validation",
                is_dry_run=True,
            ))
            history.append(run1)

            # Run 2: alice=SKIPPED(already completed), bob=SKIPPED(unresolved hold)
            run2 = RunSummary(started_at=fixed_now, finished_at=fixed_now)
            run2.add_result(RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.SKIPPED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message=f"Already sent successfully on {today_local}",
            ))
            run2.add_result(RecipientResult(
                recipient_name="Bob",
                username="bob",
                status=RecipientStatus.SKIPPED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                error_message="Prior submission for @bob is unresolved (unconfirmed)",
            ))
            history.append(run2)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                now_provider=lambda: fixed_now,
                systemd_adapter=MockSystemdAdapter(),
            )
            fail_text, _ = asyncio.run(controller.router.render_failed())

            # Alice (completed + skipped) and Dave (skipped) MUST NOT appear anywhere in /failed
            self.assertNotIn("@alice", fail_text)
            self.assertNotIn("@dave", fail_text)
            # Charlie (genuine failed + confirmed_not_sent) appears in Confirmed Not Sent
            self.assertIn("@charlie", fail_text)
            self.assertIn("Chắc chắn chưa gửi (Confirmed Not Sent)", fail_text)
            # Bob (UNCONFIRMED followed by SKIPPED) MUST appear under Unconfirmed, NOT Confirmed Not Sent
            self.assertIn("@bob", fail_text)
            cns_section = fail_text.split("⛔ *Chưa xác nhận")[0]
            unconf_section = fail_text.split("⛔ *Chưa xác nhận")[1]
            self.assertIn("@charlie", cns_section)
            self.assertNotIn("@bob", cns_section)
            self.assertIn("@bob", unconf_section)

    def test_f03_event_loop_responsive_during_blocking_ipc_cancel_pause_and_exceptions(self) -> None:
        """F-03: Verify worker-thread Rust IPC keeps event loop responsive for heartbeats, /cancel-run, /pause, and errors."""
        from daily_streak.rust_adapter import RustTikTokAdapter
        import threading

        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = Path(tmp_dir) / "config.json"
            cookie_path = Path(tmp_dir) / "cookies.json"
            cookie_path.write_text(
                json.dumps([{"name": "sessionid", "value": "fake_sess", "domain": ".tiktok.com"}]),
                encoding="utf-8",
            )
            cfg = sample_v2_config(data_dir)
            cfg["cookie_file"] = str(cookie_path)
            cfg["tiktok"] = {"cookies_path": str(cookie_path), "device_id": "72918273645123456"}
            save_config(cfg, cfg_path)

            # --- Part A: Event loop responsiveness + /cancel-run mid-flight (Alice VERIFIED, Bob halted at boundary) ---
            ipc_entered_alice = threading.Event()
            release_alice_ipc = threading.Event()
            sent_targets: list[str] = []

            def blocking_send_command(cmd: str, **kw: Any) -> dict[str, Any]:
                if cmd == "check_session":
                    return {"username": "sender_acc", "user_id": "9999999999999999999"}
                if cmd == "resolve_recipients":
                    uid = kw["candidate_uids"][0]
                    uname = "alice" if uid.startswith("111") else "bob"
                    return [{"user_id": uid, "unique_id": uname, "nick_name": uname.title()}]
                if cmd == "send_message":
                    target = kw["target_username"]
                    sent_targets.append(target)
                    if target == "alice":
                        ipc_entered_alice.set()
                        assert release_alice_ipc.wait(timeout=5.0), "Timed out waiting for event loop to release IPC"
                    return {"status": "VERIFIED", "server_message_id": "8811223344", "detail": "ok"}
                return {}

            async def wait_for_ipc_event(
                event: threading.Event,
                task: asyncio.Task[Any],
                label: str,
                timeout: float = 5.0,
            ) -> None:
                deadline = asyncio.get_running_loop().time() + timeout
                while not event.is_set():
                    if task.done():
                        exc = task.exception() if not task.cancelled() else None
                        raise AssertionError(
                            f"Worker task exited before entering {label} IPC"
                            + (f": {exc!r}" if exc is not None else " (completed without calling send_message)")
                        )
                    if asyncio.get_running_loop().time() >= deadline:
                        raise AssertionError(f"Timed out after {timeout:.1f}s waiting for worker to enter {label} IPC")
                    await asyncio.sleep(0.005)

            created_clients: list[Any] = []

            def make_adapter(c: Mapping[str, Any], **kw: Any) -> RustTikTokAdapter:
                ad = RustTikTokAdapter(c, config_path=cfg_path)
                ad.video_pool = MagicMock()
                ad.video_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"
                ad.session_resolution = MagicMock(is_authenticated=True, error=None, device_id="72918273645123456")
                mock_client = MagicMock()
                mock_client.send_command.side_effect = blocking_send_command
                created_clients.append(mock_client)
                ad._get_engine_client = MagicMock(return_value=mock_client)
                return ad

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                sender_factory=make_adapter,
                systemd_adapter=MockSystemdAdapter(),
            )

            async def run_cancel_scenario() -> None:
                send_task: asyncio.Task[Any] | None = None
                try:
                    with patch("telegram.Bot") as mock_bot_cls:
                        mock_bot = MagicMock()
                        mock_bot.send_message = AsyncMock()
                        mock_bot_cls.return_value = mock_bot

                        send_task = asyncio.create_task(controller._execute_manual_send("123456789"))

                        # Wait with a hard deadline (proving event loop ticks!) until worker thread enters blocking IPC
                        await wait_for_ipc_event(ipc_entered_alice, send_task, "alice")

                        # Sender lock and RunLock are both held while Alice IPC is blocked
                        self.assertTrue(controller._sender_lock.locked())
                        self.assertTrue(RunLock(data_dir).is_active())

                        # Event loop processes /status and /cancel-run WHILE worker thread is blocked in IPC!
                        status_up = FakeUpdateV2(user_id=1001, text="/status")
                        await controller.handle_status(status_up, None)
                        status_up.message.reply_text.assert_called_once()

                        cancel_up = FakeUpdateV2(user_id=1001, text="/cancel-run")
                        await controller.handle_cancel_run(cancel_up, None)
                        self.assertIn("Đã gửi yêu cầu hủy", cancel_up.message.reply_text.call_args[0][0])

                        # Allow in-flight Alice IPC to finish
                        release_alice_ipc.set()
                        await asyncio.wait_for(send_task, timeout=5.0)
                finally:
                    release_alice_ipc.set()
                    if send_task is not None and not send_task.done():
                        send_task.cancel()
                        try:
                            await asyncio.wait_for(send_task, timeout=5.0)
                        except (asyncio.CancelledError, Exception):
                            pass
                    for cl in created_clients:
                        try:
                            cl.stop()
                        except Exception:
                            pass

            asyncio.run(run_cancel_scenario())
            self.assertEqual(sent_targets, ["alice"])  # Bob halted at boundary!
            self.assertFalse(controller._sender_lock.locked())
            self.assertIsNone(controller.router.active_cancellation_token)
            self.assertFalse(RunLock(data_dir).is_active())
            last_hist = RunHistoryStore(data_dir).load()[-1]
            self.assertEqual(len(last_hist["results"]), 1)
            self.assertEqual(last_hist["results"][0]["username"], "alice")
            self.assertEqual(last_hist["results"][0]["delivery_status"], "verified")

            # --- Part B: /pause during UNCONFIRMED in-flight recipient preserves UNCONFIRMED and halts before Bob ---
            for f in data_dir.iterdir():
                f.unlink()
            ipc_entered_b = threading.Event()
            release_b = threading.Event()
            sent_targets_b: list[str] = []

            def blocking_unconfirmed_ipc(cmd: str, **kw: Any) -> dict[str, Any]:
                if cmd == "check_session":
                    return {"username": "sender_acc", "user_id": "9999999999999999999"}
                if cmd == "resolve_recipients":
                    uid = kw["candidate_uids"][0]
                    uname = "alice" if uid.startswith("111") else "bob"
                    return [{"user_id": uid, "unique_id": uname, "nick_name": uname.title()}]
                if cmd == "send_message":
                    target = kw["target_username"]
                    sent_targets_b.append(target)
                    ipc_entered_b.set()
                    assert release_b.wait(timeout=5.0)
                    return {"status": "UNCONFIRMED", "detail": "WS ACK timeout"}
                return {}

            created_clients_b: list[Any] = []

            def make_adapter_b(c: Mapping[str, Any], **kw: Any) -> RustTikTokAdapter:
                ad = RustTikTokAdapter(c, config_path=cfg_path)
                ad.video_pool = MagicMock()
                ad.video_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"
                ad.session_resolution = MagicMock(is_authenticated=True, error=None, device_id="72918273645123456")
                mock_client = MagicMock()
                mock_client.send_command.side_effect = blocking_unconfirmed_ipc
                created_clients_b.append(mock_client)
                ad._get_engine_client = MagicMock(return_value=mock_client)
                return ad

            controller.sender_factory = make_adapter_b

            async def run_pause_scenario() -> None:
                send_task: asyncio.Task[Any] | None = None
                try:
                    with patch("telegram.Bot") as mock_bot_cls:
                        mock_bot = MagicMock()
                        mock_bot.send_message = AsyncMock()
                        mock_bot_cls.return_value = mock_bot

                        send_task = asyncio.create_task(controller._execute_manual_send("123456789"))
                        await wait_for_ipc_event(ipc_entered_b, send_task, "alice (pause scenario)")

                        # Trigger scheduler_pause callback on event loop while Alice is mid-flight
                        cb_pause = FakeCallbackUpdateV2(user_id=1001, data="scheduler_pause")
                        await controller.handle_callback(cb_pause, None)
                        self.assertTrue(PauseStore(data_dir).is_paused())

                        release_b.set()
                        await asyncio.wait_for(send_task, timeout=5.0)
                finally:
                    release_b.set()
                    if send_task is not None and not send_task.done():
                        send_task.cancel()
                        try:
                            await asyncio.wait_for(send_task, timeout=5.0)
                        except (asyncio.CancelledError, Exception):
                            pass
                    for cl in created_clients_b:
                        try:
                            cl.stop()
                        except Exception:
                            pass

            asyncio.run(run_pause_scenario())
            self.assertEqual(sent_targets_b, ["alice"])  # Bob halted by pause before dispatch!
            last_hist_b = RunHistoryStore(data_dir).load()[-1]
            self.assertEqual(len(last_hist_b["results"]), 1)
            # In-flight Alice records exact UNCONFIRMED status (NOT converted to confirmed_not_sent!)
            self.assertEqual(last_hist_b["results"][0]["status"], "unconfirmed")
            self.assertEqual(last_hist_b["results"][0]["delivery_status"], "unconfirmed")
            PauseStore(data_dir).resume()

            # --- Part C: Worker exception propagates cleanly and releases both _sender_lock and RunLock ---
            def crashing_adapter(c: Mapping[str, Any], **kw: Any) -> RustTikTokAdapter:
                ad = RustTikTokAdapter(c, config_path=cfg_path)
                ad.session_resolution = MagicMock(is_authenticated=True, error=None, device_id="72918273645123456")
                ad._load_daily_state = MagicMock(side_effect=RuntimeError("Fatal state crash inside worker"))
                return ad

            controller.sender_factory = crashing_adapter
            with patch("telegram.Bot") as mock_bot_cls:
                mock_bot = MagicMock()
                mock_bot.send_message = AsyncMock()
                mock_bot_cls.return_value = mock_bot
                asyncio.run(controller._execute_manual_send("123456789"))
                mock_bot.send_message.assert_called_once()
                self.assertIn("Fatal state crash inside worker", mock_bot.send_message.call_args[1]["text"])

            self.assertFalse(controller._sender_lock.locked())
            self.assertIsNone(controller.router.active_cancellation_token)
            self.assertFalse(RunLock(data_dir).is_active())

    def test_f04_uid_binding_rename_and_post_runlock_interleaving_races(self) -> None:
        """F-04: Deterministic synchronization tests for UID binding, rename, and post-RunLock races."""
        from daily_streak.live_observer import AttemptState, AttemptStore
        from daily_streak.rust_adapter import RustTikTokAdapter
        import threading

        with TemporaryDirectory() as tmp_dir:
            base_dir = Path(tmp_dir)
            cookie_path = base_dir / "cookies.json"
            cookie_path.write_text(
                json.dumps([{"name": "sessionid", "value": "fake_sess", "domain": ".tiktok.com"}]),
                encoding="utf-8",
            )

            def setup_case(name: str) -> tuple[Path, Path, dict[str, Any]]:
                case_dir = base_dir / name
                data_dir = case_dir / "data"
                data_dir.mkdir(parents=True)
                cfg_path = case_dir / "config.json"
                cfg = sample_v2_config(data_dir)
                cfg["cookie_file"] = str(cookie_path)
                cfg["tiktok"] = {"cookies_path": str(cookie_path), "device_id": "72918273645123456"}
                save_config(cfg, cfg_path)
                fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
                s_fail = RunSummary(started_at=fixed_now, finished_at=fixed_now)
                s_fail.add_result(RecipientResult(
                    recipient_name="Alice User",
                    username="alice",
                    recipient_uid="1111111111111111111",
                    status=RecipientStatus.FAILED,
                    delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                    error_message="Initial pre-send timeout",
                    send_action_reached=False,
                ))
                RunHistoryStore(data_dir).append(s_fail)
                return data_dir, cfg_path, cfg

            fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

            def build_mocked_adapter(
                c: Mapping[str, Any],
                cfg_path: Path,
                send_log: list[tuple[str, str]],
                *,
                pre_lock_gate: tuple[threading.Event, threading.Event] | None = None,
                config_loader: Any = None,
            ) -> RustTikTokAdapter:
                ad = RustTikTokAdapter(
                    c,
                    config_path=cfg_path,
                    config_loader=config_loader,
                    now_provider=lambda: fixed_now,
                )
                ad.video_pool = MagicMock()
                ad.video_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"
                ad.session_resolution = MagicMock(is_authenticated=True, error=None, device_id="72918273645123456")

                def fake_ipc(cmd: str, **kw: Any) -> dict[str, Any]:
                    if cmd == "check_session":
                        return {"username": "sender_acc", "user_id": "9999999999999999999"}
                    if cmd == "resolve_recipients":
                        uid = kw["candidate_uids"][0]
                        # Look up current configured username for this uid
                        recs = ad.config.get("recipients", [])
                        uname = next(
                            (r["username"] for r in recs if str(r.get("uid")) == str(uid)),
                            "alice",
                        )
                        return [{"user_id": str(uid), "unique_id": uname, "nick_name": "Alice User"}]
                    if cmd == "send_message":
                        send_log.append((kw["target_username"], kw["candidate_uids"][0]))
                        return {"status": "VERIFIED", "server_message_id": "770011223344", "detail": "ok"}
                    return {}

                mock_client = MagicMock()
                mock_client.send_command.side_effect = fake_ipc
                ad._get_engine_client = MagicMock(return_value=mock_client)

                if pre_lock_gate is not None:
                    reached_ev, release_ev = pre_lock_gate
                    real_acquire = ad.run_lock.acquire

                    def gated_acquire() -> None:
                        reached_ev.set()
                        assert release_ev.wait(timeout=5.0), "Timed out waiting at pre-RunLock gate"
                        real_acquire()

                    ad.run_lock.acquire = gated_acquire  # type: ignore[method-assign]
                return ad

            # ------------------------------------------------------------------
            # 1. Exact 8-step interleaving race:
            #    Retry passes initial check -> paused before RunLock -> Batch 2 acquires RunLock,
            #    completes @alice, records success & releases RunLock -> Retry acquires RunLock,
            #    reloads state, rejects @alice without second send!
            # ------------------------------------------------------------------
            d1, cp1, _ = setup_case("race_interleaving")
            send_calls_1: list[tuple[str, str]] = []
            reached_1 = threading.Event()
            release_1 = threading.Event()

            ctrl_1 = TelegramControllerV2(
                cp1,
                now_provider=lambda: fixed_now,
                sender_factory=lambda c, **kw: build_mocked_adapter(
                    c, cp1, send_calls_1, pre_lock_gate=(reached_1, release_1), config_loader=kw.get("config_loader")
                ),
                systemd_adapter=MockSystemdAdapter(),
            )

            # Preview binds expected_uid
            up_prev = FakeUpdateV2(user_id=1001, text="/retry @alice")
            asyncio.run(ctrl_1.handle_retry(up_prev, None))
            tok_1 = list(ctrl_1._confirmations.keys())[-1]
            self.assertEqual(ctrl_1._confirmations[tok_1].metadata.get("expected_uid"), "1111111111111111111")

            async def run_8_step_race() -> str:
                with patch("telegram.Bot") as mock_bot_cls:
                    mock_bot = MagicMock()
                    mock_bot.send_message = AsyncMock()
                    mock_bot_cls.return_value = mock_bot

                    cb_1 = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{tok_1}")
                    await ctrl_1.handle_callback(cb_1, None)

                    # Wait deterministically on event until retry passed initial checks and reached pre-RunLock gate
                    await asyncio.to_thread(reached_1.wait, 5.0)
                    self.assertTrue(reached_1.is_set())
                    self.assertFalse(RunLock(d1).is_active())

                    # Intervening Batch 2 acquires RunLock, sends @alice, persists completion, releases RunLock
                    from daily_streak.config import load_config

                    batch2 = build_mocked_adapter(load_config(cp1), cp1, send_calls_1)
                    batch2.recipients = [r for r in batch2.recipients if r["username"] == "alice"]
                    sum_b2 = await batch2.send_daily_links()
                    self.assertEqual(sum_b2.success_count, 1)
                    self.assertEqual(len(send_calls_1), 1)
                    self.assertFalse(RunLock(d1).is_active())

                    # Release retry to acquire RunLock and revalidate
                    release_1.set()
                    # Wait until controller _sender_lock releases (background task done)
                    async with ctrl_1._sender_lock:
                        pass
                    return mock_bot.send_message.call_args[1]["text"]

            final_msg_1 = asyncio.run(run_8_step_race())
            # External send was called EXACTLY ONCE across both Batch 2 and Retry!
            self.assertEqual(send_calls_1, [("alice", "1111111111111111111")])
            self.assertIn("Từ chối gửi lại", final_msg_1)

            # ------------------------------------------------------------------
            # 2. Recipient removed after preview -> rejected & token consumed (cannot replay)
            # ------------------------------------------------------------------
            d2, cp2, cfg2 = setup_case("removed_after_preview")
            send_calls_2: list[tuple[str, str]] = []
            ctrl_2 = TelegramControllerV2(
                cp2,
                now_provider=lambda: fixed_now,
                sender_factory=lambda c, **kw: build_mocked_adapter(c, cp2, send_calls_2),
                systemd_adapter=MockSystemdAdapter(),
            )
            asyncio.run(ctrl_2.handle_retry(FakeUpdateV2(user_id=1001, text="/retry @alice"), None))
            tok_2 = list(ctrl_2._confirmations.keys())[-1]

            cfg2_removed = dict(cfg2)
            cfg2_removed["recipients"] = [r for r in cfg2["recipients"] if r["username"] != "alice"]
            save_config(cfg2_removed, cp2)

            cb_2 = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{tok_2}")
            asyncio.run(ctrl_2.handle_callback(cb_2, None))
            cb_2.callback_query.answer.assert_called_with("Yêu cầu thử lại không còn hợp lệ!", show_alert=True)
            self.assertEqual(send_calls_2, [])

            # Restore recipient and attempt replay -> must fail because token was consumed!
            save_config(cfg2, cp2)
            cb_2_replay = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{tok_2}")
            asyncio.run(ctrl_2.handle_callback(cb_2_replay, None))
            self.assertEqual(send_calls_2, [])

            # ------------------------------------------------------------------
            # 3. UID changed after preview (to another valid numeric UID) & SMID after preview -> rejected
            # ------------------------------------------------------------------
            d3, cp3, cfg3 = setup_case("uid_changed_after_preview")
            send_calls_3: list[tuple[str, str]] = []
            ctrl_3 = TelegramControllerV2(
                cp3,
                now_provider=lambda: fixed_now,
                sender_factory=lambda c, **kw: build_mocked_adapter(c, cp3, send_calls_3),
                systemd_adapter=MockSystemdAdapter(),
            )
            asyncio.run(ctrl_3.handle_retry(FakeUpdateV2(user_id=1001, text="/retry @alice"), None))
            tok_3 = list(ctrl_3._confirmations.keys())[-1]

            # Mutate @alice UID to a different valid numeric string
            cfg3_mut = json.loads(json.dumps(cfg3))
            cfg3_mut["recipients"][0]["uid"] = "5555555555555555555"
            cfg3_mut["recipients"][0]["recipient_uid"] = "5555555555555555555"
            save_config(cfg3_mut, cp3)

            cb_3 = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{tok_3}")
            asyncio.run(ctrl_3.handle_callback(cb_3, None))
            cb_3.callback_query.answer.assert_called_with("Yêu cầu thử lại không còn hợp lệ!", show_alert=True)
            self.assertIn("UID", cb_3.callback_query.edit_message_text.call_args[0][0])
            self.assertEqual(send_calls_3, [])

            # Restore UID, create new preview, then add verified server_message_id in AttemptStore after preview
            save_config(cfg3, cp3)
            asyncio.run(ctrl_3.handle_retry(FakeUpdateV2(user_id=1001, text="/retry @alice"), None))
            tok_3_smid = list(ctrl_3._confirmations.keys())[-1]
            AttemptStore(d3).save(AttemptState(
                attempt_id="smid_after_prev",
                recipient_username="alice",
                recipient_name="Alice User",
                recipient_uid="1111111111111111111",
                sender_account="tester",
                selected_video_url="https://vt.tiktok.com/VIDEO1/",
                canonical_video_id="12345",
                started_at=fixed_now.isoformat(),
                finished_at=fixed_now.isoformat(),
                status="VERIFIED",
                phase="COMPLETED",
                send_action_reached=True,
                terminal_delivery_status="verified",
                server_message_id="919293949596",
            ))
            cb_3_smid = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{tok_3_smid}")
            asyncio.run(ctrl_3.handle_callback(cb_3_smid, None))
            cb_3_smid.callback_query.answer.assert_called_with("Yêu cầu thử lại không còn hợp lệ!", show_alert=True)
            self.assertIn("server_message_id", cb_3_smid.callback_query.edit_message_text.call_args[0][0])
            self.assertEqual(send_calls_3, [])

            # ------------------------------------------------------------------
            # 4. Post-initial-check, pre-RunLock mutations:
            #    (a) UID changed, (b) Daily completion, (c) Unresolved attempt, (d) Pause activated
            # ------------------------------------------------------------------
            for subcase, mutator, expected_substr in [
                (
                    "uid_pre_lock",
                    lambda d, cp, cfg: save_config(
                        {
                            **cfg,
                            "recipients": [
                                {
                                    "name": "Alice User",
                                    "username": "alice",
                                    "uid": "8888888888888888888",
                                    "recipient_uid": "8888888888888888888",
                                }
                            ],
                        },
                        cp,
                    ),
                    "UID",
                ),
                (
                    "completed_pre_lock",
                    lambda d, cp, cfg: DailyStateStore(d).record_success(
                        DailyStateStore(d).load("2026-11-29", "Asia/Ho_Chi_Minh"),
                        "alice",
                        "https://vt.tiktok.com/VIDEO1/",
                        fixed_now,
                    ),
                    "đã được gửi thành công",
                ),
                (
                    "unresolved_pre_lock",
                    lambda d, cp, cfg: AttemptStore(d).save(AttemptState(
                        attempt_id="unres_pre_lock",
                        recipient_username="alice",
                        recipient_name="Alice User",
                        recipient_uid="1111111111111111111",
                        sender_account="tester",
                        selected_video_url="https://vt.tiktok.com/VIDEO1/",
                        canonical_video_id="12345",
                        started_at=fixed_now.isoformat(),
                        finished_at=fixed_now.isoformat(),
                        status="UNCONFIRMED",
                        phase="COMPLETED",
                        send_action_reached=True,
                        terminal_delivery_status="unconfirmed",
                    )),
                    "Chưa xác nhận",
                ),
                (
                    "paused_pre_lock",
                    lambda d, cp, cfg: PauseStore(d).pause(reason="pre_lock_test"),
                    "paused",
                ),
            ]:
                d_sub, cp_sub, cfg_sub = setup_case(subcase)
                sub_sends: list[tuple[str, str]] = []
                ev_reached = threading.Event()
                ev_release = threading.Event()
                ctrl_sub = TelegramControllerV2(
                    cp_sub,
                    now_provider=lambda: fixed_now,
                    sender_factory=lambda c, _cp=cp_sub, _s=sub_sends, _r=ev_reached, _rel=ev_release, **kw: build_mocked_adapter(
                        c, _cp, _s, pre_lock_gate=(_r, _rel), config_loader=kw.get("config_loader")
                    ),
                    systemd_adapter=MockSystemdAdapter(),
                )

                async def run_pre_lock_mutation(
                    _ctrl: Any = ctrl_sub,
                    _d: Path = d_sub,
                    _cp: Path = cp_sub,
                    _cfg: dict[str, Any] = cfg_sub,
                    _mut: Any = mutator,
                    _r: threading.Event = ev_reached,
                    _rel: threading.Event = ev_release,
                ) -> str:
                    with patch("telegram.Bot") as mb_cls:
                        mb = MagicMock()
                        mb.send_message = AsyncMock()
                        mb_cls.return_value = mb

                        t = asyncio.create_task(
                            _ctrl._execute_manual_send(
                                "123456789",
                                target_recipient="alice",
                                expected_recipient_uid="1111111111111111111",
                            )
                        )
                        await asyncio.to_thread(_r.wait, 5.0)
                        _mut(_d, _cp, _cfg)
                        _rel.set()
                        await t
                        return mb.send_message.call_args[1]["text"]

                out_text = asyncio.run(run_pre_lock_mutation())
                self.assertEqual(sub_sends, [], f"Expected 0 sends in {subcase}")
                self.assertIn(expected_substr.lower(), out_text.lower(), f"Mismatch in {subcase}: {out_text}")

            # ------------------------------------------------------------------
            # 5. Identity-preserving username rename while UID remains unchanged -> SUCCEEDS ONCE!
            # ------------------------------------------------------------------
            d_ren, cp_ren, cfg_ren = setup_case("rename_same_uid")
            ren_sends: list[tuple[str, str]] = []
            ev_ren_reached = threading.Event()
            ev_ren_release = threading.Event()
            ctrl_ren = TelegramControllerV2(
                cp_ren,
                now_provider=lambda: fixed_now,
                sender_factory=lambda c, **kw: build_mocked_adapter(
                    c, cp_ren, ren_sends, pre_lock_gate=(ev_ren_reached, ev_ren_release), config_loader=kw.get("config_loader")
                ),
                systemd_adapter=MockSystemdAdapter(),
            )
            # Preview created under old username @alice (UID 1111111111111111111)
            asyncio.run(ctrl_ren.handle_retry(FakeUpdateV2(user_id=1001, text="/retry @alice"), None))
            tok_ren = list(ctrl_ren._confirmations.keys())[-1]

            # Rename @alice -> @alice_new_handle in config while keeping UID 1111111111111111111 identical!
            cfg_renamed = json.loads(json.dumps(cfg_ren))
            cfg_renamed["recipients"][0]["username"] = "alice_new_handle"
            save_config(cfg_renamed, cp_ren)

            async def run_rename_flow() -> str:
                with patch("telegram.Bot") as mb_cls:
                    mb = MagicMock()
                    mb.send_message = AsyncMock()
                    mb_cls.return_value = mb

                    cb_r = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{tok_ren}")
                    await ctrl_ren.handle_callback(cb_r, None)
                    await asyncio.to_thread(ev_ren_reached.wait, 5.0)
                    ev_ren_release.set()
                    async with ctrl_ren._sender_lock:
                        pass
                    return mb.send_message.call_args[1]["text"]

            ren_msg = asyncio.run(run_rename_flow())
            self.assertEqual(ren_sends, [("alice_new_handle", "1111111111111111111")])
            self.assertIn("Hoàn tất lượt gửi", ren_msg)

    def test_f05_controller_lock_flock_lifecycle_signals_sigkill_and_fd_inheritance(self) -> None:
        """F-05: Verify advisory flock across normal exit, SIGTERM, SIGKILL, recycled PIDs, FD inheritance, and inode persistence."""
        import signal
        import subprocess

        repo_root = str(Path(__file__).resolve().parent.parent)
        env = dict(os.environ)
        env["PYTHONPATH"] = f"{repo_root}:{env.get('PYTHONPATH', '')}" if env.get("PYTHONPATH") else repo_root
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        with TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir(parents=True)
            lock_file = data_dir / "telegram-controller.lock"

            # 1. Persistent lock file with LIVE recycled PID (current process PID & PID 1) does NOT block acquisition
            for recycled_pid in (os.getpid(), 1):
                lock_file.write_text(
                    json.dumps({"pid": recycled_pid, "token": "stale_crash_token", "created_at": 1.0}) + "\n",
                    encoding="utf-8",
                )
                l_recycled = ControllerLock(data_dir)
                l_recycled.acquire()
                self.assertTrue(l_recycled.is_acquired)
                # Mode is 0o600
                self.assertEqual(oct(lock_file.stat().st_mode & 0o777), "0o600")
                ino_active = lock_file.stat().st_ino

                # Failed acquisition cannot unlock active owner's lock
                contender = ControllerLock(data_dir)
                with self.assertRaises(RuntimeError):
                    contender.acquire()
                contender.release()  # No-op!
                contender_check = ControllerLock(data_dir)
                with self.assertRaises(RuntimeError):
                    contender_check.acquire()

                # Normal release does NOT unlink or replace the persistent lock file
                l_recycled.release()
                self.assertTrue(lock_file.is_file())
                self.assertEqual(lock_file.stat().st_ino, ino_active)

            # 2. Subprocess normal exit releases kernel lock while keeping file persistent
            normal_script = (
                "import sys; from daily_streak.telegram.lock import ControllerLock; "
                "lk = ControllerLock(sys.argv[1]); lk.acquire(); print('ACQUIRED', flush=True)"
            )
            res_norm = subprocess.run(
                [sys.executable, "-B", "-c", normal_script, str(data_dir)],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            self.assertIn("ACQUIRED", res_norm.stdout)
            self.assertTrue(lock_file.is_file())
            after_norm = ControllerLock(data_dir)
            after_norm.acquire()
            after_norm.release()

            # 3. Subprocess SIGTERM releases lock cleanly
            hold_script = (
                "import signal, sys, time\n"
                "from daily_streak.telegram.lock import ControllerLock\n"
                "lk = ControllerLock(sys.argv[1])\n"
                "lk.acquire()\n"
                "def _stop(s, f):\n"
                "    lk.release()\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, _stop)\n"
                "print('READY_SIGTERM', flush=True)\n"
                "while True:\n"
                "    time.sleep(0.05)\n"
            )
            proc_term = subprocess.Popen(
                [sys.executable, "-B", "-c", hold_script, str(data_dir)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc_term.stdout is not None
                self.assertEqual(proc_term.stdout.readline().strip(), "READY_SIGTERM")
                # While child holds lock, parent cannot acquire
                with self.assertRaises(RuntimeError):
                    ControllerLock(data_dir).acquire()
                proc_term.send_signal(signal.SIGTERM)
                self.assertEqual(proc_term.wait(timeout=5.0), 0)
            finally:
                if proc_term.poll() is None:
                    proc_term.kill()
                    proc_term.wait(timeout=5.0)

            after_term = ControllerLock(data_dir)
            after_term.acquire()
            after_term.release()

            # 4. Subprocess SIGKILL / abrupt death: kernel releases flock automatically; persistent file does not block!
            kill_script = (
                "import sys, time\n"
                "from daily_streak.telegram.lock import ControllerLock\n"
                "lk = ControllerLock(sys.argv[1])\n"
                "lk.acquire()\n"
                "print('READY_SIGKILL', flush=True)\n"
                "while True:\n"
                "    time.sleep(0.2)\n"
            )
            proc_kill = subprocess.Popen(
                [sys.executable, "-B", "-c", kill_script, str(data_dir)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc_kill.stdout is not None
                self.assertEqual(proc_kill.stdout.readline().strip(), "READY_SIGKILL")
                with self.assertRaises(RuntimeError):
                    ControllerLock(data_dir).acquire()
                os.kill(proc_kill.pid, signal.SIGKILL)
                proc_kill.wait(timeout=5.0)
            finally:
                if proc_kill.poll() is None:
                    proc_kill.kill()
                    proc_kill.wait(timeout=5.0)

            self.assertTrue(lock_file.is_file())
            after_kill = ControllerLock(data_dir)
            after_kill.acquire()
            after_kill.release()

            # 5. Descriptor inheritance check (both subprocess.Popen O_CLOEXEC and raw os.fork at-fork handler):
            #    Parent acquires lock, spawns long-running child, then parent dies.
            #    Surviving child MUST NOT inherit the lock FD or block new acquisitions!
            inherit_script = (
                "import subprocess, sys, time\n"
                "from daily_streak.telegram.lock import ControllerLock\n"
                "lk = ControllerLock(sys.argv[1])\n"
                "lk.acquire()\n"
                "grandchild = subprocess.Popen(\n"
                "    [sys.executable, '-B', '-c', 'import time; time.sleep(30)'],\n"
                "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                ")\n"
                "print(f'GRANDCHILD:{grandchild.pid}', flush=True)\n"
                "while True:\n"
                "    time.sleep(0.2)\n"
            )
            proc_parent = subprocess.Popen(
                [sys.executable, "-B", "-c", inherit_script, str(data_dir)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            grandchild_pid: int | None = None
            try:
                assert proc_parent.stdout is not None
                line = proc_parent.stdout.readline().strip()
                self.assertTrue(line.startswith("GRANDCHILD:"), f"Unexpected output: {line}")
                grandchild_pid = int(line.split(":", 1)[1])

                # Kill parent abruptly with SIGKILL while grandchild remains running
                os.kill(proc_parent.pid, signal.SIGKILL)
                proc_parent.wait(timeout=5.0)

                # Confirm grandchild is still alive
                os.kill(grandchild_pid, 0)

                # New ControllerLock MUST succeed immediately because O_CLOEXEC prevented FD inheritance!
                after_inherit = ControllerLock(data_dir)
                after_inherit.acquire()
                after_inherit.release()
            finally:
                if proc_parent.poll() is None:
                    proc_parent.kill()
                    proc_parent.wait(timeout=5.0)
                if grandchild_pid is not None:
                    try:
                        os.kill(grandchild_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

            if hasattr(os, "fork"):
                fork_script = (
                    "import os, sys, time\n"
                    "from daily_streak.telegram.lock import ControllerLock\n"
                    "lk = ControllerLock(sys.argv[1])\n"
                    "lk.acquire()\n"
                    "pid = os.fork()\n"
                    "if pid == 0:\n"
                    "    os.close(1)\n"
                    "    os.close(2)\n"
                    "    time.sleep(30)\n"
                    "    os._exit(0)\n"
                    "print(f'FORKCHILD:{pid}', flush=True)\n"
                    "while True:\n"
                    "    time.sleep(0.2)\n"
                )
                proc_fparent = subprocess.Popen(
                    [sys.executable, "-B", "-c", fork_script, str(data_dir)],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                forkchild_pid: int | None = None
                try:
                    assert proc_fparent.stdout is not None
                    fline = proc_fparent.stdout.readline().strip()
                    self.assertTrue(fline.startswith("FORKCHILD:"), f"Unexpected output: {fline}")
                    forkchild_pid = int(fline.split(":", 1)[1])

                    # Parent STILL holds lock even after forked child closed its inherited FD
                    with self.assertRaises(RuntimeError):
                        ControllerLock(data_dir).acquire()

                    os.kill(proc_fparent.pid, signal.SIGKILL)
                    proc_fparent.wait(timeout=5.0)
                    os.kill(forkchild_pid, 0)

                    after_fork = ControllerLock(data_dir)
                    after_fork.acquire()
                    after_fork.release()
                finally:
                    if proc_fparent.poll() is None:
                        proc_fparent.kill()
                        proc_fparent.wait(timeout=5.0)
                    if forkchild_pid is not None:
                        try:
                            os.kill(forkchild_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass


@contextmanager
def _with_real_ptb_modules() -> Any:
    """Temporarily restore real python-telegram-bot in sys.modules over module-level MagicMock stubs."""
    saved: dict[str, Any] = {}
    for k in list(sys.modules.keys()):
        if k == "telegram" or k.startswith("telegram."):
            if isinstance(sys.modules[k], MagicMock):
                saved[k] = sys.modules.pop(k)
    try:
        import telegram  # noqa: F401

        yield
    finally:
        if saved:
            for k in list(sys.modules.keys()):
                if k == "telegram" or k.startswith("telegram."):
                    sys.modules.pop(k, None)
            sys.modules.update(saved)


def _strict_parse_telegram_markdown_v1(md_text: str) -> tuple[str, list[Any]]:
    """Strict Telegram Bot API Markdown v1 entity parser returning (plain_text, list[MessageEntity]).

    Enforces Telegram legacy Markdown v1 rules:
    - Inline entities ``*bold*``, ``_italic_``, `` `code` ``, `` ```pre``` ``, and ``[text](url)``.
    - Outside ``code``/``pre``, ``\\`` escapes ``_``, ``*``, `` ` ``, ``[``.
    - Inside ``code``/``pre``, backslashes and ``_``/``*``/``[`` are literal; only closing backticks end the span.
    - Nested entities are prohibited in Markdown v1.
    - Unclosed delimiters raise ``ValueError`` (matching Telegram ``BadRequest: Can't parse entities``).
    """
    from telegram import MessageEntity

    out_chars: list[str] = []
    u16_offset = 0
    entities: list[MessageEntity] = []

    def append_plain(s: str) -> None:
        nonlocal u16_offset
        out_chars.append(s)
        u16_offset += len(s.encode("utf-16-le")) // 2

    i = 0
    n = len(md_text)
    while i < n:
        ch = md_text[i]
        if ch == "\\" and i + 1 < n and md_text[i + 1] in ("_", "*", "`", "["):
            append_plain(md_text[i + 1])
            i += 2
            continue

        if md_text.startswith("```", i):
            end_idx = md_text.find("```", i + 3)
            if end_idx == -1:
                raise ValueError(f"Unclosed ``` pre block starting at offset {i}")
            inner = md_text[i + 3 : end_idx]
            start_u16 = u16_offset
            append_plain(inner)
            entities.append(
                MessageEntity(type=MessageEntity.PRE, offset=start_u16, length=u16_offset - start_u16)
            )
            i = end_idx + 3
            continue

        if ch == "`":
            end_idx = md_text.find("`", i + 1)
            if end_idx == -1:
                raise ValueError(f"Unclosed ` code span starting at offset {i}")
            inner = md_text[i + 1 : end_idx]
            start_u16 = u16_offset
            append_plain(inner)
            entities.append(
                MessageEntity(type=MessageEntity.CODE, offset=start_u16, length=u16_offset - start_u16)
            )
            i = end_idx + 1
            continue

        if ch in ("*", "_"):
            delim = ch
            ent_type = MessageEntity.BOLD if delim == "*" else MessageEntity.ITALIC
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                c2 = md_text[j]
                if c2 == "\\" and j + 1 < n and md_text[j + 1] in ("_", "*", "`", "["):
                    buf.append(md_text[j + 1])
                    j += 2
                    continue
                if c2 == delim:
                    closed = True
                    break
                if c2 in ("*", "_", "`", "["):
                    raise ValueError(
                        f"Nested or unescaped delimiter {c2!r} inside {delim}...{delim} at offset {j} in: {md_text!r}"
                    )
                buf.append(c2)
                j += 1
            if not closed:
                raise ValueError(f"Unclosed {delim!r} entity starting at offset {i} in: {md_text!r}")
            inner_str = "".join(buf)
            start_u16 = u16_offset
            append_plain(inner_str)
            entities.append(MessageEntity(type=ent_type, offset=start_u16, length=u16_offset - start_u16))
            i = j + 1
            continue

        if ch == "[":
            close_b = md_text.find("]", i + 1)
            if close_b != -1 and close_b + 1 < n and md_text[close_b + 1] == "(":
                close_p = md_text.find(")", close_b + 2)
                if close_p == -1:
                    raise ValueError(f"Unclosed link URL starting at offset {i}")
                label = md_text[i + 1 : close_b]
                url = md_text[close_b + 2 : close_p]
                start_u16 = u16_offset
                append_plain(label)
                entities.append(
                    MessageEntity(
                        type=MessageEntity.TEXT_LINK,
                        offset=start_u16,
                        length=u16_offset - start_u16,
                        url=url,
                    )
                )
                i = close_p + 1
                continue
            append_plain(ch)
            i += 1
            continue

        append_plain(ch)
        i += 1

    return "".join(out_chars), entities


class TestRemediationF06TelegramMarkdownEntities(unittest.TestCase):
    """F-06: Verify usernames with underscores/metacharacters parse cleanly in Telegram Markdown."""

    def test_f06_retry_messages_with_underscores_and_ptb_entity_roundtrip(self) -> None:
        with _with_real_ptb_modules():
            self._run_f06_body()

    def _run_f06_body(self) -> None:
        from telegram import Chat, Message, MessageEntity

        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        handles = [
            ("alice_1", "1110001110001110001"),
            ("user_name_2026", "2220002220002220002"),
            ("alice2026", "3330003330003330003"),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = Path(tmpdir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["recipients"] = [
                {"name": f"Display {h}", "username": h, "uid": uid}
                for h, uid in handles
            ]
            save_config(cfg, cfg_path)

            hist = RunHistoryStore(data_dir)
            hist.append(
                RunSummary(
                    started_at=datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 11, 29, 9, 1, 0, tzinfo=timezone.utc),
                    results=[
                        RecipientResult(
                            recipient_name=f"Display {h}",
                            username=h,
                            recipient_uid=uid,
                            selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message=f"Timeout contacting @{h} via `ipc_pipe`",
                        )
                        for h, uid in handles
                    ],
                )
            )

            for handle, uid in handles:
                controller = TelegramControllerV2(
                    cfg_path,
                    config_loader=load_config,
                    systemd_adapter=MockSystemdAdapter(),
                    now_provider=lambda: fixed_now,
                )

                # 1. Retry preview via /retry @<handle>
                up_retry = FakeUpdateV2(user_id=1001, text=f"/retry @{handle}")
                asyncio.run(controller.handle_retry(up_retry, None))
                preview_md, preview_kb = up_retry.message.reply_text.call_args[0][0], up_retry.message.reply_text.call_args[1]["reply_markup"]
                plain_preview, preview_ents = _strict_parse_telegram_markdown_v1(preview_md)
                self.assertIn(f"@{handle}", plain_preview)
                self.assertTrue(any(e.type == MessageEntity.BOLD for e in preview_ents))
                self.assertTrue(any(e.type == MessageEntity.CODE for e in preview_ents))

                # Verify PTB Message._parse_markdown round-trip on the bold header line
                header_line = preview_md.splitlines()[0]
                header_plain, header_ents = _strict_parse_telegram_markdown_v1(header_line)
                ptb_msg = Message(
                    message_id=1,
                    date=fixed_now,
                    chat=Chat(id=123456789, type="private"),
                    text=header_plain,
                    entities=tuple(header_ents),
                )
                self.assertEqual(ptb_msg.text_markdown, header_line)
                self.assertEqual(ptb_msg.parse_entity(header_ents[0]), f"Xác nhận thử lại gửi tin nhắn cho @{handle}")

                # 2. Confirm callback -> verify progress edit + completion message + setup_error rejection
                tok = next(k for k, v in controller._confirmations.items() if not v.consumed and v.target == handle)

                class SucceedingMockSender:
                    async def send_daily_links(self, **kwargs: Any) -> RunSummary:
                        return RunSummary(
                            started_at="2026-11-29T10:00:00Z",
                            finished_at="2026-11-29T10:00:02Z",
                            results=[
                                RecipientResult(
                                    recipient_name=f"Display {handle}",
                                    username=handle,
                                    recipient_uid=uid,
                                    selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                                    status=RecipientStatus.SUCCESS,
                                    delivery_status=DeliveryStatus.VERIFIED,
                                )
                            ],
                        )

                controller.sender_factory = lambda *_a, **_kw: SucceedingMockSender()

                async def run_confirm_check(_c: TelegramControllerV2 = controller, _t: str = tok) -> tuple[str, str]:
                    with patch("telegram.Bot") as mb_cls:
                        mb = MagicMock()
                        mb.send_message = AsyncMock()
                        mb_cls.return_value = mb
                        cb = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{_t}")
                        await _c.handle_callback(cb, None)
                        for _ in range(100):
                            if mb.send_message.called and not _c._sender_lock.locked():
                                break
                            await asyncio.sleep(0.02)
                        prog_md = cb.callback_query.edit_message_text.call_args[0][0]
                        done_md = mb.send_message.call_args[1]["text"]
                        return prog_md, done_md

                prog_md, done_md = asyncio.run(run_confirm_check())
                prog_plain, prog_ents = _strict_parse_telegram_markdown_v1(prog_md)
                self.assertIn(f"@{handle}", prog_plain)
                self.assertEqual(len(prog_ents), 1)
                self.assertEqual(prog_ents[0].type, MessageEntity.BOLD)

                done_plain, done_ents = _strict_parse_telegram_markdown_v1(done_md)
                self.assertIn(f"@{handle}", done_plain)
                self.assertTrue(any(e.type == MessageEntity.BOLD for e in done_ents))
                self.assertTrue(any(e.type == MessageEntity.CODE for e in done_ents))

                # 3. Verify RETRY_REJECTED and setup_error with embedded backticks parse cleanly
                class RejectingMockSender:
                    async def send_daily_links(self, **_kwargs: Any) -> RunSummary:
                        s = RunSummary(
                            started_at="2026-11-29T10:00:00Z",
                            finished_at="2026-11-29T10:00:01Z",
                        )
                        s.setup_error = f"RETRY_REJECTED: ⛔ *Từ chối thử lại:* UID của `@{handle}` không khớp."
                        return s

                controller.sender_factory = lambda *_a, **_kw: RejectingMockSender()

                async def run_reject_check(_c: TelegramControllerV2 = controller, _h: str = handle, _u: str = uid) -> str:
                    with patch("telegram.Bot") as mb_cls:
                        mb = MagicMock()
                        mb.send_message = AsyncMock()
                        mb_cls.return_value = mb
                        await _c._execute_manual_send("123456789", target_recipient=_h, expected_recipient_uid=_u)
                        return str(mb.send_message.call_args[1]["text"])

                rej_md = asyncio.run(run_reject_check())
                rej_plain, rej_ents = _strict_parse_telegram_markdown_v1(rej_md)
                self.assertIn(f"@{handle}", rej_plain)
                self.assertTrue(any(e.type == MessageEntity.BOLD for e in rej_ents))

                # 4. Verify non-retry setup_error containing backticks + @alice_1 cannot break out of code entity
                class BacktickErrorSender:
                    async def send_daily_links(self, **_kwargs: Any) -> RunSummary:
                        s = RunSummary(started_at="2026-11-29T10:00:00Z", finished_at="2026-11-29T10:00:01Z")
                        s.setup_error = f"Cannot dispatch `@alice_1` due to `send.lock` contention *bold*"
                        return s

                controller.sender_factory = lambda *_a, **_kw: BacktickErrorSender()

                async def run_setup_err_check(_c: TelegramControllerV2 = controller) -> str:
                    with patch("telegram.Bot") as mb_cls:
                        mb = MagicMock()
                        mb.send_message = AsyncMock()
                        mb_cls.return_value = mb
                        await _c._execute_manual_send("123456789")
                        return str(mb.send_message.call_args[1]["text"])

                err_md = asyncio.run(run_setup_err_check())
                err_plain, err_ents = _strict_parse_telegram_markdown_v1(err_md)
                self.assertIn("@alice_1", err_plain)
                code_ents = [e for e in err_ents if e.type == MessageEntity.CODE]
                self.assertEqual(len(code_ents), 1)


class _RealisticPlaywrightComposerHarness:
    """Mocked Playwright browser/context/page/service harness driving real TikTokSender flows."""

    def __init__(
        self,
        *,
        on_new_page_hook: Any = None,
        on_select_conversation_hook: Any = None,
        on_press_enter_hook: Any = None,
    ) -> None:
        self.on_new_page_hook = on_new_page_hook
        self.on_select_conversation_hook = on_select_conversation_hook
        self.on_press_enter_hook = on_press_enter_hook
        self.selected_conversations: list[tuple[str, str | None, int | None]] = []
        self.submitted_messages: list[tuple[str, str]] = []
        self._current_chat_user: str | None = None
        self.dm_page = self._make_page()
        self.context = self._make_context()

    def _make_page(self) -> Any:
        harness = self

        class FakeInputLocator:
            async def click(self) -> None:
                return None

        class FakeChatItemsLocator:
            def __init__(self) -> None:
                self._base = 0

            async def count(self) -> int:
                return len(harness.submitted_messages)

        class FakeKeyboard:
            def __init__(self) -> None:
                self.typed_buffer = ""

            async def type(self, text: str) -> None:
                self.typed_buffer = text

            async def press(self, key: str) -> None:
                if key == "Enter":
                    if harness.on_press_enter_hook is not None:
                        harness.on_press_enter_hook(harness._current_chat_user, self.typed_buffer)
                    harness.submitted_messages.append((harness._current_chat_user or "", self.typed_buffer))

        class FakePage:
            def __init__(self) -> None:
                self.url = "https://www.tiktok.com/messages"
                self._closed = False
                self.keyboard = FakeKeyboard()
                self._input = FakeInputLocator()

            def is_closed(self) -> bool:
                return self._closed

            async def close(self) -> None:
                self._closed = True

            def locator(self, selector: str) -> Any:
                if "dm-new-chat-item" in selector:
                    return FakeChatItemsLocator()
                m = MagicMock()
                m.count = AsyncMock(return_value=0)
                return m

        return FakePage()

    def _make_context(self) -> Any:
        harness = self

        class FakeContext:
            def __init__(self) -> None:
                self.pages = [harness.dm_page]

            async def new_page(self) -> Any:
                if harness.on_new_page_hook is not None:
                    harness.on_new_page_hook()
                p = harness._make_page()
                self.pages.append(p)
                return p

        return FakeContext()

    def make_recipient_service(self) -> Any:
        harness = self

        class FakeRecipientService:
            dm_readiness_timeout_ms = 5000
            dm_load_attempts = 1

            async def select_recipient_for_username_with_page(
                self,
                page: Any,
                username: str,
                notifier: Any,
                *,
                configured_display_name: str | None = None,
                reuse_existing_page: bool = False,
                user_id: int | None = None,
                profile_resolver: Any = None,
                on_recipient_recovered: Any = None,
            ) -> tuple[Any, str]:
                if harness.on_select_conversation_hook is not None:
                    harness.on_select_conversation_hook(username, user_id)
                harness.selected_conversations.append((username, configured_display_name, user_id))
                harness._current_chat_user = username
                return page, configured_display_name or username

            async def extract_username_from_chat(self, page: Any) -> str | None:
                return harness._current_chat_user

            async def wait_for_message_input(self, page: Any) -> Any:
                return page._input

        return FakeRecipientService()

    def make_session(self) -> Any:
        harness = self

        class FakeBrowserSession:
            def __init__(self) -> None:
                self.context = harness.context

            async def load_cookies(self, _cookie_file: Path) -> bool:
                return True

            async def get_page(self) -> Any:
                return harness.dm_page

            async def close(self) -> None:
                return None

        return FakeBrowserSession()


class _OfflineSenderNotifier:
    def desktop(self, title: str, message: str) -> None:
        return None

    async def telegram(self, message: str) -> None:
        return None

    async def captcha_alert(self, page_url: str) -> None:
        return None

    def send_summary(self, *_a: Any, **_kw: Any) -> None:
        return None


class TestRemediationF07PlaywrightSenderUidAndPauseCancel(unittest.TestCase):
    """F-07: Verify TikTokSender Playwright fallback enforces expected UID & pre-send pause/cancel."""

    def _base_playwright_config(self, data_dir: Path, cookie_file: Path) -> dict[str, Any]:
        cfg = sample_v2_config(data_dir)
        cfg["engine"] = {"mode": "playwright"}
        cfg["cookie_file"] = str(cookie_file)
        cfg["videos"] = ["https://www.tiktok.com/@creator/video/7123456789012345678"]
        cfg["tiktok"] = {
            "message_format": "raw_url",
            "recipient_retries": 0,
            "message_delay_seconds": [0, 0],
            "action_timeout_ms": 2000,
        }
        return cfg

    def test_f07_target_a_uid_111_vs_target_b_display_name_alice_uid_222(self) -> None:
        from daily_streak.sender import TikTokSender

        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cookie_file = Path(tmpdir) / "cookies.json"
            cookie_file.write_text('[{"name": "sessionid", "value": "tok"}]', encoding="utf-8")
            cfg_path = Path(tmpdir) / "config.json"

            cfg = self._base_playwright_config(data_dir, cookie_file)
            cfg["recipients"] = [
                {"name": "Alice Real", "username": "alice", "uid": "111"},
                {"name": "alice", "username": "bob", "uid": "222"},
            ]
            save_config(cfg, cfg_path)

            RunHistoryStore(data_dir).append(
                RunSummary(
                    started_at=datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 11, 29, 9, 1, 0, tzinfo=timezone.utc),
                    results=[
                        RecipientResult(
                            recipient_name="Alice Real",
                            username="alice",
                            recipient_uid="111",
                            selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message="Network timeout pre-send",
                        )
                    ],
                )
            )

            harness = _RealisticPlaywrightComposerHarness()
            resolved_uids: list[int] = []

            def fake_profile_resolver(uid: int) -> dict[str, Any]:
                resolved_uids.append(uid)
                if uid == 111:
                    return {"user_id": 111, "unique_id": "alice", "nick_name": "Alice Real"}
                return {"user_id": 222, "unique_id": "bob", "nick_name": "alice"}

            def build_real_playwright_sender(loaded_cfg: Mapping[str, Any], **kw: Any) -> TikTokSender:
                from daily_streak.videos import VideoPool

                s = TikTokSender(
                    loaded_cfg,
                    _OfflineSenderNotifier(),  # type: ignore[arg-type]
                    VideoPool(loaded_cfg),
                    recipient_service=harness.make_recipient_service(),
                    profile_resolver=fake_profile_resolver,
                    streak_refresher=AsyncMock(),
                    now_provider=lambda: fixed_now,
                    **kw,
                )
                s._probe_outgoing_message = AsyncMock(return_value={"verified": True, "matched_by": "video_id"})
                s._handle_tiktok_interruptions = AsyncMock()
                return s

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=load_config,
                sender_factory=build_real_playwright_sender,
                systemd_adapter=MockSystemdAdapter(),
                now_provider=lambda: fixed_now,
            )

            up_retry = FakeUpdateV2(user_id=1001, text="/retry @alice")
            asyncio.run(controller.handle_retry(up_retry, None))
            tok = next(k for k, v in controller._confirmations.items() if not v.consumed)

            class DummyAsyncPlaywrightCM:
                async def __aenter__(self) -> Any:
                    return MagicMock()

                async def __aexit__(self, *_a: Any) -> None:
                    return None

            async def run_confirm() -> str:
                with (
                    patch("playwright.async_api.async_playwright", return_value=DummyAsyncPlaywrightCM()),
                    patch("daily_streak.sender.launch_browser_session", AsyncMock(return_value=harness.make_session())),
                    patch("daily_streak.sender.check_cookies_valid", return_value=True),
                    patch("daily_streak.sender.navigate_to_messages", AsyncMock()),
                    patch("telegram.Bot") as mb_cls,
                ):
                    mb = MagicMock()
                    mb.send_message = AsyncMock()
                    mb_cls.return_value = mb
                    cb = FakeCallbackUpdateV2(user_id=1001, data=f"retry_confirm:{tok}")
                    await controller.handle_callback(cb, None)
                    for _ in range(200):
                        if mb.send_message.called and not controller._sender_lock.locked():
                            break
                        await asyncio.sleep(0.02)
                    return str(mb.send_message.call_args[1]["text"])

            done_text = asyncio.run(run_confirm())
            self.assertIn("Hoàn tất lượt gửi", done_text)
            self.assertEqual(resolved_uids, [111])
            self.assertEqual(len(harness.submitted_messages), 1)
            self.assertEqual(harness.submitted_messages[0][0], "alice")
            self.assertEqual([c[0] for c in harness.selected_conversations], ["alice"])

    def test_f07_mismatched_live_profile_uid_results_in_zero_external_sends(self) -> None:
        from daily_streak.notifications import Notifier
        from daily_streak.sender import TikTokSender
        from daily_streak.videos import VideoPool

        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cookie_file = Path(tmpdir) / "cookies.json"
            cookie_file.write_text('[{"name": "sessionid", "value": "tok"}]', encoding="utf-8")
            cfg_path = Path(tmpdir) / "config.json"

            cfg = self._base_playwright_config(data_dir, cookie_file)
            cfg["recipients"] = [{"name": "Alice", "username": "alice", "uid": "111"}]
            save_config(cfg, cfg_path)

            RunHistoryStore(data_dir).append(
                RunSummary(
                    started_at=datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 11, 29, 9, 1, 0, tzinfo=timezone.utc),
                    results=[
                        RecipientResult(
                            recipient_name="Alice",
                            username="alice",
                            recipient_uid="111",
                            selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message="Pre-send failure",
                        )
                    ],
                )
            )

            harness = _RealisticPlaywrightComposerHarness()
            sender = TikTokSender(
                cfg,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg),
                recipient_service=harness.make_recipient_service(),
                config_path=cfg_path,
                config_loader=load_config,
                profile_resolver=lambda _uid: {"user_id": 999, "unique_id": "alice", "nick_name": "Wrong Owner"},
                streak_refresher=AsyncMock(),
                now_provider=lambda: fixed_now,
            )
            sender._handle_tiktok_interruptions = AsyncMock()

            class DummyAsyncPlaywrightCM:
                async def __aenter__(self) -> Any:
                    return MagicMock()

                async def __aexit__(self, *_a: Any) -> None:
                    return None

            with (
                patch("playwright.async_api.async_playwright", return_value=DummyAsyncPlaywrightCM()),
                patch("daily_streak.sender.launch_browser_session", AsyncMock(return_value=harness.make_session())),
                patch("daily_streak.sender.check_cookies_valid", return_value=True),
                patch("daily_streak.sender.navigate_to_messages", AsyncMock()),
            ):
                summary = asyncio.run(
                    sender.send_daily_links(
                        target_recipient="alice",
                        expected_recipient_uid="111",
                        retry_mode=True,
                    )
                )

            self.assertEqual(harness.selected_conversations, [])
            self.assertEqual(harness.submitted_messages, [])
            self.assertEqual(summary.success_count, 0)
            self.assertEqual(summary.failed_count, 1)
            self.assertEqual(summary.results[0].delivery_status, DeliveryStatus.CONFIRMED_NOT_SENT)
            self.assertFalse(summary.results[0].send_action_reached)

    def test_f07_duplicate_or_ambiguous_uid_fails_closed_without_browser(self) -> None:
        from daily_streak.notifications import Notifier
        from daily_streak.sender import TikTokSender
        from daily_streak.videos import VideoPool

        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cookie_file = Path(tmpdir) / "cookies.json"
            cookie_file.write_text('[{"name": "sessionid", "value": "tok"}]', encoding="utf-8")
            cfg_path = Path(tmpdir) / "config.json"

            cfg = self._base_playwright_config(data_dir, cookie_file)
            cfg["recipients"] = [
                {"name": "Alice 1", "username": "alice", "uid": "111"},
                {"name": "Alice Dup", "username": "alice_dup", "uid": "111"},
            ]
            save_config(cfg, cfg_path)

            RunHistoryStore(data_dir).append(
                RunSummary(
                    started_at=datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 11, 29, 9, 1, 0, tzinfo=timezone.utc),
                    results=[
                        RecipientResult(
                            recipient_name="Alice 1",
                            username="alice",
                            recipient_uid="111",
                            selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message="Timeout",
                        )
                    ],
                )
            )

            sender = TikTokSender(
                cfg,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg),
                config_path=cfg_path,
                config_loader=load_config,
                now_provider=lambda: fixed_now,
            )

            with patch("daily_streak.sender.launch_browser_session", AsyncMock()) as mock_launch:
                summary = asyncio.run(
                    sender.send_daily_links(
                        target_recipient="alice",
                        expected_recipient_uid="111",
                        retry_mode=True,
                    )
                )
                mock_launch.assert_not_called()

            self.assertIsNotNone(summary.setup_error)
            self.assertTrue(str(summary.setup_error).startswith("RETRY_REJECTED:"))
            self.assertEqual(summary.success_count, 0)

            # Also verify direct send_recipients call rejects duplicate UID fail-closed
            harness = _RealisticPlaywrightComposerHarness()
            direct_summary = asyncio.run(
                sender.send_recipients(
                    harness.context,
                    target_recipient="alice",
                    expected_recipient_uid="111",
                    retry_mode=True,
                )
            )
            self.assertTrue(str(direct_summary.setup_error).startswith("RETRY_REJECTED:"))
            self.assertEqual(harness.submitted_messages, [])

    def test_f07_username_rename_with_same_uid_and_normal_non_retry_batch(self) -> None:
        from daily_streak.notifications import Notifier
        from daily_streak.sender import TikTokSender
        from daily_streak.videos import VideoPool

        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cookie_file = Path(tmpdir) / "cookies.json"
            cookie_file.write_text('[{"name": "sessionid", "value": "tok"}]', encoding="utf-8")
            cfg_path = Path(tmpdir) / "config.json"

            # Part A: Retry where config had @alice (UID 111) renamed to @alice_renamed_2026 (UID 111),
            # AND live profile further confirms UID 111 -> @alice_live_2026
            cfg = self._base_playwright_config(data_dir, cookie_file)
            cfg["recipients"] = [
                {"name": "Alice", "username": "alice_renamed_2026", "uid": "111"},
                {"name": "Bob", "username": "bob", "uid": "222"},
            ]
            save_config(cfg, cfg_path)

            RunHistoryStore(data_dir).append(
                RunSummary(
                    started_at=datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 11, 29, 9, 1, 0, tzinfo=timezone.utc),
                    results=[
                        RecipientResult(
                            recipient_name="Alice",
                            username="alice",
                            recipient_uid="111",
                            selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message="Timeout",
                        )
                    ],
                )
            )

            harness_retry = _RealisticPlaywrightComposerHarness()
            sender_retry = TikTokSender(
                cfg,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg),
                recipient_service=harness_retry.make_recipient_service(),
                config_path=cfg_path,
                config_loader=load_config,
                profile_resolver=lambda uid: {
                    "user_id": uid,
                    "unique_id": "alice_live_2026",
                    "nick_name": "Alice Live",
                },
                streak_refresher=AsyncMock(),
                now_provider=lambda: fixed_now,
            )
            sender_retry._probe_outgoing_message = AsyncMock(return_value={"verified": True, "matched_by": "video_id"})
            sender_retry._handle_tiktok_interruptions = AsyncMock()

            class DummyAsyncPlaywrightCM:
                async def __aenter__(self) -> Any:
                    return MagicMock()

                async def __aexit__(self, *_a: Any) -> None:
                    return None

            with (
                patch("playwright.async_api.async_playwright", return_value=DummyAsyncPlaywrightCM()),
                patch("daily_streak.sender.launch_browser_session", AsyncMock(return_value=harness_retry.make_session())),
                patch("daily_streak.sender.check_cookies_valid", return_value=True),
                patch("daily_streak.sender.navigate_to_messages", AsyncMock()),
            ):
                retry_summary = asyncio.run(
                    sender_retry.send_daily_links(
                        target_recipient="alice",
                        expected_recipient_uid="111",
                        retry_mode=True,
                    )
                )

            self.assertIsNone(retry_summary.setup_error)
            self.assertEqual(retry_summary.success_count, 1)
            self.assertEqual([m[0] for m in harness_retry.submitted_messages], ["alice_live_2026"])

            # Part B: Normal non-retry batch behavior remains unchanged (processes remaining uncompleted Bob)
            harness_batch = _RealisticPlaywrightComposerHarness()
            cfg_batch = load_config(cfg_path)
            sender_batch = TikTokSender(
                cfg_batch,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg_batch),
                recipient_service=harness_batch.make_recipient_service(),
                config_path=cfg_path,
                streak_refresher=AsyncMock(),
                now_provider=lambda: fixed_now,
            )
            sender_batch._probe_outgoing_message = AsyncMock(return_value={"verified": True, "matched_by": "video_id"})
            sender_batch._handle_tiktok_interruptions = AsyncMock()

            with (
                patch("playwright.async_api.async_playwright", return_value=DummyAsyncPlaywrightCM()),
                patch("daily_streak.sender.launch_browser_session", AsyncMock(return_value=harness_batch.make_session())),
                patch("daily_streak.sender.check_cookies_valid", return_value=True),
                patch("daily_streak.sender.navigate_to_messages", AsyncMock()),
            ):
                batch_summary = asyncio.run(sender_batch.send_daily_links())

            self.assertIsNone(batch_summary.setup_error)
            self.assertEqual(batch_summary.success_count, 1)
            self.assertEqual(batch_summary.skipped_count, 1)
            self.assertEqual([m[0] for m in harness_batch.submitted_messages], ["bob"])

    def test_f07_playwright_pause_and_cancel_after_page_setup_and_inflight_completion(self) -> None:
        from daily_streak.notifications import Notifier
        from daily_streak.sender import TikTokSender
        from daily_streak.telegram.controller import ThreadSafeCancellationToken
        from daily_streak.videos import VideoPool

        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            # Subcase A: Pause arrives during page setup (context.new_page) -> zero sends
            data_dir_a = Path(tmpdir) / "data_pause"
            data_dir_a.mkdir(parents=True, exist_ok=True)
            cookie_file = Path(tmpdir) / "cookies.json"
            cookie_file.write_text('[{"name": "sessionid", "value": "tok"}]', encoding="utf-8")
            cfg_a = self._base_playwright_config(data_dir_a, cookie_file)
            cfg_a["recipients"] = [{"name": "Alice", "username": "alice", "uid": "111"}]

            def pause_during_page_setup() -> None:
                PauseStore(data_dir_a).pause(reason="mid_page_setup")

            harness_a = _RealisticPlaywrightComposerHarness(on_new_page_hook=pause_during_page_setup)
            harness_a.context.pages.clear()
            sender_a = TikTokSender(
                cfg_a,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg_a),
                recipient_service=harness_a.make_recipient_service(),
                streak_refresher=AsyncMock(),
                now_provider=lambda: fixed_now,
            )
            sender_a._handle_tiktok_interruptions = AsyncMock()
            sum_a = asyncio.run(sender_a.send_recipients(harness_a.context, dm_page=None))
            self.assertEqual(harness_a.submitted_messages, [])
            self.assertEqual(len(sum_a.results), 0)

            # Subcase B: Cancellation arrives AFTER conversation selection, immediately before composer send -> zero sends
            data_dir_b = Path(tmpdir) / "data_pre_send_cancel"
            data_dir_b.mkdir(parents=True, exist_ok=True)
            cfg_b = self._base_playwright_config(data_dir_b, cookie_file)
            cfg_b["recipients"] = [{"name": "Alice", "username": "alice", "uid": "111"}]
            tok_b = ThreadSafeCancellationToken()

            harness_b = _RealisticPlaywrightComposerHarness(
                on_select_conversation_hook=lambda _u, _uid: tok_b.set()
            )
            sender_b = TikTokSender(
                cfg_b,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg_b),
                recipient_service=harness_b.make_recipient_service(),
                streak_refresher=AsyncMock(),
                now_provider=lambda: fixed_now,
            )
            sender_b._handle_tiktok_interruptions = AsyncMock()
            sum_b = asyncio.run(
                sender_b.send_recipients(
                    harness_b.context,
                    dm_page=harness_b.dm_page,
                    cancellation_token=tok_b,
                )
            )
            self.assertEqual(harness_b.selected_conversations[0][0], "alice")
            self.assertEqual(harness_b.submitted_messages, [])
            self.assertEqual(len(sum_b.results), 0)

            # Subcase C: Cancellation arrives AFTER Enter keypress (send already in flight) ->
            # Recipient 1 completes verification & persists DailyState, Recipient 2 is halted before dispatch!
            data_dir_c = Path(tmpdir) / "data_inflight"
            data_dir_c.mkdir(parents=True, exist_ok=True)
            cfg_c = self._base_playwright_config(data_dir_c, cookie_file)
            cfg_c["recipients"] = [
                {"name": "Alice", "username": "alice", "uid": "111"},
                {"name": "Bob", "username": "bob", "uid": "222"},
            ]
            tok_c = ThreadSafeCancellationToken()

            harness_c = _RealisticPlaywrightComposerHarness(
                on_press_enter_hook=lambda _u, _msg: tok_c.set()
            )
            sender_c = TikTokSender(
                cfg_c,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg_c),
                recipient_service=harness_c.make_recipient_service(),
                streak_refresher=AsyncMock(),
                now_provider=lambda: fixed_now,
            )
            sender_c._probe_outgoing_message = AsyncMock(return_value={"verified": True, "matched_by": "video_id"})
            sender_c._handle_tiktok_interruptions = AsyncMock()
            sum_c = asyncio.run(
                sender_c.send_recipients(
                    harness_c.context,
                    dm_page=harness_c.dm_page,
                    cancellation_token=tok_c,
                )
            )
            self.assertEqual([m[0] for m in harness_c.submitted_messages], ["alice"])
            self.assertEqual(sum_c.success_count, 1)
            self.assertEqual(len(sum_c.results), 1)
            persisted_state = DailyStateStore(data_dir_c).load("2026-11-29", "Asia/Ho_Chi_Minh")
            self.assertTrue(persisted_state.is_completed("alice"))
            self.assertFalse(persisted_state.is_completed("bob"))

    def test_f07_native_video_card_flow_uid_and_pre_send_halt(self) -> None:
        from daily_streak.notifications import Notifier
        from daily_streak.sender import TikTokSender
        from daily_streak.telegram.controller import ThreadSafeCancellationToken
        from daily_streak.videos import VideoPool

        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data_card"
            data_dir.mkdir(parents=True, exist_ok=True)
            cookie_file = Path(tmpdir) / "cookies.json"
            cookie_file.write_text('[{"name": "sessionid", "value": "tok"}]', encoding="utf-8")
            cfg = self._base_playwright_config(data_dir, cookie_file)
            cfg["tiktok"]["message_format"] = "native_video_card"
            cfg["videos"] = ["https://www.tiktok.com/@creator/video/7123456789012345678"]
            cfg["recipients"] = [
                {"name": "Alice Card", "username": "alice", "uid": "111"},
                {"name": "alice", "username": "bob", "uid": "222"},
            ]

            tok = ThreadSafeCancellationToken()
            send_clicks: list[str] = []

            class CardVideoPage:
                def __init__(self, trigger_cancel_before_send: bool) -> None:
                    self.trigger_cancel_before_send = trigger_cancel_before_send
                    self.closed = False

                async def goto(self, *_a: Any, **_kw: Any) -> None:
                    return None

                async def close(self) -> None:
                    self.closed = True

                def locator(self, selector: str) -> Any:
                    loc = MagicMock()
                    loc.first = loc
                    if "share-icon" in selector:
                        loc.wait_for = AsyncMock()
                        loc.click = AsyncMock()
                        return loc
                    if "share-alice" in selector:
                        loc.count = AsyncMock(return_value=1)
                        loc.is_visible = AsyncMock(return_value=True)
                        loc.click = AsyncMock()
                        loc.get_attribute = AsyncMock(return_value="share-alice")
                        return loc
                    if "SelectedUser" in selector or "selected-user" in selector:
                        chip = MagicMock()
                        chip.get_attribute = AsyncMock(
                            side_effect=lambda attr: "alice" if attr in ("data-username", "data-unique-id") else None
                        )
                        chip.inner_text = AsyncMock(return_value="@alice")
                        empty_loc = MagicMock()
                        empty_loc.count = AsyncMock(return_value=0)
                        empty_loc.evaluate_all = AsyncMock(return_value=[])
                        chip.locator = MagicMock(return_value=empty_loc)
                        loc.count = AsyncMock(return_value=1)
                        loc.nth = MagicMock(return_value=chip)
                        return loc
                    if "TUXButton--primary:has-text('Send')" in selector or "StyledSendButton" in selector:
                        if self.trigger_cancel_before_send:
                            async def wait_and_cancel(**_kw: Any) -> None:
                                tok.set()

                            loc.wait_for = AsyncMock(side_effect=wait_and_cancel)
                        else:
                            loc.wait_for = AsyncMock()

                        async def record_click(**_kw: Any) -> None:
                            send_clicks.append("clicked")

                        loc.click = AsyncMock(side_effect=record_click)
                        return loc
                    loc.count = AsyncMock(return_value=0)
                    loc.wait_for = AsyncMock()
                    return loc

            harness = _RealisticPlaywrightComposerHarness()

            async def make_card_video_page() -> Any:
                return CardVideoPage(trigger_cancel_before_send=True)

            harness.context.new_page = make_card_video_page  # type: ignore[method-assign]

            sender = TikTokSender(
                cfg,
                _OfflineSenderNotifier(),  # type: ignore[arg-type]
                VideoPool(cfg),
                recipient_service=harness.make_recipient_service(),
                profile_resolver=lambda uid: {"user_id": uid, "unique_id": "alice", "nick_name": "Alice Card"},
                streak_refresher=AsyncMock(),
                now_provider=lambda: fixed_now,
            )
            sender._handle_tiktok_interruptions = AsyncMock()

            # 1. Cancellation fires right before Send button click (inside on_pre_send) -> Send NEVER clicked!
            sum_halt = asyncio.run(
                sender.send_recipients(
                    harness.context,
                    dm_page=harness.dm_page,
                    target_recipient="alice",
                    expected_recipient_uid="111",
                    retry_mode=True,
                    cancellation_token=tok,
                )
            )
            self.assertEqual(send_clicks, [])
            self.assertEqual(len(sum_halt.results), 0)

            # 2. Without cancellation -> UID 111 verified, Send clicked once for @alice, @bob untouched!
            tok2 = ThreadSafeCancellationToken()

            async def make_card_video_page_ok() -> Any:
                return CardVideoPage(trigger_cancel_before_send=False)

            harness.context.new_page = make_card_video_page_ok  # type: ignore[method-assign]
            sender._probe_outgoing_message = AsyncMock(return_value={"verified": True, "matched_by": "video_id"})
            with patch("asyncio.sleep", AsyncMock()):
                sum_ok = asyncio.run(
                    sender.send_recipients(
                        harness.context,
                        dm_page=harness.dm_page,
                        target_recipient="alice",
                        expected_recipient_uid="111",
                        retry_mode=True,
                        cancellation_token=tok2,
                    )
                )
            self.assertEqual(send_clicks, ["clicked"])
            self.assertEqual(sum_ok.success_count, 1)
            self.assertEqual(sum_ok.results[0].username, "alice")
            self.assertEqual(sum_ok.results[0].recipient_uid, "111")


class TestRemediationF08RenderFailedAttemptStoreConsistency(unittest.TestCase):
    """F-08: Verify render_failed shares authoritative AttemptStore reconciliation with retry eligibility."""

    def test_f08_latest_attempt_only_verified_override_unresolved_skipped_valid_cns_and_corrupt(self) -> None:
        fixed_now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

        # 1. latest_observer_attempt.json ONLY (no history.jsonl, no observer_attempt_*.json)
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = Path(tmpdir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["recipients"] = [{"name": "Alice", "username": "alice_1", "uid": "111"}]
            save_config(cfg, cfg_path)

            (data_dir / "latest_observer_attempt.json").write_text(
                json.dumps(
                    {
                        "attempt_id": "att_latest_only",
                        "recipient_username": "alice_1",
                        "recipient_uid": "111",
                        "status": "in_progress",
                        "phase": "observing",
                        "send_action_reached": True,
                        "started_at": "2026-11-29T09:50:00Z",
                    }
                ),
                encoding="utf-8",
            )

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=load_config,
                systemd_adapter=MockSystemdAdapter(),
                now_provider=lambda: fixed_now,
            )
            fail_text, _ = asyncio.run(controller.router.render_failed())
            self.assertIn("⛔ *Chưa xác nhận (Unconfirmed)*", fail_text)
            self.assertIn("@alice_1", fail_text)
            self.assertNotIn("Chắc chắn chưa gửi (Confirmed Not Sent)", fail_text)
            elig, _, _, _ = controller.router.check_retry_eligibility("alice_1")
            self.assertFalse(elig)

        # 2, 3, 4. Combined authoritative reconciliation:
        #   - @alice_verified: failed+confirmed_not_sent in history, but referenced by verified_attempt_ids -> NOT failed, NOT retryable
        #   - @bob_unresolved: unconfirmed attempt followed by SKIPPED in history -> Unconfirmed, NEVER confirmed_not_sent
        #   - @charlie_cns: genuine failed+confirmed_not_sent -> Confirmed Not Sent AND retryable
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = Path(tmpdir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["recipients"] = [
                {"name": "Alice", "username": "alice_verified", "uid": "111"},
                {"name": "Bob", "username": "bob_unresolved", "uid": "222"},
                {"name": "Charlie", "username": "charlie_cns", "uid": "333"},
            ]
            save_config(cfg, cfg_path)

            (data_dir / "observer_attempt_att_alice_1.json").write_text(
                json.dumps(
                    {
                        "attempt_id": "att_alice_1",
                        "recipient_username": "alice_verified",
                        "recipient_uid": "111",
                        "status": "failed",
                        "terminal_delivery_status": "confirmed_not_sent",
                        "send_action_reached": False,
                        "finished_at": "2026-11-28T20:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "observer_verification_att_alice_1.json").write_text(
                json.dumps(
                    {
                        "attempt_id": "att_alice_1",
                        "status": "verified_manual",
                        "delivery_status": "verified_manual",
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "latest_observer_attempt.json").write_text(
                json.dumps(
                    {
                        "attempt_id": "att_bob_unconf",
                        "recipient_username": "bob_unresolved",
                        "recipient_uid": "222",
                        "status": "unconfirmed",
                        "terminal_delivery_status": "unconfirmed",
                        "send_action_reached": True,
                        "finished_at": "2026-11-29T08:00:00Z",
                    }
                ),
                encoding="utf-8",
            )

            hist = RunHistoryStore(data_dir)
            hist.append(
                RunSummary(
                    started_at=datetime(2026, 11, 28, 20, 0, 0, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 11, 28, 20, 1, 0, tzinfo=timezone.utc),
                    results=[
                        RecipientResult(
                            recipient_name="Alice",
                            username="alice_verified",
                            recipient_uid="111",
                            selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message="Transient pre-send error",
                        ),
                    ],
                )
            )
            hist.append(
                RunSummary(
                    started_at=datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 11, 29, 9, 1, 0, tzinfo=timezone.utc),
                    results=[
                        RecipientResult(
                            recipient_name="Bob",
                            username="bob_unresolved",
                            recipient_uid="222",
                            selected_video=None,
                            status=RecipientStatus.SKIPPED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message="Skipped due to prior unresolved hold",
                        ),
                        RecipientResult(
                            recipient_name="Charlie",
                            username="charlie_cns",
                            recipient_uid="333",
                            selected_video="https://www.tiktok.com/@creator/video/7123456789012345678",
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            error_message="Pre-send check rejected",
                        ),
                    ],
                )
            )

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=load_config,
                systemd_adapter=MockSystemdAdapter(),
                now_provider=lambda: fixed_now,
            )
            fail_text, _ = asyncio.run(controller.router.render_failed())
            with _with_real_ptb_modules():
                plain_fail, _ = _strict_parse_telegram_markdown_v1(fail_text)
            self.assertNotIn("@alice_verified", plain_fail)

            cns_part, unconf_part = fail_text.split("⛔ *Chưa xác nhận (Unconfirmed)*", 1)
            self.assertIn("@charlie_cns", cns_part)
            self.assertNotIn("@bob_unresolved", cns_part)
            self.assertIn("@bob_unresolved", unconf_part)

            self.assertFalse(controller.router.check_retry_eligibility("alice_verified")[0])
            self.assertFalse(controller.router.check_retry_eligibility("bob_unresolved")[0])
            self.assertTrue(controller.router.check_retry_eligibility("charlie_cns")[0])

            # 5. Corrupt latest_observer_attempt.json -> BOTH render_failed and check_retry_eligibility fail closed!
            (data_dir / "latest_observer_attempt.json").write_text("{corrupt_json_state", encoding="utf-8")
            corrupt_fail_text, _ = asyncio.run(controller.router.render_failed())
            self.assertIn("⛔ Không thể xác minh dữ liệu trạng thái/lịch sử an toàn", corrupt_fail_text)
            self.assertNotIn("Có thể retry", corrupt_fail_text)
            self.assertFalse(controller.router.check_retry_eligibility("charlie_cns")[0])


class TestRemediationF09BotLifecycleAndLockContentionCleanup(unittest.TestCase):
    """F-09: Verify real Bot HTTP client closure, docstrings, and ControllerLock metadata under contention."""

    def test_f09_real_telegram_bot_http_clients_closed_after_transient_send(self) -> None:
        with _with_real_ptb_modules():
            self._run_f09_bot_body()

    def _run_f09_bot_body(self) -> None:
        from telegram import Bot
        from telegram.request import HTTPXRequest

        created_bots: list[Bot] = []
        orig_bot_init = Bot.__init__

        def tracking_bot_init(self_bot: Bot, *args: Any, **kwargs: Any) -> None:
            orig_bot_init(self_bot, *args, **kwargs)
            created_bots.append(self_bot)

        async def fake_do_request(
            self_req: HTTPXRequest,
            url: str,
            method: str,
            request_data: Any = None,
            read_timeout: Any = None,
            write_timeout: Any = None,
            connect_timeout: Any = None,
            pool_timeout: Any = None,
        ) -> tuple[int, bytes]:
            if url.endswith("/getMe"):
                payload = {"ok": True, "result": {"id": 999, "is_bot": True, "first_name": "TestBot", "username": "test_bot"}}
            else:
                payload = {
                    "ok": True,
                    "result": {
                        "message_id": 42,
                        "date": 1764410400,
                        "chat": {"id": 123456789, "type": "private"},
                        "text": "ok",
                    },
                }
            return 200, json.dumps(payload).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = Path(tmpdir) / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["telegram"]["bot_token"] = "000000:TEST_SENTINEL"
            save_config(cfg, cfg_path)

            class NoopSender:
                async def send_daily_links(self, **_kwargs: Any) -> RunSummary:
                    return RunSummary(started_at="2026-11-29T10:00:00Z", finished_at="2026-11-29T10:00:01Z")

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=load_config,
                sender_factory=lambda *_a, **_kw: NoopSender(),
                systemd_adapter=MockSystemdAdapter(),
            )

            with (
                patch.object(Bot, "__init__", tracking_bot_init),
                patch.object(HTTPXRequest, "do_request", fake_do_request),
            ):
                asyncio.run(controller._execute_manual_send("123456789"))

            self.assertEqual(len(created_bots), 1)
            transient_bot = created_bots[0]
            self.assertTrue(transient_bot._request[0]._client.is_closed)
            self.assertTrue(transient_bot._request[1]._client.is_closed)

    def test_f09_lock_docstrings_compat_kwarg_and_contention_metadata_integrity(self) -> None:
        from daily_streak.lock import DaemonLock, RunLock

        self.assertIn("RunLock", RunLock.token.fget.__doc__ or "")
        self.assertIn("DaemonLock", DaemonLock.token.fget.__doc__ or "")
        self.assertNotIn("RunLock", DaemonLock.token.fget.__doc__ or "")

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)

            # Verify max_stale_retries compatibility kwarg remains accepted and documented
            self.assertIn("max_stale_retries", ControllerLock.acquire.__doc__ or "")
            lk1 = ControllerLock(data_dir)
            lk1.acquire(max_stale_retries=5)
            try:
                meta1 = json.loads(lk1.path.read_text(encoding="utf-8"))
                self.assertEqual(meta1["pid"], os.getpid())
                self.assertTrue(bool(meta1["token"]))

                # Under active contention, losing acquirer always observes valid holder PID metadata
                for _ in range(10):
                    with self.assertRaises(RuntimeError) as ctx:
                        ControllerLock(data_dir).acquire(max_stale_retries=0)
                    self.assertIn(f"with PID {os.getpid()}", str(ctx.exception))
            finally:
                lk1.release()

            # Re-acquiring overwrites in-place without leaving malformed JSON
            lk2 = ControllerLock(data_dir, pid=424242)
            lk2.acquire()
            try:
                meta2 = json.loads(lk2.path.read_text(encoding="utf-8"))
                self.assertEqual(meta2["pid"], 424242)
                self.assertNotEqual(meta2["token"], meta1["token"])
            finally:
                lk2.release()

    def test_start_onboarding_viewer_unauthorized_and_no_daemon_side_effects(self) -> None:
        """Verify /start acts as a harmless onboarding command for VIEWER without touching daemon/sender/scheduler."""
        from daily_streak.daemon import DaemonService

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            data_dir = base / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = base / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            daemon_mock = MagicMock(spec=DaemonService)
            daemon_mock.start.side_effect = AssertionError("daemon.start must never be called")
            daemon_mock.get_status.side_effect = AssertionError("daemon.get_status must never be called on onboarding")
            sender_factory_mock = MagicMock(side_effect=AssertionError("sender_factory must never be called"))
            systemd_mock = MockSystemdAdapter()
            systemd_mock.start_timer = AsyncMock(side_effect=AssertionError("start_timer must never be called"))
            systemd_mock.stop_timer = AsyncMock(side_effect=AssertionError("stop_timer must never be called"))

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                daemon_service=daemon_mock,
                sender_factory=sender_factory_mock,
                systemd_adapter=systemd_mock,
                start_onboarding_only=True,
            )

            # 1. Authorized VIEWER (user_id=3001) receives harmless welcome + main menu with zero daemon side effects
            viewer_update = FakeUpdateV2(chat_id="123456789", user_id=3001, text="/start")
            asyncio.run(controller.handle_start(viewer_update, None))
            viewer_update.message.reply_text.assert_called_once()
            reply_body = viewer_update.message.reply_text.call_args[0][0]
            self.assertIn("Chào mừng", reply_body)
            self.assertIn("VIEWER", reply_body)
            self.assertIn("Telegram Control Center v2", reply_body)
            daemon_mock.start.assert_not_called()
            daemon_mock.get_status.assert_not_called()
            sender_factory_mock.assert_not_called()
            self.assertEqual(list(data_dir.iterdir()), [])

            # 2. Even without start_onboarding_only=True, an authorized VIEWER never triggers daemon.start()
            controller_std = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                daemon_service=daemon_mock,
                sender_factory=sender_factory_mock,
                systemd_adapter=systemd_mock,
            )
            viewer_update_std = FakeUpdateV2(chat_id="123456789", user_id=3001, text="/start")
            asyncio.run(controller_std.handle_start(viewer_update_std, None))
            viewer_update_std.message.reply_text.assert_called_once()
            self.assertIn("VIEWER", viewer_update_std.message.reply_text.call_args[0][0])
            daemon_mock.start.assert_not_called()
            daemon_mock.get_status.assert_not_called()

            # 3. Default controller (daemon_service=None) never spawns ProcessDaemonManager even for OWNER
            controller_no_daemon = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                sender_factory=sender_factory_mock,
                systemd_adapter=systemd_mock,
            )
            with patch.object(controller_no_daemon, "get_daemon_service", side_effect=AssertionError("must not init daemon")):
                owner_update = FakeUpdateV2(chat_id="123456789", user_id=1001, text="/start")
                asyncio.run(controller_no_daemon.handle_start(owner_update, None))
                owner_update.message.reply_text.assert_called_once()
                self.assertIn("OWNER", owner_update.message.reply_text.call_args[0][0])

            # 4. Unauthorized user ID and unauthorized chat ID are strictly rejected
            unauth_user_update = FakeUpdateV2(chat_id="123456789", user_id=9999, text="/start")
            asyncio.run(controller.handle_start(unauth_user_update, None))
            unauth_user_update.message.reply_text.assert_not_called()

            unauth_chat_update = FakeUpdateV2(chat_id="999999999", user_id=3001, text="/start")
            asyncio.run(controller.handle_start(unauth_chat_update, None))
            unauth_chat_update.message.reply_text.assert_not_called()
            self.assertEqual(list(data_dir.iterdir()), [])

    def test_viewer_receives_only_permitted_buttons_on_start_menu_and_streaks(self) -> None:
        """Verify VIEWER receives only legitimate read-only inline buttons across /start, /menu, menu:main, and /streaks."""
        import daily_streak.telegram.keyboards as kb_mod

        class _Btn:
            def __init__(self, text: str, callback_data: str = "") -> None:
                self.text = text
                self.callback_data = callback_data

        class _Markup:
            def __init__(self, inline_keyboard: list[list[Any]]) -> None:
                self.inline_keyboard = inline_keyboard

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(kb_mod, "InlineKeyboardButton", _Btn),
            patch.object(kb_mod, "InlineKeyboardMarkup", _Markup),
            patch("telegram.InlineKeyboardButton", _Btn),
            patch("telegram.InlineKeyboardMarkup", _Markup),
        ):
            base = Path(tmpdir)
            data_dir = base / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = base / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=MockSystemdAdapter(),
                start_onboarding_only=True,
            )

            expected_viewer_cbs = {
                "menu:dashboard",
                "menu:recipients:1",
                "menu:videos:1",
                "menu:failed",
                "menu:history:1",
                "menu:health",
                "menu:version",
                "menu:help",
            }
            forbidden_viewer_cbs = {
                "menu:scheduler",
                "menu:run_preview",
                "menu:logs:1",
                "menu:backup",
            }

            def _extract_cbs(markup: Any) -> set[str]:
                return {
                    btn.callback_data
                    for row in markup.inline_keyboard
                    for btn in row
                }

            # 1. /start as VIEWER
            v_start = FakeUpdateV2(user_id=3001, text="/start")
            asyncio.run(controller.handle_start(v_start, None))
            start_markup = v_start.message.reply_text.call_args[1]["reply_markup"]
            self.assertEqual(_extract_cbs(start_markup), expected_viewer_cbs)
            self.assertTrue(_extract_cbs(start_markup).isdisjoint(forbidden_viewer_cbs))

            # 2. /menu as VIEWER
            v_menu = FakeUpdateV2(user_id=3001, text="/menu")
            asyncio.run(controller.handle_menu(v_menu, None))
            menu_markup = v_menu.message.reply_text.call_args[1]["reply_markup"]
            self.assertEqual(_extract_cbs(menu_markup), expected_viewer_cbs)

            # 3. menu:main callback as VIEWER
            cb_main = FakeCallbackUpdateV2(user_id=3001, data="menu:main")
            asyncio.run(controller.handle_callback(cb_main, None))
            cb_markup = cb_main.callback_query.edit_message_text.call_args[1]["reply_markup"]
            self.assertEqual(_extract_cbs(cb_markup), expected_viewer_cbs)

            # 4. /streaks as VIEWER omits live refresh trigger button, whereas OPERATOR gets streaks_refresh
            v_streaks = FakeUpdateV2(user_id=3001, text="/streaks")
            asyncio.run(controller.handle_streaks(v_streaks, None))
            v_streaks_markup = v_streaks.message.reply_text.call_args[1]["reply_markup"]
            self.assertNotIn("streaks_refresh", _extract_cbs(v_streaks_markup))

            op_streaks = FakeUpdateV2(user_id=2001, text="/streaks")
            asyncio.run(controller.handle_streaks(op_streaks, None))
            op_streaks_markup = op_streaks.message.reply_text.call_args[1]["reply_markup"]
            self.assertIn("streaks_refresh", _extract_cbs(op_streaks_markup))

            # 5. OPERATOR gets Scheduler & Operator buttons but not OWNER-only backup; OWNER gets all 12
            op_menu = FakeUpdateV2(user_id=2001, text="/menu")
            asyncio.run(controller.handle_menu(op_menu, None))
            op_cbs = _extract_cbs(op_menu.message.reply_text.call_args[1]["reply_markup"])
            self.assertIn("menu:scheduler", op_cbs)
            self.assertIn("menu:run_preview", op_cbs)
            self.assertIn("menu:failed", op_cbs)
            self.assertIn("menu:logs:1", op_cbs)
            self.assertNotIn("menu:backup", op_cbs)

            ow_menu = FakeUpdateV2(user_id=1001, text="/menu")
            asyncio.run(controller.handle_menu(ow_menu, None))
            ow_cbs = _extract_cbs(ow_menu.message.reply_text.call_args[1]["reply_markup"])
            self.assertEqual(len(ow_cbs), 12)
            self.assertTrue(forbidden_viewer_cbs.issubset(ow_cbs))

    def test_viewer_cannot_invoke_privileged_callbacks_and_forged_callbacks_rejected(self) -> None:
        """Verify server-side RBAC blocks VIEWER from all privileged callbacks and safely rejects forged callback data."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            data_dir = base / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = base / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            systemd_mock = MockSystemdAdapter(timer_active=False)
            sender_mock = MagicMock(side_effect=AssertionError("sender must never run"))
            refresher_mock = MagicMock(side_effect=AssertionError("streak refresher must never run"))

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                sender_factory=sender_mock,
                streak_refresher=refresher_mock,
                systemd_adapter=systemd_mock,
                start_onboarding_only=True,
            )

            # Seed real confirmation tokens created by OWNER so forged token-consumption by VIEWER is tested too
            run_tok = controller.confirmation_manager.create("run", user_id=1001, chat_id="123456789").token
            retry_tok = controller.confirmation_manager.create("retry", user_id=1001, chat_id="123456789", target="alice").token
            stop_tok = controller.confirmation_manager.create("stop", user_id=1001, chat_id="123456789").token
            bkp_tok = controller.confirmation_manager.create("backup", user_id=1001, chat_id="123456789").token

            privileged_callbacks = [
                "menu:scheduler",
                "menu:run_preview",
                "menu:logs",
                "menu:logs:1",
                "menu:backup",
                "menu:stop_preview",
                "page:logs:1",
                "streaks_refresh",
                "scheduler_start",
                "scheduler_pause",
                "scheduler_resume",
                f"run_confirm:{run_tok}",
                f"run_cancel:{run_tok}",
                f"retry_confirm:{retry_tok}",
                f"retry_cancel:{retry_tok}",
                f"stop_confirm:{stop_tok}",
                f"stop_cancel:{stop_tok}",
                f"backup_confirm:{bkp_tok}",
            ]

            for cb_data in privileged_callbacks:
                cb_up = FakeCallbackUpdateV2(user_id=3001, data=cb_data)
                asyncio.run(controller.handle_callback(cb_up, None))
                cb_up.callback_query.answer.assert_called_once()
                self.assertIn("Quyền không đủ", cb_up.callback_query.answer.call_args[0][0])
                self.assertTrue(cb_up.callback_query.answer.call_args[1].get("show_alert"))
                cb_up.callback_query.edit_message_text.assert_not_called()

            self.assertEqual(systemd_mock.calls, [])
            self.assertFalse(PauseStore(data_dir).is_paused())
            sender_mock.assert_not_called()
            refresher_mock.assert_not_called()

            # Forged / malformed callback payloads are explicitly rejected without side effects
            forged_callbacks = [
                "menu:forged_admin",
                "menu:recipients:notanint",
                "menu:recipients:0",
                "menu:dashboard:2",
                "page:failed:1",
                "page:scheduler:1",
                "page:recipients:0",
                "page:recipients:abc",
                "page:onlytwo",
                "forged_action:12345",
            ]
            for bad_data in forged_callbacks:
                cb_bad = FakeCallbackUpdateV2(user_id=3001, data=bad_data)
                asyncio.run(controller.handle_callback(cb_bad, None))
                cb_bad.callback_query.answer.assert_called_once()
                self.assertIn("không hợp lệ", cb_bad.callback_query.answer.call_args[0][0])
                self.assertTrue(cb_bad.callback_query.answer.call_args[1].get("show_alert"))
                cb_bad.callback_query.edit_message_text.assert_not_called()

    def test_unauthorized_users_cannot_invoke_any_callback(self) -> None:
        """Verify UNAUTHORIZED identities (unlisted user or wrong chat) are blocked on every callback including noop."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            data_dir = base / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = base / "config.json"
            cfg = sample_v2_config(data_dir)
            save_config(cfg, cfg_path)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=MockSystemdAdapter(),
                start_onboarding_only=True,
            )

            all_sample_callbacks = [
                "noop",
                "menu:main",
                "menu:dashboard",
                "menu:health",
                "menu:scheduler",
                "page:recipients:1",
                "page:logs:1",
                "streaks_refresh",
                "scheduler_start",
                "run_confirm:fake",
                "arbitrary_forged_cb",
            ]

            for cb_data in all_sample_callbacks:
                # Unlisted user in configured chat
                u1 = FakeCallbackUpdateV2(chat_id="123456789", user_id=9999, data=cb_data)
                asyncio.run(controller.handle_callback(u1, None))
                u1.callback_query.answer.assert_called_once_with("Truy cập không được phép.", show_alert=True)
                u1.callback_query.edit_message_text.assert_not_called()

                # Authorized viewer ID in wrong chat
                u2 = FakeCallbackUpdateV2(chat_id="999999999", user_id=3001, data=cb_data)
                asyncio.run(controller.handle_callback(u2, None))
                u2.callback_query.answer.assert_called_once_with("Truy cập không được phép.", show_alert=True)
                u2.callback_query.edit_message_text.assert_not_called()

    def test_health_report_markdown_escapes_underscores_in_cookie_filenames_and_details(self) -> None:
        """Regression test for live /health BadRequest when cookie filename contains underscores (cookies_synthetic.json)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            data_dir = base / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cookie_file = base / "cookies_synthetic.json"
            cookie_file.write_text(
                json.dumps([{"name": "sessionid", "value": "syn"}, {"name": "ttwid", "value": "syn"}]),
                encoding="utf-8",
            )
            cfg_path = base / "config.json"
            cfg = sample_v2_config(data_dir)
            cfg["cookie_file"] = str(cookie_file)
            save_config(cfg, cfg_path)

            controller = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                systemd_adapter=MockSystemdAdapter(),
                start_onboarding_only=True,
            )

            health_up = FakeUpdateV2(user_id=3001, text="/health")
            asyncio.run(controller.handle_health(health_up, None))
            health_up.message.reply_text.assert_called_once()
            rendered = health_up.message.reply_text.call_args[0][0]
            self.assertIn("cookies\\_synthetic.json", rendered)
            # Ensure zero unescaped '_' remain in rendered Markdown v1
            stripped_escaped = rendered.replace("\\_", "")
            self.assertNotIn("_", stripped_escaped)

    def _build_isolated_staging_fixture(self, base: Path) -> tuple[Path, Path, Path, Path, dict[str, Any]]:
        data_dir = base / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        cookie_file = base / "cookies_synthetic.json"
        cookie_file.write_text(
            json.dumps([{"name": "sessionid", "value": "syn"}, {"name": "ttwid", "value": "syn"}]),
            encoding="utf-8",
        )
        os.chmod(cookie_file, 0o600)

        engine_bin = base / "daily-streak-engine"
        engine_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(engine_bin, 0o755)

        env_file = base / "staging-bot.env"
        env_file.write_text("STAGING_TELEGRAM_BOT_TOKEN=8841207479:SYNTHETIC_UNIT_TEST\n", encoding="utf-8")
        os.chmod(env_file, 0o600)

        hb_file = data_dir / "telegram-heartbeat.json"
        hb_file.write_text(
            json.dumps({"pid": os.getpid(), "timestamp": datetime.now(timezone.utc).isoformat(), "uptime_seconds": 60}),
            encoding="utf-8",
        )

        cfg = sample_v2_config(data_dir)
        cfg["engine"] = {"mode": "rust_wss"}
        cfg["rust"] = {"binary_path": str(engine_bin)}
        cfg["cookie_file"] = str(cookie_file)
        cfg["telegram"] = {
            "enabled": False,
            "bot_token": "8841207479:SYNTHETIC_UNIT_TEST",
            "chat_id": "3001",
            "commands_enabled": True,
            "authorized_users": {"owners": [], "operators": [], "viewers": [3001]},
        }
        cfg_path = base / "config.json"
        save_config(cfg, cfg_path)
        os.chmod(cfg_path, 0o600)
        return cfg_path, data_dir, cookie_file, env_file, cfg

    def test_staging_read_only_health_report_healthy_and_isolated(self) -> None:
        """Verify healthy isolated staging reports HEALTHY overall, STAGING — READ ONLY banner, and ISOLATED timer/sender while production mode stays unchanged."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cfg_path, data_dir, _, _, cfg = self._build_isolated_staging_fixture(base)

            isolated_systemd = MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False)
            checker = HealthChecker(
                cfg,
                cfg_path,
                isolated_systemd,
                controller_pid=os.getpid(),
                staging_read_only=True,
            )
            report = asyncio.run(checker.check())
            self.assertEqual(report.overall_status, "healthy")
            self.assertEqual(report.environment_mode, "STAGING — READ ONLY")

            by_name = {c.name: c for c in report.components}
            self.assertEqual(by_name["Controller Process"].status, "healthy")
            self.assertEqual(by_name["Heartbeat Telemetry"].status, "healthy")
            self.assertEqual(by_name["Telegram Polling"].status, "healthy")
            self.assertEqual(by_name["Staging Configuration"].status, "healthy")
            self.assertEqual(by_name["Systemd Timer"].status, "isolated")
            self.assertEqual(by_name["Sender Service"].status, "isolated")
            self.assertEqual(by_name["Execution Lock (send.lock)"].status, "isolated")
            self.assertEqual(by_name["Persistent Pause State"].status, "isolated")

            md = report.to_markdown()
            self.assertIn("`STAGING — READ ONLY`", md)
            self.assertIn("`HEALTHY`", md)
            self.assertIn("[local, ISOLATED]", md)
            self.assertIn("cookies\\_synthetic.json", md)
            self.assertNotIn("_", md.replace("\\_", ""))

            # Production mode (staging_read_only=False) remains completely unchanged: inactive timer -> degraded
            prod_checker = HealthChecker(cfg, cfg_path, isolated_systemd, controller_pid=os.getpid())
            prod_report = asyncio.run(prod_checker.check())
            self.assertIsNone(prod_report.environment_mode)
            self.assertEqual(prod_report.overall_status, "degraded")
            prod_by_name = {c.name: c for c in prod_report.components}
            self.assertEqual(prod_by_name["Systemd Timer"].status, "degraded")
            self.assertNotIn("STAGING — READ ONLY", prod_report.to_markdown())

    def test_staging_read_only_health_detects_all_genuine_failures(self) -> None:
        """Verify staging read-only health never suppresses genuine process, heartbeat, polling, config, file, or unexpected activation failures."""
        from daily_streak.lock import DaemonLock

        # 1. Dead controller PID
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, _, _, _, cfg = self._build_isolated_staging_fixture(Path(tmpdir))
            chk = HealthChecker(
                cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                controller_pid=-1,
                staging_read_only=True,
            )
            rep = asyncio.run(chk.check())
            self.assertEqual(rep.overall_status, "unhealthy")
            self.assertEqual(next(c for c in rep.components if c.name == "Controller Process").status, "unhealthy")

        # 2. Missing heartbeat & stale heartbeat
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, data_dir, _, _, cfg = self._build_isolated_staging_fixture(Path(tmpdir))
            hb = data_dir / "telegram-heartbeat.json"
            hb.unlink()
            chk = HealthChecker(
                cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                staging_read_only=True,
            )
            rep_missing = asyncio.run(chk.check())
            self.assertEqual(rep_missing.overall_status, "unhealthy")
            self.assertEqual(next(c for c in rep_missing.components if c.name == "Heartbeat Telemetry").status, "unhealthy")

            hb.write_text(
                json.dumps({"pid": os.getpid(), "timestamp": "2020-01-01T00:00:00+00:00"}),
                encoding="utf-8",
            )
            rep_stale = asyncio.run(chk.check())
            self.assertEqual(rep_stale.overall_status, "unhealthy")
            self.assertEqual(next(c for c in rep_stale.components if c.name == "Heartbeat Telemetry").status, "unhealthy")

        # 3. Telegram polling errors
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, _, _, _, cfg = self._build_isolated_staging_fixture(Path(tmpdir))
            chk_deg = HealthChecker(
                cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                poll_error_count=1,
                staging_read_only=True,
            )
            self.assertEqual(asyncio.run(chk_deg.check()).overall_status, "degraded")

            chk_unh = HealthChecker(
                cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                poll_error_count=5,
                staging_read_only=True,
            )
            self.assertEqual(asyncio.run(chk_unh.check()).overall_status, "unhealthy")

        # 4. Invalid configuration (e.g. owners present or telegram.enabled=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, _, _, _, cfg = self._build_isolated_staging_fixture(Path(tmpdir))
            bad_cfg = json.loads(json.dumps(cfg))
            bad_cfg["telegram"]["authorized_users"]["owners"] = [1001]
            chk_bad_cfg = HealthChecker(
                bad_cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                staging_read_only=True,
            )
            rep_bad = asyncio.run(chk_bad_cfg.check())
            self.assertEqual(rep_bad.overall_status, "unhealthy")
            self.assertEqual(next(c for c in rep_bad.components if c.name == "Staging Configuration").status, "unhealthy")

        # 5. Missing required staging files (staging-bot.env, cookies, or rust binary)
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, _, cookie_file, env_file, cfg = self._build_isolated_staging_fixture(Path(tmpdir))
            env_file.unlink()
            chk_env = HealthChecker(
                cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                staging_read_only=True,
            )
            self.assertEqual(asyncio.run(chk_env.check()).overall_status, "unhealthy")

            env_file.write_text("STAGING_TELEGRAM_BOT_TOKEN=8841207479:SYN\n", encoding="utf-8")
            os.chmod(env_file, 0o600)
            cookie_file.unlink()
            self.assertEqual(asyncio.run(chk_env.check()).overall_status, "unhealthy")

        # 6. Unexpected timer, sender service, send.lock, or daemon.lock activation
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, data_dir, _, _, cfg = self._build_isolated_staging_fixture(Path(tmpdir))
            # Unexpected timer active
            chk_timer = HealthChecker(
                cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=True, timer_enabled=True, service_active=False),
                staging_read_only=True,
            )
            rep_timer = asyncio.run(chk_timer.check())
            self.assertEqual(rep_timer.overall_status, "unhealthy")
            self.assertEqual(next(c for c in rep_timer.components if c.name == "Systemd Timer").status, "unhealthy")

            # Unexpected sender service active
            chk_svc = HealthChecker(
                cfg,
                cfg_path,
                MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=True),
                staging_read_only=True,
            )
            rep_svc = asyncio.run(chk_svc.check())
            self.assertEqual(rep_svc.overall_status, "unhealthy")
            self.assertEqual(next(c for c in rep_svc.components if c.name == "Sender Service").status, "unhealthy")

            # Unexpected RunLock active
            rl = RunLock(data_dir)
            rl.acquire()
            try:
                chk_rl = HealthChecker(
                    cfg,
                    cfg_path,
                    MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                    staging_read_only=True,
                )
                rep_rl = asyncio.run(chk_rl.check())
                self.assertEqual(rep_rl.overall_status, "unhealthy")
                self.assertEqual(next(c for c in rep_rl.components if c.name == "Execution Lock (send.lock)").status, "unhealthy")
            finally:
                rl.release()

            # Unexpected DaemonLock active
            dl = DaemonLock(data_dir, config_path=cfg_path)
            dl.acquire()
            try:
                chk_dl = HealthChecker(
                    cfg,
                    cfg_path,
                    MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                    staging_read_only=True,
                )
                rep_dl = asyncio.run(chk_dl.check())
                self.assertEqual(rep_dl.overall_status, "unhealthy")
                self.assertEqual(next(c for c in rep_dl.components if c.name == "Sender Service").status, "unhealthy")
            finally:
                dl.release()

    def test_production_read_only_pilot_mode_comprehensive_restrictions_and_health(self) -> None:
        """Phase 3.2 (1–9): Comprehensive verification of production_read_only_pilot across roles, commands, callbacks, data reading, and health."""
        import daily_streak.telegram.keyboards as kb_mod

        class _Btn:
            def __init__(self, text: str, callback_data: str = "") -> None:
                self.text = text
                self.callback_data = callback_data

        class _Markup:
            def __init__(self, inline_keyboard: list[list[Any]]) -> None:
                self.inline_keyboard = inline_keyboard

        def _extract_cbs(markup: Any) -> set[str]:
            return {btn.callback_data for row in markup.inline_keyboard for btn in row}

        # Mutual-exclusion check between staging_read_only and production_read_only_pilot
        with tempfile.TemporaryDirectory() as tmpdir:
            base_m = Path(tmpdir)
            _, _, _, _, cfg_m = self._build_isolated_staging_fixture(base_m)
            with self.assertRaises(ValueError):
                HealthChecker(
                    cfg_m,
                    base_m / "config.json",
                    MockSystemdAdapter(),
                    staging_read_only=True,
                    production_read_only_pilot=True,
                )
            with self.assertRaises(ValueError):
                TelegramControllerV2(
                    base_m / "config.json",
                    config_loader=lambda _: cfg_m,
                    staging_read_only=True,
                    production_read_only_pilot=True,
                )

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(kb_mod, "InlineKeyboardButton", _Btn),
            patch.object(kb_mod, "InlineKeyboardMarkup", _Markup),
            patch("telegram.InlineKeyboardButton", _Btn),
            patch("telegram.InlineKeyboardMarkup", _Markup),
        ):
            base = Path(tmpdir)
            data_dir = base / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            session_dir = base / "session"
            session_dir.mkdir(parents=True, exist_ok=True)
            cookie_file = session_dir / "cookies.json"
            cookie_file.write_text(
                json.dumps([{"name": "sessionid", "value": "prod_syn"}, {"name": "ttwid", "value": "prod_syn"}]),
                encoding="utf-8",
            )
            engine_bin = base / "daily-streak-engine"
            engine_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(engine_bin, 0o755)

            # Seed realistic production state: daily-state.json, history.jsonl, observer_attempt, and heartbeat
            now_utc = datetime.now(timezone.utc)
            hb_path = data_dir / "telegram-heartbeat.json"
            hb_path.write_text(
                json.dumps({"pid": os.getpid(), "timestamp": now_utc.isoformat(), "uptime_seconds": 300}),
                encoding="utf-8",
            )
            summary = RunSummary(started_at=now_utc, finished_at=now_utc)
            summary.add_result(RecipientResult(
                recipient_name="Alice User",
                username="alice",
                recipient_uid="1111111111111111111",
                status=RecipientStatus.SUCCESS,
                delivery_status=DeliveryStatus.VERIFIED,
                send_action_reached=True,
            ))
            RunHistoryStore(data_dir).append(summary)
            from zoneinfo import ZoneInfo
            today_vn = now_utc.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date().isoformat()
            store = DailyStateStore(data_dir)
            ds = store.load(today_vn, "Asia/Ho_Chi_Minh")
            store.record_success(ds, "alice", "https://vt.tiktok.com/VIDEO1/", now_utc)

            cfg = sample_v2_config(data_dir)
            cfg["engine"] = {"mode": "rust_wss"}
            cfg["rust"] = {"binary_path": str(engine_bin)}
            cfg["cookie_file"] = str(cookie_file)
            cfg_path = base / "config.json"
            save_config(cfg, cfg_path)

            systemd_mock = MockSystemdAdapter(timer_active=True, timer_enabled=True, service_active=False)
            systemd_mock.start_timer = AsyncMock(side_effect=AssertionError("start_timer must never run in pilot"))
            systemd_mock.stop_timer = AsyncMock(side_effect=AssertionError("stop_timer must never run in pilot"))
            sender_mock = MagicMock(side_effect=AssertionError("sender_factory must never run in pilot"))
            refresher_mock = MagicMock(side_effect=AssertionError("streak_refresher must never run in pilot"))
            daemon_mock = MagicMock()
            daemon_mock.get_status.return_value = {
                "status": "Active (systemd timer)",
                "is_running": True,
                "is_paused": False,
                "pid": None,
                "next_run": "2026-12-06 00:00:00 +07",
                "backend": "systemd (daily-streak.timer)",
            }
            daemon_mock.is_paused.return_value = False
            daemon_mock.start.side_effect = AssertionError("daemon.start must never run in pilot")
            daemon_mock.stop.side_effect = AssertionError("daemon.stop must never run in pilot")
            daemon_mock.pause.side_effect = AssertionError("daemon.pause must never run in pilot")
            daemon_mock.resume.side_effect = AssertionError("daemon.resume must never run in pilot")

            pilot = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: cfg,
                daemon_service=daemon_mock,
                sender_factory=sender_mock,
                streak_refresher=refresher_mock,
                systemd_adapter=systemd_mock,
                production_read_only_pilot=True,
            )

            expected_ro_buttons = {
                "menu:dashboard",
                "menu:recipients:1",
                "menu:videos:1",
                "menu:failed",
                "menu:history:1",
                "menu:health",
                "menu:version",
                "menu:help",
            }

            # (1) & (6): Approved read-only commands succeed and read production data; EVEN OWNER gets only 8 read-only buttons!
            for role_uid in (1001, 2001, 3001):  # OWNER, OPERATOR, VIEWER
                st_up = FakeUpdateV2(user_id=role_uid, text="/start")
                asyncio.run(pilot.handle_start(st_up, None))
                self.assertIn("READ-ONLY PILOT", st_up.message.reply_text.call_args[0][0])
                self.assertEqual(_extract_cbs(st_up.message.reply_text.call_args[1]["reply_markup"]), expected_ro_buttons)

                mn_up = FakeUpdateV2(user_id=role_uid, text="/menu")
                asyncio.run(pilot.handle_menu(mn_up, None))
                self.assertEqual(_extract_cbs(mn_up.message.reply_text.call_args[1]["reply_markup"]), expected_ro_buttons)

                hp_up = FakeUpdateV2(user_id=role_uid, text="/help")
                asyncio.run(pilot.handle_help(hp_up, None))
                hp_body = hp_up.message.reply_text.call_args[0][0]
                self.assertIn("PRODUCTION — READ-ONLY PILOT", hp_body)
                self.assertNotIn("/retry @username", hp_body)

                strk_up = FakeUpdateV2(user_id=role_uid, text="/streaks")
                asyncio.run(pilot.handle_streaks(strk_up, None))
                self.assertNotIn("streaks_refresh", _extract_cbs(strk_up.message.reply_text.call_args[1]["reply_markup"]))

            for ro_handler, expected_snippet in (
                (pilot.handle_status, "1/2"),
                (pilot.handle_health, "PRODUCTION — READ-ONLY PILOT"),
                (pilot.handle_version, "v2.4.0rc1"),
                (pilot.handle_next, "Lịch gửi tự động kế tiếp"),
                (pilot.handle_last, "*Thành công:* `1`"),
                (pilot.handle_history, "Thành công: 1"),
                (pilot.handle_recipients, "✅ Đã gửi"),
                (pilot.handle_videos, "VIDEO1"),
                (pilot.handle_failed, "Không ghi nhận"),
            ):
                ro_up = FakeUpdateV2(user_id=1001, text="/ro")
                asyncio.run(ro_handler(ro_up, None))
                self.assertIn(expected_snippet, ro_up.message.reply_text.call_args[0][0])

            # (7): Production pilot health uses production semantics (active timer => HEALTHY, inactive timer => DEGRADED)
            rep_pilot_ok = asyncio.run(pilot.health_checker.check())
            self.assertEqual(rep_pilot_ok.overall_status, "healthy")
            self.assertEqual(rep_pilot_ok.environment_mode, "PRODUCTION — READ-ONLY PILOT")
            systemd_mock.timer_active = False
            rep_pilot_deg = asyncio.run(pilot.health_checker.check())
            self.assertEqual(rep_pilot_deg.overall_status, "degraded")
            systemd_mock.timer_active = True

            # (2), (4), (5): OWNER (1001), OPERATOR (2001), and VIEWER (3001) CANNOT execute ANY mutating/privileged command or callback
            blocked_cmds = [
                (pilot.handle_run, "/run"),
                (pilot.handle_cancel_run, "/cancel-run"),
                (pilot.handle_retry, "/retry @bob"),
                (pilot.handle_pause, "/pause"),
                (pilot.handle_resume, "/resume"),
                (pilot.handle_stop, "/stop"),
                (pilot.handle_scheduler_start, "/scheduler-start"),
                (pilot.handle_scheduler_stop, "/scheduler-stop"),
                (pilot.handle_backup, "/backup"),
                (pilot.handle_logs, "/logs"),
            ]
            for uid in (1001, 2001, 3001):
                for handler_fn, cmd_txt in blocked_cmds:
                    b_up = FakeUpdateV2(user_id=uid, text=cmd_txt)
                    asyncio.run(handler_fn(b_up, None))
                    b_up.message.reply_text.assert_called_once()
                    reply_t = b_up.message.reply_text.call_args[0][0]
                    self.assertTrue("Read-Only Pilot" in reply_t or "Quyền không đủ" in reply_t)

            # Seed confirmation tokens to prove even pre-existing tokens cannot be consumed by OWNER during pilot
            r_tok = pilot.confirmation_manager.create("run", user_id=1001, chat_id="123456789").token
            rt_tok = pilot.confirmation_manager.create("retry", user_id=1001, chat_id="123456789", target="bob").token
            st_tok = pilot.confirmation_manager.create("stop", user_id=1001, chat_id="123456789").token
            bk_tok = pilot.confirmation_manager.create("backup", user_id=1001, chat_id="123456789").token

            blocked_cbs = [
                "streaks_refresh",
                "menu:scheduler",
                "menu:run_preview",
                "menu:logs",
                "menu:logs:1",
                "menu:backup",
                "menu:stop_preview",
                "page:logs:1",
                "scheduler_start",
                "scheduler_pause",
                "scheduler_resume",
                f"run_confirm:{r_tok}",
                f"run_cancel:{r_tok}",
                f"retry_confirm:{rt_tok}",
                f"retry_cancel:{rt_tok}",
                f"stop_confirm:{st_tok}",
                f"stop_cancel:{st_tok}",
                f"backup_confirm:{bk_tok}",
            ]
            for uid in (1001, 2001, 3001):
                for cb_str in blocked_cbs:
                    cb_u = FakeCallbackUpdateV2(user_id=uid, data=cb_str)
                    asyncio.run(pilot.handle_callback(cb_u, None))
                    cb_u.callback_query.answer.assert_called_once()
                    ans_t = cb_u.callback_query.answer.call_args[0][0]
                    self.assertTrue("Read-Only Pilot" in ans_t or "Quyền không đủ" in ans_t)
                    cb_u.callback_query.edit_message_text.assert_not_called()

            # (3): Forged callbacks denied even for OWNER
            for forged in ("menu:forged", "menu:recipients:abc", "page:failed:1", "page:recipients:0", "evil:payload"):
                f_cb = FakeCallbackUpdateV2(user_id=1001, data=forged)
                asyncio.run(pilot.handle_callback(f_cb, None))
                f_cb.callback_query.answer.assert_called_once()
                self.assertIn("không hợp lệ", f_cb.callback_query.answer.call_args[0][0])
                f_cb.callback_query.edit_message_text.assert_not_called()

            # Direct helper guards raise RuntimeError immediately
            with self.assertRaises(RuntimeError):
                asyncio.run(pilot._execute_manual_send("123456789"))
            with self.assertRaises(RuntimeError):
                asyncio.run(pilot._execute_streaks_refresh_direct())

            sender_mock.assert_not_called()
            refresher_mock.assert_not_called()
            systemd_mock.start_timer.assert_not_called()
            systemd_mock.stop_timer.assert_not_called()
            self.assertFalse(PauseStore(data_dir).is_paused())

            # Single-user private chat RBAC schema (matching production config.json without authorized_users)
            single_user_cfg = json.loads(json.dumps(cfg))
            single_user_cfg["telegram"].pop("authorized_users", None)
            single_user_cfg["telegram"]["chat_id"] = "777888999"
            pilot_single = TelegramControllerV2(
                cfg_path,
                config_loader=lambda _: single_user_cfg,
                daemon_service=daemon_mock,
                sender_factory=sender_mock,
                streak_refresher=refresher_mock,
                systemd_adapter=systemd_mock,
                production_read_only_pilot=True,
            )
            # Designated private owner (777888999) gets read-only pilot access, mutating /run blocked, stranger denied
            ok_single = FakeUpdateV2(chat_id="777888999", user_id=777888999, text="/start")
            asyncio.run(pilot_single.handle_start(ok_single, None))
            self.assertEqual(_extract_cbs(ok_single.message.reply_text.call_args[1]["reply_markup"]), expected_ro_buttons)

            blk_single = FakeUpdateV2(chat_id="777888999", user_id=777888999, text="/run")
            asyncio.run(pilot_single.handle_run(blk_single, None))
            self.assertIn("Read-Only Pilot", blk_single.message.reply_text.call_args[0][0])

            stranger = FakeUpdateV2(chat_id="111222333", user_id=111222333, text="/start")
            asyncio.run(pilot_single.handle_start(stranger, None))
            stranger.message.reply_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()
