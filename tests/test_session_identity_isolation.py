"""Comprehensive regression test suite for Session Identity Isolation.

Covers all required edge cases:
1. Authentication:
   - Empty cookie list
   - ttwid only
   - Tracking cookies only
   - uid_tt only (never qualifies as authenticated session)
   - sessionid only
   - sessionid_ss only
   - Valid authenticated session
   - Missing/unauthenticated session token representation

2. Persisted context:
   - Valid matching fingerprint
   - Mismatched fingerprint
   - Missing persisted fingerprint
   - Empty expected fingerprint
   - Missing cookie file
   - Unauthenticated cookie file with old persisted context
   - Authenticated cookie file with old context belonging to another session

3. Browser metadata:
   - Matching metadata session cookies
   - Mismatched metadata session cookies
   - Metadata without session cookies
   - Metadata with only a device ID
   - Stale metadata from another account
   - Unauthenticated cookie jar with valid-looking browser metadata
   - No metadata present

4. End-to-end:
   - Rejected context never enters IPC
   - Rejected context never reaches delivery
   - Scheduler aborts before recipient iteration
   - No recipient attempt records are created
   - Correct authenticated session restores expected context after process restart
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from daily_streak.daemon import DaemonRunner
from daily_streak.rust_adapter import RustTikTokAdapter, RustWssSender
from daily_streak.session_context import (
    ERROR_ACCOUNT_FINGERPRINT_MISMATCH,
    ERROR_MISSING_CONTEXT_FINGERPRINT,
    ERROR_MISSING_SESSION_CONTEXT,
    ERROR_UNAUTHENTICATED_SESSION,
    DeviceContext,
    compute_account_fingerprint,
    extract_cookies_and_identity,
    get_device_context_path,
    inspect_browser_metadata,
    load_device_context,
    resolve_session_context,
    save_device_context,
)

SYNTHETIC_DEVICE_ID = "7656371827538658836"
SYNTHETIC_DEVICE_ID_ALT = "7699999999999999999"


# ==============================================================================
# 1. Authentication Scenarios
# ==============================================================================


class TestAuthenticationScenarios:
    def test_empty_cookie_list(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text("[]", encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["exists"] is True
        assert info["session_id"] is None
        assert info["is_authenticated"] is False
        assert info["account_fingerprint"] == ""

        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_UNAUTHENTICATED_SESSION in (res.error or "")

    def test_ttwid_only(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "ttwid", "value": "1%7Ctoken..."}]), encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["session_id"] is None
        assert info["is_authenticated"] is False
        assert info["account_fingerprint"] == ""

        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_UNAUTHENTICATED_SESSION in (res.error or "")

    def test_tracking_cookies_only(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cookies = [
            {"name": "_ga", "value": "GA1.2.12345"},
            {"name": "msToken", "value": "xyz123abc"},
        ]
        cfile.write_text(json.dumps(cookies), encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["session_id"] is None
        assert info["is_authenticated"] is False
        assert info["account_fingerprint"] == ""

        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_UNAUTHENTICATED_SESSION in (res.error or "")

    def test_uid_tt_only_never_authenticates(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cookies = [
            {"name": "uid_tt", "value": "7560756121511429140"},
            {"name": "ttwid", "value": "1%7Ctoken..."},
        ]
        cfile.write_text(json.dumps(cookies), encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["session_id"] is None
        assert info["uid"] == "7560756121511429140"
        # uid_tt alone must NEVER produce an authenticated fingerprint
        assert info["is_authenticated"] is False
        assert info["account_fingerprint"] == ""
        assert compute_account_fingerprint(None, "7560756121511429140") == ""

        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_UNAUTHENTICATED_SESSION in (res.error or "")

    def test_sessionid_only(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "test_sid_123"}]), encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["session_id"] == "test_sid_123"
        assert info["is_authenticated"] is True
        assert len(info["account_fingerprint"]) == 32

    def test_sessionid_ss_only(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid_ss", "value": "test_sid_ss_456"}]), encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["session_id"] == "test_sid_ss_456"
        assert info["is_authenticated"] is True
        assert len(info["account_fingerprint"]) == 32

    def test_valid_authenticated_session(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cookies = [
            {"name": "sessionid", "value": "test_sid_789"},
            {"name": "uid_tt", "value": "7560756121511429140"},
            {"name": "ttwid", "value": "1%7Ctoken..."},
        ]
        cfile.write_text(json.dumps(cookies), encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["session_id"] == "test_sid_789"
        assert info["uid"] == "7560756121511429140"
        assert info["is_authenticated"] is True
        assert len(info["account_fingerprint"]) == 32

    def test_missing_session_tokens_representation(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps({"cookies": []}), encoding="utf-8")

        info = extract_cookies_and_identity(cfile)
        assert info["is_authenticated"] is False
        assert info["session_id"] is None


# ==============================================================================
# 2. Persisted Context Scenarios
# ==============================================================================


class TestPersistedContextScenarios:
    def test_valid_matching_fingerprint(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(
            json.dumps([
                {"name": "sessionid", "value": "token_match_123"},
                {"name": "uid_tt", "value": "7560756121511429140"},
            ]),
            encoding="utf-8",
        )
        fp = compute_account_fingerprint("token_match_123", "7560756121511429140")

        ctx_file = tmp_path / "device_context.json"
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="persisted",
                account_fingerprint=fp,
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        loaded, err = load_device_context(ctx_file, expected_fingerprint=fp)
        assert err is None
        assert loaded is not None
        assert loaded.device_id == SYNTHETIC_DEVICE_ID

        res = resolve_session_context(cfile)
        assert res.is_valid is True
        assert res.device_id == SYNTHETIC_DEVICE_ID
        assert res.source == "persisted"
        assert res.account_fingerprint == fp

    def test_mismatched_fingerprint_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(
            json.dumps([
                {"name": "sessionid", "value": "new_session_token_999"},
                {"name": "uid_tt", "value": "7560756121511429140"},
            ]),
            encoding="utf-8",
        )

        old_fp = compute_account_fingerprint("old_session_token_111", "7560756121511429140")
        ctx_file = tmp_path / "device_context.json"
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="persisted",
                account_fingerprint=old_fp,
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        new_fp = compute_account_fingerprint("new_session_token_999", "7560756121511429140")
        loaded, err = load_device_context(ctx_file, expected_fingerprint=new_fp)
        assert loaded is None
        assert ERROR_ACCOUNT_FINGERPRINT_MISMATCH in (err or "")

        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_ACCOUNT_FINGERPRINT_MISMATCH in (res.persisted_error or "")

    def test_missing_persisted_fingerprint_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "test_token_1"}]), encoding="utf-8")

        ctx_file = tmp_path / "device_context.json"
        # Context stored with empty fingerprint
        ctx_file.write_text(
            json.dumps({
                "schema_version": 1,
                "device_id": SYNTHETIC_DEVICE_ID,
                "source": "persisted",
                "account_fingerprint": "",
                "created_at": "2026-11-15T00:00:00Z",
                "updated_at": "2026-11-15T00:00:00Z",
            }),
            encoding="utf-8",
        )

        loaded, err = load_device_context(ctx_file, expected_fingerprint="some_active_fp")
        assert loaded is None
        assert ERROR_MISSING_CONTEXT_FINGERPRINT in (err or "")

        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_MISSING_CONTEXT_FINGERPRINT in (res.persisted_error or "")

    def test_empty_expected_fingerprint_rejected(self, tmp_path: Path):
        ctx_file = tmp_path / "device_context.json"
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="persisted",
                account_fingerprint="valid_fp_12345678901234567890",
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        loaded, err = load_device_context(ctx_file, expected_fingerprint="")
        assert loaded is None
        assert ERROR_UNAUTHENTICATED_SESSION in (err or "")

    def test_missing_cookie_file_rejected(self, tmp_path: Path):
        cfile = tmp_path / "non_existent_cookies.json"
        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert "not found" in (res.error or "").lower()

    def test_unauthenticated_cookie_file_with_old_persisted_context_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        # Unauthenticated cookies
        cfile.write_text(json.dumps([{"name": "ttwid", "value": "1%7Ctoken..."}]), encoding="utf-8")

        # Previously stored valid context
        ctx_file = tmp_path / "device_context.json"
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="persisted",
                account_fingerprint="previous_user_fingerprint_12345",
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        res = resolve_session_context(cfile)
        # MUST be rejected! Old device ID must NEVER be exposed
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_UNAUTHENTICATED_SESSION in (res.error or "")

    def test_authenticated_cookie_file_with_old_context_from_another_session_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "user_b_token"}]), encoding="utf-8")

        ctx_file = tmp_path / "device_context.json"
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="persisted",
                account_fingerprint=compute_account_fingerprint("user_a_token"),
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        res = resolve_session_context(cfile)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_ACCOUNT_FINGERPRINT_MISMATCH in (res.persisted_error or "")


# ==============================================================================
# 3. Browser Metadata Scenarios
# ==============================================================================


class TestBrowserMetadataScenarios:
    def test_matching_metadata_session_cookies_accepted(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "browser_sid_123"}]), encoding="utf-8")

        # Playwright storageState format
        state_file = tmp_path / "storageState.json"
        state_file.write_text(
            json.dumps({
                "cookies": [{"name": "sessionid", "value": "browser_sid_123"}],
                "origins": [{
                    "origin": "https://www.tiktok.com",
                    "localStorage": [{"name": "device_id", "value": SYNTHETIC_DEVICE_ID}],
                }],
            }),
            encoding="utf-8",
        )

        did, err = inspect_browser_metadata(cfile, expected_session_id="browser_sid_123")
        assert err is None
        assert did == SYNTHETIC_DEVICE_ID

        res = resolve_session_context(cfile, allow_legacy_env=False)
        assert res.is_valid is True
        assert res.device_id == SYNTHETIC_DEVICE_ID
        assert res.source == "browser_session"

    def test_mismatched_metadata_session_cookies_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "active_user_sid"}]), encoding="utf-8")

        state_file = tmp_path / "storageState.json"
        state_file.write_text(
            json.dumps({
                "cookies": [{"name": "sessionid", "value": "different_user_sid"}],
                "origins": [{
                    "origin": "https://www.tiktok.com",
                    "localStorage": [{"name": "device_id", "value": SYNTHETIC_DEVICE_ID}],
                }],
            }),
            encoding="utf-8",
        )

        did, err = inspect_browser_metadata(cfile, expected_session_id="active_user_sid")
        assert did is None

        res = resolve_session_context(cfile, allow_legacy_env=False)
        assert res.is_valid is False
        assert res.device_id is None

    def test_metadata_without_session_cookies_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "active_sid"}]), encoding="utf-8")

        state_file = tmp_path / "storageState.json"
        state_file.write_text(
            json.dumps({
                "cookies": [],
                "origins": [{
                    "origin": "https://www.tiktok.com",
                    "localStorage": [{"name": "device_id", "value": SYNTHETIC_DEVICE_ID}],
                }],
            }),
            encoding="utf-8",
        )

        did, err = inspect_browser_metadata(cfile, expected_session_id="active_sid")
        assert did is None

        res = resolve_session_context(cfile, allow_legacy_env=False)
        assert res.is_valid is False

    def test_metadata_with_only_device_id_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "active_sid"}]), encoding="utf-8")

        # session_metadata.json with only device_id and no session identity
        meta_file = tmp_path / "session_metadata.json"
        meta_file.write_text(json.dumps({"device_id": SYNTHETIC_DEVICE_ID}), encoding="utf-8")

        did, err = inspect_browser_metadata(cfile, expected_session_id="active_sid")
        assert did is None

        res = resolve_session_context(cfile, allow_legacy_env=False)
        assert res.is_valid is False

    def test_stale_metadata_from_another_account_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "account_b_sid"}]), encoding="utf-8")

        meta_file = tmp_path / "session_metadata.json"
        meta_file.write_text(
            json.dumps({
                "session_id": "account_a_sid",
                "device_id": SYNTHETIC_DEVICE_ID,
            }),
            encoding="utf-8",
        )

        did, err = inspect_browser_metadata(cfile, expected_session_id="account_b_sid")
        assert did is None

        res = resolve_session_context(cfile, allow_legacy_env=False)
        assert res.is_valid is False

    def test_unauthenticated_cookie_jar_with_valid_looking_browser_metadata_rejected(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        # Unauthenticated cookies
        cfile.write_text("[]", encoding="utf-8")

        # Valid-looking browser metadata in directory
        state_file = tmp_path / "storageState.json"
        state_file.write_text(
            json.dumps({
                "cookies": [{"name": "sessionid", "value": "some_sid"}],
                "origins": [{
                    "origin": "https://www.tiktok.com",
                    "localStorage": [{"name": "device_id", "value": SYNTHETIC_DEVICE_ID}],
                }],
            }),
            encoding="utf-8",
        )

        res = resolve_session_context(cfile, allow_legacy_env=False)
        assert res.is_valid is False
        assert res.device_id is None
        assert ERROR_UNAUTHENTICATED_SESSION in (res.error or "")

    def test_no_metadata_present(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(json.dumps([{"name": "sessionid", "value": "active_sid"}]), encoding="utf-8")

        did, err = inspect_browser_metadata(cfile, expected_session_id="active_sid")
        assert did is None


# ==============================================================================
# 4. End-to-End & Durability Scenarios
# ==============================================================================


class TestEndToEndIsolation:
    def test_rejected_context_never_enters_ipc(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        # Unauthenticated cookies
        cfile.write_text(json.dumps([{"name": "ttwid", "value": "1%7Ctoken"}]), encoding="utf-8")

        # Put old context in directory
        ctx_file = tmp_path / "device_context.json"
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="persisted",
                account_fingerprint="old_fp",
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        config_path = tmp_path / "config.json"
        config = {
            "cookie_file": str(cfile),
            "recipients": [{"name": "user1", "username": "user1"}],
            "schedule": {"time": "00:00", "timezone": "UTC"},
            "data_dir": str(tmp_path / "data"),
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")

        with patch.dict(os.environ, {}, clear=True):
            adapter = RustTikTokAdapter(config, MagicMock(), MagicMock(), config_path=config_path)
            # Device ID must be None
            assert adapter.device_id is None

            # Preflight MUST fail with unauthenticated session error
            with pytest.raises(RuntimeError) as exc_info:
                adapter.validate_preflight()
            assert ERROR_UNAUTHENTICATED_SESSION in str(exc_info.value)

            # Mock engine client to verify IPC is never called
            mock_client = MagicMock()
            adapter.engine_client = mock_client

            async def _run():
                return await adapter.send_daily_links()

            summary = asyncio.run(_run())
            # Setup error must be set, 0 sends occurred
            assert summary.setup_error is not None
            assert ERROR_UNAUTHENTICATED_SESSION in summary.setup_error
            assert not mock_client.send_command.called

    def test_scheduler_aborts_before_recipient_iteration_with_zero_attempts(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text("[]", encoding="utf-8")

        config_path = tmp_path / "config.json"
        config = {
            "cookie_file": str(cfile),
            "recipients": [
                {"name": "user1", "username": "user1"},
                {"name": "user2", "username": "user2"},
                {"name": "user3", "username": "user3"},
            ],
            "schedule": {"time": "00:00", "timezone": "UTC"},
            "data_dir": str(tmp_path / "data"),
            "engine": {"mode": "rust_wss"},
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")

        with patch.dict(os.environ, {}, clear=True):
            runner = DaemonRunner(config_path)

            async def _run():
                return await runner.run_once()

            summary = asyncio.run(_run())

            assert summary.setup_error is not None
            assert ERROR_UNAUTHENTICATED_SESSION in summary.setup_error
            assert summary.success_count == 0
            assert summary.failed_count == 0
            assert summary.unconfirmed_count == 0
            assert summary.skipped_count == 0
            assert len(summary.results) == 0

            # Verify AttemptStore directory has 0 attempt files
            data_dir = tmp_path / "data"
            attempt_files = list(data_dir.glob("observer_attempt_*.json"))
            assert len(attempt_files) == 0

    def test_authenticated_session_restores_expected_context_after_restart(self, tmp_path: Path):
        cfile = tmp_path / "cookies.json"
        cfile.write_text(
            json.dumps([
                {"name": "sessionid", "value": "persistent_login_token"},
                {"name": "uid_tt", "value": "7560756121511429140"},
            ]),
            encoding="utf-8",
        )
        fp = compute_account_fingerprint("persistent_login_token", "7560756121511429140")

        ctx_file = tmp_path / "device_context.json"
        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="persisted",
                account_fingerprint=fp,
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        # Simulate cold process restart with clean environment
        with patch.dict(os.environ, {}, clear=True):
            res = resolve_session_context(cfile, allow_legacy_env=False)
            assert res.is_valid is True
            assert res.device_id == SYNTHETIC_DEVICE_ID
            assert res.source == "persisted"
            assert res.account_fingerprint == fp

    def test_directory_permissions_hardened(self, tmp_path: Path):
        session_dir = tmp_path / "session"
        ctx_file = session_dir / "device_context.json"

        save_device_context(
            DeviceContext(
                device_id=SYNTHETIC_DEVICE_ID,
                source="explicit",
                account_fingerprint="fp12345678901234567890123456789012",
                created_at="2026-11-15T00:00:00Z",
                updated_at="2026-11-15T00:00:00Z",
            ),
            ctx_file,
        )

        assert session_dir.exists()
        # Directory mode on Linux should be 0700
        dir_mode = oct(session_dir.stat().st_mode & 0o777)
        assert dir_mode == "0o700"

        # Context file mode should be 0600
        file_mode = oct(ctx_file.stat().st_mode & 0o777)
        assert file_mode == "0o600"
