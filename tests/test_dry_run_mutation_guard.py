"""Tests for Dry-Run Non-Mutation Guarantee across Python and Rust.

Verifies:
1. dry_run=True passes dry_run=True to Rust IPC.
2. dry_run=False passes dry_run=False to Rust IPC.
3. dry_run=True records AttemptState with status="SKIPPED", is_dry_run=True, send_action_reached=False.
4. dry_run=True does not record server_message_id even if mock engine returns one (defensive guard).
5. dry_run=True performs check_session; if check_session fails, execution aborts with error, not SKIPPED.
6. dry_run=True resolves recipient UID and conversation ID before skipping.
7. dry_run=True with unauthenticated session aborts before send_message IPC.
8. dry_run=False with unauthenticated session aborts before send_message IPC.
9. dry_run=True records valid streak info from read-only query.
10. dry_run=True logs explicit "[DRY RUN]" marker at INFO level.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from daily_streak.history import RunHistoryStore
from daily_streak.live_observer import AttemptStore
from daily_streak.models import DeliveryStatus, RecipientStatus
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.state import DailyStateStore


def _setup_adapter(
    tmp_path: Path,
    dry_run: bool = True,
    authenticated: bool = True,
) -> tuple[RustTikTokAdapter, MagicMock, Path]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cookies_path = tmp_path / "cookies.json"

    if authenticated:
        cookies_path.write_text(
            json.dumps([
                {"name": "sessionid", "value": "test_session_id_val"},
                {"name": "ttwid", "value": "1%7Ctest_ttwid"},
                {"name": "device_id", "value": "7656371827538658836"},
            ]),
            encoding="utf-8",
        )
    else:
        # Unauthenticated: no sessionid
        cookies_path.write_text(
            json.dumps([
                {"name": "ttwid", "value": "1%7Ctest_ttwid"},
            ]),
            encoding="utf-8",
        )

    config = {
        "engine": {"mode": "rust_wss"},
        "dry_run": dry_run,
        "data_dir": str(data_dir),
        "cookie_file": str(cookies_path),
        "schedule": {"time": "00:00", "timezone": "UTC"},
        "recipients": [
            {"name": "Huy Long", "username": "huylong276", "uid": "6790873866824434689"}
        ],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "device_id": "7656371827538658836",
    }

    history_store = RunHistoryStore(data_dir)
    state_store = DailyStateStore(data_dir)
    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://vt.tiktok.com/ZSCaGfTRS/"

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        history_store=history_store,
        state_store=state_store,
        dry_run=dry_run,
    )

    mock_client = MagicMock()
    # Default check_session returns valid account
    mock_client.send_command.side_effect = lambda cmd, **kwargs: _mock_send_command(cmd, **kwargs)
    adapter.engine_client = mock_client

    return adapter, mock_client, data_dir


def _mock_send_command(cmd: str, **kwargs):
    if cmd == "check_session":
        return {"username": "w11user", "user_id": "70000000001"}
    elif cmd == "get_recipient_profile":
        return [{"unique_id": "huylong276", "user_id": "6790873866824434689"}]
    elif cmd == "send_message":
        return {
            "status": "SKIPPED",
            "detail": "Dry-run send skipped actual WebSocket mutation",
            "recipient_uid": "6790873866824434689",
            "client_message_id": "test-cmid-123",
            "server_message_id": None,
        }
    return {}


# 1. dry_run=True passes dry_run=True to Rust IPC
def test_c2_01_dry_run_true_passes_dry_run_flag(tmp_path: Path):
    adapter, mock_client, _ = _setup_adapter(tmp_path, dry_run=True, authenticated=True)
    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    # Check that send_command("send_message") was called with dry_run=True
    send_msg_calls = [
        call for call in mock_client.send_command.call_args_list if call.args and call.args[0] == "send_message"
    ]
    assert len(send_msg_calls) == 1
    assert send_msg_calls[0].kwargs.get("dry_run") is True


# 2. dry_run=False passes dry_run=False to Rust IPC
def test_c2_02_dry_run_false_passes_dry_run_flag(tmp_path: Path):
    adapter, mock_client, _ = _setup_adapter(tmp_path, dry_run=False, authenticated=True)

    def _mock_send_verified(cmd: str, **kwargs):
        if cmd == "check_session":
            return {"username": "w11user", "user_id": "70000000001"}
        elif cmd == "get_recipient_profile":
            return [{"unique_id": "huylong276", "user_id": "6790873866824434689"}]
        elif cmd == "send_message":
            return {
                "status": "VERIFIED",
                "detail": "Message verified",
                "recipient_uid": "6790873866824434689",
                "client_message_id": "test-cmid-123",
                "server_message_id": 999999999,
            }
        return {}

    mock_client.send_command.side_effect = _mock_send_verified
    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    send_msg_calls = [
        call for call in mock_client.send_command.call_args_list if call.args and call.args[0] == "send_message"
    ]
    assert len(send_msg_calls) == 1
    assert send_msg_calls[0].kwargs.get("dry_run") is False


# 3. dry_run=True records AttemptState with status="SKIPPED", is_dry_run=True, send_action_reached=False
def test_c2_03_dry_run_true_records_skipped_attempt(tmp_path: Path):
    adapter, _, data_dir = _setup_adapter(tmp_path, dry_run=True, authenticated=True)
    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    assert summary.results[0].status == RecipientStatus.SKIPPED

    attempt_store = AttemptStore(data_dir)
    attempts = attempt_store.load_all()
    assert len(attempts) == 1
    att = attempts[0]
    assert att.status == "SKIPPED"
    assert att.phase == "DRY_RUN"
    assert att.is_dry_run is True
    assert att.send_action_reached is False
    assert att.server_message_id is None
    assert att.terminal_delivery_status == "skipped"


# 4. dry_run=True does not record server_message_id even if mock engine returns one (defensive guard)
def test_c2_04_dry_run_defensive_guard_rejects_server_message_id(tmp_path: Path):
    adapter, mock_client, data_dir = _setup_adapter(tmp_path, dry_run=True, authenticated=True)

    # Malformed mock returns server_message_id despite dry_run
    def _mock_rogue_server(cmd: str, **kwargs):
        if cmd == "check_session":
            return {"username": "w11user", "user_id": "70000000001"}
        elif cmd == "get_recipient_profile":
            return [{"unique_id": "huylong276", "user_id": "6790873866824434689"}]
        elif cmd == "send_message":
            return {
                "status": "SKIPPED",
                "detail": "Rogue response with unexpected smid",
                "server_message_id": 88888888888,
            }
        return {}

    mock_client.send_command.side_effect = _mock_rogue_server
    summary = asyncio.run(adapter.send_daily_links())

    attempt_store = AttemptStore(data_dir)
    attempts = attempt_store.load_all()
    assert len(attempts) == 1
    att = attempts[0]
    # Defensive guard MUST erase server_message_id for dry_run
    assert att.server_message_id is None, "Dry run must never record server_message_id!"


# 5. dry_run=True performs check_session; if check_session fails, execution aborts with error, not SKIPPED
def test_c2_05_dry_run_aborts_on_check_session_failure(tmp_path: Path):
    adapter, mock_client, data_dir = _setup_adapter(tmp_path, dry_run=True, authenticated=True)

    # check_session fails
    mock_client.send_command.side_effect = RuntimeError("Session expired on remote TikTok endpoint")
    summary = asyncio.run(adapter.send_daily_links())

    assert summary.setup_error is not None
    assert "Session verification failed" in summary.setup_error
    assert len(summary.results) == 0, "No recipients should be processed if check_session fails"

    # Crucial: send_message IPC was never called
    send_msg_calls = [
        call for call in mock_client.send_command.call_args_list if call.args and call.args[0] == "send_message"
    ]
    assert len(send_msg_calls) == 0


# 6. dry_run=True resolves recipient UID and conversation ID before skipping
def test_c2_06_dry_run_resolves_recipient_and_conversation_id(tmp_path: Path):
    adapter, _, data_dir = _setup_adapter(tmp_path, dry_run=True, authenticated=True)
    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    res = summary.results[0]
    assert res.recipient_uid == "6790873866824434689"
    # Canonical conversation ID calculated between 70000000001 and 6790873866824434689
    assert res.conversation_id == "0:1:70000000001:6790873866824434689"

    attempt_store = AttemptStore(data_dir)
    attempts = attempt_store.load_all()
    assert len(attempts) == 1
    assert attempts[0].conversation_id == "0:1:70000000001:6790873866824434689"


# 7. dry_run=True with unauthenticated session aborts before send_message IPC
def test_c2_07_dry_run_true_unauthenticated_session_aborts_pre_ipc(tmp_path: Path):
    adapter, mock_client, _ = _setup_adapter(tmp_path, dry_run=True, authenticated=False)
    summary = asyncio.run(adapter.send_daily_links())

    assert summary.setup_error is not None
    assert "UNAUTHENTICATED_SESSION" in summary.setup_error
    assert len(summary.results) == 0

    # Ensure zero IPC commands were sent
    send_msg_calls = [
        call for call in mock_client.send_command.call_args_list if call.args and call.args[0] == "send_message"
    ]
    assert len(send_msg_calls) == 0


# 8. dry_run=False with unauthenticated session aborts before send_message IPC
def test_c2_08_dry_run_false_unauthenticated_session_aborts_pre_ipc(tmp_path: Path):
    adapter, mock_client, _ = _setup_adapter(tmp_path, dry_run=False, authenticated=False)
    summary = asyncio.run(adapter.send_daily_links())

    assert summary.setup_error is not None
    assert "UNAUTHENTICATED_SESSION" in summary.setup_error
    assert len(summary.results) == 0

    send_msg_calls = [
        call for call in mock_client.send_command.call_args_list if call.args and call.args[0] == "send_message"
    ]
    assert len(send_msg_calls) == 0


# 9. dry_run=True records valid streak info from read-only query
def test_c2_09_dry_run_reads_streak_info(tmp_path: Path):
    adapter, mock_client, _ = _setup_adapter(tmp_path, dry_run=True, authenticated=True)

    def _mock_with_streak(cmd: str, **kwargs):
        if cmd == "check_session":
            return {"username": "w11user", "user_id": "70000000001"}
        elif cmd == "get_recipient_profile":
            return [{"unique_id": "huylong276", "user_id": "6790873866824434689"}]
        elif cmd == "send_message":
            return {
                "status": "SKIPPED",
                "detail": "Streak active count=5; dry run skipped",
            }
        return {}

    mock_client.send_command.side_effect = _mock_with_streak
    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    assert summary.results[0].status == RecipientStatus.SKIPPED
    assert "Streak active count=5" in summary.results[0].error_message


# 10. dry_run=True logs explicit "[DRY RUN]" marker at INFO level
def test_c2_10_dry_run_logs_explicit_marker(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    adapter, _, _ = _setup_adapter(tmp_path, dry_run=True, authenticated=True)
    with caplog.at_level(logging.INFO):
        summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    # Check that [DRY RUN] was logged at INFO level
    dry_run_records = [
        rec for rec in caplog.records if "[DRY RUN]" in rec.message and rec.levelno == logging.INFO
    ]
    assert len(dry_run_records) >= 1, "Expected at least one [DRY RUN] INFO log message!"
