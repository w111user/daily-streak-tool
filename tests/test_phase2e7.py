"""Phase 2E.7 Regression and Integration Tests.

Validates:
1. Native direct message discovery pipeline and profile hydration.
2. scan_native_direct_message_recipients returns both 'name' and 'display_name'.
3. resolve_native_recipients populates 'name' and 'display_name' consistently.
4. TuiController._find_catalog_index prioritizes UID -> CID -> Username -> Name.
5. TuiController._merge_recipients preserves manually configured display names and avoids duplicates.
6. Newly discovered recipients remain unselected by default.
7. TuiController.recipient_rows exposes profile_status and profile_resolved.
8. Textual TUI Recipients table mounts and renders 5 columns: Selected, Name, Username, Profile, Streak.
9. Profile resolution status is completely independent of streak cache status.
10. CLI _format_recipients uses display_name fallback and eliminates '(unnamed)'.
"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from daily_streak.cli import _format_recipients
from daily_streak.recipients import (
    resolve_native_recipients,
    scan_native_direct_message_recipients,
)
from daily_streak.tui import TuiController


def sample_tui_config(data_dir: Path, engine: str = "rust_wss") -> dict:
    return {
        "account_name": "w11user",
        "data_dir": str(data_dir),
        "engine": {"mode": engine},
        "cookie_file": "cookies.json",
        "recipients": [
            {"name": "Custom Huy", "username": "_kh.huyfn1", "uid": "7243283608315560966"},
            {"name": "Configured Long", "username": "huylong276"},
        ],
        "videos": ["https://www.tiktok.com/@test/video/1234567890"],
    }


class TestPhase2E7RecipientsScan(unittest.TestCase):
    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_scan_native_recipients_returns_name_and_display_name(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.scan_conversations.return_value = [
            {
                "recipient_uid": "7243283608315560966",
                "username": "_kh.huyfn1",
                "display_name": "h",
                "avatar_url": "https://p16.tiktokcdn.com/avatar1.jpg",
                "conversation_id": "0:1:7243283608315560966:7560756121511429140",
                "has_unread": False,
                "last_message_timestamp": 1794200680470918,
                "profile_resolved": True,
            },
            {
                "recipient_uid": "11223344",
                "username": "unnamed_user",
                "display_name": "",
                "avatar_url": None,
                "conversation_id": "0:1:11223344:7560756121511429140",
                "has_unread": True,
                "last_message_timestamp": 1794100000000000,
                "profile_resolved": False,
            },
        ]

        results = scan_native_direct_message_recipients({"cookie_file": "cookies.json"})
        self.assertEqual(len(results), 2)

        first = results[0]
        self.assertEqual(first["name"], "h")
        self.assertEqual(first["display_name"], "h")
        self.assertEqual(first["username"], "_kh.huyfn1")
        self.assertEqual(first["uid"], "7243283608315560966")
        self.assertTrue(first["profile_resolved"])

        # Second item had empty display_name -> falls back to username
        second = results[1]
        self.assertEqual(second["name"], "unnamed_user")
        self.assertEqual(second["display_name"], "unnamed_user")
        self.assertEqual(second["username"], "unnamed_user")
        self.assertFalse(second["profile_resolved"])

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_resolve_native_recipients_populates_name_and_display_name(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.resolve_recipients.return_value = [
            {
                "recipient_uid": "7243283608315560966",
                "username": "_kh.huyfn1",
                "display_name": "h",
                "avatar_url": "https://p16.tiktokcdn.com/avatar1.jpg",
                "profile_resolved": True,
            }
        ]

        resolved = resolve_native_recipients(["7243283608315560966"], {"cookie_file": "cookies.json"})
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["name"], "h")
        self.assertEqual(resolved[0]["display_name"], "h")
        self.assertEqual(resolved[0]["uid"], "7243283608315560966")
        self.assertTrue(resolved[0]["profile_resolved"])


class TestPhase2E7TuiCatalogMergeAndDeduplication(unittest.TestCase):
    def test_merge_deduplicates_by_uid_and_preserves_configured_name(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            # Discover Huy with a different display name ("h") returned from TikTok profile API
            discovered = [
                {
                    "name": "h",
                    "display_name": "h",
                    "username": "_kh.huyfn1",
                    "uid": "7243283608315560966",
                    "recipient_uid": "7243283608315560966",
                    "conversation_id": "0:1:7243283608315560966:7560756121511429140",
                    "avatar_url": "https://p16.tiktokcdn.com/avatar.jpg",
                    "profile_resolved": True,
                }
            ]

            ctrl._merge_recipients(discovered)
            rows = ctrl.recipient_rows()

            # Should not create a duplicate row (still 2 recipients)
            self.assertEqual(len(rows), 2)
            huy_row = next(r for r in rows if r["username"] == "_kh.huyfn1")

            # Preserves manually configured name "Custom Huy"
            self.assertEqual(huy_row["name"], "Custom Huy")
            self.assertEqual(huy_row["uid"], "7243283608315560966")
            self.assertEqual(huy_row["profile_status"], "Resolved")
            self.assertTrue(huy_row["profile_resolved"])
            self.assertTrue(huy_row["selected"])

    def test_merge_deduplicates_by_canonical_conversation_id(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            # Config has a recipient with conversation_id
            cfg["recipients"][1]["conversation_id"] = "0:1:6790873866824434689:7560756121511429140"
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            # Discovered has matching conversation_id but different username casing
            discovered = [
                {
                    "name": "HuyLong Real",
                    "display_name": "HuyLong Real",
                    "username": "HuyLong276",
                    "uid": "6790873866824434689",
                    "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                    "profile_resolved": True,
                }
            ]

            ctrl._merge_recipients(discovered)
            rows = ctrl.recipient_rows()
            self.assertEqual(len(rows), 2)
            long_row = next(r for r in rows if r["uid"] == "6790873866824434689")
            self.assertEqual(long_row["name"], "Configured Long")
            self.assertEqual(long_row["profile_status"], "Resolved")

    def test_newly_discovered_recipients_remain_unselected_by_default(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            # Discover brand new user
            discovered = [
                {
                    "name": "Long Anh",
                    "display_name": "Long Anh",
                    "username": "longanh_pvla",
                    "uid": "7111222333444",
                    "conversation_id": "0:1:7111222333444:7560756121511429140",
                    "profile_resolved": True,
                }
            ]

            ctrl._merge_recipients(discovered)
            rows = ctrl.recipient_rows()
            self.assertEqual(len(rows), 3)

            new_user = next(r for r in rows if r["username"] == "longanh_pvla")
            self.assertEqual(new_user["name"], "Long Anh")
            self.assertFalse(new_user["selected"])
            self.assertEqual(new_user["profile_status"], "Resolved")

    def test_unresolved_profile_displays_unresolved_status(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            discovered = [
                {
                    "name": "ghost_user",
                    "display_name": "",
                    "username": "ghost_user",
                    "uid": "999998888",
                    "conversation_id": "0:1:999998888:7560756121511429140",
                    "profile_resolved": False,
                }
            ]

            ctrl._merge_recipients(discovered)
            rows = ctrl.recipient_rows()
            ghost = next(r for r in rows if r["username"] == "ghost_user")
            self.assertEqual(ghost["profile_status"], "Unresolved")
            self.assertFalse(ghost["profile_resolved"])


class TestPhase2E7CliFormatting(unittest.TestCase):
    def test_format_recipients_uses_display_name_fallback(self) -> None:
        payload = {
            "recipients": [
                {"name": "", "display_name": "Long Anh", "username": "longanh_pvla"},
                {"name": "Huy", "display_name": "", "username": "huylong276"},
                {"name": "", "display_name": "", "username": "unknown_account"},
            ],
            "show_streaks": False,
        }

        output = _format_recipients(payload)
        self.assertIn("Long Anh  @longanh_pvla", output)
        self.assertIn("Huy  @huylong276", output)
        self.assertIn("(unnamed)  @unknown_account", output)
        self.assertNotIn("(unnamed)  @longanh_pvla", output)


class TestPhase2E7TuiDataTableColumns(unittest.IsolatedAsyncioTestCase):
    async def test_tui_mount_creates_5_columns_in_recipients_table(self) -> None:
        from daily_streak.tui import create_tui_app

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(controller=ctrl)

            async with app.run_test() as pilot:
                from textual.widgets import DataTable

                table = app.query_one("#recipients", DataTable)
                # Verify columns
                column_labels = [col.label.plain for col in table.columns.values()]
                self.assertEqual(
                    column_labels,
                    ["Selected", "Name", "Username", "Profile", "Streak"],
                )

                # Verify rows rendered
                self.assertEqual(len(table.rows), 2)
                row_0_cells = [table.get_cell_at((0, c)) for c in range(5)]
                self.assertEqual(row_0_cells[0], "✓")
                self.assertEqual(row_0_cells[1], "Custom Huy")
                self.assertEqual(row_0_cells[2], "@_kh.huyfn1")
                self.assertEqual(row_0_cells[3], "Configured")
                self.assertEqual(row_0_cells[4], "Chưa xác định")


class TestPhase2E7SafetyAndIndependence(unittest.IsolatedAsyncioTestCase):
    def test_streak_status_independent_from_profile_resolution(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            discovered = [
                {
                    "name": "Long Anh",
                    "display_name": "Long Anh",
                    "username": "longanh_pvla",
                    "uid": "7111222333444",
                    "profile_resolved": True,
                },
                {
                    "name": "unresolved_bob",
                    "display_name": "",
                    "username": "unresolved_bob",
                    "uid": "8111222333444",
                    "profile_resolved": False,
                },
            ]

            ctrl._merge_recipients(discovered)
            rows = ctrl.recipient_rows()

            resolved_item = next(r for r in rows if r["username"] == "longanh_pvla")
            unresolved_item = next(r for r in rows if r["username"] == "unresolved_bob")

            # Both have unknown streaks ("Chưa xác định")
            self.assertEqual(resolved_item["streak"], "Chưa xác định")
            self.assertEqual(unresolved_item["streak"], "Chưa xác định")

            # But their profile statuses are independent
            self.assertEqual(resolved_item["profile_status"], "Resolved")
            self.assertEqual(unresolved_item["profile_status"], "Unresolved")

    @patch("daily_streak.rust_adapter.RustEngineClient")
    async def test_scan_does_not_modify_config_file(self, mock_client_cls: MagicMock) -> None:
        import json

        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.scan_conversations.return_value = [
            {
                "recipient_uid": "999888777",
                "username": "brand_new_user",
                "display_name": "Brand New",
                "profile_resolved": True,
            }
        ]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = root / "config.json"
            cfg_data = sample_tui_config(root / "data")
            cfg_path.write_text(json.dumps(cfg_data, indent=2))
            orig_stat = cfg_path.stat().st_mtime_ns
            orig_content = cfg_path.read_text()

            ctrl = TuiController(cfg_path)
            # Run scan
            await ctrl.scan()

            # Verify in-memory catalog has the new user
            rows = ctrl.recipient_rows()
            self.assertEqual(len(rows), 3)

            # But config file remains completely untouched
            new_content = cfg_path.read_text()
            self.assertEqual(orig_content, new_content)
            saved_cfg = json.loads(new_content)
            self.assertEqual(len(saved_cfg["recipients"]), 2)
            self.assertEqual(
                [r["username"] for r in saved_cfg["recipients"]],
                ["_kh.huyfn1", "huylong276"],
            )

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_scan_native_invokes_no_browser_automation(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.scan_conversations.return_value = []

        with patch("daily_streak.recipient_actions.scan_recipients") as mock_browser_scan:
            scan_native_direct_message_recipients({"cookie_file": "cookies.json"})
            # Browser scan was never invoked
            mock_browser_scan.assert_not_called()

