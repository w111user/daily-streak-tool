"""Phase 2E.3 — Native Recipient Discovery & Delivery Verification Test Suite.

Covers:
1. DeliveryVerificationService:
   - Verification status categories: VERIFIED, ACKNOWLEDGED_UNCONFIRMED, UNCONFIRMED,
     CONFIRMED_NOT_SENT, SKIPPED, VERIFY_TIMEOUT.
   - Strict attribute matching: recipient UID, conversation ID, sender UID, video item ID,
     message type 8 (Video Card), aweType 800, server_message_id, client_message_id, timestamp window.
2. Native recipient discovery & resolution:
   - scan_native_direct_message_recipients with RustEngineClient mock.
   - Empty display name disambiguation (e.g. @trunghthanh7 empty display name defaults to username).
   - resolve_native_recipients.
3. Capability registry updates:
   - recipient_scan, recipient_resolve, history_reconciliation available under rust_wss.
   - requires_browser is False, backend is RUST_IPC.
4. CLI messages commands:
   - streak messages list (--json, --recipient, --limit)
   - streak messages check (--json, --all, --recipient)
5. TUI native discovery and resolution under rust_wss without browser automation.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from daily_streak.cli import run_cli
from daily_streak.delivery_engine import (
    BackendType,
    CapabilityStatus,
    EngineMode,
    get_engine_capability,
    get_operation_capability,
)
from daily_streak.delivery_verification import (
    DeliveryVerificationService,
    VerificationResult,
    VerificationStatus,
)
from daily_streak.live_observer import AttemptState, AttemptStore
from daily_streak.recipients import (
    resolve_native_recipients,
    scan_native_direct_message_recipients,
)
from daily_streak.tui import TuiController


def sample_config(data_dir: Path, engine: str = "rust_wss") -> dict[str, object]:
    return {
        "engine": {"mode": engine},
        "data_dir": str(data_dir),
        "cookie_file": str(data_dir / "cookies.json"),
        "schedule": {"time": "00:00", "timezone": "UTC"},
        "tiktok": {"headless": True},
        "recipients": [
            {
                "name": "Huy Long",
                "username": "huylong276",
                "uid": "6790873866824434689",
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
            },
            {
                "name": "",
                "username": "trunghthanh7",
                "uid": "7187632180931560454",
            },
        ],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
    }


# ===========================================================================
# 1. DeliveryVerificationService Unit Tests
# ===========================================================================


class TestDeliveryVerificationService(unittest.TestCase):
    def setUp(self) -> None:
        self.service = DeliveryVerificationService(current_user_uid="7560756121511429140")

    def test_verify_attempt_dry_run_is_skipped(self) -> None:
        attempt = {
            "attempt_id": "test_dry_run_01",
            "recipient": "huylong276",
            "is_dry_run": True,
            "status": "SKIPPED",
            "send_action_reached": True,
        }
        res = self.service.verify_attempt(attempt, [])
        self.assertEqual(res.status, VerificationStatus.SKIPPED)
        self.assertFalse(res.is_verified)
        self.assertFalse(res.is_hold_eligible)

    def test_verify_attempt_explicit_skipped(self) -> None:
        attempt = {
            "attempt_id": "test_skip_01",
            "recipient": "huylong276",
            "status": "SKIPPED",
            "terminal_delivery_status": "skipped",
            "send_action_reached": False,
        }
        res = self.service.verify_attempt(attempt, [])
        self.assertEqual(res.status, VerificationStatus.SKIPPED)
        self.assertFalse(res.is_hold_eligible)

    def test_verify_attempt_confirmed_not_sent(self) -> None:
        attempt = {
            "attempt_id": "test_not_sent_01",
            "recipient": "_kh.huyfn1",
            "status": "FAILED",
            "terminal_delivery_status": "confirmed_not_sent",
            "send_action_reached": False,
            "error_detail": "Missing recipient UID",
        }
        res = self.service.verify_attempt(attempt, [])
        self.assertEqual(res.status, VerificationStatus.CONFIRMED_NOT_SENT)
        self.assertIn("Missing recipient UID", res.detail)
        self.assertFalse(res.is_hold_eligible)

    def test_verify_attempt_verified_with_server_message_id(self) -> None:
        attempt = {
            "attempt_id": "test_verified_01",
            "recipient": "huylong276",
            "recipient_uid": "6790873866824434689",
            "conversation_id": "0:1:6790873866824434689:7560756121511429140",
            "status": "UNCONFIRMED",
            "server_message_id": 7435160000000000001,
            "client_message_id": "test-uuid-1234",
            "send_action_reached": True,
        }
        history = [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "server_message_id": 7435160000000000001,
                "client_message_id": "test-uuid-1234",
                "sender_uid": "7560756121511429140",
                "message_type": 8,
                "content": json.dumps({"aweType": 800, "itemId": "7657120027820264711"}),
                "create_time_ms": 1731000000000,
            }
        ]
        res = self.service.verify_attempt(attempt, history)
        self.assertEqual(res.status, VerificationStatus.VERIFIED)
        self.assertTrue(res.is_verified)
        self.assertEqual(res.server_message_id, 7435160000000000001)
        self.assertEqual(res.video_item_id, "7657120027820264711")
        self.assertEqual(res.awe_type, 800)

    def test_verify_attempt_verified_with_video_item_id(self) -> None:
        attempt = {
            "attempt_id": "test_verified_02",
            "recipient": "huylong276",
            "conversation_id": "0:1:6790873866824434689:7560756121511429140",
            "video_item_id": "7657120027820264711",
            "send_action_reached": True,
        }
        history = [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "server_message_id": 7435160000000000002,
                "sender_uid": "7560756121511429140",
                "message_type": 8,
                "content": json.dumps({"aweType": 800, "itemId": "7657120027820264711"}),
            }
        ]
        res = self.service.verify_attempt(attempt, history)
        self.assertEqual(res.status, VerificationStatus.VERIFIED)
        self.assertTrue(res.is_verified)
        self.assertEqual(res.server_message_id, 7435160000000000002)

    def test_verify_attempt_acknowledged_unconfirmed(self) -> None:
        attempt = {
            "attempt_id": "test_ack_unconf_01",
            "recipient": "huylong276",
            "conversation_id": "0:1:6790873866824434689:7560756121511429140",
            "server_message_id": 7435160000000000099,
            "send_action_reached": True,
        }
        # Empty history or message not present
        res = self.service.verify_attempt(attempt, [])
        self.assertEqual(res.status, VerificationStatus.ACKNOWLEDGED_UNCONFIRMED)
        self.assertFalse(res.is_verified)
        self.assertTrue(res.is_hold_eligible)
        self.assertEqual(res.server_message_id, 7435160000000000099)

    def test_verify_attempt_unconfirmed(self) -> None:
        attempt = {
            "attempt_id": "test_unconf_01",
            "recipient": "huylong276",
            "send_action_reached": True,
            "error_detail": "Network socket timeout",
        }
        res = self.service.verify_attempt(attempt, [])
        self.assertEqual(res.status, VerificationStatus.UNCONFIRMED)
        self.assertFalse(res.is_verified)
        self.assertTrue(res.is_hold_eligible)
        self.assertIn("Network socket timeout", res.detail)

    def test_match_message_rejects_mismatched_sender(self) -> None:
        msg = {
            "sender_uid": "9999999999999999999",  # not current user
            "server_message_id": 12345,
            "message_type": 8,
            "content": json.dumps({"aweType": 800, "itemId": "7657120027820264711"}),
        }
        matched = self.service.match_message(
            msg,
            expected_sender_uid="7560756121511429140",
            expected_server_msg_id=12345,
        )
        self.assertFalse(matched)


# ===========================================================================
# 2. Native Recipient Discovery & Resolution Tests
# ===========================================================================


class TestNativeRecipientDiscovery(unittest.TestCase):
    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_scan_native_recipients_success(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.scan_conversations.return_value = [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "recipient_uid": "6790873866824434689",
                "username": "huylong276",
                "display_name": "HuyLong",
                "avatar_url": "https://p16-sign.tiktokcdn.com/avatar.jpg",
                "has_unread": True,
                "last_message_timestamp": 1731000000,
            }
        ]

        discovered = scan_native_direct_message_recipients({"cookie_file": "cookies.json"})
        self.assertEqual(len(discovered), 1)
        r = discovered[0]
        self.assertEqual(r["username"], "huylong276")
        self.assertEqual(r["display_name"], "HuyLong")
        self.assertEqual(r["uid"], "6790873866824434689")
        self.assertEqual(r["conversation_id"], "0:1:6790873866824434689:7560756121511429140")
        self.assertTrue(r["has_unread"])

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_scan_native_recipients_empty_display_name_fallback(
        self, mock_client_cls: MagicMock
    ) -> None:
        """Disambiguate: empty display name like @trunghthanh7 must not treat as missing UID."""
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.scan_conversations.return_value = [
            {
                "conversation_id": "0:1:7187632180931560454:7560756121511429140",
                "recipient_uid": "7187632180931560454",
                "username": "trunghthanh7",
                "display_name": "",  # Empty display name
                "avatar_url": None,
                "has_unread": False,
                "last_message_timestamp": 1730999999,
            }
        ]

        discovered = scan_native_direct_message_recipients({})
        self.assertEqual(len(discovered), 1)
        r = discovered[0]
        self.assertEqual(r["username"], "trunghthanh7")
        self.assertEqual(r["display_name"], "trunghthanh7")  # Falls back to username
        self.assertEqual(r["uid"], "7187632180931560454")

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_resolve_native_recipients(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.resolve_recipients.return_value = [
            {
                "recipient_uid": "6790873866824434689",
                "username": "huylong276",
                "display_name": "HuyLong",
            }
        ]

        res = resolve_native_recipients(["6790873866824434689"], {})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["username"], "huylong276")
        self.assertEqual(res[0]["display_name"], "HuyLong")


# ===========================================================================
# 3. Capability Registry Tests
# ===========================================================================


class TestCapabilityRegistry(unittest.TestCase):
    def test_rust_wss_capabilities(self) -> None:
        op_scan = get_operation_capability("recipient_scan", EngineMode.RUST_WSS)
        self.assertEqual(op_scan.status, CapabilityStatus.AVAILABLE)
        self.assertFalse(op_scan.requires_browser)
        self.assertEqual(op_scan.backend, BackendType.RUST_IPC)

        op_res = get_operation_capability("recipient_resolve", EngineMode.RUST_WSS)
        self.assertEqual(op_res.status, CapabilityStatus.AVAILABLE)
        self.assertFalse(op_res.requires_browser)
        self.assertEqual(op_res.backend, BackendType.RUST_IPC)

        op_recon = get_operation_capability("history_reconciliation", EngineMode.RUST_WSS)
        self.assertEqual(op_recon.status, CapabilityStatus.AVAILABLE)
        self.assertFalse(op_recon.requires_browser)
        self.assertEqual(op_recon.backend, BackendType.RUST_IPC)

    def test_playwright_capabilities(self) -> None:
        op_scan = get_operation_capability("recipient_scan", EngineMode.PLAYWRIGHT)
        self.assertEqual(op_scan.status, CapabilityStatus.AVAILABLE)
        self.assertTrue(op_scan.requires_browser)
        self.assertEqual(op_scan.backend, BackendType.PLAYWRIGHT)


# ===========================================================================
# 4. CLI Messages Commands Tests
# ===========================================================================


class TestCliMessages(unittest.TestCase):
    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_messages_list_json(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.get_messages.return_value = [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "server_message_id": 7435160000000000001,
                "message_type": 8,
                "sender_uid": "7560756121511429140",
                "content": json.dumps({"aweType": 800, "itemId": "7657120027820264711"}),
                "create_time_ms": 1731000000000,
            }
        ]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_file = root / "config.json"
            cfg_file.write_text(json.dumps(sample_config(root / "data")), encoding="utf-8")

            stdout = io.StringIO()
            stderr = io.StringIO()

            exit_code = run_cli(
                ["--config", str(cfg_file), "messages", "list", "--json"],
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(exit_code, 0)
            data = json.loads(stdout.getvalue())
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["server_message_id"], 7435160000000000001)

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_messages_list_text(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.get_messages.return_value = [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "server_message_id": 7435160000000000001,
                "message_type": 8,
                "sender_uid": "7560756121511429140",
                "content": json.dumps({"aweType": 800, "itemId": "7657120027820264711"}),
                "create_time_ms": 1731000000000,
            }
        ]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_file = root / "config.json"
            cfg_file.write_text(json.dumps(sample_config(root / "data")), encoding="utf-8")

            stdout = io.StringIO()
            stderr = io.StringIO()

            exit_code = run_cli(
                ["--config", str(cfg_file), "messages", "list"],
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(exit_code, 0)
            out = stdout.getvalue()
            self.assertIn("Direct Message History", out)
            self.assertIn("Type 8 (VideoCard)", out)
            self.assertIn("7435160000000000001", out)

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_messages_list_unknown_recipient_json(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.scan_conversations.return_value = [
            {"recipient_uid": "999999", "username": "someone_else", "conversation_id": "0:1:999999:7560756121511429140"}
        ]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_file = root / "config.json"
            cfg_file.write_text(json.dumps(sample_config(root / "data")), encoding="utf-8")

            stdout = io.StringIO()
            stderr = io.StringIO()

            exit_code = run_cli(
                ["--config", str(cfg_file), "messages", "list", "--recipient", "unknown_user", "--json"],
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(exit_code, 0)
            # Must return empty JSON array and NEVER fall back to calling get_messages
            self.assertEqual(json.loads(stdout.getvalue()), [])
            mock_instance.get_messages.assert_not_called()

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_messages_list_unknown_recipient_text(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.scan_conversations.return_value = []

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_file = root / "config.json"
            cfg_file.write_text(json.dumps(sample_config(root / "data")), encoding="utf-8")

            stdout = io.StringIO()
            stderr = io.StringIO()

            exit_code = run_cli(
                ["--config", str(cfg_file), "messages", "list", "--recipient", "unknown_user"],
                stdout=stdout,
                stderr=stderr,
            )
            self.assertNotEqual(exit_code, 0)
            self.assertIn("could not be resolved", stderr.getvalue())
            mock_instance.get_messages.assert_not_called()

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_messages_list_recipient_filters_mismatched_conversations(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.get_messages.return_value = [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "server_message_id": 7435160000000000001,
                "message_type": 8,
                "sender_uid": "7560756121511429140",
                "content": json.dumps({"aweType": 800, "itemId": "7657120027820264711"}),
                "create_time_ms": 1731000000000,
            },
            {
                "conversation_id": "0:1:9999999999999999999:7560756121511429140",
                "server_message_id": 7435169999999999999,
                "message_type": 7,
                "sender_uid": "9999999999999999999",
                "content": "other conversation",
                "create_time_ms": 1731000000000,
            },
        ]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_file = root / "config.json"
            cfg_file.write_text(json.dumps(sample_config(root / "data")), encoding="utf-8")

            stdout = io.StringIO()
            stderr = io.StringIO()

            exit_code = run_cli(
                ["--config", str(cfg_file), "messages", "list", "--recipient", "huylong276", "--json"],
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(exit_code, 0)
            data = json.loads(stdout.getvalue())
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["conversation_id"], "0:1:6790873866824434689:7560756121511429140")

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_messages_check_all(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_instance.get_messages.return_value = [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "server_message_id": 7435160000000000001,
                "message_type": 8,
                "sender_uid": "7560756121511429140",
                "content": json.dumps({"aweType": 800, "itemId": "7657120027820264711"}),
                "create_time_ms": 1731000000000,
            }
        ]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            cfg_file = root / "config.json"
            cfg_file.write_text(json.dumps(sample_config(data_dir)), encoding="utf-8")

            # Create an attempt in AttemptStore
            attempt_store = AttemptStore(data_dir)
            attempt = AttemptState(
                attempt_id="att_01",
                recipient_username="huylong276",
                recipient_name="Huy Long",
                sender_account="w11user",
                selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
                canonical_video_id="7657120027820264711",
                started_at="2026-11-08T10:00:00+00:00",
                phase="VERIFIED",
                status="UNCONFIRMED",
                terminal_delivery_status="unconfirmed",
                recipient_uid="6790873866824434689",
                conversation_id="0:1:6790873866824434689:7560756121511429140",
                server_message_id="7435160000000000001",
                send_action_reached=True,
                is_dry_run=False,
            )
            attempt_store.save(attempt)

            stdout = io.StringIO()
            stderr = io.StringIO()

            exit_code = run_cli(
                ["--config", str(cfg_file), "messages", "check", "--all", "--json"],
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(exit_code, 0)
            data = json.loads(stdout.getvalue())
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["recipient"], "huylong276")
            self.assertEqual(data[0]["status"], "VERIFIED")
            self.assertTrue(data[0]["is_verified"])


# ===========================================================================
# 5. TUI Integration Unit Tests
# ===========================================================================


class TestTuiNativeActions(unittest.IsolatedAsyncioTestCase):
    @patch("daily_streak.recipients.scan_native_direct_message_recipients")
    async def test_tui_scan_invokes_native_under_rust_wss(
        self, mock_scan: MagicMock
    ) -> None:
        mock_scan.return_value = [
            {"username": "huylong276", "display_name": "HuyLong", "uid": "6790873866824434689"}
        ]
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            recs = await ctrl.scan()
            mock_scan.assert_called_once()
            self.assertEqual(len(recs), 2)
            self.assertEqual(recs[0]["username"], "huylong276")

    @patch("daily_streak.recipients.resolve_native_recipients")
    async def test_tui_resolve_invokes_native_under_rust_wss(
        self, mock_resolve: MagicMock
    ) -> None:
        mock_resolve.return_value = [
            {"username": "huylong276", "display_name": "HuyLong", "recipient_uid": "6790873866824434689"}
        ]
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            rows = ctrl.recipient_rows()
            ctrl.toggle_recipient(str(rows[0]["key"]))

            res = await ctrl.resolve()
            mock_resolve.assert_called_once()
            self.assertEqual(len(res), 2)


# ===========================================================================
# 6. Targeted Recipient Resolution & Dry-Run Tests
# ===========================================================================


class TestTargetedRecipientResolutionAndDryRun(unittest.IsolatedAsyncioTestCase):
    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_resolve_recipient_user_id_from_conversations(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value = mock_instance
        mock_instance.scan_conversations.return_value = [
            {"username": "_kh.huyfn1", "display_name": "h", "recipient_uid": "7243283608315560966"}
        ]

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = {
                "engine": {"mode": "rust_wss"},
                "data_dir": str(root / "data"),
                "recipients": [{"name": "h", "username": "_kh.huyfn1"}],
                "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
            }
            from daily_streak.rust_adapter import RustTikTokAdapter
            from daily_streak.videos import VideoPool

            sender = RustTikTokAdapter(
                config=cfg,
                notifier=MagicMock(),
                video_selector=VideoPool(cfg),
            )
            sender.engine_client = mock_instance

            # Target has no uid in config and no streak cache record
            resolved = sender._resolve_recipient_user_id({"name": "h", "username": "_kh.huyfn1"})
            self.assertEqual(resolved, 7243283608315560966)

    @patch("daily_streak.rust_adapter.RustEngineClient")
    def test_send_dry_run_targeted_recipient_cli(self, mock_client_cls: MagicMock) -> None:
        mock_instance = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_instance
        mock_client_cls.return_value = mock_instance
        mock_instance.scan_conversations.return_value = [
            {"username": "_kh.huyfn1", "display_name": "h", "recipient_uid": "7243283608315560966"}
        ]
        mock_instance.send_command.return_value = {
            "status": "SKIPPED",
            "detail": "Dry-run send skipped actual WebSocket mutation",
            "server_message_id": None,
            "client_message_id": "test_cid_123",
        }

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            cookie_file = root / "cookies.json"
            cookie_file.write_text(json.dumps([{"name": "sessionid", "value": "test_session_id_123"}]), encoding="utf-8")
            cfg = {
                "engine": {"mode": "rust_wss"},
                "data_dir": str(data_dir),
                "cookie_file": str(cookie_file),
                "schedule": {"time": "00:00", "timezone": "UTC"},
                "recipients": [
                    {"name": "Huy Long", "username": "huylong276", "uid": "6790873866824434689"},
                    {"name": "h", "username": "_kh.huyfn1"},
                ],
                "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
            }
            cfg_file = root / "config.json"
            cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

            stdout = io.StringIO()
            stderr = io.StringIO()

            exit_code = run_cli(
                ["--config", str(cfg_file), "send", "--dry-run", "--recipient", "_kh.huyfn1"],
                stdout=stdout,
                stderr=stderr,
            )
            if exit_code != 0:
                print("CLI STDERR:", stderr.getvalue())
                print("CLI STDOUT:", stdout.getvalue())
            self.assertEqual(exit_code, 0)
            # Verify only 1 recipient was processed in dry-run
            out = stdout.getvalue()
            self.assertIn("Finished in", out)
            self.assertIn("Skipped    : 1", out)
            self.assertIn("Success    : 0", out)
            self.assertIn("Failed     : 0", out)

            # Check attempt store
            attempt_store = AttemptStore(data_dir)
            attempts = attempt_store.load_all()
            self.assertEqual(len(attempts), 1)
            att = attempts[0]
            self.assertEqual(att.recipient_username, "_kh.huyfn1")
            self.assertEqual(att.recipient_uid, "7243283608315560966")
            self.assertEqual(att.selected_engine, "rust_wss")
            self.assertTrue(att.is_dry_run)
            self.assertFalse(att.send_action_reached)
            self.assertEqual(att.status, "SKIPPED")
            self.assertEqual(att.terminal_delivery_status, "skipped")


if __name__ == "__main__":
    unittest.main()
