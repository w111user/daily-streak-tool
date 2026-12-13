"""Comprehensive tests for Dynamic Operator Authentication & Session Management."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock

if "telegram" not in sys.modules:
    sys.modules["telegram"] = MagicMock()
if "telegram.ext" not in sys.modules:
    sys.modules["telegram.ext"] = MagicMock()

from daily_streak.models import DeliveryStatus, RecipientResult, RecipientStatus, RunSummary
from daily_streak.telegram import (
    AuthAuditLogger,
    AuthManager,
    ConfigSessionStore,
    ConfigSessionStoreError,
    HealthChecker,
    LogReader,
    MockSystemdAdapter,
    Role,
    TelegramControllerV2,
    hash_operator_password,
    redact_secrets,
    verify_operator_password,
)


TEST_PASSWORD = "StagingOp!2026#VerySecretPassword"
TEST_PASSWORD_2 = "RotatedOp!2026#AnotherSecretPassword"


class FakeClock:
    """Deterministic controllable UTC clock for timeout and lockout testing."""

    def __init__(self, initial: datetime | None = None) -> None:
        self.current = initial or datetime(2026, 12, 13, 1, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


class FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class FakeChat:
    def __init__(self, chat_id: str | int, chat_type: str = "group") -> None:
        self.id = chat_id
        self.type = chat_type


class FakeMessage:
    def __init__(
        self,
        text: str = "",
        chat_id: str | int = "-100123456789",
        message_id: int = 10,
        *,
        delete_fails: bool = False,
        with_delete: bool = True,
    ) -> None:
        self.text = text
        self.chat_id = chat_id
        self.message_id = message_id
        self.reply_text = AsyncMock()
        if with_delete:
            if delete_fails:
                self.delete = AsyncMock(side_effect=RuntimeError("Missing delete permission"))
            else:
                self.delete = AsyncMock(return_value=True)


class FakeUpdate:
    def __init__(
        self,
        *,
        user_id: int,
        chat_id: str | int,
        chat_type: str = "private",
        text: str = "",
        delete_fails: bool = False,
        with_delete: bool = True,
    ) -> None:
        self.effective_user = FakeUser(user_id)
        self.effective_chat = FakeChat(chat_id, chat_type=chat_type)
        self.message = FakeMessage(
            text=text,
            chat_id=chat_id,
            delete_fails=delete_fails,
            with_delete=with_delete,
        )
        self.callback_query = None


class FakeContext:
    def __init__(self, args: list[str] | None = None) -> None:
        self.args = args or []


class FakeCallbackQuery:
    def __init__(
        self,
        *,
        user_id: int,
        chat_id: str | int,
        chat_type: str = "supergroup",
        data: str = "",
    ) -> None:
        self.from_user = FakeUser(user_id)
        self.data = data
        self.message = FakeMessage(chat_id=chat_id)
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class FakeCallbackUpdate:
    def __init__(
        self,
        *,
        user_id: int,
        chat_id: str | int,
        chat_type: str = "supergroup",
        data: str = "",
    ) -> None:
        self.effective_user = FakeUser(user_id)
        self.effective_chat = FakeChat(chat_id, chat_type=chat_type)
        self.message = None
        self.callback_query = FakeCallbackQuery(
            user_id=user_id,
            chat_id=chat_id,
            chat_type=chat_type,
            data=data,
        )


def _write_auth_config(
    base: Path,
    *,
    chat_id: str = "-100555666777",
    owners: list[int] | None = None,
    operators: list[int] | None = None,
    viewers: list[int] | None = None,
    password: str = TEST_PASSWORD,
    enabled: bool = True,
    idle_timeout_minutes: int = 60,
    absolute_timeout_hours: float = 12,
    warning_before_expiry_minutes: int = 5,
    max_failed_attempts: int = 5,
    lockout_minutes: int = 15,
    staging_isolated: bool = False,
) -> tuple[Path, Path]:
    data_dir = base / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cookie_file = base / "cookies_synthetic.json"
    cookie_file.write_text(json.dumps([{"name": "sessionid", "value": "SYNTHETIC_COOKIE_XYZ"}]), encoding="utf-8")

    if staging_isolated:
        env_file = base / "staging-bot.env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=999999999:SYNTHETIC_STAGING_TOKEN_ABCDEFGH123456\n", encoding="utf-8")
        os.chmod(env_file, 0o600)

    cfg: dict[str, Any] = {
        "data_dir": str(data_dir),
        "cookie_file": str(cookie_file),
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh", "run_on_start": False},
        "custom_extra_field": {"preserve_me": True, "count": 42},
        "recipients": [
            {"name": "Alice", "username": "alice_1", "uid": "1111111111", "recipient_uid": "1111111111", "enabled": True},
        ],
        "videos": ["https://vt.tiktok.com/VIDEO1/"],
        "telegram": {
            "enabled": False if staging_isolated else True,
            "bot_token": "999999999:SYNTHETIC_TEST_TOKEN_ABCDEFGH123456",
            "chat_id": chat_id,
            "commands_enabled": True,
            "authorized_users": {
                "owners": owners if owners is not None else [1001],
                "operators": operators if operators is not None else [],
                "viewers": viewers if viewers is not None else [],
            },
            "operator_auth": {
                "enabled": enabled,
                "password_hash": hash_operator_password(password),
                "session_policy": {
                    "idle_timeout_minutes": idle_timeout_minutes,
                    "absolute_timeout_hours": absolute_timeout_hours,
                    "warning_before_expiry_minutes": warning_before_expiry_minutes,
                },
                "max_failed_attempts": max_failed_attempts,
                "lockout_minutes": lockout_minutes,
                "sessions": {},
            },
        },
    }
    cfg_path = base / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    return cfg_path, data_dir


class DynamicOperatorAuthTests(unittest.TestCase):
    def test_argon2id_hashing_salted_and_secret_redaction(self) -> None:
        h1 = hash_operator_password(TEST_PASSWORD)
        h2 = hash_operator_password(TEST_PASSWORD)
        self.assertTrue(h1.startswith("$argon2id$"))
        self.assertNotEqual(h1, h2)
        self.assertTrue(verify_operator_password(h1, TEST_PASSWORD))
        self.assertFalse(verify_operator_password(h1, "wrong-password"))
        self.assertFalse(verify_operator_password("$bcrypt$invalid", TEST_PASSWORD))

        with self.assertRaises(ValueError):
            hash_operator_password("   ")

        redacted = redact_secrets(f"password_hash={h1} password=MyPlainPassword123")
        self.assertNotIn(h1, redacted)
        self.assertNotIn("MyPlainPassword123", redacted)
        self.assertIn("[REDACTED_PASSWORD_HASH]", redacted)
        self.assertIn("[REDACTED_PASSWORD]", redacted)

    def test_private_chat_login_success_and_honest_message_deletion(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, data_dir = _write_auth_config(Path(tmp))
            controller = TelegramControllerV2(
                cfg_path,
                now_provider=clock,
                systemd_adapter=MockSystemdAdapter(),
                start_onboarding_only=True,
            )

            # Group member starts as VIEWER
            self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)

            # Login via private chat succeeds and deletes message
            up_ok = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}")
            asyncio.run(controller.handle_login(up_ok, FakeContext([TEST_PASSWORD])))
            up_ok.message.delete.assert_awaited_once()
            reply = up_ok.message.reply_text.call_args[0][0]
            self.assertIn("Xác thực Operator thành công", reply)
            self.assertIn("Đã xóa tự động", reply)
            self.assertNotIn(TEST_PASSWORD, reply)
            self.assertNotIn("$argon2id$", reply)

            # Now holds Role.OPERATOR in both configured group and private chat
            self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.OPERATOR)
            self.assertEqual(controller.auth_manager.get_role(4001, 4001, chat_type="private"), Role.OPERATOR)

            # Session persisted in config.json with restrictive 0600 mode
            mode = os.stat(cfg_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("4001", saved["telegram"]["operator_auth"]["sessions"])
            sess = saved["telegram"]["operator_auth"]["sessions"]["4001"]
            self.assertEqual(sess["user_id"], 4001)
            self.assertEqual(sess["role"], "OPERATOR")
            self.assertNotIn(TEST_PASSWORD, json.dumps(saved))
            # Custom unrelated field preserved
            self.assertEqual(saved["custom_extra_field"], {"preserve_me": True, "count": 42})

            # Failed deletion must NOT claim deletion succeeded
            up_nodel = FakeUpdate(
                user_id=4002,
                chat_id=4002,
                chat_type="private",
                text=f"/login {TEST_PASSWORD}",
                delete_fails=True,
            )
            asyncio.run(controller.handle_login(up_nodel, FakeContext([TEST_PASSWORD])))
            reply_nodel = up_nodel.message.reply_text.call_args[0][0]
            self.assertIn("Chưa thể xác nhận xóa", reply_nodel)
            self.assertNotIn("Đã xóa tự động", reply_nodel)

            # delete() returning literal False without raising also must NOT claim deletion succeeded
            up_ret_false = FakeUpdate(user_id=4003, chat_id=4003, chat_type="private", text=f"/login {TEST_PASSWORD}")
            up_ret_false.message.delete = AsyncMock(return_value=False)
            asyncio.run(controller.handle_login(up_ret_false, FakeContext([TEST_PASSWORD])))
            reply_false = up_ret_false.message.reply_text.call_args[0][0]
            self.assertIn("Chưa thể xác nhận xóa", reply_false)
            self.assertNotIn("Đã xóa tự động", reply_false)

    def test_group_password_submission_rejected_and_incorrect_password_generic(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, data_dir = _write_auth_config(Path(tmp))
            controller = TelegramControllerV2(
                cfg_path,
                now_provider=clock,
                systemd_adapter=MockSystemdAdapter(),
                start_onboarding_only=True,
            )

            # Group chat /login must be rejected even with the correct password
            up_group = FakeUpdate(
                user_id=4001,
                chat_id="-100555666777",
                chat_type="supergroup",
                text=f"/login {TEST_PASSWORD}",
            )
            asyncio.run(controller.handle_login(up_group, FakeContext([TEST_PASSWORD])))
            up_group.message.delete.assert_awaited_once()
            self.assertIn("chat riêng (DM)", up_group.message.reply_text.call_args[0][0])
            self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)

            # Incorrect password gives same generic response for Owner and non-Owner (no role oracle)
            up_bad_non_owner = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text="/login badpass")
            up_bad_owner = FakeUpdate(user_id=1001, chat_id=1001, chat_type="private", text="/login badpass")
            asyncio.run(controller.handle_login(up_bad_non_owner, FakeContext(["badpass"])))
            asyncio.run(controller.handle_login(up_bad_owner, FakeContext(["badpass"])))
            self.assertEqual(
                up_bad_non_owner.message.reply_text.call_args[0][0],
                up_bad_owner.message.reply_text.call_args[0][0],
            )
            self.assertNotIn("Owner", up_bad_owner.message.reply_text.call_args[0][0])

            # Unlisted user submitting WRONG password in DM remains UNAUTHORIZED and gets generic error
            cfg_priv, _ = _write_auth_config(Path(tmp) / "priv", chat_id="3001", owners=[], viewers=[3001])
            ctrl_priv = TelegramControllerV2(cfg_priv, now_provider=clock, systemd_adapter=MockSystemdAdapter())
            outsider_bad = FakeUpdate(user_id=999999, chat_id=999999, chat_type="private", text="/login wrong_pw")
            asyncio.run(ctrl_priv.handle_login(outsider_bad, FakeContext(["wrong_pw"])))
            self.assertIn("Xác thực thất bại", outsider_bad.message.reply_text.call_args[0][0])
            self.assertEqual(ctrl_priv.auth_manager.get_role(999999, 999999, chat_type="private"), Role.UNAUTHORIZED)
            self.assertEqual(ctrl_priv.auth_manager.get_role(999999, "3001"), Role.UNAUTHORIZED)

    def test_rate_limiting_lockout_persists_across_restart_and_recovers(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, _ = _write_auth_config(Path(tmp), max_failed_attempts=5, lockout_minutes=15)
            ctrl1 = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())

            for idx in range(4):
                up = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text="/login wrong")
                asyncio.run(ctrl1.handle_login(up, FakeContext(["wrong"])))
                self.assertIn("Xác thực thất bại", up.message.reply_text.call_args[0][0])
                clock.advance(seconds=5)

            # 5th failure triggers lockout
            up5 = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text="/login wrong")
            asyncio.run(ctrl1.handle_login(up5, FakeContext(["wrong"])))
            self.assertIn("Tạm khóa xác thực", up5.message.reply_text.call_args[0][0])

            # Simulate controller restart: lockout persists and blocks even the CORRECT password
            ctrl2 = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())
            clock.advance(minutes=10)
            up_locked = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}")
            asyncio.run(ctrl2.handle_login(up_locked, FakeContext([TEST_PASSWORD])))
            self.assertIn("Tạm khóa xác thực", up_locked.message.reply_text.call_args[0][0])
            self.assertEqual(ctrl2.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)

            # After 15-minute lockout elapses, valid password succeeds
            clock.advance(minutes=6)
            up_unlocked = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}")
            asyncio.run(ctrl2.handle_login(up_unlocked, FakeContext([TEST_PASSWORD])))
            self.assertIn("Xác thực Operator thành công", up_unlocked.message.reply_text.call_args[0][0])
            self.assertEqual(ctrl2.auth_manager.get_role(4001, "-100555666777"), Role.OPERATOR)

    def test_idle_timeout_absolute_timeout_renewal_and_non_renewal_rules(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, data_dir = _write_auth_config(
                Path(tmp),
                idle_timeout_minutes=60,
                absolute_timeout_hours=3,
                warning_before_expiry_minutes=5,
            )
            controller = TelegramControllerV2(
                cfg_path,
                now_provider=clock,
                systemd_adapter=MockSystemdAdapter(),
                start_onboarding_only=True,
            )

            # Login at T=0
            up_login = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}")
            asyncio.run(controller.handle_login(up_login, FakeContext([TEST_PASSWORD])))
            s0 = controller.session_store.get_session_status(4001, touch=False)
            self.assertTrue(s0.active)
            abs_deadline = s0.absolute_expires_at
            idle_before = s0.idle_expires_at

            # 1. Calling /session does NOT refresh idle_expires_at
            clock.advance(minutes=20)
            up_sess = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text="/session")
            asyncio.run(controller.handle_session(up_sess, None))
            sess_reply = up_sess.message.reply_text.call_args[0][0]
            self.assertIn("OPERATOR", sess_reply)
            self.assertIn("40 phút", sess_reply)
            s_after_session_cmd = controller.session_store.get_session_status(4001, touch=False)
            self.assertEqual(s_after_session_cmd.idle_expires_at, idle_before)

            # 2. Unauthorized command (/stop requires OWNER) must NOT refresh idle_expires_at
            up_unauth_cmd = FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text="/stop")
            asyncio.run(controller.handle_stop(up_unauth_cmd, None))
            self.assertIn("Quyền không đủ", up_unauth_cmd.message.reply_text.call_args[0][0])
            s_after_denied = controller.session_store.get_session_status(4001, touch=False)
            self.assertEqual(s_after_denied.idle_expires_at, idle_before)

            # 3. Failed / forged / noop callbacks must NOT refresh idle_expires_at
            retry_tok = controller.confirmation_manager.create("retry", user_id=1001, chat_id="-100555666777", target="alice_1").token
            stop_tok = controller.confirmation_manager.create("stop", user_id=1001, chat_id="-100555666777").token
            for bad_cb in (
                "noop",
                "arbitrary_forged_cb",
                "menu:backup",
                "run_confirm:forged_token",
                "retry_cancel:forged_token",
                f"retry_cancel:{retry_tok}",
            ):
                cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data=bad_cb)
                asyncio.run(controller.handle_callback(cb, None))
                cb.callback_query.edit_message_text.assert_not_called()
            s_after_bad_cb = controller.session_store.get_session_status(4001, touch=False)
            self.assertEqual(s_after_bad_cb.idle_expires_at, idle_before)

            # Owner cross-user / forged stop_cancel also must be rejected without editing
            for bad_stop_cb in ("stop_cancel:forged", f"stop_cancel:{stop_tok}"):
                target_uid = 1002 if bad_stop_cb == f"stop_cancel:{stop_tok}" else 1001
                scb = FakeCallbackUpdate(user_id=target_uid, chat_id="-100555666777", data=bad_stop_cb)
                asyncio.run(controller.handle_callback(scb, None))
                self.assertTrue(scb.callback_query.answer.call_args[1].get("show_alert"))
                scb.callback_query.edit_message_text.assert_not_called()

            # 4. Simulated background heartbeat file update does NOT refresh sessions
            hb_path = data_dir / "telegram-heartbeat.json"
            hb_path.write_text(json.dumps({"pid": os.getpid(), "timestamp": clock().isoformat()}), encoding="utf-8")
            self.assertEqual(controller.session_store.get_session_status(4001, touch=False).idle_expires_at, idle_before)

            # 5. Valid authorized OPERATOR action (/logs) DOES renew idle_expires_at, without moving absolute_expires_at
            up_logs = FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text="/logs")
            asyncio.run(controller.handle_logs(up_logs, None))
            s_renewed = controller.session_store.get_session_status(4001, touch=False)
            self.assertGreater(s_renewed.idle_expires_at, idle_before)
            self.assertEqual(s_renewed.absolute_expires_at, abs_deadline)

            # 6. Idle timeout triggers revocation once 60 minutes pass without valid activity
            clock.advance(minutes=61)
            self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)
            up_run_expired = FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text="/run")
            asyncio.run(controller.handle_run(up_run_expired, None))
            self.assertIn("Quyền không đủ", up_run_expired.message.reply_text.call_args[0][0])

            # 7. Re-login and verify absolute timeout applies even with continuous activity every 30 min
            up_relogin = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}")
            asyncio.run(controller.handle_login(up_relogin, FakeContext([TEST_PASSWORD])))
            for _ in range(5):  # 5 * 30 = 150 min < 180 min (3 hours)
                clock.advance(minutes=30)
                up_act = FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text="/failed")
                asyncio.run(controller.handle_failed(up_act, None))
                self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.OPERATOR)
            # Check expiring_soon flag at 176 min (4 min left < 5 min warning threshold)
            clock.advance(minutes=26)
            s_warn = controller.session_store.get_session_status(4001, touch=False)
            self.assertTrue(s_warn.active)
            self.assertTrue(s_warn.expiring_soon)
            # Advance past 3h absolute timeout -> immediately revoked
            clock.advance(minutes=5)
            self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)

    def test_restart_persistence_logout_and_password_hash_rotation(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, _ = _write_auth_config(Path(tmp), idle_timeout_minutes=60, absolute_timeout_hours=12)
            ctrl1 = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())

            asyncio.run(ctrl1.handle_login(
                FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                FakeContext([TEST_PASSWORD]),
            ))
            s1 = ctrl1.session_store.get_session_status(4001, touch=False)

            # Advance 25m and instantiate a brand-new controller (simulating service restart)
            clock.advance(minutes=25)
            ctrl2 = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())
            s2 = ctrl2.session_store.get_session_status(4001, touch=False)
            self.assertTrue(s2.active)
            # Restart must NOT reset idle or absolute expiration timestamps
            self.assertEqual(s2.idle_expires_at, s1.idle_expires_at)
            self.assertEqual(s2.absolute_expires_at, s1.absolute_expires_at)
            self.assertLessEqual(s2.remaining_idle_seconds, 35 * 60)

            # Password hash rotation immediately invalidates all sessions
            rotated = ctrl2.session_store.set_password_hash(hash_operator_password(TEST_PASSWORD_2))
            self.assertEqual(rotated, 1)
            self.assertEqual(ctrl2.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)

            # Re-login with rotated password, then test explicit /logout revocation
            asyncio.run(ctrl2.handle_login(
                FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD_2}"),
                FakeContext([TEST_PASSWORD_2]),
            ))
            self.assertEqual(ctrl2.auth_manager.get_role(4001, "-100555666777"), Role.OPERATOR)
            up_logout = FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text="/logout")
            asyncio.run(ctrl2.handle_logout(up_logout, None))
            self.assertIn("Đã thu hồi phiên Operator", up_logout.message.reply_text.call_args[0][0])
            self.assertEqual(ctrl2.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)

    def test_concurrent_logins_and_concurrent_config_updates_preserve_data(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, _ = _write_auth_config(Path(tmp))
            store = ConfigSessionStore(cfg_path, now_provider=clock)

            # Concurrent logins across 8 threads for same user + additional user
            def _do_login(uid: int) -> bool:
                return store.authenticate(uid, TEST_PASSWORD).success

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(_do_login, [4001, 4001, 4001, 4002, 4001, 4002, 4001, 4002]))
            self.assertTrue(all(results))

            cfg_after = store.load_validated_config()
            sessions = cfg_after["telegram"]["operator_auth"]["sessions"]
            self.assertEqual(set(sessions.keys()), {"4001", "4002"})
            self.assertEqual(cfg_after["custom_extra_field"], {"preserve_me": True, "count": 42})
            self.assertEqual(len(cfg_after["recipients"]), 1)

            # Also test concurrent asyncio.gather on TelegramControllerV2.handle_login
            controller = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())

            async def _gather_logins() -> None:
                updates = [
                    FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}")
                    for _ in range(4)
                ]
                await asyncio.gather(*(controller.handle_login(u, FakeContext([TEST_PASSWORD])) for u in updates))

            asyncio.run(_gather_logins())
            self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.OPERATOR)

    def test_config_corruption_fails_closed_without_truncating_or_overwriting(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, _ = _write_auth_config(Path(tmp))
            controller = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())

            # Corrupt JSON on disk
            corrupt_payload = "{ corrupt json !!!"
            cfg_path.write_text(corrupt_payload, encoding="utf-8")

            with self.assertRaises(ConfigSessionStoreError):
                controller.session_store.load_validated_config()

            # AuthManager fails closed to UNAUTHORIZED even for configured Owner
            self.assertEqual(controller.auth_manager.get_role(1001, "-100555666777"), Role.UNAUTHORIZED)
            # Corrupt file was NOT overwritten with defaults
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), corrupt_payload)

            # Invalid schema (e.g. non-Argon2 hash when enabled=True) also fails closed
            cfg_path2, _ = _write_auth_config(Path(tmp) / "badschema")
            bad = json.loads(cfg_path2.read_text(encoding="utf-8"))
            bad["telegram"]["operator_auth"]["password_hash"] = "plaintext-not-argon2"
            cfg_path2.write_text(json.dumps(bad), encoding="utf-8")
            store2 = ConfigSessionStore(cfg_path2, now_provider=clock)
            with self.assertRaises(ConfigSessionStoreError):
                store2.load_validated_config()
            auth2 = AuthManager(bad, session_store=store2)
            self.assertEqual(auth2.get_role(1001, "-100555666777"), Role.UNAUTHORIZED)

    def test_owner_precedence_and_operator_cannot_access_owner_actions(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, data_dir = _write_auth_config(Path(tmp), owners=[1001])
            controller = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())

            # Owner 1001 does NOT require an Operator session
            self.assertEqual(controller.auth_manager.get_role(1001, "-100555666777"), Role.OWNER)
            self.assertFalse(controller.session_store.get_session_status(1001).active)

            # Even if Owner logs in as Operator and then logs out or expires, Owner retains Role.OWNER
            asyncio.run(controller.handle_login(
                FakeUpdate(user_id=1001, chat_id=1001, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                FakeContext([TEST_PASSWORD]),
            ))
            self.assertEqual(controller.auth_manager.get_role(1001, "-100555666777"), Role.OWNER)
            asyncio.run(controller.handle_logout(
                FakeUpdate(user_id=1001, chat_id=1001, chat_type="private", text="/logout"),
                None,
            ))
            self.assertEqual(controller.auth_manager.get_role(1001, "-100555666777"), Role.OWNER)

            # User 4001 logs in as OPERATOR
            asyncio.run(controller.handle_login(
                FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                FakeContext([TEST_PASSWORD]),
            ))
            self.assertEqual(controller.auth_manager.get_role(4001, "-100555666777"), Role.OPERATOR)

            # Operator cannot access Owner-only actions (/stop, /scheduler-stop, /backup)
            for cmd_fn, txt in (
                (controller.handle_stop, "/stop"),
                (controller.handle_scheduler_stop, "/scheduler-stop"),
                (controller.handle_backup, "/backup"),
            ):
                up = FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text=txt)
                asyncio.run(cmd_fn(up, None))
                self.assertIn("Quyền không đủ", up.message.reply_text.call_args[0][0])

            for owner_cb in ("menu:stop_preview", "stop_confirm:abc", "menu:backup", "backup_confirm:abc"):
                cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data=owner_cb)
                asyncio.run(controller.handle_callback(cb, None))
                self.assertIn("Quyền không đủ", cb.callback_query.answer.call_args[0][0])

            # Ensure Owner allowlist update triggers owner_auth_change audit log
            cfg_now = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_now["telegram"]["authorized_users"]["owners"] = [1001, 1002]
            cfg_path.write_text(json.dumps(cfg_now, indent=2), encoding="utf-8")
            self.assertEqual(controller.auth_manager.get_role(1002, "-100555666777"), Role.OWNER)
            audit_entries = controller.auth_audit_logger.read_entries()
            self.assertTrue(any(e["action"] == "owner_auth_change" for e in audit_entries))

    def test_pre_side_effect_revalidation_and_inflight_sender_protection(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, _ = _write_auth_config(Path(tmp), idle_timeout_minutes=10, absolute_timeout_hours=1)

            async def _scenario() -> None:
                send_started = asyncio.Event()
                allow_finish = asyncio.Event()

                class SlowSender:
                    async def send_daily_links(self, **kwargs: Any) -> RunSummary:
                        send_started.set()
                        await allow_finish.wait()
                        return RunSummary(
                            started_at=clock(),
                            finished_at=clock(),
                            results=[
                                RecipientResult(
                                    recipient_name="Alice",
                                    username="alice_1",
                                    selected_video="https://vt.tiktok.com/VIDEO1/",
                                    status=RecipientStatus.SUCCESS,
                                    attempts=1,
                                    delivery_status=DeliveryStatus.VERIFIED,
                                    recipient_uid="1111111111",
                                    send_action_reached=True,
                                )
                            ],
                        )

                ctrl = TelegramControllerV2(
                    cfg_path,
                    now_provider=clock,
                    systemd_adapter=MockSystemdAdapter(),
                    sender_factory=lambda *args, **kwargs: SlowSender(),
                )
                ctrl._send_telegram_message = AsyncMock()

                # Login as 4001 and generate /run confirmation
                await ctrl.handle_login(
                    FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                    FakeContext([TEST_PASSWORD]),
                )
                await ctrl.handle_run(
                    FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text="/run"),
                    None,
                )
                token = list(ctrl._confirmations.keys())[0]

                # Cross-user confirmation rejected
                await ctrl.handle_login(
                    FakeUpdate(user_id=4002, chat_id=4002, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                    FakeContext([TEST_PASSWORD]),
                )
                cross_cb = FakeCallbackUpdate(user_id=4002, chat_id="-100555666777", data=f"run_confirm:{token}")
                await ctrl.handle_callback(cross_cb, None)
                self.assertIn("Chỉ người khởi tạo", cross_cb.callback_query.answer.call_args[0][0])

                # Expire 4001's Operator session AFTER preview -> confirmation callback MUST be rejected!
                clock.advance(minutes=11)
                expired_cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data=f"run_confirm:{token}")
                await ctrl.handle_callback(expired_cb, None)
                self.assertIn("Quyền không đủ", expired_cb.callback_query.answer.call_args[0][0])
                self.assertFalse(send_started.is_set())

                # Re-login 4001, create new /run, confirm, and allow sender to start
                await ctrl.handle_login(
                    FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                    FakeContext([TEST_PASSWORD]),
                )
                await ctrl.handle_run(
                    FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text="/run"),
                    None,
                )
                token2 = list(ctrl._confirmations.keys())[-1]
                valid_cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data=f"run_confirm:{token2}")
                await ctrl.handle_callback(valid_cb, None)

                # Replay of same consumed token must be rejected
                replay_cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data=f"run_confirm:{token2}")
                await ctrl.handle_callback(replay_cb, None)
                self.assertTrue(replay_cb.callback_query.answer.call_args[1].get("show_alert"))

                await asyncio.wait_for(send_started.wait(), timeout=2.0)

                # Session expires MID-SEND -> must NOT interrupt already-running sender execution!
                clock.advance(minutes=15)
                self.assertEqual(ctrl.auth_manager.get_role(4001, "-100555666777"), Role.VIEWER)
                allow_finish.set()

                # Wait briefly for background send task completion notification
                for _ in range(50):
                    if ctrl._send_telegram_message.await_count > 0:
                        break
                    await asyncio.sleep(0.02)
                self.assertGreater(ctrl._send_telegram_message.await_count, 0)
                final_msg = ctrl._send_telegram_message.call_args.kwargs["text"]
                self.assertIn("Thành công: `1`", final_msg)

            asyncio.run(_scenario())

    def test_audit_log_completeness_and_zero_secret_leakage_across_views(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, data_dir = _write_auth_config(Path(tmp), staging_isolated=True, owners=[], viewers=[3001], chat_id="3001")

            controller = TelegramControllerV2(
                cfg_path,
                now_provider=clock,
                systemd_adapter=MockSystemdAdapter(timer_active=False, timer_enabled=False, service_active=False),
                start_onboarding_only=True,
                staging_read_only=True,
            )

            # Check Staging HealthChecker compatibility with operator_auth present
            health_text, _ = asyncio.run(controller.router.render_health())
            self.assertIn("STAGING — READ ONLY", health_text)
            self.assertIn("HEALTHY", health_text)
            self.assertNotIn("$argon2id$", health_text)
            self.assertNotIn(TEST_PASSWORD, health_text)

            dash_text, _ = asyncio.run(controller.router.render_dashboard())
            self.assertNotIn("$argon2id$", dash_text)
            self.assertNotIn(TEST_PASSWORD, dash_text)

            # Audit log contains structured metadata and NEVER exposes plaintext password, hash, token, or cookies
            controller.auth_audit_logger.record(
                "login_failure",
                user_id=3001,
                outcome="failure",
                details={
                    "password": TEST_PASSWORD,
                    "password_hash": "$argon2id$v=19$m=65536,t=3,p=4$fake$hash",
                    "token": "999999999:SYNTHETIC_STAGING_TOKEN_ABCDEFGH123456",
                    "cookie": "sessionid=SYNTHETIC_COOKIE_XYZ",
                },
            )
            audit_raw = (data_dir / "telegram-auth-audit.jsonl").read_text(encoding="utf-8")
            self.assertNotIn(TEST_PASSWORD, audit_raw)
            self.assertNotIn("$argon2id$", audit_raw)
            self.assertNotIn("SYNTHETIC_STAGING_TOKEN", audit_raw)
            self.assertNotIn("SYNTHETIC_COOKIE_XYZ", audit_raw)
            mode = os.stat(data_dir / "telegram-auth-audit.jsonl").st_mode & 0o777
            self.assertEqual(mode, 0o600)

            # LogReader also redacts Argon2 hashes and password fields
            log_file = Path(tmp) / "daily-streak.log"
            log_file.write_text("INFO debug password_hash=$argon2id$v=19$m=65536$abc$def password=SuperSecret\n", encoding="utf-8")
            tail = LogReader(log_file).read_tail(limit=5)
            self.assertEqual(len(tail), 1)
            self.assertNotIn("$argon2id$", tail[0])
            self.assertNotIn("SuperSecret", tail[0])

    def test_background_polling_and_heartbeat_loop_never_refresh_session(self) -> None:
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            cfg_path, data_dir = _write_auth_config(Path(tmp), idle_timeout_minutes=60)
            ctrl = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())

            asyncio.run(ctrl.handle_login(
                FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                FakeContext([TEST_PASSWORD]),
            ))
            before = ctrl.session_store.get_session_status(4001, touch=False)

            fake_app = MagicMock()
            fake_app.initialize = AsyncMock()
            fake_app.start = AsyncMock()
            fake_app.stop = AsyncMock()
            fake_app.shutdown = AsyncMock()
            fake_app.updater = MagicMock()
            fake_app.updater.running = True
            fake_app.updater.start_polling = AsyncMock()
            fake_app.updater.stop = AsyncMock()
            ctrl.build_application = MagicMock(return_value=fake_app)

            async def _run_brief_polling() -> None:
                clock.advance(minutes=15)
                stop_ev = asyncio.Event()

                async def _stop_soon() -> None:
                    await asyncio.sleep(0.05)
                    stop_ev.set()

                await asyncio.gather(
                    ctrl.run_forever(stop_event=stop_ev),
                    _stop_soon(),
                )

            asyncio.run(_run_brief_polling())
            self.assertTrue((data_dir / "telegram-heartbeat.json").is_file())
            after = ctrl.session_store.get_session_status(4001, touch=False)
            self.assertEqual(after.last_activity_at, before.last_activity_at)
            self.assertEqual(after.idle_expires_at, before.idle_expires_at)

    def test_open_password_based_operator_registration_and_chat_scoping(self) -> None:
        """Task 2: Any unlisted user knowing shared password obtains OPERATOR in configured chat only."""
        with TemporaryDirectory() as tmp:
            clock = FakeClock()
            # Explicit allowlist contains only owner 1001 and viewer 3001; user 888001 is absent everywhere
            cfg_path, _ = _write_auth_config(
                Path(tmp),
                chat_id="-100777888999",
                owners=[1001],
                operators=[],
                viewers=[3001],
                idle_timeout_minutes=30,
                absolute_timeout_hours=6,
            )
            ctrl = TelegramControllerV2(cfg_path, now_provider=clock, systemd_adapter=MockSystemdAdapter())

            # Before login: 888001 is absent from all allowlists -> UNAUTHORIZED everywhere
            self.assertEqual(ctrl.auth_manager.get_role(888001, "-100777888999"), Role.UNAUTHORIZED)
            self.assertEqual(ctrl.auth_manager.get_role(888001, 888001, chat_type="private"), Role.UNAUTHORIZED)

            # 1 & 2. Incorrect password rejected; correct password succeeds for unlisted user 888001
            bad_up = FakeUpdate(user_id=888001, chat_id=888001, chat_type="private", text="/login nope")
            asyncio.run(ctrl.handle_login(bad_up, FakeContext(["nope"])))
            self.assertIn("Xác thực thất bại", bad_up.message.reply_text.call_args[0][0])
            self.assertEqual(ctrl.auth_manager.get_role(888001, "-100777888999"), Role.UNAUTHORIZED)

            ok_up = FakeUpdate(user_id=888001, chat_id=888001, chat_type="private", text=f"/login {TEST_PASSWORD}")
            asyncio.run(ctrl.handle_login(ok_up, FakeContext([TEST_PASSWORD])))
            self.assertIn("Xác thực Operator thành công", ok_up.message.reply_text.call_args[0][0])

            # 3. Valid session grants OPERATOR in the configured operational group and own private DM
            self.assertEqual(ctrl.auth_manager.get_role(888001, "-100777888999"), Role.OPERATOR)
            self.assertEqual(ctrl.auth_manager.get_role(888001, 888001, chat_type="private"), Role.OPERATOR)

            # 6. Authenticated user CANNOT access unrelated chat scopes
            self.assertEqual(ctrl.auth_manager.get_role(888001, "-100999999999"), Role.UNAUTHORIZED)
            self.assertEqual(ctrl.auth_manager.get_role(888001, 555555, chat_type="private"), Role.UNAUTHORIZED)
            self.assertEqual(ctrl.auth_manager.get_role(888001, 555555), Role.UNAUTHORIZED)

            # 5. Owner stays completely independent and never needs or loses OWNER via Operator sessions
            self.assertEqual(ctrl.auth_manager.get_role(1001, "-100777888999"), Role.OWNER)
            saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_cfg["telegram"]["authorized_users"]["owners"], [1001])
            self.assertNotIn(888001, saved_cfg["telegram"]["authorized_users"]["owners"])
            self.assertNotIn(888001, saved_cfg["telegram"]["authorized_users"]["operators"])

            # 4. Expired session returns unlisted user to original role (UNAUTHORIZED here; VIEWER in open group)
            clock.advance(minutes=31)
            self.assertEqual(ctrl.auth_manager.get_role(888001, "-100777888999"), Role.UNAUTHORIZED)

            # Open group without viewers allowlist: unlisted group member 888002 reverts to VIEWER
            cfg_open, _ = _write_auth_config(Path(tmp) / "open", chat_id="-100777888000", owners=[1001], viewers=[])
            ctrl_open = TelegramControllerV2(cfg_open, now_provider=clock, systemd_adapter=MockSystemdAdapter())
            self.assertEqual(ctrl_open.auth_manager.get_role(888002, "-100777888000"), Role.VIEWER)
            asyncio.run(ctrl_open.handle_login(
                FakeUpdate(user_id=888002, chat_id=888002, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                FakeContext([TEST_PASSWORD]),
            ))
            self.assertEqual(ctrl_open.auth_manager.get_role(888002, "-100777888000"), Role.OPERATOR)
            clock.advance(minutes=65)
            self.assertEqual(ctrl_open.auth_manager.get_role(888002, "-100777888000"), Role.VIEWER)

    def test_restored_rbac_matrix_commands_and_callbacks_separately(self) -> None:
        """Task 3: Explicitly verify VIEWER, OPERATOR, and OWNER permissions across commands and callbacks."""
        from unittest.mock import patch
        import daily_streak.telegram.keyboards as kb_mod

        class _Btn:
            def __init__(self, text: str, callback_data: str = "") -> None:
                self.text = text
                self.callback_data = callback_data

        class _Markup:
            def __init__(self, inline_keyboard: list[list[Any]]) -> None:
                self.inline_keyboard = inline_keyboard

        with (
            TemporaryDirectory() as tmp,
            patch.object(kb_mod, "InlineKeyboardButton", _Btn),
            patch.object(kb_mod, "InlineKeyboardMarkup", _Markup),
        ):
            clock = FakeClock()
            cfg_path, data_dir = _write_auth_config(
                Path(tmp),
                chat_id="-100555666777",
                owners=[1001],
                viewers=[3001],
            )
            systemd_mock = MockSystemdAdapter(timer_active=True, timer_enabled=True)
            ctrl = TelegramControllerV2(
                cfg_path,
                now_provider=clock,
                systemd_adapter=systemd_mock,
                start_onboarding_only=True,
            )

            def _cbs(markup: Any) -> set[str]:
                return {btn.callback_data for row in markup.inline_keyboard for btn in row}

            # Log in 4001 as dynamic OPERATOR
            asyncio.run(ctrl.handle_login(
                FakeUpdate(user_id=4001, chat_id=4001, chat_type="private", text=f"/login {TEST_PASSWORD}"),
                FakeContext([TEST_PASSWORD]),
            ))

            # --- VIEWER (3001) ---
            # Commands: /failed allowed; /run, /retry, /pause, /resume, /scheduler-start, /logs, /stop, /backup denied
            v_failed = FakeUpdate(user_id=3001, chat_id="-100555666777", chat_type="supergroup", text="/failed")
            asyncio.run(ctrl.handle_failed(v_failed, None))
            self.assertNotIn("Quyền không đủ", v_failed.message.reply_text.call_args[0][0])

            for cmd_fn, txt in (
                (ctrl.handle_run, "/run"),
                (ctrl.handle_retry, "/retry @alice_1"),
                (ctrl.handle_pause, "/pause"),
                (ctrl.handle_resume, "/resume"),
                (ctrl.handle_scheduler_start, "/scheduler-start"),
                (ctrl.handle_logs, "/logs"),
                (ctrl.handle_stop, "/stop"),
                (ctrl.handle_backup, "/backup"),
            ):
                up = FakeUpdate(user_id=3001, chat_id="-100555666777", chat_type="supergroup", text=txt)
                asyncio.run(cmd_fn(up, None))
                self.assertIn("Quyền không đủ", up.message.reply_text.call_args[0][0], txt)

            # Callbacks: menu:failed allowed; privileged callbacks denied
            v_cb_failed = FakeCallbackUpdate(user_id=3001, chat_id="-100555666777", data="menu:failed")
            asyncio.run(ctrl.handle_callback(v_cb_failed, None))
            v_cb_failed.callback_query.edit_message_text.assert_awaited()

            for cb_str in (
                "menu:run_preview",
                "menu:scheduler",
                "menu:logs:1",
                "menu:backup",
                "menu:stop_preview",
                "scheduler_pause",
                "scheduler_resume",
                "scheduler_start",
                "streaks_refresh",
                "run_confirm:x",
                "retry_confirm:x",
                "stop_confirm:x",
                "backup_confirm:x",
            ):
                cb = FakeCallbackUpdate(user_id=3001, chat_id="-100555666777", data=cb_str)
                asyncio.run(ctrl.handle_callback(cb, None))
                self.assertIn("Quyền không đủ", cb.callback_query.answer.call_args[0][0], cb_str)

            # --- OPERATOR (4001) ---
            # Commands: /run, /retry, /pause, /resume, /scheduler-start, /logs allowed; /stop, /scheduler-stop, /backup denied
            for cmd_fn, txt, expected in (
                (ctrl.handle_run, "/run", "Xác nhận khởi chạy"),
                (ctrl.handle_pause, "/pause", "tạm dừng"),
                (ctrl.handle_resume, "/resume", "tiếp tục"),
                (ctrl.handle_scheduler_start, "/scheduler-start", "timer"),
                (ctrl.handle_retry, "/retry @alice_1", "Không tìm thấy"),  # passes RBAC, rejected safely by retry invariants
                (ctrl.handle_logs, "/logs", "Nhật ký"),
            ):
                up = FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text=txt)
                asyncio.run(cmd_fn(up, None))
                reply = up.message.reply_text.call_args[0][0]
                self.assertNotIn("Quyền không đủ", reply, txt)
                self.assertIn(expected, reply, txt)

            for cmd_fn, txt in (
                (ctrl.handle_stop, "/stop"),
                (ctrl.handle_scheduler_stop, "/scheduler-stop"),
                (ctrl.handle_backup, "/backup"),
            ):
                up = FakeUpdate(user_id=4001, chat_id="-100555666777", chat_type="supergroup", text=txt)
                asyncio.run(cmd_fn(up, None))
                self.assertIn("Quyền không đủ", up.message.reply_text.call_args[0][0], txt)

            # Callbacks: menu:scheduler allowed & hides stop button for Operator; scheduler_pause/resume allowed; stop/backup denied
            op_sched = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data="menu:scheduler")
            asyncio.run(ctrl.handle_callback(op_sched, None))
            op_sched_cbs = _cbs(op_sched.callback_query.edit_message_text.call_args[1]["reply_markup"])
            self.assertIn("scheduler_pause", op_sched_cbs)
            self.assertNotIn("menu:stop_preview", op_sched_cbs)

            op_pause_cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data="scheduler_pause")
            asyncio.run(ctrl.handle_callback(op_pause_cb, None))
            self.assertEqual(op_pause_cb.callback_query.answer.call_args[0][0], "Đã tạm dừng gửi tự động.")
            op_resume_cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data="scheduler_resume")
            asyncio.run(ctrl.handle_callback(op_resume_cb, None))
            self.assertEqual(op_resume_cb.callback_query.answer.call_args[0][0], "Đã tiếp tục gửi tự động.")

            for owner_cb in ("menu:stop_preview", "menu:backup", "stop_confirm:x", "backup_confirm:x"):
                cb = FakeCallbackUpdate(user_id=4001, chat_id="-100555666777", data=owner_cb)
                asyncio.run(ctrl.handle_callback(cb, None))
                self.assertIn("Quyền không đủ", cb.callback_query.answer.call_args[0][0], owner_cb)

            # --- OWNER (1001) ---
            ow_sched = FakeCallbackUpdate(user_id=1001, chat_id="-100555666777", data="menu:scheduler")
            asyncio.run(ctrl.handle_callback(ow_sched, None))
            ow_sched_cbs = _cbs(ow_sched.callback_query.edit_message_text.call_args[1]["reply_markup"])
            self.assertIn("menu:stop_preview", ow_sched_cbs)

            ow_stop = FakeUpdate(user_id=1001, chat_id="-100555666777", chat_type="supergroup", text="/scheduler-stop")
            asyncio.run(ctrl.handle_scheduler_stop(ow_stop, None))
            self.assertIn("Xác nhận Dừng Timer", ow_stop.message.reply_text.call_args[0][0])

    def test_audit_log_bounded_rotation_permissions_concurrency_and_recovery(self) -> None:
        """Task 4: Test bounded atomic rotation, 0o600 mode, interrupted recovery, and concurrency."""
        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            audit_path = data_dir / "telegram-auth-audit.jsonl"

            # Unrelated sender files must remain completely untouched
            hist_file = data_dir / "history.jsonl"
            hist_content = json.dumps({"started_at": "2026-12-13T00:00:00Z", "results": []}) + "\n"
            hist_file.write_text(hist_content, encoding="utf-8")
            attempt_file = data_dir / "observer_attempt_rust_wss_123_abc.json"
            attempt_content = json.dumps({"status": "VERIFIED", "attempt_id": "123_abc"})
            attempt_file.write_text(attempt_content, encoding="utf-8")

            clock = FakeClock()
            audit = AuthAuditLogger(
                audit_path,
                now_provider=clock,
                max_bytes=450,
                backup_count=3,
            )

            # 1. Trigger multiple rotations & verify bounded backups + 0o600 permissions + zero secret leaks
            for i in range(40):
                audit.record(
                    "login_failure",
                    user_id=4000 + i,
                    outcome="failure",
                    details={
                        "attempt": i,
                        "password": TEST_PASSWORD,
                        "password_hash": "$argon2id$v=19$m=19456,t=3,p=1$salt$hash",
                        "token": "999999999:SYNTHETIC_STAGING_TOKEN_ABCDEFGH123456",
                        "cookie": "sessionid=SYNTHETIC_COOKIE_XYZ",
                    },
                )
                clock.advance(seconds=1)

            rotated_files = [
                p for p in data_dir.glob("telegram-auth-audit.jsonl.*") if p.name.split(".")[-1].isdigit()
            ]
            self.assertLessEqual(len(rotated_files), 3)
            self.assertEqual(len(rotated_files), 3)
            self.assertFalse(audit.rotated_path(4).exists())

            for f in [audit_path, *rotated_files]:
                self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)
                raw = f.read_text(encoding="utf-8")
                self.assertNotIn(TEST_PASSWORD, raw)
                self.assertNotIn("$argon2id$", raw)
                self.assertNotIn("SYNTHETIC_STAGING_TOKEN", raw)
                self.assertNotIn("SYNTHETIC_COOKIE_XYZ", raw)
                for line in raw.splitlines():
                    parsed = json.loads(line)
                    self.assertIn("timestamp", parsed)
                    self.assertIn("action", parsed)
                    self.assertIn("outcome", parsed)

            # 2. Simulate interrupted rotation state (gap at .2 while .1 & .3 exist + extra .4)
            audit.rotated_path(2).unlink()
            audit.rotated_path(4).write_text('{"stale":true}\n', encoding="utf-8")
            for i in range(15):
                audit.record("session_renewed", user_id=5000 + i, outcome="success", details={"seq": i})
            self.assertFalse(audit.rotated_path(4).exists())
            self.assertTrue(audit.rotated_path(1).exists())

            # 3. Concurrent writes + rotations from 8 threads produce valid JSONL lines
            audit_conc_path = data_dir / "telegram-auth-audit-conc.jsonl"
            audit_conc = AuthAuditLogger(audit_conc_path, now_provider=clock, max_bytes=350, backup_count=2)

            def _worker(tid: int) -> int:
                for step in range(12):
                    audit_conc.record("rejected_privileged_op", user_id=6000 + tid, outcome="denied", details={"step": step})
                return 12

            with ThreadPoolExecutor(max_workers=8) as pool:
                counts = list(pool.map(_worker, range(8)))
            self.assertEqual(sum(counts), 96)

            for f in [audit_conc_path, *data_dir.glob("telegram-auth-audit-conc.jsonl.*")]:
                if f.name.endswith(".lock"):
                    continue
                for line in f.read_text(encoding="utf-8").splitlines():
                    json.loads(line)

            # Sender history and AttemptStore data remain 100% untouched
            self.assertEqual(hist_file.read_text(encoding="utf-8"), hist_content)
            self.assertEqual(attempt_file.read_text(encoding="utf-8"), attempt_content)
