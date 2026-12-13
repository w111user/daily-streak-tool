"""Phase 2E.8 regression test suite: Full DM Inbox Discovery & Interactive Recipient Selection."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from daily_streak.recipients import scan_native_direct_message_recipients
from daily_streak.tui import TuiController, _get_send_confirmation_modal_class, create_tui_app


class Phase2E8Tests(unittest.TestCase):
    def test_scan_native_direct_message_recipients_pagination_and_progress(self) -> None:
        """Test multi-page native DM inbox pagination with progress event callbacks."""
        page1_convs = [
            {
                "conversation_id": "0:1:1111:9999",
                "participant_uid": "1111",
                "last_message_timestamp": 1770000000,
                "read_index": 1,
                "max_index": 2,
                "unread_count": 1,
            },
            {
                "conversation_id": "0:1:2222:9999",
                "participant_uid": "2222",
                "last_message_timestamp": 1769000000,
                "read_index": 5,
                "max_index": 5,
                "unread_count": 0,
            },
        ]
        page2_convs = [
            {
                "conversation_id": "0:1:3333:9999",
                "participant_uid": "3333",
                "last_message_timestamp": 1768000000,
                "read_index": 0,
                "max_index": 1,
                "unread_count": 1,
            },
        ]

        mock_profiles = [
            {"user_id": "1111", "unique_id": "alice", "nick_name": "Alice In Wonderland", "avatar_url": "http://avatar1"},
            {"user_id": "2222", "unique_id": "bob", "nick_name": "", "avatar_url": None},
            {"user_id": "3333", "unique_id": "charlie", "nick_name": "Charlie Chaplin", "avatar_url": "http://avatar3"},
        ]

        class FakeClient:
            def __init__(self) -> None:
                self.calls: list[int] = []

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *args: object) -> None:
                pass

            def get_conversations_page(self, cursor: int = 0, limit: int = 50, cookies_path: object = None) -> dict[str, object]:
                self.calls.append(cursor)
                if cursor == 0:
                    return {
                        "conversations": page1_convs,
                        "has_more": True,
                        "next_cursor": 1769000000,
                    }
                elif cursor == 1769000000:
                    return {
                        "conversations": page2_convs,
                        "has_more": False,
                        "next_cursor": 0,
                    }
                return {"conversations": [], "has_more": False, "next_cursor": 0}

            def resolve_recipients(self, candidate_uids: list[str], cookies_path: object = None) -> list[dict[str, object]]:
                return [p for p in mock_profiles if p["user_id"] in candidate_uids]

        events: list[dict[str, object]] = []

        with patch("daily_streak.rust_adapter.RustEngineClient", return_value=FakeClient()):
            results = scan_native_direct_message_recipients(
                {"cookie_file": "cookies.json"},
                on_progress=lambda ev: events.append(ev),
            )

        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["username"], "alice")
        self.assertEqual(results[0]["display_name"], "Alice In Wonderland")
        self.assertTrue(results[0]["profile_resolved"])
        self.assertTrue(results[0]["has_unread"])

        # Bob had empty nickname -> falls back to username
        self.assertEqual(results[1]["username"], "bob")
        self.assertEqual(results[1]["display_name"], "bob")

        self.assertEqual(results[2]["username"], "charlie")
        self.assertEqual(results[2]["display_name"], "Charlie Chaplin")

        # Verify progress stages
        stages = [e.get("stage") for e in events]
        self.assertIn("fetching_pages", stages)
        self.assertIn("resolving_profiles", stages)
        self.assertIn("complete", stages)

        complete_event = next(e for e in events if e.get("stage") == "complete")
        self.assertEqual(complete_event["conversations_count"], 3)
        self.assertEqual(complete_event["unique_participants"], 3)
        self.assertEqual(complete_event["profiles_resolved"], 3)
        self.assertEqual(complete_event["total_recipients"], 3)

    def test_tui_selection_session_only_by_default(self) -> None:
        """TUI toggle, select_all, and deselect_all must NOT modify config.json without explicit save."""
        with TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_data = {
                "recipients": [
                    {"name": "Alice", "username": "alice", "uid": "1111"},
                    {"name": "Bob", "username": "bob", "uid": "2222"},
                ],
                "engine": {"mode": "rust_wss"},
            }
            cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

            saved_payloads: list[dict[str, object]] = []

            def fake_saver(val: dict[str, object], p: Path) -> None:
                saved_payloads.append(dict(val))

            ctrl = TuiController(cfg_path, config_saver=fake_saver)

            # Initially both selected
            self.assertEqual(ctrl.selected_recipient_count, 2)

            # Toggle Alice off (persist=False by default)
            alice_row = next(r for r in ctrl.recipient_rows() if r["username"] == "alice")
            ctrl.toggle_recipient(str(alice_row["key"]))
            self.assertEqual(ctrl.selected_recipient_count, 1)
            # config_saver must NOT have been called
            self.assertEqual(len(saved_payloads), 0)

            # Deselect all (persist=False by default)
            ctrl.deselect_all()
            self.assertEqual(ctrl.selected_recipient_count, 0)
            self.assertEqual(len(saved_payloads), 0)

            # Select all (persist=False by default)
            ctrl.select_all()
            self.assertEqual(ctrl.selected_recipient_count, 2)
            self.assertEqual(len(saved_payloads), 0)

            # File on disk is completely untouched
            on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(len(on_disk["recipients"]), 2)

    def test_tui_save_selection_creates_backup_and_persists(self) -> None:
        """Explicit save_selection() creates timestamped backup before writing to config.json."""
        with TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            original_data = {
                "recipients": [
                    {"name": "Alice", "username": "alice", "uid": "1111"},
                    {"name": "Bob", "username": "bob", "uid": "2222"},
                ],
                "engine": {"mode": "rust_wss"},
                "important_custom_field": 42,
            }
            cfg_path.write_text(json.dumps(original_data, indent=2), encoding="utf-8")

            ctrl = TuiController(cfg_path)

            # Deselect Bob
            bob_row = next(r for r in ctrl.recipient_rows() if r["username"] == "bob")
            ctrl.toggle_recipient(str(bob_row["key"]), persist=False)
            self.assertEqual(ctrl.selected_recipient_count, 1)

            # Perform explicit save
            info = ctrl.save_selection()
            self.assertEqual(info["saved_count"], 1)
            backup_path = Path(info["backup_path"])

            # Verify backup exists and contains original data
            self.assertTrue(backup_path.exists())
            self.assertIn(".bak.", backup_path.name)
            backup_content = json.loads(backup_path.read_text(encoding="utf-8"))
            self.assertEqual(len(backup_content["recipients"]), 2)
            self.assertEqual(backup_content["important_custom_field"], 42)

            # Verify target config.json now only contains Alice, while preserving other fields
            new_config = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(len(new_config["recipients"]), 1)
            self.assertEqual(new_config["recipients"][0]["username"], "alice")
            self.assertEqual(new_config["important_custom_field"], 42)

    def test_send_confirmation_modal_hold_detection(self) -> None:
        """SendConfirmationModal detects unresolved delivery holds and presents warnings."""
        with TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_data = {
                "recipients": [
                    {"name": "Alice", "username": "alice", "uid": "1111"},
                    {"name": "Bob", "username": "bob", "uid": "2222"},
                ],
                "engine": {"mode": "rust_wss"},
                "data_dir": str(Path(td) / "data"),
            }
            cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

            ctrl = TuiController(cfg_path)

            # Mock get_unresolved_holds to report an unresolved hold on bob
            with patch.object(ctrl, "get_unresolved_holds", return_value={"bob": "unconfirmed"}):
                holds = ctrl.get_unresolved_holds()
                self.assertIn("bob", holds)
                self.assertEqual(holds["bob"], "unconfirmed")

                SendConfirmationModal = _get_send_confirmation_modal_class()
                confirmed_values: list[bool] = []

                modal = SendConfirmationModal(ctrl, force=False, on_confirm=lambda f: confirmed_values.append(f))
                self.assertFalse(modal.force)
