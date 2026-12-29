"""Regression tests verifying /help command registry completeness, RBAC, and Telegram rendering."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from daily_streak.telegram.auth import Role
from daily_streak.telegram.command_registry import (
    COMMAND_REGISTRY,
    primary_registered_commands,
    render_help_pages,
    render_help_text,
)
from daily_streak.telegram.controller import TelegramControllerV2
from daily_streak.telegram.systemd import MockSystemdAdapter


def _extract_registered_commands_from_controller() -> set[str]:
    controller_path = Path(__file__).resolve().parent.parent / "daily_streak" / "telegram" / "controller.py"
    src = controller_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_name = ""
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        if func_name == "CommandHandler" and node.args and isinstance(node.args[0], ast.List):
            for elt in node.args[0].elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    found.add(elt.value)
        elif func_name == "Regex" and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            m = re.match(r"^\^/([a-z0-9_-]+)", node.args[0].value)
            if m:
                found.add(m.group(1))
    return found


class TelegramHelpRegistryTests(unittest.TestCase):
    def test_exact_bijection_with_registered_handlers(self) -> None:
        registered = _extract_registered_commands_from_controller()
        documented = primary_registered_commands()
        self.assertEqual(
            registered,
            documented,
            f"Drift! missing_in_registry={sorted(registered - documented)} extra_in_registry={sorted(documented - registered)}",
        )

    def test_no_duplicate_command_keys(self) -> None:
        keys = [spec.command for spec in COMMAND_REGISTRY]
        self.assertEqual(len(keys), len(set(keys)))

    def test_role_based_help_isolation(self) -> None:
        unauth = render_help_text(Role.UNAUTHORIZED)
        self.assertIn("/whoami", unauth)
        self.assertIn("/login", unauth)
        self.assertIn("/help", unauth)
        for forbidden in ("/owners", "/add-owner", "/remove-owner", "/run", "/backup", "/unconfirmed", "/logs"):
            self.assertNotIn(forbidden, unauth)

        viewer = render_help_text(Role.VIEWER)
        for expected in ("/status", "/videos", "/video-health", "/unconfirmed", "/unconfirmed stats", "/whoami", "/health"):
            self.assertIn(expected, viewer)
        for forbidden in ("/run ", "/run`", "/run-details", "/logs", "/owners", "/add-owner", "/remove-owner", "/backup", "/stop", "/scheduler-stop", "/unconfirmed resolve", "/unconfirmed all", "/unconfirmed groups", "/unconfirmed manage"):
            self.assertNotIn(forbidden, viewer)

        pilot = render_help_text(Role.OWNER, pilot_read_only=True)
        self.assertIn("READ-ONLY PILOT", pilot)
        self.assertNotIn("/add-owner", pilot)
        self.assertNotIn("/backup", pilot)

        op = render_help_text(Role.OPERATOR)
        for expected in ("/run`", "/run-details", "/cancel-run", "/retry", "/pause", "/resume", "/scheduler-start", "/logs"):
            self.assertIn(expected, op)
        for forbidden in ("/owners", "/add-owner", "/remove-owner", "/backup", "/scheduler-stop", "/stop`", "/unconfirmed resolve", "/unconfirmed all"):
            self.assertNotIn(forbidden, op)

        owner = render_help_text(Role.OWNER)
        for expected in (
            "/owners",
            "/add-owner <telegram_user_id>",
            "/remove-owner <telegram_user_id>",
            "/unconfirmed resolve <attempt_id>",
            "/unconfirmed groups",
            "/unconfirmed all",
            "/unconfirmed manage",
            "/backup",
            "/scheduler-stop",
            "ForceReply",
            "CLOSE ALL <N>",
            "Không có bulk retry",
            "daily-streak.timer",
            "QUARANTINED",
            "RECOVERING",
        ):
            self.assertIn(expected, owner)

    def test_pages_within_telegram_limit_and_balanced_markdown(self) -> None:
        for role in (Role.UNAUTHORIZED, Role.VIEWER, Role.OPERATOR, Role.OWNER):
            pages = render_help_pages(role)
            self.assertGreaterEqual(len(pages), 1)
            for page in pages:
                self.assertLessEqual(len(page), 4096)
                # Backticks must always be balanced
                self.assertEqual(page.count("`") % 2, 0, f"Unbalanced backtick in {role} page")
                # Ensure no raw bot tokens, secrets, or IPv4 addresses leaked
                self.assertIsNone(re.search(r"\b\d{8,12}:[A-Za-z0-9_-]{20,}\b", page))
                self.assertIsNone(re.search(r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b", page))

    def test_handle_help_unauthorized_group_silent_private_safe_and_owner_pages(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data = root / "data"
                data.mkdir()
                cfg_path = root / "config.json"
                cfg = {
                    "data_dir": str(data),
                    "recipients": [],
                    "videos": [],
                    "telegram": {
                        "enabled": True,
                        "commands_enabled": True,
                        "bot_token": "999999:SYNTHETIC",
                        "chat_id": "-100123",
                        "authorized_users": {"owners": [9001], "operators": [9002], "viewers": [9003]},
                    },
                }
                cfg_path.write_text(json.dumps(cfg))
                ctrl = TelegramControllerV2(
                    cfg_path,
                    config_loader=lambda p: json.loads(Path(p).read_text()),
                    systemd_adapter=MockSystemdAdapter(),
                )

                # Unauthorized in group: silent
                ug_msg = SimpleNamespace(text="/help", reply_text=AsyncMock())
                ug_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=7777),
                    effective_chat=SimpleNamespace(id=-999999, type="supergroup"),
                    message=ug_msg,
                )
                await ctrl.handle_help(ug_upd, None)
                ug_msg.reply_text.assert_not_awaited()

                # Unauthorized in private chat: safe public entry points only
                up_msg = SimpleNamespace(text="/help", reply_text=AsyncMock())
                up_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=7777),
                    effective_chat=SimpleNamespace(id=7777, type="private"),
                    message=up_msg,
                )
                await ctrl.handle_help(up_upd, None)
                up_msg.reply_text.assert_awaited_once()
                sent_unauth = up_msg.reply_text.call_args.args[0]
                self.assertIn("/whoami", sent_unauth)
                self.assertIn("/login", sent_unauth)
                self.assertNotIn("/owners", sent_unauth)

                # Viewer in group
                vw_msg = SimpleNamespace(text="/help", reply_text=AsyncMock())
                vw_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=9003),
                    effective_chat=SimpleNamespace(id=-100123, type="supergroup"),
                    message=vw_msg,
                )
                await ctrl.handle_help(vw_upd, None)
                vw_text = "\n".join(c.args[0] for c in vw_msg.reply_text.await_args_list)
                self.assertIn("/video-health", vw_text)
                self.assertNotIn("/add-owner", vw_text)

                # Owner in group sees full paginated help
                ow_msg = SimpleNamespace(text="/help", reply_text=AsyncMock())
                ow_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=9001),
                    effective_chat=SimpleNamespace(id=-100123, type="supergroup"),
                    message=ow_msg,
                )
                await ctrl.handle_help(ow_upd, None)
                ow_text = "\n".join(c.args[0] for c in ow_msg.reply_text.await_args_list)
                self.assertIn("/owners", ow_text)
                self.assertIn("/unconfirmed all", ow_text)

                # Server-side RBAC remains enforced for Viewer calling Owner-only /owners & /backup
                bad_ow_msg = SimpleNamespace(text="/owners", reply_text=AsyncMock())
                bad_ow_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=9003),
                    effective_chat=SimpleNamespace(id=-100123, type="supergroup"),
                    message=bad_ow_msg,
                )
                await ctrl.handle_owners(bad_ow_upd, None)
                for call in bad_ow_msg.reply_text.await_args_list:
                    self.assertNotIn("9001", call.args[0])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
