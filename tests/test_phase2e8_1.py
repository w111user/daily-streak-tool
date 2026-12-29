"""Phase 2E.8.1 tests: Complete DM inbox pagination, continuation state, and catalog integrity."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import MagicMock, patch

from daily_streak.recipients import scan_native_direct_message_recipients
from daily_streak.tui import TuiController, _CatalogRecipient


def make_conv(cid: str, p_uid: str, ts: int = 1794200000000) -> dict[str, Any]:
    return {
        "conversation_id": cid,
        "participant_uid": p_uid,
        "last_message_timestamp": ts,
        "read_index": 10,
        "max_index": 10,
        "unread_count": 0,
    }


class TestPhase2E81Pagination(unittest.TestCase):
    """Test pagination bounds, termination, cycle detection, and resumption."""

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_complete_pagination_terminates_on_has_more_false(self, mock_client_cls: Any) -> None:
        """Scan terminates with COMPLETE when has_more=False is reached."""
        client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = client

        # Page 1 -> has_more=True, Page 2 -> has_more=False (terminal)
        client.get_conversations_page.side_effect = [
            {
                "conversations": [make_conv("0:1:111:999", "111")],
                "has_more": True,
                "next_cursor": 100,
                "tag9_count": 1,
                "tag2_count": 0,
            },
            {
                "conversations": [make_conv("0:1:222:999", "222")],
                "has_more": False,
                "next_cursor": 200,
                "tag9_count": 1,
                "tag2_count": 0,
            },
        ]
        client.resolve_recipients.return_value = [
            {"user_id": "111", "unique_id": "user111", "nick_name": "User 111"},
            {"user_id": "222", "unique_id": "user222", "nick_name": "User 222"},
        ]

        progress_events = []
        meta = scan_native_direct_message_recipients(
            {"cookie_file": "cookies.json"},
            on_progress=lambda e: progress_events.append(e),
            return_metadata=True,
        )

        self.assertIsInstance(meta, dict)
        self.assertEqual(meta["status"], "COMPLETE")
        self.assertFalse(meta["has_more"])
        self.assertEqual(meta["pages_scanned"], 2)
        self.assertEqual(meta["last_cursor"], 200)
        self.assertEqual(len(meta["recipients"]), 2)
        self.assertEqual(progress_events[-1]["status"], "COMPLETE")

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_reaches_safety_ceiling_reports_incomplete_never_complete(self, mock_client_cls: Any) -> None:
        """Scan reaching max_pages with has_more=True reports INCOMPLETE, never COMPLETE."""
        client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = client

        # Pages always return has_more=True
        client.get_conversations_page.side_effect = lambda cursor, limit, cookies_path: {
            "conversations": [make_conv(f"0:1:{cursor + 1}:999", str(cursor + 1))],
            "has_more": True,
            "next_cursor": cursor + 10,
            "tag9_count": 1,
            "tag2_count": 0,
        }
        client.resolve_recipients.side_effect = lambda uids, cookies_path: [
            {"user_id": uid, "unique_id": f"user_{uid}", "nick_name": f"Name {uid}"}
            for uid in uids
        ]

        progress_events = []
        meta = scan_native_direct_message_recipients(
            {"cookie_file": "cookies.json"},
            max_pages=3,
            on_progress=lambda e: progress_events.append(e),
            return_metadata=True,
        )

        self.assertIsInstance(meta, dict)
        self.assertEqual(meta["status"], "INCOMPLETE")
        self.assertTrue(meta["has_more"])
        self.assertEqual(meta["pages_scanned"], 3)
        self.assertEqual(meta["last_cursor"], 30)
        self.assertEqual(progress_events[-1]["status"], "INCOMPLETE")

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_cursor_cycle_detection(self, mock_client_cls: Any) -> None:
        """Scan terminates with CURSOR_CYCLE when a cursor is repeated or stalls."""
        client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = client

        # Page 1 returns next_cursor=10, Page 2 returns next_cursor=10 (cycle/stall)
        client.get_conversations_page.side_effect = [
            {
                "conversations": [make_conv("0:1:111:999", "111")],
                "has_more": True,
                "next_cursor": 10,
                "tag9_count": 1,
                "tag2_count": 0,
            },
            {
                "conversations": [make_conv("0:1:222:999", "222")],
                "has_more": True,
                "next_cursor": 10, # stalls on 10!
                "tag9_count": 1,
                "tag2_count": 0,
            },
        ]
        client.resolve_recipients.return_value = []

        meta = scan_native_direct_message_recipients(
            {"cookie_file": "cookies.json"},
            return_metadata=True,
        )

        self.assertIsInstance(meta, dict)
        self.assertEqual(meta["status"], "CURSOR_CYCLE")
        self.assertEqual(meta["pages_scanned"], 2)

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_resumption_from_cursor_preserves_accumulated_participants(self, mock_client_cls: Any) -> None:
        """Scan starting from non-zero cursor preserves existing recipients."""
        client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = client

        existing = [{
            "uid": "111",
            "conversation_id": "0:1:111:999",
            "name": "User 111",
            "username": "user111",
        }]

        client.get_conversations_page.return_value = {
            "conversations": [make_conv("0:1:222:999", "222")],
            "has_more": False,
            "next_cursor": 500,
            "tag9_count": 1,
            "tag2_count": 0,
        }
        client.resolve_recipients.return_value = [
            {"user_id": "222", "unique_id": "user222", "nick_name": "User 222"}
        ]

        meta = scan_native_direct_message_recipients(
            {"cookie_file": "cookies.json"},
            cursor=300,
            existing_recipients=existing,
            return_metadata=True,
        )

        self.assertIsInstance(meta, dict)
        self.assertEqual(meta["status"], "COMPLETE")
        self.assertEqual(meta["unique_participants"], 2)
        self.assertEqual(meta["recipients"][0]["uid"], "222")


class TestPhase2E81IdentityAndSelectionIntegrity(unittest.TestCase):
    """Test duplicate display names with distinct UIDs and catalog selection integrity."""

    def test_duplicate_display_names_with_distinct_uids_remain_distinct(self) -> None:
        """Two recipients with the same display name 'h' but different UIDs are never merged."""
        with TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            ctrl = TuiController(cfg_path, config_loader=lambda _: {"recipients": []})

            # Add two distinct participants who share the same display name 'h'
            p1 = {
                "name": "h",
                "display_name": "h",
                "username": "_kh.huyfn1",
                "uid": "7243283608315560966",
                "conversation_id": "0:1:7243283608315560966:7560756121511429140",
            }
            p2 = {
                "name": "h",
                "display_name": "h",
                "username": "other_h",
                "uid": "7189841974567945243",
                "conversation_id": "0:1:7189841974567945243:7560756121511429140",
            }

            ctrl._merge_recipients([p1, p2])

            rows = ctrl.recipient_rows()
            self.assertEqual(len(rows), 2, "Duplicate display names with distinct UIDs must produce 2 distinct rows")
            uids = {r["uid"] for r in rows}
            self.assertEqual(uids, {"7243283608315560966", "7189841974567945243"})
            usernames = {r["username"] for r in rows}
            self.assertEqual(usernames, {"_kh.huyfn1", "other_h"})

    def test_newly_discovered_recipients_remain_unselected(self) -> None:
        """Newly discovered recipients must default to selected=False."""
        with TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            ctrl = TuiController(cfg_path, config_loader=lambda _: {"recipients": []})

            p1 = {
                "name": "Alice",
                "username": "alice",
                "uid": "111",
                "conversation_id": "0:1:111:999",
            }
            ctrl._merge_recipients([p1])

            rows = ctrl.recipient_rows()
            self.assertEqual(len(rows), 1)
            self.assertFalse(rows[0]["selected"], "Discovered recipient must be unselected by default")
            self.assertEqual(ctrl.selected_recipient_count, 0)


if __name__ == "__main__":
    unittest.main()
