import asyncio
import json
from pathlib import Path
import pytest
from unittest.mock import MagicMock, patch

from daily_streak.models import (
    DeliveryStatus,
    RecipientResult,
    RecipientStatus,
    RunSummary,
)
from daily_streak.state import DailyRecipientState, DailyState
from daily_streak.streak_reader import StreakCache, StreakRecord, StreakStatus
from daily_streak.rust_adapter import (
    RustEngineClient,
    RustTikTokAdapter,
    find_rust_engine_binary,
)
from daily_streak.daemon import create_sender
from daily_streak.sender import TikTokSender


def test_find_rust_engine_binary():
    bin_path = find_rust_engine_binary()
    assert bin_path is not None
    assert bin_path.exists()
    assert bin_path.name == "daily-streak-engine"


def test_rust_engine_client_ping():
    client = RustEngineClient()
    with client:
        res = client.send_command("ping")
        assert res.get("pong") is True


def test_rust_engine_client_unknown_cmd():
    client = RustEngineClient()
    with client:
        with pytest.raises(RuntimeError, match="Unknown command"):
            client.send_command("non_existent_command_123")


def test_rust_engine_client_send_video_card_dry_run_ipc(tmp_path):
    """Test send_video_card IPC command handled by Rust engine."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy_sess"}]))

    client = RustEngineClient()
    with client:
        res = client.send_command(
            "send_video_card",
            cookies_path=str(cookies_file),
            target_username="bob",
            candidate_uids=["70001"],
            video_item_id="7692788440974298375",
            author_uid="7680477208565941269",
            author_sec_uid="MS4wLjABAAAA",
            author_name="Duc Trung",
            thumb_url="https://example.com/thumb.jpg",
            cover_url="https://example.com/cover.jpg",
            dry_run=True,
        )
        assert res.get("status") in ("SKIPPED", "CONFIRMED_NOT_SENT")
        assert "client_message_id" in res


def test_rust_engine_ipc_plain_text_rejected(tmp_path):
    """Regression test: Plain text message format is rejected with UNSUPPORTED_MESSAGE_TYPE."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy_sess"}]))

    client = RustEngineClient()
    with client:
        with pytest.raises(RuntimeError, match="UNSUPPORTED_MESSAGE_TYPE"):
            client.send_command(
                "send_message",
                cookies_path=str(cookies_file),
                target_username="bob",
                message_type="text",
                text="Hello TikTok",
            )


def test_rust_engine_ipc_ambiguous_message_type_rejected(tmp_path):
    """Regression test: Both video_item_id and text present without explicit type fails closed."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy_sess"}]))

    client = RustEngineClient()
    with client:
        with pytest.raises(RuntimeError, match="AMBIGUOUS_MESSAGE_TYPE"):
            client.send_command(
                "send_message",
                cookies_path=str(cookies_file),
                target_username="bob",
                video_item_id="7692788440974298375",
                text="conflicting text",
            )


def test_rust_engine_ipc_missing_message_payload_rejected(tmp_path):
    """Regression test: Missing video_item_id and text payload fails closed."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy_sess"}]))

    client = RustEngineClient()
    with client:
        with pytest.raises(RuntimeError, match="MISSING_MESSAGE_TYPE"):
            client.send_command(
                "send_message",
                cookies_path=str(cookies_file),
                target_username="bob",
            )


def test_rust_engine_ipc_device_id_missing_fails_closed(tmp_path):
    """Regression test: Missing device_id in session context or IPC fails closed with CONFIRMED_NOT_SENT."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy_sess"}]))

    client = RustEngineClient()
    with client:
        res = client.send_command(
            "send_video_card",
            cookies_path=str(cookies_file),
            target_username="bob",
            candidate_uids=["70001"],
            video_item_id="7692788440974298375",
            author_uid="7680477208565941269",
            dry_run=False,
        )
        assert res.get("status") == "CONFIRMED_NOT_SENT"
        assert "MISSING_SESSION_CONTEXT" in res.get("detail", "") or "Pre-send session check failed" in res.get("detail", "")


def test_rust_engine_ipc_check_ws_missing_ttwid(tmp_path):
    """Regression test: check_ws IPC command without ttwid fails before network call."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy_sess"}]))

    client = RustEngineClient()
    with client:
        with pytest.raises(RuntimeError, match="Missing required 'ttwid'"):
            client.send_command(
                "check_ws",
                cookies_path=str(cookies_file),
            )


def test_rust_engine_ipc_send_video_card_missing_device_id(tmp_path):
    """Regression test: send_video_card IPC command still requires device_id."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(
        json.dumps([
            {"name": "sessionid", "value": "dummy_sess"},
            {"name": "ttwid", "value": "dummy_ttwid"},
        ])
    )

    client = RustEngineClient()
    with client:
        res = client.send_command(
            "send_video_card",
            cookies_path=str(cookies_file),
            target_username="bob",
            candidate_uids=["70001"],
            video_item_id="7692788440974298375",
            author_uid="7680477208565941269",
            author_sec_uid="MS4wLjABAAAA",
            author_name="Duc Trung",
            thumb_url="https://example.com/thumb.jpg",
            cover_url="https://example.com/cover.jpg",
            device_id="",
        )
        assert res.get("status") in ("FAILED", "CONFIRMED_NOT_SENT")
        assert "MISSING_SESSION_CONTEXT" in res.get("detail", "") or "Pre-send session check failed" in res.get("detail", "")


def test_create_sender_selects_engine(tmp_path):
    config_playwright = {
        "runtime": {"engine": "playwright"},
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [],
    }
    sender_pw = create_sender(config_playwright)
    assert isinstance(sender_pw, TikTokSender)

    config_rust = {
        "runtime": {"engine": "rust"},
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [],
    }
    sender_rust = create_sender(config_rust)
    assert isinstance(sender_rust, RustTikTokAdapter)


def test_rust_adapter_missing_cookies(tmp_path):
    config = {
        "cookie_file": str(tmp_path / "non_existent_cookies.json"),
        "recipients": [{"name": "alice", "username": "alice"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock())
    summary = asyncio.run(adapter.send_daily_links())

    assert summary.setup_error is not None
    assert "Cookie file not found" in summary.setup_error


def test_rust_adapter_skipped_already_completed(tmp_path):
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "alice", "username": "alice"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_state_store = MagicMock()
    mock_daily_state = DailyState("2026-11-05", "UTC")
    # Pre-record alice as completed
    mock_daily_state.recipients["alice"] = DailyRecipientState(
        status="success",
        video="https://tiktok.com/@u/video/123",
        completed_at="2026-11-05T00:00:00Z",
    )
    mock_state_store.load.return_value = mock_daily_state

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        MagicMock(),
        state_store=mock_state_store,
        history_store=MagicMock(),
        run_lock=MagicMock(),
    )
    mock_client = MagicMock()
    mock_client.send_command.return_value = {"user_id": "60001", "username": "me", "is_login": True}
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links(force=False))
    assert summary.setup_error is None
    assert summary.skipped_count == 1
    assert summary.results[0].status == RecipientStatus.SKIPPED


def test_rust_adapter_verified_delivery_flow(tmp_path):
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "bob", "username": "bob", "user_id": "70001"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session
        {
            "recipient_username": "bob",
            "recipient_uid": "70001",
            "status": "VERIFIED",
            "client_message_id": "uuid-123",
            "server_message_id": 99999,
            "timestamp_ms": 1730000000000,
            "detail": "Verified in history",
        },  # send_message
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"

    mock_state_store = MagicMock()
    mock_daily_state = DailyState("2026-11-05", "UTC")
    mock_state_store.load.return_value = mock_daily_state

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

    assert summary.success_count == 1
    assert summary.results[0].status == RecipientStatus.SUCCESS
    assert summary.results[0].delivery_status == DeliveryStatus.VERIFIED
    mock_state_store.record_success.assert_called_once()


def test_rust_adapter_unconfirmed_delivery_fails_closed_no_retry(tmp_path):
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "charlie", "username": "charlie", "user_id": "70002"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session
        {
            "recipient_username": "charlie",
            "recipient_uid": "70002",
            "status": "UNCONFIRMED",
            "client_message_id": "uuid-unconfirmed",
            "server_message_id": None,
            "timestamp_ms": 1730000000000,
            "detail": "Message not visible in conversation history",
        },  # send_message
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"

    mock_state_store = MagicMock()
    mock_daily_state = DailyState("2026-11-05", "UTC")
    mock_state_store.load.return_value = mock_daily_state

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

    # Must be marked unconfirmed with UNCONFIRMED delivery_status
    assert summary.success_count == 0
    assert summary.unconfirmed_count == 1
    assert summary.acknowledged_unconfirmed_count == 0
    assert summary.failed_count == 0
    assert summary.results[0].status == RecipientStatus.UNCONFIRMED
    assert summary.results[0].delivery_status == DeliveryStatus.UNCONFIRMED
    # Must NOT record success
    mock_state_store.record_success.assert_not_called()
    # Must only have been attempted once
    assert mock_client.send_command.call_count == 2  # check_session + single send_message


def test_rust_adapter_acknowledged_unconfirmed_delivery_fails_closed_no_retry(tmp_path):
    """Server-acknowledged but unreconciled delivery must fail closed as UNCONFIRMED with no retries."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "charlie", "username": "charlie", "user_id": "70002"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session
        {
            "recipient_username": "charlie",
            "recipient_uid": "70002",
            "status": "ACKNOWLEDGED_UNCONFIRMED",
            "client_message_id": "uuid-ack-unconfirmed",
            "server_message_id": 7561234567890123456,
            "timestamp_ms": 1730000000000,
            "detail": "Server acknowledged submission (server_message_id: 7561234567890123456)",
        },  # send_message
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"

    mock_state_store = MagicMock()
    mock_daily_state = DailyState("2026-11-05", "UTC")
    mock_state_store.load.return_value = mock_daily_state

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

    # Must be marked unconfirmed with ACKNOWLEDGED_UNCONFIRMED delivery_status
    assert summary.success_count == 0
    assert summary.unconfirmed_count == 1
    assert summary.acknowledged_unconfirmed_count == 1
    assert summary.failed_count == 0
    assert summary.results[0].status == RecipientStatus.UNCONFIRMED
    assert summary.results[0].delivery_status == DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED
    assert "Server acknowledged submission" in summary.results[0].error_message
    # Must NOT record success
    mock_state_store.record_success.assert_not_called()
    # Must only have been attempted once (zero retries)
    assert mock_client.send_command.call_count == 2


# ==============================================================================
# Focused Recipient Resolution & StreakCache Integration Tests (Section 7)
# ==============================================================================


def test_recipient_resolution_config_user_id_precedence(tmp_path):
    """1. Explicit user_id in recipient config takes precedence over cached UID."""
    cache = StreakCache(tmp_path)
    cache.set(StreakRecord(username="alice", status=StreakStatus.AVAILABLE, user_id=22222, count=10))

    config = {
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [{"name": "alice", "username": "alice", "user_id": 11111}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), streak_cache=cache)
    resolved_uid = adapter._resolve_recipient_user_id(config["recipients"][0])
    assert resolved_uid == 11111


def test_recipient_resolution_cached_uid_used_when_config_absent(tmp_path):
    """2. Non-stale cached UID is used when config UID is absent."""
    cache = StreakCache(tmp_path)
    cache.set(StreakRecord(username="bob", status=StreakStatus.AVAILABLE, user_id=33333, count=25))

    config = {
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [{"name": "bob", "username": "bob"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), streak_cache=cache)
    resolved_uid = adapter._resolve_recipient_user_id(config["recipients"][0])
    assert resolved_uid == 33333


def test_recipient_resolution_uid_fallback(tmp_path):
    """3. Config 'uid' works as fallback when 'user_id' is absent, and takes precedence over cache."""
    cache = StreakCache(tmp_path)
    cache.set(StreakRecord(username="charlie", status=StreakStatus.AVAILABLE, user_id=55555, count=5))

    config = {
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [{"name": "charlie", "username": "charlie", "uid": 44444}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), streak_cache=cache)
    resolved_uid = adapter._resolve_recipient_user_id(config["recipients"][0])
    assert resolved_uid == 44444

    # Also verify invalid user_id falls through to valid uid
    recipient_both = {"name": "charlie", "username": "charlie", "user_id": "", "uid": 44444}
    assert adapter._resolve_recipient_user_id(recipient_both) == 44444


def test_recipient_resolution_missing_cache_record_unresolved(tmp_path):
    """4. Missing cache record produces an unresolved result; send is not attempted."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    cache = StreakCache(tmp_path)  # empty cache

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "dave", "username": "dave"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.return_value = {"user_id": "60001", "username": "me", "is_login": True}

    mock_state_store = MagicMock()
    mock_daily_state = DailyState("2026-11-05", "UTC")
    mock_state_store.load.return_value = mock_daily_state

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        MagicMock(),
        state_store=mock_state_store,
        history_store=MagicMock(),
        run_lock=MagicMock(),
        streak_cache=cache,
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links())

    assert summary.failed_count == 1
    assert summary.results[0].status == RecipientStatus.FAILED
    assert summary.results[0].delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert summary.results[0].attempts == 0
    assert "no valid UID" in summary.results[0].error_message
    # Critical: send_message was never dispatched to Rust engine!
    assert mock_client.send_command.call_count == 1  # only check_session


def test_recipient_resolution_stale_cache_record_rejected(tmp_path):
    """5. Stale cache record is rejected; unresolved result produced."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    cache = StreakCache(tmp_path)
    record = StreakRecord(username="eve", status=StreakStatus.AVAILABLE, user_id=66666, count=12)
    record.stale = True
    cache.set(record)

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "eve", "username": "eve"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), streak_cache=cache)
    resolved_uid = adapter._resolve_recipient_user_id(config["recipients"][0])
    assert resolved_uid is None


def test_recipient_resolution_empty_username_rejected_safely(tmp_path):
    """6. Empty or whitespace username is rejected safely without exceptions."""
    cache = StreakCache(tmp_path)
    config = {
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [
            {"name": "empty", "username": ""},
            {"name": "spaces", "username": "   "},
            {"name": "none", "username": None},
        ],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), streak_cache=cache)
    for r in config["recipients"]:
        assert adapter._resolve_recipient_user_id(r) is None


def test_recipient_resolution_username_normalization(tmp_path):
    """7. Username normalization handles leading @, uppercase, and spaces."""
    cache = StreakCache(tmp_path)
    cache.set(StreakRecord(username="frank_99", status=StreakStatus.AVAILABLE, user_id=77777, count=40))

    config = {
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [{"name": "frank", "username": " @Frank_99  "}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), streak_cache=cache)
    resolved_uid = adapter._resolve_recipient_user_id(config["recipients"][0])
    assert resolved_uid == 77777


def test_recipient_resolution_multiple_recipients_resolve_independently(tmp_path):
    """8. Multiple recipients resolve independently (config, cache, unresolved)."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    cache = StreakCache(tmp_path)
    cache.set(StreakRecord(username="user_two", status=StreakStatus.AVAILABLE, user_id=202020, count=15))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [
            {"name": "One", "username": "user_one", "user_id": 101010},  # config
            {"name": "Two", "username": "user_two"},                    # cache
            {"name": "Three", "username": "user_three"},                # unresolved
        ],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session
        {
            "recipient_username": "user_one",
            "recipient_uid": "101010",
            "status": "VERIFIED",
            "client_message_id": "uuid-1",
            "server_message_id": 111,
            "timestamp_ms": 1730000000000,
            "detail": "Verified",
        },
        {
            "recipient_username": "user_two",
            "recipient_uid": "202020",
            "status": "VERIFIED",
            "client_message_id": "uuid-2",
            "server_message_id": 222,
            "timestamp_ms": 1730000000000,
            "detail": "Verified",
        },
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@c/video/7412345678901234567"

    mock_state_store = MagicMock()
    mock_daily_state = DailyState("2026-11-05", "UTC")
    mock_state_store.load.return_value = mock_daily_state

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        state_store=mock_state_store,
        history_store=MagicMock(),
        run_lock=MagicMock(),
        streak_cache=cache,
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 3
    # user_one: SUCCESS
    assert summary.results[0].status == RecipientStatus.SUCCESS
    assert summary.results[0].delivery_status == DeliveryStatus.VERIFIED
    # user_two: SUCCESS
    assert summary.results[1].status == RecipientStatus.SUCCESS
    assert summary.results[1].delivery_status == DeliveryStatus.VERIFIED
    # user_three: FAILED (unresolved, attempts=0, no send)
    assert summary.results[2].status == RecipientStatus.FAILED
    assert summary.results[2].delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert summary.results[2].attempts == 0

    # Two send_message commands sent, with respective candidate UIDs
    send_calls = [c for c in mock_client.send_command.call_args_list if c.args[0] == "send_message"]
    assert len(send_calls) == 2
    assert send_calls[0].kwargs["candidate_uids"] == ["101010"]
    assert send_calls[1].kwargs["candidate_uids"] == ["202020"]


def test_recipient_resolution_no_uid_fabricated(tmp_path):
    """9. No UID is guessed, fabricated, or matched via display name or substring."""
    cache = StreakCache(tmp_path)
    # Cache has "grace_backup" but target is "grace"
    cache.set(StreakRecord(username="grace_backup", status=StreakStatus.AVAILABLE, user_id=99999, count=5))

    config = {
        "cookie_file": str(tmp_path / "cookies.json"),
        "recipients": [{"name": "grace_backup", "username": "grace"}],  # display name says grace_backup!
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), streak_cache=cache)
    # Must NOT match "grace" with "grace_backup" and must NOT use display name!
    resolved_uid = adapter._resolve_recipient_user_id(config["recipients"][0])
    assert resolved_uid is None


def test_recipient_resolution_ipc_payload_compatible(tmp_path):
    """10. Existing JSONL IPC payload schema remains 100% compatible."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    cache = StreakCache(tmp_path)
    cache.set(StreakRecord(username="heidi", status=StreakStatus.AVAILABLE, user_id=88888, count=50))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "heidi", "username": "heidi"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
        "dry_run": True,
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session
        {
            "recipient_username": "heidi",
            "recipient_uid": "88888",
            "status": "SKIPPED",
            "client_message_id": "uuid-dry",
            "server_message_id": None,
            "timestamp_ms": 1730000000000,
            "detail": "Dry-run skipped mutation",
        },
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@c/video/7412345678901234567"

    mock_state_store = MagicMock()
    mock_daily_state = DailyState("2026-11-05", "UTC")
    mock_state_store.load.return_value = mock_daily_state

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        state_store=mock_state_store,
        history_store=MagicMock(),
        run_lock=MagicMock(),
        streak_cache=cache,
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links())

    assert summary.skipped_count == 1
    assert summary.results[0].status == RecipientStatus.SKIPPED
    assert summary.results[0].delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT

    # Inspect exact IPC payload arguments
    send_call = mock_client.send_command.call_args_list[1]
    assert send_call.args[0] == "send_message"
    assert send_call.kwargs["cookies_path"] == str(cookies_file)
    assert send_call.kwargs["target_username"] == "heidi"
    assert send_call.kwargs["candidate_uids"] == ["88888"]
    assert send_call.kwargs["video_item_id"] == "7412345678901234567"
    assert send_call.kwargs["dry_run"] is True


# ==============================================================================
# Invariant & State Consistency Audit Regression Tests
# ==============================================================================


def test_history_store_get_unresolved_recipients_for_date(tmp_path):
    """RunHistoryStore correctly identifies unresolved recipients for a specific date."""
    from daily_streak.history import RunHistoryStore
    from daily_streak.models import RunSummary, RecipientResult, RecipientStatus, DeliveryStatus
    from datetime import datetime, timezone

    history_store = RunHistoryStore(tmp_path)

    # 1. First run today: Alice is ACKNOWLEDGED_UNCONFIRMED, Bob is UNCONFIRMED
    summary1 = RunSummary(
        started_at=datetime(2026, 11, 5, 9, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 5, 9, 1, 0, tzinfo=timezone.utc),
        results=[
            RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.UNCONFIRMED,
                delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED,
                attempts=1,
            ),
            RecipientResult(
                recipient_name="Bob",
                username="bob",
                status=RecipientStatus.UNCONFIRMED,
                delivery_status=DeliveryStatus.UNCONFIRMED,
                attempts=1,
            ),
        ],
    )
    history_store.append(summary1)

    unresolved = history_store.get_unresolved_recipients_for_date("2026-11-05", "UTC")
    assert unresolved == {
        "alice": "acknowledged_unconfirmed",
        "bob": "unconfirmed",
    }

    # Record from yesterday does not affect today
    unresolved_yesterday = history_store.get_unresolved_recipients_for_date("2026-11-04", "UTC")
    assert unresolved_yesterday == {}

    # 2. Subsequent run today: Alice is successfully resent with force
    summary2 = RunSummary(
        started_at=datetime(2026, 11, 5, 10, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 5, 10, 1, 0, tzinfo=timezone.utc),
        results=[
            RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.SUCCESS,
                delivery_status=DeliveryStatus.VERIFIED,
                attempts=1,
            ),
        ],
    )
    history_store.append(summary2)

    # Alice is now cleared because she was verified; Bob remains unresolved
    unresolved_after = history_store.get_unresolved_recipients_for_date("2026-11-05", "UTC")
    assert "alice" not in unresolved_after
    assert unresolved_after == {"bob": "unconfirmed"}


def test_scheduler_rerun_skips_unresolved_prior_submission_without_force(tmp_path):
    """INVARIANT 5: Re-running scheduler/sender must skip any recipient with an unresolved prior submission today."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    from daily_streak.history import RunHistoryStore
    from daily_streak.models import RunSummary, RecipientResult, RecipientStatus, DeliveryStatus
    from datetime import datetime, timezone

    history_store = RunHistoryStore(tmp_path)
    # Seed history with an unresolved attempt from earlier today
    history_store.append(
        RunSummary(
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            results=[
                RecipientResult(
                    recipient_name="Alice",
                    username="alice",
                    status=RecipientStatus.UNCONFIRMED,
                    delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED,
                    attempts=1,
                )
            ],
        )
    )

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "Alice", "username": "alice", "user_id": "70001"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.return_value = {"user_id": "60001", "username": "me", "is_login": True}

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        MagicMock(),
        history_store=history_store,
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links(force=False))

    # Must be skipped without any send attempt
    assert summary.skipped_count == 1
    assert summary.success_count == 0
    assert summary.failed_count == 0
    assert summary.unconfirmed_count == 0
    assert summary.results[0].status == RecipientStatus.SKIPPED
    assert summary.results[0].delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert summary.results[0].attempts == 0
    assert "unresolved (acknowledged_unconfirmed)" in summary.results[0].error_message

    # send_command was only called for check_session, NOT send_message!
    assert mock_client.send_command.call_count == 1
    assert mock_client.send_command.call_args[0][0] == "check_session"


def test_scheduler_rerun_allows_retry_with_force(tmp_path):
    """With force=True, re-running sender allows retrying an unresolved prior submission."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    from daily_streak.history import RunHistoryStore
    from daily_streak.models import RunSummary, RecipientResult, RecipientStatus, DeliveryStatus
    from datetime import datetime, timezone

    history_store = RunHistoryStore(tmp_path)
    history_store.append(
        RunSummary(
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            results=[
                RecipientResult(
                    recipient_name="Alice",
                    username="alice",
                    status=RecipientStatus.UNCONFIRMED,
                    delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED,
                    attempts=1,
                )
            ],
        )
    )

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "Alice", "username": "alice", "user_id": "70001"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session (1st run)
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session (2nd run)
        {
            "recipient_username": "alice",
            "recipient_uid": "70001",
            "status": "VERIFIED",
            "client_message_id": "forced-uuid",
            "server_message_id": 999123456,
            "timestamp_ms": 1730000000000,
            "detail": "Verified",
        },
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        history_store=history_store,
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    # 1. Ordinary force=True must NOT bypass unresolved hold!
    summary_force = asyncio.run(adapter.send_daily_links(force=True, override_unresolved=False))
    assert summary_force.skipped_count == 1
    assert summary_force.success_count == 0
    assert summary_force.results[0].status == RecipientStatus.SKIPPED
    assert summary_force.results[0].delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert summary_force.results[0].attempts == 0
    assert "ordinary force does not bypass unresolved hold" in summary_force.results[0].error_message
    assert mock_client.send_command.call_count == 1  # check_session only

    # 2. Explicit manual override (override_unresolved=True) bypasses hold and records decision
    adapter_override = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        history_store=history_store,
        run_lock=MagicMock(),
    )
    adapter_override.engine_client = mock_client
    summary_override = asyncio.run(adapter_override.send_daily_links(force=True, override_unresolved=True))
    assert summary_override.success_count == 1
    assert summary_override.results[0].status == RecipientStatus.SUCCESS
    assert summary_override.results[0].delivery_status == DeliveryStatus.VERIFIED
    assert summary_override.results[0].unresolved_override is True
    assert summary_override.unresolved_override_count == 1


def test_ipc_communication_error_during_send_fails_closed_as_unconfirmed(tmp_path):
    """INVARIANT 6: Ambiguous communication failure while awaiting send_message response maps to UNCONFIRMED."""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "Dave", "username": "dave", "user_id": "70005"}],
        "runtime": {"engine": "rust"},
        "data_dir": str(tmp_path),
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session
        RuntimeError("Broken pipe: Rust process exited unexpectedly while awaiting send response"),
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        history_store=MagicMock(),
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links())

    assert summary.unconfirmed_count == 1
    assert summary.success_count == 0
    assert summary.failed_count == 0
    assert summary.results[0].status == RecipientStatus.UNCONFIRMED
    assert summary.results[0].delivery_status == DeliveryStatus.UNCONFIRMED
    assert "Rust engine communication error during send" in summary.results[0].error_message


def test_notification_and_cli_distinguish_acknowledged_unconfirmed():
    """INVARIANT 9: Summaries and notifications preserve distinction between acknowledgement and confirmed delivery."""
    from daily_streak.cli import summary_to_payload, _format_summary
    from daily_streak.notifications import format_batch_completion_message
    from daily_streak.models import RunSummary, RecipientResult, RecipientStatus, DeliveryStatus

    summary = RunSummary(
        results=[
            RecipientResult(
                recipient_name="Alice",
                username="alice",
                status=RecipientStatus.UNCONFIRMED,
                delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED,
                attempts=1,
            ),
            RecipientResult(
                recipient_name="Bob",
                username="bob",
                status=RecipientStatus.UNCONFIRMED,
                delivery_status=DeliveryStatus.UNCONFIRMED,
                attempts=1,
            ),
            RecipientResult(
                recipient_name="Charlie",
                username="charlie",
                status=RecipientStatus.SUCCESS,
                delivery_status=DeliveryStatus.VERIFIED,
                attempts=1,
            ),
        ]
    )

    # 1. Properties
    assert summary.success_count == 1
    assert summary.unconfirmed_count == 2
    assert summary.acknowledged_unconfirmed_count == 1

    # 2. Telegram message formatting
    msg = format_batch_completion_message(summary)
    assert "Success: 1" in msg
    assert "Unconfirmed: 2 (1 acknowledged)" in msg

    # 3. CLI payload serialization
    payload = summary_to_payload(summary)
    assert payload["success"] == 1
    assert payload["unconfirmed"] == 2
    assert payload["acknowledged_unconfirmed"] == 1

    # 4. CLI text formatting
    text = _format_summary(payload)
    assert "Success    : 1" in text
    assert "Unconfirmed: 2 (1 acknowledged)" in text


# ---------------------------------------------------------------------------
# Unified Rust engine binary resolution parity tests
# ---------------------------------------------------------------------------

def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _write_rust_test_config(tmp_path: Path, extra: dict | None = None) -> tuple[Path, dict]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]), encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg: dict = {
        "engine": {"mode": "rust_wss"},
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh", "run_on_start": False},
        "cookie_file": str(cookies_file),
        "data_dir": str(data_dir),
        "recipients": [],
        "videos": [],
    }
    if extra:
        for k, v in extra.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path, cfg


def _get_doctor_rust_check(cfg_path: Path):
    from daily_streak.doctor import collect_doctor_report

    report, _ = collect_doctor_report(cfg_path, check_browser=False)
    return next(c for c in report.checks if c.name == "rust_engine")


def _get_health_rust_check(cfg: dict, cfg_path: Path):
    from daily_streak.telegram.health import HealthChecker

    class _DummySystemd:
        async def get_timer_status(self):
            return {"active": True, "enabled": True, "next_run": "2026-12-30 00:00:00"}

        async def get_service_status(self):
            return {"active": False, "enabled": False}

    checker = HealthChecker(cfg, cfg_path, _DummySystemd())
    rep = asyncio.run(checker.check())
    return next(c for c in rep.components if c.name == "Rust Delivery Engine")


def test_binary_resolution_default_config_parity(tmp_path, monkeypatch):
    from daily_streak.doctor import CheckStatus
    from daily_streak.rust_adapter import resolve_rust_engine_binary

    monkeypatch.delenv("DAILY_STREAK_ENGINE_BIN", raising=False)
    cfg_path, cfg = _write_rust_test_config(tmp_path)

    res = resolve_rust_engine_binary(config=cfg, config_path=cfg_path)
    adapter = RustTikTokAdapter(cfg, config_path=cfg_path)
    doc = _get_doctor_rust_check(cfg_path)
    health = _get_health_rust_check(cfg, cfg_path)

    assert res.is_valid
    assert not res.explicit
    assert adapter.binary_path == res.path
    assert doc.status is CheckStatus.PASS
    assert str(res.path) in doc.message
    assert health.status == "healthy"
    assert str(res.path) in health.details


def test_binary_resolution_explicit_canonical_and_alias_parity(tmp_path, monkeypatch):
    from daily_streak.doctor import CheckStatus
    from daily_streak.rust_adapter import resolve_rust_engine_binary

    monkeypatch.delenv("DAILY_STREAK_ENGINE_BIN", raising=False)
    bin_engine = _make_executable(tmp_path / "bins" / "engine-bin")
    bin_rust = _make_executable(tmp_path / "bins" / "rust-alias-bin")

    # 1. Canonical engine.binary_path
    cfg_path, cfg = _write_rust_test_config(tmp_path / "c1", {"engine": {"binary_path": str(bin_engine)}})
    assert resolve_rust_engine_binary(config=cfg, config_path=cfg_path).source == "config:engine.binary_path"
    assert RustTikTokAdapter(cfg, config_path=cfg_path).binary_path == bin_engine.resolve()
    doc = _get_doctor_rust_check(cfg_path)
    health = _get_health_rust_check(cfg, cfg_path)
    assert doc.status is CheckStatus.PASS and str(bin_engine.resolve()) in doc.message
    assert health.status == "healthy" and str(bin_engine.resolve()) in health.details

    # 2. Legacy alias rust.binary_path
    cfg_path, cfg = _write_rust_test_config(tmp_path / "c2", {"rust": {"binary_path": str(bin_rust)}})
    assert resolve_rust_engine_binary(config=cfg, config_path=cfg_path).source == "config:rust.binary_path"
    assert RustTikTokAdapter(cfg, config_path=cfg_path).binary_path == bin_rust.resolve()
    doc = _get_doctor_rust_check(cfg_path)
    health = _get_health_rust_check(cfg, cfg_path)
    assert doc.status is CheckStatus.PASS and str(bin_rust.resolve()) in doc.message
    assert health.status == "healthy" and str(bin_rust.resolve()) in health.details

    # 3. Canonical engine.binary_path beats legacy rust.binary_path
    cfg_path, cfg = _write_rust_test_config(
        tmp_path / "c3",
        {"engine": {"binary_path": str(bin_engine)}, "rust": {"binary_path": str(bin_rust)}},
    )
    assert RustTikTokAdapter(cfg, config_path=cfg_path).binary_path == bin_engine.resolve()
    assert str(bin_engine.resolve()) in _get_doctor_rust_check(cfg_path).message
    assert str(bin_engine.resolve()) in _get_health_rust_check(cfg, cfg_path).details

    # 4. Relative engine.binary_path resolves relative to config_path.parent
    c4_dir = tmp_path / "c4"
    rel_bin = _make_executable(c4_dir / "bin" / "daily-streak-engine")
    cfg_path, cfg = _write_rust_test_config(c4_dir, {"engine": {"binary_path": "bin/daily-streak-engine"}})
    assert RustTikTokAdapter(cfg, config_path=cfg_path).binary_path == rel_bin.resolve()
    assert str(rel_bin.resolve()) in _get_doctor_rust_check(cfg_path).message
    assert str(rel_bin.resolve()) in _get_health_rust_check(cfg, cfg_path).details


def test_binary_resolution_env_override_parity(tmp_path, monkeypatch):
    from daily_streak.doctor import CheckStatus
    from daily_streak.rust_adapter import resolve_rust_engine_binary

    bin_env = _make_executable(tmp_path / "env-engine")
    bin_engine = _make_executable(tmp_path / "cfg-engine")
    bin_rust = _make_executable(tmp_path / "cfg-rust")

    monkeypatch.setenv("DAILY_STREAK_ENGINE_BIN", str(bin_env))
    cfg_path, cfg = _write_rust_test_config(
        tmp_path,
        {"engine": {"binary_path": str(bin_engine)}, "rust": {"binary_path": str(bin_rust)}},
    )

    res = resolve_rust_engine_binary(config=cfg, config_path=cfg_path)
    assert res.source == "env" and res.path == bin_env.resolve()
    assert RustTikTokAdapter(cfg, config_path=cfg_path).binary_path == bin_env.resolve()
    doc = _get_doctor_rust_check(cfg_path)
    health = _get_health_rust_check(cfg, cfg_path)
    assert doc.status is CheckStatus.PASS and str(bin_env.resolve()) in doc.message
    assert health.status == "healthy" and str(bin_env.resolve()) in health.details


def test_binary_resolution_missing_and_invalid_paths_fail_fast(tmp_path, monkeypatch):
    from daily_streak.doctor import CheckStatus
    from daily_streak.rust_adapter import resolve_rust_engine_binary

    missing = tmp_path / "does-not-exist"
    non_exec = tmp_path / "not-executable"
    non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    non_exec.chmod(0o644)
    dir_path = tmp_path / "a-directory"
    dir_path.mkdir()

    # 1. Missing paths across engine.binary_path, rust.binary_path, DAILY_STREAK_ENGINE_BIN
    for label, extra, env_val in (
        ("engine_key", {"engine": {"binary_path": str(missing)}}, None),
        ("rust_key", {"rust": {"binary_path": str(missing)}}, None),
        ("env_var", {}, str(missing)),
    ):
        if env_val is not None:
            monkeypatch.setenv("DAILY_STREAK_ENGINE_BIN", env_val)
        else:
            monkeypatch.delenv("DAILY_STREAK_ENGINE_BIN", raising=False)
        cfg_path, cfg = _write_rust_test_config(tmp_path / f"miss_{label}", extra)
        assert find_rust_engine_binary(config=cfg, config_path=cfg_path) is None
        res = resolve_rust_engine_binary(config=cfg, config_path=cfg_path)
        assert res.explicit and not res.exists and not res.is_valid
        adapter = RustTikTokAdapter(cfg, config_path=cfg_path)
        assert adapter.binary_path is None
        with pytest.raises(FileNotFoundError):
            adapter._get_engine_client()
        assert _get_doctor_rust_check(cfg_path).status is CheckStatus.FAIL
        assert _get_health_rust_check(cfg, cfg_path).status == "unhealthy"

    # 2. Non-executable file fails fast with PermissionError (no silent fallback)
    monkeypatch.delenv("DAILY_STREAK_ENGINE_BIN", raising=False)
    cfg_path, cfg = _write_rust_test_config(tmp_path / "nonexec", {"engine": {"binary_path": str(non_exec)}})
    assert find_rust_engine_binary(config=cfg, config_path=cfg_path) is None
    adapter = RustTikTokAdapter(cfg, config_path=cfg_path)
    with pytest.raises(PermissionError):
        adapter._get_engine_client()
    assert _get_doctor_rust_check(cfg_path).status is CheckStatus.FAIL
    assert _get_health_rust_check(cfg, cfg_path).status == "unhealthy"

    # 3. Directory path instead of file fails fast with FileNotFoundError
    cfg_path, cfg = _write_rust_test_config(tmp_path / "dir", {"engine": {"binary_path": str(dir_path)}})
    assert find_rust_engine_binary(config=cfg, config_path=cfg_path) is None
    adapter = RustTikTokAdapter(cfg, config_path=cfg_path)
    with pytest.raises(FileNotFoundError):
        adapter._get_engine_client()
    assert _get_doctor_rust_check(cfg_path).status is CheckStatus.FAIL
    assert _get_health_rust_check(cfg, cfg_path).status == "unhealthy"

