"""Comprehensive tests for Telegram Controller V2 Owner & User Management."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from daily_streak.cli import EXIT_CONFIGURATION, EXIT_OK, run_cli
from daily_streak.config import load_config
from daily_streak.telegram import (
    AuthAuditLogger,
    AuthManager,
    ConfigSessionStore,
    ConfigSessionStoreError,
    MockSystemdAdapter,
    OwnerManager,
    Role,
    TelegramControllerV2,
    hash_operator_password,
    validate_operator_auth_schema,
)


TEST_PASSWORD = "OwnerMgmt!2026#SecretPassword"
TEST_PASSWORD_NEW = "RotatedMgmt!2026#AnotherSecret"
REPO_ROOT = Path(__file__).resolve().parent.parent


class FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class FakeChat:
    def __init__(self, chat_id: str | int, chat_type: str = "group") -> None:
        self.id = chat_id
        self.type = chat_type


class FakeMessage:
    def __init__(self, text: str = "", chat_id: str | int = "-100123456789", message_id: int = 10) -> None:
        self.text = text
        self.chat_id = chat_id
        self.message_id = message_id
        self.reply_text = AsyncMock()
        self.delete = AsyncMock(return_value=True)


class FakeCallbackQuery:
    def __init__(self, data: str, user_id: int, chat_id: str | int, message_id: int = 55) -> None:
        self.data = data
        self.from_user = FakeUser(user_id)
        self.message = FakeMessage(chat_id=chat_id, message_id=message_id)
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class FakeUpdate:
    def __init__(
        self,
        *,
        user_id: int,
        chat_id: str | int,
        chat_type: str = "group",
        text: str = "",
        callback_data: str | None = None,
    ) -> None:
        self.effective_user = FakeUser(user_id)
        self.effective_chat = FakeChat(chat_id, chat_type)
        if callback_data is not None:
            self.callback_query = FakeCallbackQuery(callback_data, user_id, chat_id)
            self.message = None
            self.effective_message = self.callback_query.message
        else:
            self.callback_query = None
            self.message = FakeMessage(text=text, chat_id=chat_id)
            self.effective_message = self.message


class FakeContext:
    def __init__(self, args: list[str] | None = None) -> None:
        self.args = list(args or [])


def _base_config(
    tmp_path: Path,
    *,
    owners: list[int] | None = None,
    operators: list[int] | None = None,
    viewers: list[int] | None = None,
    op_auth_enabled: bool = True,
    password_hash: str | None = None,
) -> dict[str, Any]:
    return {
        "engine": {"mode": "rust_wss"},
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh", "run_on_start": False},
        "cookie_file": str(tmp_path / "cookies.json"),
        "data_dir": str(tmp_path / "data"),
        "custom_metadata": {"site": "staging-isolated", "keep_me": 42},
        "recipients": [
            {"name": "Alice", "username": "alice_1", "user_id": 111},
            {"name": "Bob", "username": "bob_2", "user_id": 222},
        ],
        "videos": ["https://www.tiktok.com/@example/video/1234567890"],
        "telegram": {
            "enabled": True,
            "bot_token": "999999999:SYNTHETIC_OWNER_MGMT_TEST_TOKEN",
            "chat_id": "-100123456789",
            "commands_enabled": True,
            "authorized_users": {
                "owners": list(owners or []),
                "operators": list(operators or []),
                "viewers": list(viewers or []),
            },
            "operator_auth": {
                "enabled": op_auth_enabled,
                "password_hash": password_hash if password_hash is not None else hash_operator_password(TEST_PASSWORD),
                "session_policy": {
                    "idle_timeout_minutes": 60,
                    "absolute_timeout_hours": 12,
                    "warning_before_expiry_minutes": 5,
                },
                "max_failed_attempts": 5,
                "lockout_minutes": 15,
                "sessions": {},
                "rate_limits": {},
            },
        },
    }


def _write_cfg(path: Path, cfg: dict[str, Any]) -> None:
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    (path.parent / "cookies.json").write_text("[]", encoding="utf-8")
    (path.parent / "data").mkdir(parents=True, exist_ok=True)


def _read_audit_events(data_dir: Path) -> list[dict[str, Any]]:
    audit_path = data_dir / "telegram-auth-audit.jsonl"
    if not audit_path.exists():
        return []
    return [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class OwnerManagerCoreTests(unittest.TestCase):
    def test_first_owner_bootstrap_and_second_claim_rejected(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            _write_cfg(cfg_path, _base_config(root, owners=[]))

            audit = AuthAuditLogger(root / "data" / "telegram-auth-audit.jsonl")
            store = ConfigSessionStore(cfg_path, audit_logger=audit)
            mgr = OwnerManager(store)

            self.assertEqual(mgr.list_owners(), [])
            res1 = mgr.init_owner(1001)
            self.assertTrue(res1.success)
            self.assertEqual(res1.status, "INITIALIZED")
            self.assertEqual(res1.owners, [1001])

            res2 = mgr.init_owner(2002)
            self.assertFalse(res2.success)
            self.assertEqual(res2.status, "ALREADY_INITIALIZED")
            self.assertEqual(res2.owners, [1001])
            self.assertEqual(mgr.list_owners(), [1001])

            events = _read_audit_events(root / "data")
            self.assertEqual([e["action"] for e in events], ["owner_init"])
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

    def test_add_duplicate_remove_self_removal_and_last_owner_protection(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            _write_cfg(cfg_path, _base_config(root, owners=[1001], operators=[3003], viewers=[4004]))

            audit = AuthAuditLogger(root / "data" / "telegram-auth-audit.jsonl")
            store = ConfigSessionStore(cfg_path, audit_logger=audit)
            mgr = OwnerManager(store)

            # Duplicate rejected
            dup = mgr.add_owner(1001, actor_user_id=1001)
            self.assertFalse(dup.success)
            self.assertEqual(dup.status, "DUPLICATE_OWNER")

            # Cannot remove sole remaining owner
            last_reject = mgr.remove_owner(1001, actor_user_id=1001)
            self.assertFalse(last_reject.success)
            self.assertEqual(last_reject.status, "LAST_OWNER_PROTECTED")
            self.assertEqual(mgr.list_owners(), [1001])

            # Add second owner
            added = mgr.add_owner(2002, actor_user_id=1001)
            self.assertTrue(added.success)
            self.assertEqual(added.owners, [1001, 2002])

            # Give 1001 an active Operator session in config.json and verify removal revokes it
            auth_res = store.authenticate(1001, TEST_PASSWORD)
            self.assertTrue(auth_res.success)
            self.assertTrue(store.get_session_status(1001).active)

            # Intentional self-removal succeeds when another owner (2002) remains
            removed = mgr.remove_owner(1001, actor_user_id=1001)
            self.assertTrue(removed.success)
            self.assertTrue(removed.self_removal)
            self.assertTrue(removed.operator_session_revoked)
            self.assertEqual(removed.owners, [2002])
            self.assertFalse(store.get_session_status(1001).active)

            # All unrelated config preserved
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["custom_metadata"], {"site": "staging-isolated", "keep_me": 42})
            self.assertEqual(saved["recipients"][0]["user_id"], 111)
            self.assertEqual(saved["telegram"]["authorized_users"]["operators"], [3003])
            self.assertEqual(saved["telegram"]["authorized_users"]["viewers"], [4004])

            events = _read_audit_events(root / "data")
            actions = [(e["action"], e["outcome"]) for e in events]
            self.assertIn(("owner_remove", "denied"), actions)
            self.assertIn(("owner_add", "success"), actions)
            self.assertIn(("owner_remove", "success"), actions)

    def test_concurrent_owner_updates_and_last_owner_protection(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            _write_cfg(cfg_path, _base_config(root, owners=[1001, 2002, 3003]))

            store = ConfigSessionStore(cfg_path)
            mgr = OwnerManager(store)

            # Concurrent additions
            add_targets = [5001, 5002, 5003, 5004]
            barrier = threading.Barrier(len(add_targets))

            def _do_add(uid: int) -> Any:
                barrier.wait(timeout=5.0)
                return mgr.add_owner(uid, actor_user_id=1001)

            with ThreadPoolExecutor(max_workers=len(add_targets)) as pool:
                add_results = list(pool.map(_do_add, add_targets))
            self.assertTrue(all(r.success for r in add_results))
            self.assertEqual(mgr.list_owners(), [1001, 2002, 3003, 5001, 5002, 5003, 5004])

            # Concurrent removals of all owners simultaneously: at least 1 must survive
            all_owners = list(mgr.list_owners())
            rem_barrier = threading.Barrier(len(all_owners))

            def _do_remove(uid: int) -> Any:
                rem_barrier.wait(timeout=5.0)
                return mgr.remove_owner(uid, actor_user_id=1001)

            with ThreadPoolExecutor(max_workers=len(all_owners)) as pool:
                rem_results = list(pool.map(_do_remove, all_owners))

            final_owners = mgr.list_owners()
            self.assertGreaterEqual(len(final_owners), 1)
            self.assertTrue(any(not r.success for r in rem_results))

    def test_corrupt_config_fails_closed_and_preserves_legacy_owner(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            cfg = _base_config(root, owners=[])
            cfg["telegram"]["owner_id"] = 7777
            _write_cfg(cfg_path, cfg)

            store = ConfigSessionStore(cfg_path)
            mgr = OwnerManager(store)
            # Legacy owner recognized -> init_owner must NOT claim over existing installation
            self.assertEqual(mgr.list_owners(), [7777])
            init_res = mgr.init_owner(8888)
            self.assertFalse(init_res.success)
            self.assertEqual(init_res.status, "ALREADY_INITIALIZED")

            # Add 8888, then remove legacy 7777 -> legacy key cleaned up
            self.assertTrue(mgr.add_owner(8888, actor_user_id=7777).success)
            rem_res = mgr.remove_owner(7777, actor_user_id=8888)
            self.assertTrue(rem_res.success)
            self.assertEqual(mgr.list_owners(), [8888])
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn("owner_id", saved["telegram"])

            # Corrupt JSON fails closed on OwnerManager and AuthManager
            cfg_path.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(ConfigSessionStoreError):
                mgr.list_owners()
            auth = AuthManager(cfg, config_path=cfg_path)
            self.assertEqual(auth.get_role(8888, "-100123456789"), Role.UNAUTHORIZED)


class OwnerTelegramCommandsAndCallbacksTests(unittest.IsolatedAsyncioTestCase):
    async def test_whoami_available_to_all_users_without_refreshing_session(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            _write_cfg(cfg_path, _base_config(root, owners=[1001]))
            ctrl = TelegramControllerV2(cfg_path, systemd_adapter=MockSystemdAdapter())

            # External user in unrelated chat -> UNAUTHORIZED
            u_ext = FakeUpdate(user_id=9999, chat_id=9999, chat_type="private", text="/whoami")
            await ctrl.handle_whoami(u_ext, FakeContext())
            text_ext = u_ext.message.reply_text.call_args.args[0]
            self.assertIn("9999", text_ext)
            self.assertIn("UNAUTHORIZED", text_ext)

            # Group member -> VIEWER
            u_grp = FakeUpdate(user_id=5555, chat_id="-100123456789", chat_type="group", text="/whoami")
            await ctrl.handle_whoami(u_grp, FakeContext())
            self.assertIn("VIEWER", u_grp.message.reply_text.call_args.args[0])

            # Authenticated Operator -> OPERATOR, session idle NOT refreshed
            assert ctrl.session_store is not None
            ctrl.session_store.authenticate(5555, TEST_PASSWORD)
            before = ctrl.session_store.get_session_status(5555, touch=False)
            await ctrl.handle_whoami(u_grp, FakeContext())
            after = ctrl.session_store.get_session_status(5555, touch=False)
            self.assertIn("OPERATOR", u_grp.message.reply_text.call_args.args[0])
            self.assertEqual(before.last_activity_at, after.last_activity_at)

            # Owner -> OWNER
            u_own = FakeUpdate(user_id=1001, chat_id="-100123456789", chat_type="group", text="/whoami")
            await ctrl.handle_whoami(u_own, FakeContext())
            self.assertIn("OWNER", u_own.message.reply_text.call_args.args[0])

    async def test_owner_management_two_step_flow_and_immediate_privilege_recalc(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            _write_cfg(cfg_path, _base_config(root, owners=[1001]))
            ctrl = TelegramControllerV2(cfg_path, systemd_adapter=MockSystemdAdapter())
            assert ctrl.session_store is not None

            # Verify handler registration (works whether real python-telegram-bot or mocked by sibling module)
            app = ctrl.build_application()
            if isinstance(app, MagicMock):
                self.assertGreaterEqual(len(app.add_handler.call_args_list), 20)
            else:
                handlers = app.handlers[0]
                callbacks = {getattr(h, "callback", None) for h in handlers}
                self.assertIn(ctrl.handle_whoami, callbacks)
                self.assertIn(ctrl.handle_owners, callbacks)
                self.assertIn(ctrl.handle_add_owner, callbacks)
                self.assertIn(ctrl.handle_remove_owner, callbacks)

            # 1. Non-owners (VIEWER, authenticated OPERATOR, UNAUTHORIZED) rejected on /owners, /add-owner, /remove-owner
            ctrl.session_store.authenticate(2002, TEST_PASSWORD)
            for uid, chat_id in [(3003, "-100123456789"), (2002, "-100123456789"), (9999, 9999)]:
                for handler, cmd_text, args in [
                    (ctrl.handle_owners, "/owners", []),
                    (ctrl.handle_add_owner, "/add-owner 4004", ["4004"]),
                    (ctrl.handle_remove_owner, "/remove-owner 1001", ["1001"]),
                ]:
                    upd = FakeUpdate(user_id=uid, chat_id=chat_id, text=cmd_text)
                    await handler(upd, FakeContext(args))
            self.assertEqual(ctrl.owner_manager.list_owners(), [1001])

            # 2. Owner adds 2002 via hyphenated command (empty context.args fallback!)
            class _Btn:
                def __init__(self, text: str, callback_data: str) -> None:
                    self.text = text
                    self.callback_data = callback_data

            class _Markup:
                def __init__(self, inline_keyboard: list[list[Any]]) -> None:
                    self.inline_keyboard = inline_keyboard

            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                u_add = FakeUpdate(user_id=1001, chat_id="-100123456789", text="/add-owner 2002")
                await ctrl.handle_add_owner(u_add, FakeContext([]))
                markup = u_add.message.reply_text.call_args.kwargs["reply_markup"]
                confirm_data = markup.inline_keyboard[0][0].callback_data
                self.assertIsInstance(confirm_data, str)
                self.assertTrue(confirm_data.startswith("owner_add_confirm:"))

                # Cross-user confirmation rejected without consuming token
                cb_cross = FakeUpdate(
                    user_id=2002,
                    chat_id="-100123456789",
                    callback_data=confirm_data,
                )
                await ctrl.handle_callback(cb_cross, FakeContext())
                cb_cross.callback_query.edit_message_text.assert_not_called()
                self.assertEqual(ctrl.owner_manager.list_owners(), [1001])

                # Initiating Owner confirms -> 2002 added
                cb_ok = FakeUpdate(user_id=1001, chat_id="-100123456789", callback_data=confirm_data)
                await ctrl.handle_callback(cb_ok, FakeContext())
                self.assertEqual(ctrl.owner_manager.list_owners(), [1001, 2002])
                self.assertEqual(ctrl.auth_manager.get_role(2002, "-100123456789"), Role.OWNER)

                # Replayed confirmation fails closed without mutating config or editing message
                cb_replay = FakeUpdate(user_id=1001, chat_id="-100123456789", callback_data=confirm_data)
                await ctrl.handle_callback(cb_replay, FakeContext())
                cb_replay.callback_query.answer.assert_awaited()
                self.assertTrue(cb_replay.callback_query.answer.call_args.kwargs.get("show_alert"))
                cb_replay.callback_query.edit_message_text.assert_not_called()

                # 3. 2002 lists owners, then removes 1001 (with operator session revoked simultaneously!)
                u_owners = FakeUpdate(user_id=2002, chat_id="-100123456789", text="/owners")
                await ctrl.handle_owners(u_owners, FakeContext())
                self.assertIn("1001", u_owners.message.reply_text.call_args.args[0])
                self.assertIn("2002", u_owners.message.reply_text.call_args.args[0])

                ctrl.session_store.authenticate(1001, TEST_PASSWORD)
                u_rem = FakeUpdate(user_id=2002, chat_id="-100123456789", text="/remove-owner 1001")
                await ctrl.handle_remove_owner(u_rem, FakeContext(["1001"]))
                rem_markup = u_rem.message.reply_text.call_args.kwargs["reply_markup"]
                rem_confirm = rem_markup.inline_keyboard[0][0].callback_data
                self.assertIsInstance(rem_confirm, str)
                self.assertTrue(rem_confirm.startswith("owner_remove_confirm:"))

                cb_rem = FakeUpdate(user_id=2002, chat_id="-100123456789", callback_data=rem_confirm)
                await ctrl.handle_callback(cb_rem, FakeContext())
                self.assertEqual(ctrl.owner_manager.list_owners(), [2002])

                # Immediate privilege recalculation: 1001 dropped to VIEWER and Operator session revoked!
                self.assertEqual(ctrl.auth_manager.get_role(1001, "-100123456789"), Role.VIEWER)
                self.assertFalse(ctrl.session_store.get_session_status(1001).active)

    async def test_forged_expired_and_actor_demotion_callback_rejections(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            _write_cfg(cfg_path, _base_config(root, owners=[1001, 2002]))
            ctrl = TelegramControllerV2(cfg_path, systemd_adapter=MockSystemdAdapter())

            # Forged confirm & cancel tokens -> show_alert=True and zero edits
            for cb_data in ("owner_add_confirm:deadbeef", "owner_remove_cancel:deadbeef"):
                cb_forged = FakeUpdate(user_id=1001, chat_id="-100123456789", callback_data=cb_data)
                await ctrl.handle_callback(cb_forged, FakeContext())
                self.assertTrue(cb_forged.callback_query.answer.call_args.kwargs.get("show_alert"))
                cb_forged.callback_query.edit_message_text.assert_not_called()

            # Expired token rejected
            expired_conf = ctrl.confirmation_manager.create(
                "add_owner",
                1001,
                "-100123456789",
                target="4444",
                ttl_seconds=-1.0,
                metadata={"target_user_id": 4444},
            )
            cb_exp = FakeUpdate(
                user_id=1001,
                chat_id="-100123456789",
                callback_data=f"owner_add_confirm:{expired_conf.token}",
            )
            await ctrl.handle_callback(cb_exp, FakeContext())
            cb_exp.callback_query.edit_message_text.assert_not_called()
            self.assertEqual(ctrl.owner_manager.list_owners(), [1001, 2002])

            # Concurrent actor demotion between preview and confirm -> fails closed
            pending = ctrl.confirmation_manager.create(
                "add_owner",
                1001,
                "-100123456789",
                target="4444",
                ttl_seconds=60.0,
                metadata={"target_user_id": 4444},
            )
            # Owner 2002 removes 1001 before 1001 clicks confirm
            assert ctrl.owner_manager is not None
            self.assertTrue(ctrl.owner_manager.remove_owner(1001, actor_user_id=2002).success)

            cb_demoted = FakeUpdate(
                user_id=1001,
                chat_id="-100123456789",
                callback_data=f"owner_add_confirm:{pending.token}",
            )
            await ctrl.handle_callback(cb_demoted, FakeContext())
            self.assertEqual(ctrl.owner_manager.list_owners(), [2002])


class CliAuthAndReleaseAssetsTests(unittest.TestCase):
    def test_cli_init_owner_list_owners_and_set_password(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            _write_cfg(cfg_path, _base_config(root, owners=[], op_auth_enabled=False, password_hash=""))

            # Initialize first owner via CLI
            out, err = io.StringIO(), io.StringIO()
            rc = run_cli(["--config", str(cfg_path), "auth", "init-owner", "1001", "--json"], stdout=out, stderr=err)
            self.assertEqual(rc, EXIT_OK)
            self.assertEqual(json.loads(out.getvalue())["owners"], [1001])

            # Second init-owner fails cleanly
            out2, err2 = io.StringIO(), io.StringIO()
            rc2 = run_cli(["--config", str(cfg_path), "auth", "init-owner", "2002"], stdout=out2, stderr=err2)
            self.assertEqual(rc2, EXIT_CONFIGURATION)
            self.assertIn("ALREADY_INITIALIZED", err2.getvalue())

            # list-owners reports [1001]
            out3, err3 = io.StringIO(), io.StringIO()
            rc3 = run_cli(["--config", str(cfg_path), "auth", "list-owners", "--json"], stdout=out3, stderr=err3)
            self.assertEqual(rc3, EXIT_OK)
            self.assertEqual(json.loads(out3.getvalue())["owners"], [1001])

            # Mismatched password prompt rejected without modifying config
            prompts = iter([TEST_PASSWORD, "different_password"])
            out4, err4 = io.StringIO(), io.StringIO()
            rc4 = run_cli(
                ["--config", str(cfg_path), "auth", "set-password", "--enable"],
                stdout=out4,
                stderr=err4,
                password_reader=lambda _: next(prompts),
            )
            self.assertEqual(rc4, EXIT_CONFIGURATION)
            self.assertNotIn(TEST_PASSWORD, out4.getvalue() + err4.getvalue())

            # Set password via hidden prompt (--enable) and verify zero plaintext/hash leakage
            store = ConfigSessionStore(cfg_path)
            # First set initial password and authenticate an operator to verify invalidation on rotation
            prompts_first = iter([TEST_PASSWORD, TEST_PASSWORD])
            out5, err5 = io.StringIO(), io.StringIO()
            rc5 = run_cli(
                ["--config", str(cfg_path), "auth", "set-password", "--enable", "--json"],
                stdout=out5,
                stderr=err5,
                password_reader=lambda _: next(prompts_first),
            )
            self.assertEqual(rc5, EXIT_OK)
            combined_5 = out5.getvalue() + err5.getvalue()
            self.assertNotIn(TEST_PASSWORD, combined_5)
            self.assertNotIn("$argon2id$", combined_5)

            self.assertTrue(store.authenticate(7007, TEST_PASSWORD).success)
            self.assertTrue(store.get_session_status(7007).active)

            # Rotate password -> invalidates active operator session
            prompts_rot = iter([TEST_PASSWORD_NEW, TEST_PASSWORD_NEW])
            out6, err6 = io.StringIO(), io.StringIO()
            rc6 = run_cli(
                ["--config", str(cfg_path), "auth", "set-password", "--json"],
                stdout=out6,
                stderr=err6,
                password_reader=lambda _: next(prompts_rot),
            )
            self.assertEqual(rc6, EXIT_OK)
            payload6 = json.loads(out6.getvalue())
            self.assertEqual(payload6["invalidated_sessions"], 1)
            self.assertNotIn(TEST_PASSWORD_NEW, out6.getvalue() + err6.getvalue())
            self.assertNotIn("$argon2id$", out6.getvalue() + err6.getvalue())
            self.assertFalse(store.get_session_status(7007).active)

            # Corrupt config fails closed with EXIT_CONFIGURATION
            cfg_path.write_text("{corrupt", encoding="utf-8")
            out7, err7 = io.StringIO(), io.StringIO()
            rc7 = run_cli(["--config", str(cfg_path), "auth", "list-owners"], stdout=out7, stderr=err7)
            self.assertEqual(rc7, EXIT_CONFIGURATION)

    def test_public_github_release_template_and_gitignore_safety(self) -> None:
        template_path = REPO_ROOT / "config.example.json"
        if not template_path.exists():
            self.skipTest("config.example.json only verified in source tree")

        cfg = load_config(template_path)
        policy = validate_operator_auth_schema(cfg)
        self.assertEqual(policy.idle_timeout_minutes, 60)
        self.assertEqual(policy.absolute_timeout_hours, 12.0)

        raw = template_path.read_text(encoding="utf-8")
        self.assertIn("PASTE_BOT_TOKEN_HERE", raw)
        self.assertIn("PASTE_CHAT_ID_HERE", raw)
        self.assertNotIn("$argon2id$", raw)
        self.assertEqual(cfg["telegram"]["authorized_users"]["owners"], [])
        self.assertFalse(cfg["telegram"]["operator_auth"]["enabled"])
        self.assertEqual(cfg["telegram"]["operator_auth"]["sessions"], {})

        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for expected in (
            "config.json",
            "cookies.json",
            "staging-bot.env",
            "production-operator-bootstrap.txt",
            "session/",
            "data/",
            "telegram-auth-audit.jsonl*",
            "history.jsonl",
            "daily-state.json",
            "latest_observer_attempt.json",
        ):
            self.assertIn(expected, gitignore)

        for doc_name in (
            "INSTALLATION.md",
            "OWNER_BOOTSTRAP.md",
            "OPERATOR_PASSWORD_GUIDE.md",
            "PERMISSION_MATRIX.md",
            "UPGRADE_AND_MIGRATION.md",
        ):
            self.assertTrue((REPO_ROOT / "docs" / doc_name).is_file(), f"Missing docs/{doc_name}")


if __name__ == "__main__":
    unittest.main()
