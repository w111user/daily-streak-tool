"""Regression tests for Phase 2E.6: Native Message History & Delivery Reconciliation."""

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from unittest.mock import MagicMock, patch

import pytest

from daily_streak.cli import run_cli
from daily_streak.delivery_verification import (
    DeliveryVerificationService,
    VerificationResult,
    VerificationStatus,
)
from daily_streak.live_observer import AttemptState, AttemptStore
from daily_streak.models import DeliveryStatus, RecipientResult, RecipientStatus, RunSummary
from daily_streak.history import RunHistoryStore


def test_01_messages_list_recipient_defaults_to_recent_microsecond_window():
    """streak messages list --recipient defaults to 24-hour ago microsecond cursor."""
    with patch("daily_streak.rust_adapter.RustEngineClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_client
        mock_client.scan_conversations.return_value = [
            {
                "username": "testuser",
                "recipient_uid": "12345678",
                "conversation_id": "0:1:12345678:87654321",
            }
        ]
        mock_client.get_messages.return_value = []

        now_us = int(time.time() * 1_000_000)
        expected_min_cursor = now_us - int(86500 * 1_000_000)
        expected_max_cursor = now_us - int(86300 * 1_000_000)

        code = run_cli(["messages", "list", "--recipient", "testuser", "--json"])
        assert code == 0

        mock_client.get_messages.assert_called_once()
        call_kwargs = mock_client.get_messages.call_args[1]
        passed_cursor = call_kwargs.get("cursor")
        assert passed_cursor is not None
        assert expected_min_cursor <= passed_cursor <= expected_max_cursor
        assert call_kwargs.get("conversation_id") == "0:1:12345678:87654321"


def test_02_explicit_cursor_passed_unchanged():
    """Explicitly provided cursor value is passed unchanged to get_messages."""
    with patch("daily_streak.rust_adapter.RustEngineClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_client
        mock_client.scan_conversations.return_value = [
            {"username": "testuser", "recipient_uid": "12345678", "conversation_id": "0:1:12345678:87654321"}
        ]
        mock_client.get_messages.return_value = []

        explicit_cursor = 1794200000000000
        code = run_cli(["messages", "list", "--recipient", "testuser", "--cursor", str(explicit_cursor), "--json"])
        assert code == 0

        call_kwargs = mock_client.get_messages.call_args[1]
        assert call_kwargs.get("cursor") == explicit_cursor


def test_03_negative_cursor_rejected():
    """Negative cursor value is rejected with usage/configuration error."""
    code = run_cli(["messages", "list", "--cursor", "-100"])
    assert code != 0


def test_04_empty_history_vs_failure_distinction():
    """Empty history returns exit 0 with [], whereas exception returns non-zero."""
    with patch("daily_streak.rust_adapter.RustEngineClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_client
        mock_client.scan_conversations.return_value = [
            {"username": "testuser", "recipient_uid": "12345678", "conversation_id": "0:1:12345678:87654321"}
        ]
        mock_client.get_messages.return_value = []

        # When conversation resolved and returns empty list:
        code_empty = run_cli(["messages", "list", "--recipient", "testuser", "--json"])
        assert code_empty == 0

        # When transport throws error:
        mock_client.get_messages.side_effect = RuntimeError("transport error: connection reset")
        code_err = run_cli(["messages", "list", "--recipient", "testuser", "--json"])
        assert code_err != 0


def test_05_timestamp_normalization_and_precision():
    """Incident timestamp 1794200680470918 is correctly normalized without year-58865 overflow."""
    service = DeliveryVerificationService()
    incident_micros = 1794200680470918
    incident_millis = 1794200680470

    msg = {
        "conversation_id": "0:1:7243283608315560966:7560756121511429140",
        "server_message_id": 7706033229488850450,
        "create_time_us": incident_micros,
        "create_time_ms": incident_millis,
        "message_type": 8,
        "sender_uid": 7560756121511429140,
        "content": '{"aweType":800,"itemId":"7657120027820264711"}',
    }

    attempt = {
        "attempt_id": "rust_wss_1794200670_6e2f04",
        "recipient": "_kh.huyfn1",
        "recipient_uid": "7243283608315560966",
        "sender_uid": 7560756121511429140,
        "conversation_id": "0:1:7243283608315560966:7560756121511429140",
        "server_message_id": 7706033229488850450,
        "started_at": "2026-11-09T05:04:30.254412+00:00",
        "send_action_reached": True,
        "status": "ACKNOWLEDGED_UNCONFIRMED",
    }

    result = service.verify_attempt(attempt, [msg], expected_video_id="7657120027820264711")
    assert result.status == VerificationStatus.VERIFIED
    assert result.create_time_us == incident_micros
    assert result.create_time_ms == incident_millis

    # Seconds precision
    sec = result.create_time_us / 1_000_000.0
    dt = datetime.fromtimestamp(sec, tz=timezone.utc)
    assert dt.year == 2026
    assert dt.month == 11
    assert dt.day == 9
    assert dt.hour == 5
    assert dt.minute == 4
    assert dt.second == 40


def test_06_matching_ack_and_history_message_transitions_to_verified():
    """Matching ACK and history message transitions attempt to VERIFIED."""
    service = DeliveryVerificationService()
    attempt = {
        "attempt_id": "test_attempt_01",
        "recipient": "alice",
        "recipient_uid": "111",
        "sender_uid": "222",
        "conversation_id": "0:1:111:222",
        "server_message_id": 7700000000000001,
        "started_at": "2026-11-09T05:00:00+00:00",
        "send_action_reached": True,
        "status": "ACKNOWLEDGED_UNCONFIRMED",
    }

    history = [
        {
            "conversation_id": "0:1:111:222",
            "server_message_id": 7700000000000001,
            "sender_uid": 222,
            "message_type": 8,
            "create_time_us": 1794200000000000,
            "content": '{"aweType":800,"itemId":"999"}',
        }
    ]

    res = service.verify_attempt(attempt, history, expected_video_id="999")
    assert res.status == VerificationStatus.VERIFIED
    assert res.is_verified is True


def test_07_mismatched_server_message_id_remains_unresolved():
    """Mismatched server message ID leaves attempt ACKNOWLEDGED_UNCONFIRMED."""
    service = DeliveryVerificationService()
    attempt = {
        "attempt_id": "test_attempt_02",
        "recipient": "alice",
        "recipient_uid": "111",
        "sender_uid": "222",
        "conversation_id": "0:1:111:222",
        "server_message_id": 7700000000000001,
        "started_at": "2026-11-09T05:00:00+00:00",
        "send_action_reached": True,
        "status": "ACKNOWLEDGED_UNCONFIRMED",
    }

    history = [
        {
            "conversation_id": "0:1:111:222",
            "server_message_id": 8888888888888888, # different message
            "sender_uid": 222,
            "message_type": 8,
            "create_time_us": 1794200000000000,
            "content": '{"aweType":800,"itemId":"123"}',
        }
    ]

    res = service.verify_attempt(attempt, history, expected_video_id="999")
    assert res.status == VerificationStatus.ACKNOWLEDGED_UNCONFIRMED
    assert res.is_verified is False
    assert res.is_hold_eligible is True


def test_08_dry_run_attempt_cannot_be_marked_verified():
    """Dry run attempts return SKIPPED, never VERIFIED."""
    service = DeliveryVerificationService()
    attempt = {
        "attempt_id": "test_dry_run_01",
        "recipient": "alice",
        "recipient_uid": "111",
        "sender_uid": "222",
        "is_dry_run": True,
        "status": "SKIPPED",
        "terminal_delivery_status": "skipped",
    }
    history = [
        {
            "conversation_id": "0:1:111:222",
            "server_message_id": 7700000000000001,
            "sender_uid": 222,
            "message_type": 8,
            "create_time_us": 1794200000000000,
            "content": '{"aweType":800,"itemId":"999"}',
        }
    ]
    res = service.verify_attempt(attempt, history)
    assert res.status == VerificationStatus.SKIPPED
    assert res.is_verified is False


def test_09_historical_reconciliation_touches_only_specified_attempt(tmp_path: Path):
    """Reconciling a single historical attempt touches only that attempt file."""
    attempt_store = AttemptStore(tmp_path)

    # Attempt 1: target incident
    att1 = AttemptState(
        attempt_id="rust_wss_1794200670_6e2f04",
        recipient_username="_kh.huyfn1",
        recipient_name="h",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-09T05:04:30.254412+00:00",
        status="ACKNOWLEDGED_UNCONFIRMED",
        phase="completed",
        send_action_reached=True,
        server_message_id="7706033229488850450",
        terminal_delivery_status="unconfirmed",
    )
    attempt_store.save(att1)

    # Attempt 2: unrelated recipient on unresolved hold
    att2 = AttemptState(
        attempt_id="unrelated_attempt_999",
        recipient_username="other_user",
        recipient_name="Other",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-09T05:00:00+00:00",
        status="ACKNOWLEDGED_UNCONFIRMED",
        phase="completed",
        send_action_reached=True,
        server_message_id="123456",
        terminal_delivery_status="unconfirmed",
    )
    attempt_store.save(att2)

    # Before reconciliation: both are unresolved
    unresolved_before = attempt_store.get_unresolved_recipients()
    assert "_kh.huyfn1" in unresolved_before
    assert "other_user" in unresolved_before

    # Backup att1 record
    f1 = attempt_store._file_path(att1.attempt_id)
    backup_path = tmp_path / f"{f1.name}.bak"
    backup_path.write_bytes(f1.read_bytes())
    assert backup_path.exists()

    # Perform atomic update on att1 only
    att1.status = "VERIFIED"
    att1.terminal_delivery_status = "verified"
    att1.verification_source = "native_history_reconciliation_phase2e6"
    att1.reconciliation_result = {
        "reconciled_at": datetime.now(timezone.utc).isoformat(),
        "matched_server_message_id": 7706033229488850450,
        "matched_conversation_id": "0:1:7243283608315560966:7560756121511429140",
        "video_item_id": "7657120027820264711",
        "message_type": 8,
        "awe_type": 800,
    }
    attempt_store.save(att1)

    # Also persist verification record
    attempt_store.save_manual_verification(
        att1.attempt_id,
        {
            "attempt_id": att1.attempt_id,
            "status": "verified",
            "delivery_status": "verified",
            "source": "native_history_reconciliation_phase2e6",
            "server_message_id": 7706033229488850450,
        },
    )

    # After reconciliation: att1 resolved, att2 remains unresolved
    unresolved_after = attempt_store.get_unresolved_recipients()
    assert "_kh.huyfn1" not in unresolved_after
    assert "other_user" in unresolved_after
    assert unresolved_after["other_user"] == "unconfirmed"

    # Verify backup remains identical to original att1
    orig_data = json.loads(backup_path.read_text())
    assert orig_data["status"] == "ACKNOWLEDGED_UNCONFIRMED"
    assert orig_data["terminal_delivery_status"] == "unconfirmed"


def test_10_unrelated_unresolved_recipients_remain_unchanged(tmp_path: Path):
    """Unrelated unresolved recipients in RunHistoryStore remain untouched."""
    history_file = tmp_path / "history.jsonl"
    store = RunHistoryStore(history_file)

    # Add unconfirmed run for bob
    s1 = RunSummary(
        started_at=datetime(2026, 11, 9, 5, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 9, 5, 0, 30, tzinfo=timezone.utc),
    )
    s1.add_result(
        RecipientResult(
            recipient_name="Bob",
            username="bob",
            selected_video="https://vt.tiktok.com/ZSCaGfTRS/",
            status=RecipientStatus.UNCONFIRMED,
            delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED,
        )
    )
    store.append(s1)

    # Reconcile alice
    s2 = RunSummary(
        started_at=datetime(2026, 11, 9, 5, 10, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 9, 5, 10, 5, tzinfo=timezone.utc),
    )
    s2.add_result(
        RecipientResult(
            recipient_name="Alice",
            username="alice",
            selected_video="https://vt.tiktok.com/ZSCaGfTRS/",
            status=RecipientStatus.SUCCESS,
            delivery_status=DeliveryStatus.VERIFIED,
            manual_confirmation={"server_message_id": 7706033229488850450},
        )
    )
    store.append(s2)

    unresolved = store.get_all_unresolved_recipients()
    assert "bob" in unresolved
    assert unresolved["bob"] == "acknowledged_unconfirmed"
    assert "alice" not in unresolved
