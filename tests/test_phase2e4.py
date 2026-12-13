"""Phase 2E.4 Regression Tests: Targeted Native Send & UID Resolution Integration.

Tests cover:
1. `send --recipient target` selects exactly one recipient from a multi-recipient config.
2. An unknown username selects zero recipients and fails explicitly with non-zero exit code.
3. A valid native profile result is passed to the Rust sender (UID, canonical conversation ID).
4. A mismatched username/UID mapping is rejected before send (CONFIRMED_NOT_SENT, attempts=0).
5. An unresolved UID never causes fallback to the full recipient list.
6. Dry-run for `_kh.huyfn1` produces exactly one recipient result with complete audit fields.
7. Existing observer-live-test behavior is unchanged.
8. No live delivery occurs during tests (zero live network mutations).
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from daily_streak.cli import (
    EXIT_CONFIGURATION,
    EXIT_OK,
    run_cli,
)
from daily_streak.models import (
    DeliveryStatus,
    RecipientResult,
    RecipientStatus,
    RunSummary,
)
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.state import DailyState


@pytest.fixture
def multi_recipient_config(tmp_path: Path) -> dict:
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(
        json.dumps([{"name": "sessionid", "value": "dummy_sess"}, {"name": "uid_tt", "value": "7560756121511429140"}])
    )
    cfg_file = tmp_path / "config.json"
    data = {
        "cookie_file": str(cookies_file),
        "data_dir": str(tmp_path / "data"),
        "recipients": [
            {"name": "Alice", "username": "alice", "uid": "1111111111"},
            {"name": "Huy", "username": "_kh.huyfn1"},
            {"name": "Bob", "username": "bob", "uid": "3333333333"},
        ],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "engine": {"mode": "rust_wss"},
    }
    cfg_file.write_text(json.dumps(data, indent=2))
    return {"path": cfg_file, "data": data, "cookies": cookies_file}


def test_1_targeted_send_selects_exactly_one_recipient(multi_recipient_config):
    """1. `send --recipient target` selects exactly one recipient from a multi-recipient config."""
    cfg_path = multi_recipient_config["path"]

    captured_configs = []

    def fake_sender_factory(cfg, **kwargs):
        captured_configs.append(dict(cfg))
        sender = MagicMock()
        summary = RunSummary()
        summary.add_result(
            RecipientResult(
                recipient_name=cfg["recipients"][0]["name"],
                username=cfg["recipients"][0]["username"],
                status=RecipientStatus.SKIPPED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                selected_engine="rust_wss",
                is_dry_run=True,
                send_action_reached=False,
            )
        )
        sender.send_daily_links = AsyncMock(return_value=summary)
        return sender

    # Test with normalized username (without @)
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = run_cli(
        ["--config", str(cfg_path), "send", "--recipient", "_kh.huyfn1", "--dry-run"],
        stdout=stdout,
        stderr=stderr,
        sender_factory=fake_sender_factory,
    )
    assert code == EXIT_OK
    assert len(captured_configs) == 1
    recs = captured_configs[0]["recipients"]
    assert len(recs) == 1
    assert recs[0]["username"] == "_kh.huyfn1"

    # Test with leading @ normalization
    captured_configs.clear()
    code2 = run_cli(
        ["--config", str(cfg_path), "send", "--recipient", "@_kh.huyfn1", "--dry-run"],
        stdout=stdout,
        stderr=stderr,
        sender_factory=fake_sender_factory,
    )
    assert code2 == EXIT_OK
    assert len(captured_configs) == 1
    assert len(captured_configs[0]["recipients"]) == 1
    assert captured_configs[0]["recipients"][0]["username"] == "_kh.huyfn1"


def test_2_unknown_recipient_fails_explicitly(multi_recipient_config):
    """2. An unknown username selects zero recipients and fails explicitly with non-zero exit code."""
    cfg_path = multi_recipient_config["path"]

    mock_sender_factory = MagicMock()
    stdout = io.StringIO()
    stderr = io.StringIO()

    code = run_cli(
        ["--config", str(cfg_path), "send", "--recipient", "non_existent_user_999", "--dry-run"],
        stdout=stdout,
        stderr=stderr,
        sender_factory=mock_sender_factory,
    )

    assert code == EXIT_CONFIGURATION
    assert "not found in configured recipients" in stderr.getvalue()
    # The sender must NEVER be created or invoked
    assert mock_sender_factory.call_count == 0


def test_3_valid_native_profile_passed_to_rust_sender(tmp_path):
    """3. A valid native profile result is passed to the Rust sender (UID & canonical conversation ID)."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "h", "username": "_kh.huyfn1"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = lambda cmd, **kwargs: (
        {"user_id": "7560756121511429140", "username": "w11user", "is_login": True}
        if cmd == "check_session"
        else (
            {
                "recipient_username": "_kh.huyfn1",
                "recipient_uid": "7243283608315560966",
                "status": "VERIFIED",
                "client_message_id": "uuid-test-1",
                "server_message_id": 999888777,
                "timestamp_ms": 1730000000000,
                "detail": "Verified",
            }
            if cmd == "send_message"
            else {}
        )
    )

    mock_client.scan_conversations.return_value = [
        {
            "recipient_uid": "7243283608315560966",
            "username": "_kh.huyfn1",
            "display_name": "h",
            "conversation_id": "0:1:7243283608315560966:7560756121511429140",
        }
    ]

    mock_client.resolve_recipients.return_value = [
        {
            "user_id": "7243283608315560966",
            "unique_id": "_kh.huyfn1",
            "nick_name": "h",
        }
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@c/video/7657120027820264711"

    mock_state_store = MagicMock()
    mock_state_store.load.return_value = DailyState("2026-11-09", "UTC")

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        state_store=mock_state_store,
        history_store=MagicMock(),
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    res = summary.results[0]
    assert res.status == RecipientStatus.SUCCESS
    assert res.delivery_status == DeliveryStatus.VERIFIED
    assert res.recipient_uid == "7243283608315560966"
    assert res.conversation_id == "0:1:7243283608315560966:7560756121511429140"

    # Verify send_message IPC arguments
    send_calls = [c for c in mock_client.send_command.call_args_list if c.args and c.args[0] == "send_message"]
    assert len(send_calls) == 1
    assert send_calls[0].kwargs["target_username"] == "_kh.huyfn1"
    assert send_calls[0].kwargs["candidate_uids"] == ["7243283608315560966"]
    assert send_calls[0].kwargs["conversation_id"] == "0:1:7243283608315560966:7560756121511429140"


def test_4_mismatched_username_uid_mapping_rejected(tmp_path):
    """4. A mismatched username/UID mapping is rejected before send (CONFIRMED_NOT_SENT, attempts=0)."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    # Config incorrectly maps _kh.huyfn1 to huylong276's UID (6790873866824434689)
    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "h", "username": "_kh.huyfn1", "uid": "6790873866824434689"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = lambda cmd, **kwargs: (
        {"user_id": "7560756121511429140", "username": "w11user", "is_login": True}
        if cmd == "check_session"
        else {}
    )

    # Native profile lookup returns a different UID (identity mismatch)
    mock_client.resolve_recipients.return_value = [
        {
            "user_id": "9999999999999999999",
            "unique_id": "huylong276",
            "nick_name": "HuyLong",
        }
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@c/video/7657120027820264711"

    mock_state_store = MagicMock()
    mock_state_store.load.return_value = DailyState("2026-11-09", "UTC")

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        state_store=mock_state_store,
        history_store=MagicMock(),
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    res = summary.results[0]
    # Must fail closed: CONFIRMED_NOT_SENT, attempts = 0
    assert res.status == RecipientStatus.FAILED
    assert res.delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert res.attempts == 0
    assert res.send_action_reached is False

    # send_message must NEVER be called
    send_calls = [c for c in mock_client.send_command.call_args_list if c.args and c.args[0] == "send_message"]
    assert len(send_calls) == 0


def test_5_unresolved_uid_never_falls_back_to_full_list(tmp_path):
    """5. An unresolved UID never causes fallback to the full recipient list."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    cfg_file = tmp_path / "config.json"
    cfg_data = {
        "cookie_file": str(cookies_file),
        "data_dir": str(tmp_path / "data"),
        "recipients": [
            {"name": "Alice", "username": "alice", "uid": "1111111111"},
            {"name": "Unknown", "username": "unresolved_user"},
            {"name": "Charlie", "username": "charlie", "uid": "3333333333"},
        ],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "engine": {"mode": "rust_wss"},
    }
    cfg_file.write_text(json.dumps(cfg_data, indent=2))

    mock_client = MagicMock()
    mock_client.send_command.side_effect = lambda cmd, **kwargs: (
        {"user_id": "7560756121511429140", "username": "w11user", "is_login": True}
        if cmd == "check_session"
        else {}
    )
    # Profile lookup returns empty for unresolved_user
    mock_client.scan_conversations.return_value = []
    mock_client.resolve_recipients.return_value = []

    def fake_factory(cfg, **kwargs):
        mock_state_store = MagicMock()
        mock_state_store.load.return_value = DailyState("2026-11-09", "UTC")
        adapter = RustTikTokAdapter(
            cfg,
            MagicMock(),
            MagicMock(),
            state_store=mock_state_store,
            history_store=MagicMock(),
            run_lock=MagicMock(),
        )
        adapter.engine_client = mock_client
        return adapter

    stdout = io.StringIO()
    stderr = io.StringIO()

    # Target unresolved_user
    code = run_cli(
        ["--config", str(cfg_file), "send", "--recipient", "unresolved_user", "--json"],
        stdout=stdout,
        stderr=stderr,
        sender_factory=fake_factory,
    )

    payload = json.loads(stdout.getvalue())
    results = payload.get("results", [])

    # Exactly 1 result for unresolved_user, 0 for Alice or Charlie!
    assert len(results) == 1
    assert results[0]["username"] == "unresolved_user"
    assert results[0]["status"] == "failed"
    assert results[0]["delivery_status"] == "confirmed_not_sent"
    assert results[0]["attempts"] == 0

    # send_message was never dispatched
    send_calls = [c for c in mock_client.send_command.call_args_list if c.args and c.args[0] == "send_message"]
    assert len(send_calls) == 0


def test_6_dry_run_for_kh_huyfn1_produces_single_result(tmp_path):
    """6. Dry-run for `_kh.huyfn1` produces exactly one recipient result with audit fields."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    cfg_file = tmp_path / "config.json"
    cfg_data = {
        "cookie_file": str(cookies_file),
        "data_dir": str(tmp_path / "data"),
        "recipients": [
            {"name": "h", "username": "_kh.huyfn1"},
            {"name": "other", "username": "other_person"},
        ],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "engine": {"mode": "rust_wss"},
    }
    cfg_file.write_text(json.dumps(cfg_data, indent=2))

    mock_client = MagicMock()
    mock_client.send_command.side_effect = lambda cmd, **kwargs: (
        {"user_id": "7560756121511429140", "username": "w11user", "is_login": True}
        if cmd == "check_session"
        else (
            {
                "recipient_username": "_kh.huyfn1",
                "recipient_uid": "7243283608315560966",
                "status": "SKIPPED",
                "client_message_id": "uuid-dry-1",
                "server_message_id": None,
                "timestamp_ms": 1730000000000,
                "detail": "Dry-run send skipped actual delivery mutation",
            }
            if cmd == "send_message"
            else {}
        )
    )

    mock_client.scan_conversations.return_value = [
        {
            "recipient_uid": "7243283608315560966",
            "username": "_kh.huyfn1",
            "display_name": "h",
            "conversation_id": "0:1:7243283608315560966:7560756121511429140",
        }
    ]

    mock_client.resolve_recipients.return_value = [
        {
            "user_id": "7243283608315560966",
            "unique_id": "_kh.huyfn1",
            "nick_name": "h",
        }
    ]

    def fake_factory(cfg, **kwargs):
        mock_pool = MagicMock()
        mock_pool.random_video.return_value = "https://www.tiktok.com/@c/video/7657120027820264711"
        mock_state_store = MagicMock()
        mock_state_store.load.return_value = DailyState("2026-11-09", "UTC")
        adapter = RustTikTokAdapter(
            cfg,
            MagicMock(),
            mock_pool,
            state_store=mock_state_store,
            history_store=MagicMock(),
            run_lock=MagicMock(),
        )
        adapter.engine_client = mock_client
        return adapter

    stdout = io.StringIO()
    stderr = io.StringIO()

    code = run_cli(
        ["--config", str(cfg_file), "send", "--recipient", "_kh.huyfn1", "--dry-run", "--json"],
        stdout=stdout,
        stderr=stderr,
        sender_factory=fake_factory,
    )

    assert code == EXIT_OK
    payload = json.loads(stdout.getvalue())
    results = payload.get("results", [])

    assert len(results) == 1
    res = results[0]
    assert res["username"] == "_kh.huyfn1"
    assert res["recipient_uid"] == "7243283608315560966"
    assert res["conversation_id"] == "0:1:7243283608315560966:7560756121511429140"
    assert res["status"] == "skipped"
    assert res["delivery_status"] == "confirmed_not_sent"
    assert res["selected_engine"] == "rust_wss"
    assert res["is_dry_run"] is True
    assert res["send_action_reached"] is False


def test_7_observer_live_test_behavior_unchanged(tmp_path):
    """7. Existing observer-live-test behavior remains unchanged and isolated."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    cfg_file = tmp_path / "config.json"
    cfg_data = {
        "cookie_file": str(cookies_file),
        "data_dir": str(tmp_path / "data"),
        "recipients": [
            {"name": "Alice", "username": "alice"},
            {"name": "Bob", "username": "bob"},
        ],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "engine": {"mode": "playwright"},
    }
    cfg_file.write_text(json.dumps(cfg_data, indent=2))

    stdout = io.StringIO()
    stderr = io.StringIO()

    # When --observer-live-test is specified, PlaywrightSendExecutor should be used
    with patch("daily_streak.live_observer.PlaywrightSendExecutor") as MockExecutor:
        mock_instance = MockExecutor.return_value
        mock_instance.target_username = "alice"
        mock_instance.validate_preflight.return_value = None

        mock_attempt = MagicMock()
        mock_attempt.attempt_id = "test_attempt_123"
        mock_attempt.terminal_delivery_status = "verified"
        mock_attempt.send_action_reached = True
        mock_attempt.observed_messages = []
        mock_attempt.observed_network_events = []
        mock_attempt.reconciliation_result = None
        mock_attempt.to_dict.return_value = {
            "attempt_id": "test_attempt_123",
            "terminal_delivery_status": "verified",
        }
        mock_instance.execute_one_shot_test = AsyncMock(return_value=mock_attempt)

        code = run_cli(
            [
                "--config",
                str(cfg_file),
                "send",
                "--observer-live-test",
                "--recipient",
                "alice",
                "--video",
                "https://vt.tiktok.com/ZSCaGfTRS/",
            ],
            stdout=stdout,
            stderr=stderr,
        )

        assert code == EXIT_OK
        MockExecutor.assert_called_once()
        assert MockExecutor.call_args[0][1] == "alice"
        assert MockExecutor.call_args[0][2] == "https://vt.tiktok.com/ZSCaGfTRS/"


def test_8_no_live_delivery_occurs_during_tests(tmp_path):
    """8. Zero live delivery occurs during dry-run or mock tests."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "h", "username": "_kh.huyfn1"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "dry_run": True,
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = lambda cmd, **kwargs: (
        {"user_id": "7560756121511429140", "username": "w11user", "is_login": True}
        if cmd == "check_session"
        else (
            {
                "status": "SKIPPED",
                "detail": "dry run",
            }
            if cmd == "send_message"
            else {}
        )
    )
    mock_client.scan_conversations.return_value = [
        {"recipient_uid": "7243283608315560966", "username": "_kh.huyfn1", "conversation_id": "0:1:7243283608315560966:7560756121511429140"}
    ]
    mock_client.resolve_recipients.return_value = [
        {"user_id": "7243283608315560966", "unique_id": "_kh.huyfn1"}
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@c/video/7657120027820264711"

    mock_state_store = MagicMock()
    mock_state_store.load.return_value = DailyState("2026-11-09", "UTC")

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        state_store=mock_state_store,
        history_store=MagicMock(),
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    res = summary.results[0]
    assert res.is_dry_run is True
    assert res.send_action_reached is False
    assert res.status == RecipientStatus.SKIPPED
    assert res.delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT

    # Verify dry_run was passed to send_message
    send_calls = [c for c in mock_client.send_command.call_args_list if c.args and c.args[0] == "send_message"]
    assert len(send_calls) == 1
    assert send_calls[0].kwargs.get("dry_run") is True
