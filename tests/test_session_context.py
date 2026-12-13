"""Comprehensive unit and integration test suite for TikTok Device ID Auto Discovery & Persistence.

Tests coverage per specification:
1. Device ID found in a supported cookie field.
2. Device ID found in verified browser/session metadata.
3. Legacy environment variable used for initial bootstrap.
4. Successful persistence to device_context.json.
5. Context successfully restored after a simulated process restart.
6. Context restored with an empty environment.
7. Context rejected when account fingerprint changes.
8. Malformed or missing context file.
9. Atomic-write failure does not destroy the previous valid context.
10. Missing ID causes scheduler preflight to abort before recipient processing.
11. Python IPC request contains the resolved device ID.
12. Rust receives and resolves the explicit IPC device ID.
13. `streak session recover-device` never triggers delivery.
14. Existing behavior remains compatible with current configurations.
15. Dedicated cold-start / reboot simulation test.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from daily_streak.cli import run_cli
from daily_streak.daemon import DaemonRunner
from daily_streak.models import RunSummary
from daily_streak.rust_adapter import RustTikTokAdapter, RustWssSender
from daily_streak.session_context import (
    CONTEXT_FILENAME,
    DeviceContext,
    compute_account_fingerprint,
    extract_cookies_and_identity,
    get_device_context_path,
    load_device_context,
    mask_device_id,
    resolve_session_context,
    save_device_context,
    validate_device_id,
)

SYNTHETIC_DEVICE_ID = "7656371827538658836"
SYNTHETIC_DEVICE_ID_ALT = "7699999999999999999"


@pytest.fixture
def temp_session_dir(tmp_path: Path) -> Path:
    session_dir = tmp_path / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    return session_dir


@pytest.fixture
def synthetic_cookies_file(temp_session_dir: Path) -> Path:
    cookie_file = temp_session_dir / "cookies.json"
    cookies = [
        {"name": "sessionid", "value": "test_session_token_abc123"},
        {"name": "ttwid", "value": "1%7Ctest_ttwid_token_xyz789"},
        {"name": "s_v_web_id", "value": "verify_test_captcha_token"},
    ]
    cookie_file.write_text(json.dumps(cookies), encoding="utf-8")
    return cookie_file


# 1. Device ID found in a supported cookie field
def test_01_device_id_found_in_supported_cookie_field(temp_session_dir: Path):
    cookie_file = temp_session_dir / "cookies.json"
    cookies = [
        {"name": "sessionid", "value": "test_session_token_abc123"},
        {"name": "ttwid", "value": "1%7Ctest_ttwid_token_xyz789"},
        {"name": "device_id", "value": SYNTHETIC_DEVICE_ID},
    ]
    cookie_file.write_text(json.dumps(cookies), encoding="utf-8")

    res = resolve_session_context(cookie_file, allow_legacy_env=False)
    assert res.is_valid is True
    assert res.device_id == SYNTHETIC_DEVICE_ID
    assert res.source == "cookie"


# 2. Device ID found in verified browser/session metadata
def test_02_device_id_found_in_verified_browser_metadata(synthetic_cookies_file: Path):
    meta_file = synthetic_cookies_file.parent / "session_metadata.json"
    meta_file.write_text(
        json.dumps({
            "device_id": SYNTHETIC_DEVICE_ID,
            "session_id": "test_session_token_abc123",
        }),
        encoding="utf-8",
    )

    res = resolve_session_context(synthetic_cookies_file, allow_legacy_env=False)
    assert res.is_valid is True
    assert res.device_id == SYNTHETIC_DEVICE_ID
    assert res.source == "browser_session"


# 3. Legacy environment variable used for initial bootstrap
def test_03_legacy_environment_variable_used_for_bootstrap(synthetic_cookies_file: Path):
    with patch.dict(os.environ, {"TIKTOK_DEVICE_ID": SYNTHETIC_DEVICE_ID}, clear=True):
        res = resolve_session_context(synthetic_cookies_file, allow_legacy_env=True)
        assert res.is_valid is True
        assert res.device_id == SYNTHETIC_DEVICE_ID
        assert res.source == "legacy_environment"


# 4. Successful persistence to device_context.json
def test_04_successful_persistence_to_device_context_json(synthetic_cookies_file: Path):
    context_path = get_device_context_path(synthetic_cookies_file)
    cookie_info = extract_cookies_and_identity(synthetic_cookies_file)

    now_iso = datetime.now(timezone.utc).isoformat()
    ctx = DeviceContext(
        device_id=SYNTHETIC_DEVICE_ID,
        source="explicit",
        account_fingerprint=cookie_info["account_fingerprint"],
        created_at=now_iso,
        updated_at=now_iso,
    )
    save_device_context(ctx, context_path)

    assert context_path.exists()
    # Verify file permissions on POSIX
    if os.name == "posix":
        mode = oct(context_path.stat().st_mode & 0o777)
        assert mode == "0o600"

    loaded_ctx, err = load_device_context(context_path, expected_fingerprint=cookie_info["account_fingerprint"])
    assert err is None
    assert loaded_ctx is not None
    assert loaded_ctx.device_id == SYNTHETIC_DEVICE_ID
    assert loaded_ctx.source == "explicit"


# 5. Context successfully restored after a simulated process restart
def test_05_context_restored_after_simulated_restart(synthetic_cookies_file: Path):
    context_path = get_device_context_path(synthetic_cookies_file)
    cookie_info = extract_cookies_and_identity(synthetic_cookies_file)

    now_iso = datetime.now(timezone.utc).isoformat()
    save_device_context(
        DeviceContext(
            device_id=SYNTHETIC_DEVICE_ID,
            source="legacy_environment",
            account_fingerprint=cookie_info["account_fingerprint"],
            created_at=now_iso,
            updated_at=now_iso,
        ),
        context_path,
    )

    # In a new resolution call with no environment variables:
    with patch.dict(os.environ, {}, clear=True):
        res = resolve_session_context(synthetic_cookies_file, allow_legacy_env=False)
        assert res.is_valid is True
        assert res.device_id == SYNTHETIC_DEVICE_ID
        assert res.source == "persisted"
        assert res.persisted_valid is True


# 6. Context restored with an empty environment
def test_06_context_restored_with_empty_environment(synthetic_cookies_file: Path):
    context_path = get_device_context_path(synthetic_cookies_file)
    cookie_info = extract_cookies_and_identity(synthetic_cookies_file)

    save_device_context(
        DeviceContext(
            device_id=SYNTHETIC_DEVICE_ID,
            source="persisted",
            account_fingerprint=cookie_info["account_fingerprint"],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
        ),
        context_path,
    )

    # Completely cleared environment
    with patch.dict(os.environ, {}, clear=True):
        res = resolve_session_context(synthetic_cookies_file, allow_legacy_env=True)
        assert res.is_valid is True
        assert res.device_id == SYNTHETIC_DEVICE_ID
        assert res.source == "persisted"


# 7. Context rejected when account fingerprint changes
def test_07_context_rejected_when_account_fingerprint_changes(synthetic_cookies_file: Path):
    context_path = get_device_context_path(synthetic_cookies_file)
    # Save context with old fingerprint
    old_fp = "0123456789abcdef0123456789abcdef"
    save_device_context(
        DeviceContext(
            device_id=SYNTHETIC_DEVICE_ID,
            source="persisted",
            account_fingerprint=old_fp,
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
        ),
        context_path,
    )

    with patch.dict(os.environ, {}, clear=True):
        res = resolve_session_context(synthetic_cookies_file, allow_legacy_env=False)
        # Should reject persisted context due to account mismatch
        assert res.device_id is None
        assert res.persisted_valid is False
        assert "fingerprint mismatch" in (res.persisted_error or "").lower()


# 8. Malformed or missing context file
def test_08_malformed_or_missing_context_file(synthetic_cookies_file: Path):
    context_path = get_device_context_path(synthetic_cookies_file)

    # Missing file
    if context_path.exists():
        context_path.unlink()
    ctx, err = load_device_context(context_path)
    assert ctx is None
    assert "does not exist" in err.lower()

    # Malformed JSON
    context_path.write_text("NOT_VALID_JSON{:::}", encoding="utf-8")
    ctx2, err2 = load_device_context(context_path)
    assert ctx2 is None
    assert "malformed json" in err2.lower()

    # Unsupported schema version
    context_path.write_text(json.dumps({"schema_version": 999, "device_id": SYNTHETIC_DEVICE_ID}), encoding="utf-8")
    ctx3, err3 = load_device_context(context_path)
    assert ctx3 is None
    assert "unsupported schema_version" in err3.lower()


# 9. Atomic-write failure does not destroy the previous valid context
def test_09_atomic_write_failure_preserves_valid_context(synthetic_cookies_file: Path):
    context_path = get_device_context_path(synthetic_cookies_file)
    cookie_info = extract_cookies_and_identity(synthetic_cookies_file)

    original_ctx = DeviceContext(
        device_id=SYNTHETIC_DEVICE_ID,
        source="persisted",
        account_fingerprint=cookie_info["account_fingerprint"],
        created_at=datetime.now(timezone.utc).isoformat(),
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    save_device_context(original_ctx, context_path)

    # Simulate an error during rename/replace
    with patch("os.replace", side_effect=OSError("Simulated disk write error")):
        attempted_ctx = DeviceContext(
            device_id=SYNTHETIC_DEVICE_ID_ALT,
            source="persisted",
            account_fingerprint=cookie_info["account_fingerprint"],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        with pytest.raises(RuntimeError, match="Failed to atomically persist"):
            save_device_context(attempted_ctx, context_path)

    # Previous valid context remains completely intact
    reloaded_ctx, err = load_device_context(context_path, expected_fingerprint=cookie_info["account_fingerprint"])
    assert err is None
    assert reloaded_ctx is not None
    assert reloaded_ctx.device_id == SYNTHETIC_DEVICE_ID


# 10. Missing ID causes scheduler preflight to abort before recipient processing
def test_10_missing_id_causes_scheduler_preflight_to_abort(tmp_path: Path):
    async def _test():
        cookies_file = tmp_path / "cookies.json"
        cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]), encoding="utf-8")

        config_path = tmp_path / "config.json"
        config = {
            "cookie_file": str(cookies_file),
            "recipients": [
                {"name": "user1", "username": "user1"},
                {"name": "user2", "username": "user2"},
            ],
            "schedule": {"time": "00:00", "timezone": "UTC"},
            "data_dir": str(tmp_path / "data"),
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")

        # Clear legacy env
        with patch.dict(os.environ, {}, clear=True):
            sender = RustTikTokAdapter(config, MagicMock(), MagicMock(), config_path=config_path)
            with pytest.raises(RuntimeError, match="MISSING_SESSION_CONTEXT"):
                sender.validate_preflight()

            # Simulate daemon preflight check
            runner = DaemonRunner(config_path, sender_factory=lambda cfg, **kw: sender)
            summary = await runner.run_once()
            assert summary is not None
            assert "Scheduler preflight check failed" in (summary.setup_error or "")
            # Zero recipients were processed
            assert len(summary.results) == 0

    asyncio.run(_test())


# 11. Python IPC request contains the resolved device ID
def test_11_python_ipc_request_contains_resolved_device_id(synthetic_cookies_file: Path):
    context_path = get_device_context_path(synthetic_cookies_file)
    cookie_info = extract_cookies_and_identity(synthetic_cookies_file)

    save_device_context(
        DeviceContext(
            device_id=SYNTHETIC_DEVICE_ID,
            source="persisted",
            account_fingerprint=cookie_info["account_fingerprint"],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
        ),
        context_path,
    )

    config = {
        "cookie_file": str(synthetic_cookies_file),
        "recipients": [{"name": "bob", "username": "bob", "user_id": "70001"}],
        "data_dir": str(synthetic_cookies_file.parent / "data"),
    }

    with patch.dict(os.environ, {}, clear=True):
        mock_pool = MagicMock()
        mock_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"

        adapter = RustTikTokAdapter(config, MagicMock(), mock_pool)
        assert adapter.device_id == SYNTHETIC_DEVICE_ID

        mock_client = MagicMock()
        mock_client.send_command.side_effect = [
            {"user_id": "60001", "username": "me", "is_login": True},  # check_session
            {
                "recipient_username": "bob",
                "recipient_uid": "70001",
                "status": "VERIFIED",
                "server_message_id": 7699999999999999999,
                "detail": "Verified",
            },  # send_message
        ]
        adapter.engine_client = mock_client

        # Trigger message send via send_daily_links
        summary = asyncio.run(adapter.send_daily_links(force=True))
        assert summary.success_count == 1

        # Verify device_id was included in cmd_kwargs sent across IPC
        send_calls = [
            call for call in mock_client.send_command.call_args_list
            if call[0][0] == "send_message"
        ]
        assert len(send_calls) == 1
        _, cmd_args = send_calls[0]
        assert cmd_args.get("device_id") == SYNTHETIC_DEVICE_ID


# 12. Rust receives and resolves the explicit IPC device ID
def test_12_rust_receives_and_resolves_explicit_ipc_device_id():
    from daily_streak.rust_adapter import RustEngineClient, find_rust_engine_binary

    binary_path = find_rust_engine_binary()
    assert binary_path is not None and binary_path.exists()

    client = RustEngineClient(binary_path)
    with client:
        # Pass synthetic cookies dictionary and explicit device_id
        resp = client.send_command(
            "validate_context",
            cookies={"sessionid": "sess12345"},
            device_id=SYNTHETIC_DEVICE_ID,
        )
        assert resp.get("valid") is True
        assert resp.get("device_id") == SYNTHETIC_DEVICE_ID
        assert resp.get("source") == "explicit_argument"


# 13. `streak session recover-device` never triggers delivery
def test_13_streak_session_recover_device_never_triggers_delivery(synthetic_cookies_file: Path, tmp_path: Path):
    config_path = tmp_path / "config.json"
    config = {
        "cookie_file": str(synthetic_cookies_file),
        "recipients": [{"name": "alice", "username": "alice"}],
        "data_dir": str(tmp_path / "data"),
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    # Set legacy environment variable to recover from
    with patch.dict(os.environ, {"TIKTOK_DEVICE_ID": SYNTHETIC_DEVICE_ID}, clear=True):
        mock_sender_factory = MagicMock()
        exit_code = run_cli(
            ["--config", str(config_path), "session", "recover-device", "--json"],
            sender_factory=mock_sender_factory,
        )
        assert exit_code == 0
        # Zero sender instances or delivery calls were triggered
        assert not mock_sender_factory.called

    context_path = get_device_context_path(synthetic_cookies_file)
    assert context_path.exists()
    loaded_ctx, _ = load_device_context(context_path)
    assert loaded_ctx is not None
    assert loaded_ctx.device_id == SYNTHETIC_DEVICE_ID


# 14. Existing behavior remains compatible with current configurations
def test_14_backward_compatibility_with_existing_configurations(synthetic_cookies_file: Path):
    # Config with explicit device_id
    config = {
        "cookie_file": str(synthetic_cookies_file),
        "device_id": SYNTHETIC_DEVICE_ID,
    }
    with patch.dict(os.environ, {}, clear=True):
        adapter = RustTikTokAdapter(config, MagicMock(), MagicMock())
        assert adapter.device_id == SYNTHETIC_DEVICE_ID
        assert adapter.session_resolution.source == "explicit"


# 15. Dedicated cold-start / reboot simulation test
def test_15_cold_start_reboot_simulation(synthetic_cookies_file: Path, tmp_path: Path):
    """Cold-start simulation after full device reboot:

    1. Context was previously persisted to device_context.json.
    2. Reboot occurs: in-memory process tree wiped, tmux dead.
    3. TIKTOK_DEVICE_ID environment variable completely absent.
    4. Daemon starts fresh without interactive shell.
    5. Adapter restores device_id from disk without network calls.
    6. IPC request is formulated with restored device_id.
    7. Zero live delivery executed.
    """
    async def _test():
        context_path = get_device_context_path(synthetic_cookies_file)
        cookie_info = extract_cookies_and_identity(synthetic_cookies_file)

        now_iso = datetime.now(timezone.utc).isoformat()
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="legacy_environment",
                account_fingerprint=cookie_info["account_fingerprint"],
                created_at=now_iso,
                updated_at=now_iso,
            ),
            context_path,
        )

        config_path = tmp_path / "config.json"
        config = {
            "cookie_file": str(synthetic_cookies_file),
            "recipients": [{"name": "user1", "username": "user1", "user_id": "70001"}],
            "schedule": {"time": "00:00", "timezone": "UTC"},
            "data_dir": str(tmp_path / "data"),
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")

        # Simulate cold post-reboot environment: no TIKTOK_DEVICE_ID, no tmux
        with patch.dict(os.environ, {}, clear=True):
            # 1. Verify resolution works standalone
            res = resolve_session_context(synthetic_cookies_file, allow_legacy_env=False)
            assert res.is_valid is True
            assert res.device_id == SYNTHETIC_DEVICE_ID
            assert res.source == "persisted"

            # 2. Fresh sender initialization
            sender = RustWssSender(config, MagicMock(), MagicMock(), config_path=config_path)
            assert sender.device_id == SYNTHETIC_DEVICE_ID

            # 3. Preflight succeeds
            sender.validate_preflight()

            # 4. Mock client to verify IPC request serialization
            mock_client = MagicMock()
            mock_client.send_command.side_effect = [
                {"user_id": "60001", "username": "test_account", "is_login": True},  # check_session
                {
                    "recipient_username": "user1",
                    "recipient_uid": "70001",
                    "status": "VERIFIED",
                    "server_message_id": 7699999999999999999,
                    "detail": "Delivered successfully",
                },
            ]
            sender.engine_client = mock_client

            mock_pool = MagicMock()
            mock_pool.random_video.return_value = "https://www.tiktok.com/@creator/video/7412345678901234567"
            sender.video_pool = mock_pool

            # 5. Run send_daily_links (mocked engine)
            summary = await sender.send_daily_links()
            assert summary.setup_error is None
            assert summary.success_count == 1

            # 6. Verify IPC request received the restored device_id
            send_calls = [
                call for call in mock_client.send_command.call_args_list
                if call[0][0] == "send_message"
            ]
            assert len(send_calls) == 1
            _, send_kwargs = send_calls[0]
            assert send_kwargs.get("device_id") == SYNTHETIC_DEVICE_ID

    asyncio.run(_test())
