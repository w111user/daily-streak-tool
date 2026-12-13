"""Automated regression suite for UID-Anchored Username Auto-Repair in v2.4.0rc1."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from daily_streak.cli import _format_recipients, main
from daily_streak.models import DeliveryStatus, RecipientStatus
from daily_streak.recipient_repair import (
    RecipientRepairResult,
    VerificationStatus,
    apply_recipient_repair,
    compute_canonical_conversation_id,
    create_config_backup,
    extract_recipient_uid,
    save_config_atomic_with_backup,
    validate_and_classify_profile,
)
from daily_streak.rust_adapter import RustTikTokAdapter as RustAdapter


# ---------------------------------------------------------------------------
# Test 1: Username unchanged and UID matched
# ---------------------------------------------------------------------------
def test_01_username_unchanged_and_uid_matched() -> None:
    recipient = {
        "name": "Vinh",
        "username": "le.van.vinh122",
        "uid": "7600401328255124481",
        "recipient_uid": "7600401328255124481",
    }
    profile_response = [
        {
            "user_id": "7600401328255124481",
            "unique_id": "le.van.vinh122",
            "nick_name": "vinh🫠",
        }
    ]
    result = validate_and_classify_profile(recipient, profile_response)
    assert result.status == VerificationStatus.VERIFIED_UNCHANGED
    assert result.is_verified is True
    assert result.configured_uid == 7600401328255124481
    assert result.returned_username == "le.van.vinh122"
    assert result.returned_nickname == "vinh🫠"


# ---------------------------------------------------------------------------
# Test 2: Username changed but UID matched -> automatic repair succeeds
# ---------------------------------------------------------------------------
def test_02_username_changed_uid_matched_automatic_repair(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    initial_config = {
        "schedule": {"time": "00:00"},
        "cookie_file": "cookies.json",
        "videos": ["https://vt.tiktok.com/ZSghGxA5q/"],
        "recipients": [
            {
                "name": "vinh old",
                "display_name": "vinh old",
                "username": "le.van.vinh122",
                "uid": "7600401328255124481",
                "recipient_uid": "7600401328255124481",
                "conversation_id": "0:1:7560756121511429140:7600401328255124481",
                "custom_tag": "keep_this_field",
            }
        ],
    }
    config_file.write_text(json.dumps(initial_config, indent=2), encoding="utf-8")

    recipient = initial_config["recipients"][0]
    profile_response = [
        {
            "user_id": "7600401328255124481",
            "unique_id": "le.van.vinh1104",
            "nick_name": "vinh_renamed",
            "avatar_url": "https://p16.tiktokcdn.com/avatar123.jpg",
        }
    ]

    result = validate_and_classify_profile(recipient, profile_response)
    assert result.status == VerificationStatus.VERIFIED_USERNAME_CHANGE
    assert result.is_verified is True
    assert result.returned_username == "le.van.vinh1104"
    assert result.returned_nickname == "vinh_renamed"

    # Apply repair with account_uid
    repaired = apply_recipient_repair(
        initial_config,
        recipient,
        result,
        config_path=config_file,
        account_uid="7560756121511429140",
    )
    assert repaired is True

    # Check recipient dict updated
    assert recipient["username"] == "le.van.vinh1104"
    assert recipient["name"] == "vinh_renamed"
    assert recipient["display_name"] == "vinh_renamed"
    assert recipient["uid"] == "7600401328255124481"
    assert recipient["recipient_uid"] == "7600401328255124481"
    assert recipient["conversation_id"] == "0:1:7560756121511429140:7600401328255124481"
    assert recipient["custom_tag"] == "keep_this_field"

    # Check file persisted on disk
    persisted = json.loads(config_file.read_text(encoding="utf-8"))
    assert persisted["recipients"][0]["username"] == "le.van.vinh1104"
    assert persisted["recipients"][0]["name"] == "vinh_renamed"
    assert persisted["recipients"][0]["custom_tag"] == "keep_this_field"

    # Check backup file created
    backups = list(tmp_path.glob("config.json.backup_*"))
    assert len(backups) == 1
    backup_data = json.loads(backups[0].read_text(encoding="utf-8"))
    assert backup_data["recipients"][0]["username"] == "le.van.vinh122"


# ---------------------------------------------------------------------------
# Test 3: Username changed and UID mismatched -> no repair, fail closed
# ---------------------------------------------------------------------------
def test_03_username_changed_uid_mismatched_rejects_and_stops_delivery(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    initial_config = {
        "schedule": {"time": "00:00"},
        "cookie_file": "cookies.json",
        "videos": ["https://vt.tiktok.com/ZSghGxA5q/"],
        "recipients": [
            {
                "name": "vinh",
                "username": "le.van.vinh122",
                "uid": "7600401328255124481",
            }
        ],
    }
    config_file.write_text(json.dumps(initial_config, indent=2), encoding="utf-8")

    recipient = initial_config["recipients"][0]
    # Profile returned completely different user_id
    profile_response = [
        {
            "user_id": "9999999999999999999",
            "unique_id": "le.van.vinh1104",
            "nick_name": "impostor",
        }
    ]

    result = validate_and_classify_profile(recipient, profile_response)
    assert result.status == VerificationStatus.UID_MISMATCH
    assert result.is_verified is False

    # Attempting to apply repair must fail
    repaired = apply_recipient_repair(initial_config, recipient, result, config_path=config_file)
    assert repaired is False
    assert recipient["username"] == "le.van.vinh122"

    # Config file must remain untouched
    persisted = json.loads(config_file.read_text(encoding="utf-8"))
    assert persisted["recipients"][0]["username"] == "le.van.vinh122"
    backups = list(tmp_path.glob("config.json.backup_*"))
    assert len(backups) == 0


# ---------------------------------------------------------------------------
# Test 4: Native profile API returns an empty list -> FAIL, no config change
# ---------------------------------------------------------------------------
def test_04_profile_api_returns_empty_list_fails_closed(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    initial_config = {
        "recipients": [{"username": "target_user", "uid": "1234567890123456789"}]
    }
    config_file.write_text(json.dumps(initial_config), encoding="utf-8")
    recipient = initial_config["recipients"][0]

    result = validate_and_classify_profile(recipient, [])
    assert result.status == VerificationStatus.INVALID_PROFILE
    assert result.is_verified is False
    assert "empty profile list" in (result.error_reason or "")

    repaired = apply_recipient_repair(initial_config, recipient, result, config_path=config_file)
    assert repaired is False
    assert recipient["username"] == "target_user"


# ---------------------------------------------------------------------------
# Test 5: Native profile API returns malformed data -> FAIL, no config change
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "malformed_resp",
    [
        None,
        {},
        [None],
        [{}],
        [{"user_id": "", "unique_id": "new_user"}],
        [{"user_id": "abc_non_numeric", "unique_id": "new_user"}],
        [{"user_id": "-10", "unique_id": "new_user"}],
        [{"user_id": "1234567890123456789", "unique_id": ""}],
        [{"user_id": "1234567890123456789", "unique_id": "   "}],
    ],
)
def test_05_profile_api_returns_malformed_data_fails(malformed_resp: Any) -> None:
    recipient = {"username": "target_user", "uid": "1234567890123456789"}
    result = validate_and_classify_profile(recipient, malformed_resp)
    assert result.status == VerificationStatus.INVALID_PROFILE
    assert result.is_verified is False


# ---------------------------------------------------------------------------
# Test 6: Native profile API network timeout/error -> FAIL, confirmed_not_sent
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_06_profile_api_network_timeout_results_in_confirmed_not_sent(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    cookie_file = tmp_path / "cookies.json"
    cookies = [
        {"name": "sessionid", "value": "valid_session_token_mock", "domain": ".tiktok.com", "path": "/"},
        {"name": "ttwid", "value": "valid_ttwid_token_mock", "domain": ".tiktok.com", "path": "/"},
    ]
    cookie_file.write_text(json.dumps(cookies), encoding="utf-8")

    cfg = {
        "schedule": {"time": "00:00"},
        "cookie_file": str(cookie_file),
        "data_dir": str(tmp_path / "data"),
        "recipients": [
            {
                "name": "target",
                "username": "user1",
                "uid": "1111111111111111111",
            }
        ],
        "videos": ["https://vt.tiktok.com/ZSghGxA5q/"],
    }
    config_file.write_text(json.dumps(cfg), encoding="utf-8")

    adapter = RustAdapter(cfg, config_path=config_file)

    # Mock client session check and resolve_recipients raising TimeoutError
    mock_client = MagicMock()
    mock_client.send_command.side_effect = lambda cmd, **kw: (
        {"username": "w11user", "user_id": "7560756121511429140"}
        if cmd == "check_session"
        else {}
    )
    mock_client.resolve_recipients.side_effect = TimeoutError("Network timeout connecting to profile endpoint")

    with patch.object(adapter, "_get_engine_client", return_value=mock_client), \
         patch.object(adapter, "device_id", "7656371827538658836"):
        summary = await adapter.send_daily_links()

    assert summary.success_count == 0
    assert summary.failed_count == 1
    assert len(summary.results) == 1
    res = summary.results[0]
    assert res.delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert res.send_action_reached is False
    assert "failed native profile validation" in (res.error_message or "")


# ---------------------------------------------------------------------------
# Test 7: Multiple recipients with only one username change
# ---------------------------------------------------------------------------
def test_07_multiple_recipients_only_one_changed_repairs_only_target(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    initial_config = {
        "recipients": [
            {"name": "Alice", "username": "alice_old", "uid": "1001", "recipient_uid": "1001"},
            {"name": "Bob", "username": "bob_changed", "uid": "1002", "recipient_uid": "1002"},
            {"name": "Charlie", "username": "charlie_same", "uid": "1003", "recipient_uid": "1003"},
        ]
    }
    config_file.write_text(json.dumps(initial_config, indent=2), encoding="utf-8")

    # Native API returned:
    # 1001: alice_old (unchanged)
    # 1002: bob_new (username changed!)
    # 1003: charlie_same (unchanged)
    profiles = {
        1001: {"user_id": "1001", "unique_id": "alice_old", "nick_name": "Alice"},
        1002: {"user_id": "1002", "unique_id": "bob_new", "nick_name": "Bob New"},
        1003: {"user_id": "1003", "unique_id": "charlie_same", "nick_name": "Charlie"},
    }

    modified_any = False
    for r in initial_config["recipients"]:
        uid = extract_recipient_uid(r)
        assert uid is not None
        prof = profiles[uid]
        v_res = validate_and_classify_profile(r, prof)
        if v_res.status == VerificationStatus.VERIFIED_USERNAME_CHANGE:
            repaired = apply_recipient_repair(initial_config, r, v_res, config_path=config_file)
            if repaired:
                modified_any = True

    assert modified_any is True

    # Read config back from disk
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert saved["recipients"][0]["username"] == "alice_old"
    assert saved["recipients"][1]["username"] == "bob_new"
    assert saved["recipients"][1]["name"] == "Bob New"
    assert saved["recipients"][2]["username"] == "charlie_same"


# ---------------------------------------------------------------------------
# Test 8: Configuration backup and atomic persistence
# ---------------------------------------------------------------------------
def test_08_configuration_backup_and_atomic_persistence(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    original_data = {"test_key": "original_value", "recipients": []}
    config_file.write_text(json.dumps(original_data, indent=2), encoding="utf-8")

    updated_data = {"test_key": "updated_value", "recipients": []}
    backup_path = save_config_atomic_with_backup(updated_data, config_file, create_backup=True)

    assert backup_path is not None
    assert backup_path.exists()
    assert "config.json.backup_" in backup_path.name

    # Check backup has original content
    backup_json = json.loads(backup_path.read_text(encoding="utf-8"))
    assert backup_json["test_key"] == "original_value"

    # Check config_file has new content
    curr_json = json.loads(config_file.read_text(encoding="utf-8"))
    assert curr_json["test_key"] == "updated_value"


# ---------------------------------------------------------------------------
# Test 9: File permission preservation
# ---------------------------------------------------------------------------
def test_09_file_permission_preservation(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_text('{"recipients": []}', encoding="utf-8")
    os.chmod(config_file, 0o600)

    # Initial check
    initial_mode = config_file.stat().st_mode & 0o777
    assert initial_mode == 0o600

    # Save update
    save_config_atomic_with_backup({"recipients": [], "version": 2}, config_file, create_backup=True)

    # Check mode preserved
    new_mode = config_file.stat().st_mode & 0o777
    assert new_mode == 0o600


# ---------------------------------------------------------------------------
# Test 10: Repaired username does not cause duplicate delivery (Idempotency)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_10_repaired_username_respects_idempotency(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    cookie_file = tmp_path / "cookies.json"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cookies = [
        {"name": "sessionid", "value": "valid_session_token_mock", "domain": ".tiktok.com", "path": "/"},
        {"name": "ttwid", "value": "valid_ttwid_token_mock", "domain": ".tiktok.com", "path": "/"},
    ]
    cookie_file.write_text(json.dumps(cookies), encoding="utf-8")

    # Recipient already completed today under the repaired username
    daily_state_file = data_dir / "daily-state.json"
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today_date = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date().isoformat()
    daily_state_file.write_text(
        json.dumps({
            "version": 1,
            "date": today_date,
            "timezone": "Asia/Ho_Chi_Minh",
            "recipients": {
                "le.van.vinh1104": {
                    "status": "success",
                    "video": "https://vt.tiktok.com/ZSghGxA5q/",
                    "completed_at": "2026-11-21T01:00:00+07:00",
                }
            },
        }),
        encoding="utf-8",
    )

    cfg = {
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh"},
        "cookie_file": str(cookie_file),
        "data_dir": str(data_dir),
        "recipients": [
            {
                "name": "vinh",
                "username": "le.van.vinh1104",  # Already repaired
                "uid": "7600401328255124481",
                "recipient_uid": "7600401328255124481",
            }
        ],
        "videos": ["https://vt.tiktok.com/ZSghGxA5q/"],
    }
    config_file.write_text(json.dumps(cfg), encoding="utf-8")

    adapter = RustAdapter(cfg, config_path=config_file)
    mock_client = MagicMock()
    mock_client.send_command.return_value = {"username": "w11user", "user_id": "7560756121511429140"}

    with patch.object(adapter, "_get_engine_client", return_value=mock_client), \
         patch.object(adapter, "device_id", "7656371827538658836"):
        summary = await adapter.send_daily_links(force=False)

    # Must be skipped due to existing daily-state record
    assert summary.skipped_count == 1
    assert summary.success_count == 0
    assert summary.failed_count == 0
    res = summary.results[0]
    assert res.status == RecipientStatus.SKIPPED
    assert res.send_action_reached is False


# ---------------------------------------------------------------------------
# Test 11: Repair process does not modify unrelated recipient records or settings
# ---------------------------------------------------------------------------
def test_11_repair_does_not_modify_unrelated_settings_or_recipients(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    cfg = {
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh", "run_on_start": True},
        "tiktok": {"navigation_timeout_ms": 60000, "message_delay_seconds": [8, 18]},
        "videos": ["https://vt.tiktok.com/V1/", "https://vt.tiktok.com/V2/"],
        "recipients": [
            {"username": "user1", "uid": "111", "notes": "custom note 1"},
            {"username": "user2_old", "uid": "222", "notes": "custom note 2"},
            {"username": "user3", "uid": "333", "notes": "custom note 3"},
        ],
    }
    config_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    target = cfg["recipients"][1]
    res = RecipientRepairResult(
        status=VerificationStatus.VERIFIED_USERNAME_CHANGE,
        configured_username="user2_old",
        configured_uid=222,
        returned_username="user2_new",
        returned_uid=222,
        returned_nickname="User 2 New",
    )

    apply_recipient_repair(cfg, target, res, config_path=config_file)

    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert saved["schedule"]["run_on_start"] is True
    assert saved["tiktok"]["message_delay_seconds"] == [8, 18]
    assert saved["videos"] == ["https://vt.tiktok.com/V1/", "https://vt.tiktok.com/V2/"]
    assert saved["recipients"][0] == {"username": "user1", "uid": "111", "notes": "custom note 1"}
    assert saved["recipients"][1]["username"] == "user2_new"
    assert saved["recipients"][1]["notes"] == "custom note 2"
    assert saved["recipients"][2] == {"username": "user3", "uid": "333", "notes": "custom note 3"}


# ---------------------------------------------------------------------------
# Test 12: CLI recipients resolve --json correctly maps native profile fields
# ---------------------------------------------------------------------------
def test_12_cli_recipients_resolve_json_output_mapping(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_file = tmp_path / "config.json"
    cookie_file = tmp_path / "cookies.json"
    cookie_file.write_text("[]", encoding="utf-8")

    cfg = {
        "engine": {"mode": "rust_wss"},
        "cookie_file": str(cookie_file),
        "recipients": [
            {
                "name": "vinh old",
                "display_name": "vinh old",
                "username": "le.van.vinh122",
                "uid": "7600401328255124481",
                "recipient_uid": "7600401328255124481",
            }
        ],
    }
    config_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    # Native profile API returned from resolve_recipients
    mock_native_profiles = [
        {
            "user_id": "7600401328255124481",
            "unique_id": "le.van.vinh1104",
            "nick_name": "vinh_new",
            "avatar_url": "https://example.com/avatar.jpg",
            "follow_status": 1,
        }
    ]

    with patch("daily_streak.rust_adapter.RustEngineClient.resolve_recipients", return_value=mock_native_profiles):
        exit_code = main(["--config", str(config_file), "recipients", "resolve", "--json"])

    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert "recipients" in payload
    assert payload["config_modified"] is True
    recs = payload["recipients"]
    assert len(recs) == 1
    r0 = recs[0]

    # Verify all required output fields
    assert r0["username"] == "le.van.vinh1104"
    assert r0["uid"] == "7600401328255124481"
    assert r0["recipient_uid"] == "7600401328255124481"
    assert r0["name"] == "vinh_new"
    assert r0["display_name"] == "vinh_new"
    assert r0["profile_resolved"] is True

    # Verify format_recipients text reporting
    text_out = _format_recipients(payload)
    assert "Configuration was updated." in text_out
