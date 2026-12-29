"""Tests for configurable multi-engine architecture (Phase 2D.4).

Covers:
- Configuration validation and atomic persistence
- Engine mode resolution precedence
- Interactive and non-interactive CLI settings
- Doctor engine verification
- Common adapter interface and capability matrix
- Cross-engine hold enforcement and idempotency
- Strict fail-closed semantics (no cross-engine fallback)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from daily_streak.cli import run_cli, status_payload
from daily_streak.config import load_config, save_config
from daily_streak.daemon import create_sender
from daily_streak.delivery_engine import (
    DEFAULT_ENGINE_MODE,
    ENGINE_CAPABILITIES,
    EngineCapability,
    EngineMode,
    UnsupportedCapabilityError,
    get_engine_capability,
    resolve_engine_mode,
    set_engine_mode,
    validate_engine_capability,
)
from daily_streak.doctor import CheckStatus, collect_doctor_report
from daily_streak.live_observer import AttemptState, AttemptStore
from daily_streak.models import DeliveryStatus, RecipientResult, RecipientStatus, RunSummary
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.sender import TikTokSender
from daily_streak.state import DailyState, DailyStateStore
from daily_streak.tui import TuiController


# ============================================================================
# 1. Configuration & Resolution Precedence Tests
# ============================================================================


def test_engine_mode_constants():
    assert EngineMode.RUST_WSS == "rust_wss"
    assert EngineMode.PLAYWRIGHT == "playwright"
    assert DEFAULT_ENGINE_MODE == EngineMode.PLAYWRIGHT


def test_resolve_engine_mode_default():
    config = {}
    assert resolve_engine_mode(config) == EngineMode.PLAYWRIGHT


def test_resolve_engine_mode_explicit_config():
    config_rust = {"engine": {"mode": "rust_wss"}}
    assert resolve_engine_mode(config_rust) == EngineMode.RUST_WSS

    config_pw = {"engine": {"mode": "playwright"}}
    assert resolve_engine_mode(config_pw) == EngineMode.PLAYWRIGHT


def test_resolve_engine_mode_legacy_aliases():
    # Legacy alias "rust" maps to "rust_wss"
    config_alias = {"engine": {"mode": "rust"}}
    assert resolve_engine_mode(config_alias) == EngineMode.RUST_WSS

    # Legacy config layout: runtime.engine
    config_legacy_runtime = {"runtime": {"engine": "rust"}}
    assert resolve_engine_mode(config_legacy_runtime) == EngineMode.RUST_WSS

    config_legacy_pw = {"runtime": {"engine": "playwright"}}
    assert resolve_engine_mode(config_legacy_pw) == EngineMode.PLAYWRIGHT


def test_resolve_engine_mode_invalid_raises():
    config = {"engine": {"mode": "invalid_engine"}}
    with pytest.raises(ValueError, match="Invalid engine.*mode"):
        resolve_engine_mode(config)


def test_resolve_engine_mode_precedence(monkeypatch):
    # Base: config says playwright
    config = {"engine": {"mode": "playwright"}, "runtime": {"engine": "rust"}}
    # engine.mode takes precedence over legacy runtime.engine
    assert resolve_engine_mode(config) == EngineMode.PLAYWRIGHT

    # Env var overrides config
    monkeypatch.setenv("DAILY_STREAK_ENGINE", "rust_wss")
    assert resolve_engine_mode(config) == EngineMode.RUST_WSS

    # CLI override has highest precedence
    assert resolve_engine_mode(config, cli_override="playwright") == EngineMode.PLAYWRIGHT


def test_set_engine_mode_preserves_unrelated_config(tmp_path):
    config_path = tmp_path / "config.json"
    initial_config = {
        "schedule": {"time": "08:30", "timezone": "UTC"},
        "recipients": [{"name": "alice", "username": "alice"}],
        "videos": ["https://vt.tiktok.com/test1"],
        "tiktok": {"headless": True},
        "engine": {"mode": "playwright"},
    }
    save_config(initial_config, config_path)

    loaded = load_config(config_path)
    new_mode = set_engine_mode(loaded, "rust_wss")
    assert new_mode == EngineMode.RUST_WSS
    save_config(loaded, config_path)

    reloaded = load_config(config_path)
    assert reloaded["engine"]["mode"] == "rust_wss"
    assert reloaded["schedule"]["time"] == "08:30"
    assert reloaded["recipients"] == [{"name": "alice", "username": "alice"}]
    assert reloaded["videos"] == ["https://vt.tiktok.com/test1"]
    assert reloaded["tiktok"]["headless"] is True


def test_set_engine_mode_invalid_raises():
    config = {}
    with pytest.raises(ValueError, match="Invalid engine mode"):
        set_engine_mode(config, "nonexistent")


# ============================================================================
# 2. Capability Registry Tests
# ============================================================================


def test_capability_matrix():
    rust_cap = get_engine_capability(EngineMode.RUST_WSS)
    assert rust_cap.engine_id == EngineMode.RUST_WSS.value
    assert rust_cap.display_name == "Rust Native WebSocket"
    assert rust_cap.supports_video_card is True
    assert rust_cap.supports_raw_ws_capture is True
    assert rust_cap.supports_dom_observation is False
    assert rust_cap.supports_low_resource_arm64 is True

    pw_cap = get_engine_capability(EngineMode.PLAYWRIGHT)
    assert pw_cap.engine_id == EngineMode.PLAYWRIGHT.value
    assert pw_cap.display_name == "Playwright Browser"
    assert pw_cap.supports_video_card is True
    assert pw_cap.supports_dom_observation is True


def test_validate_engine_capability():
    validate_engine_capability(EngineMode.RUST_WSS, "native_video_card")
    validate_engine_capability(EngineMode.PLAYWRIGHT, "dom_observation")

    with pytest.raises(UnsupportedCapabilityError, match="does not support.*DOM observation"):
        validate_engine_capability(EngineMode.RUST_WSS, "dom_observation")


# ============================================================================
# 3. CLI & Settings Tests
# ============================================================================


def test_cli_settings_show(tmp_path):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "rust_wss"}}, config_path)

    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(["--config", str(config_path), "settings", "--show"], stdout=out, stderr=err)
    assert code == 0
    assert "Selected delivery engine: rust_wss (Rust Native WebSocket)" in out.getvalue()


def test_cli_settings_show_json(tmp_path):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "playwright"}}, config_path)

    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(["--config", str(config_path), "settings", "--show", "--json"], stdout=out, stderr=err)
    assert code == 0
    payload = json.loads(out.getvalue())
    assert payload["engine"]["mode"] == "playwright"
    assert payload["engine"]["display_name"] == "Playwright Browser"


def test_cli_settings_set_engine(tmp_path):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "playwright"}}, config_path)

    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(["--config", str(config_path), "settings", "--engine", "rust_wss"], stdout=out, stderr=err)
    assert code == 0
    assert "Delivery engine updated to: rust_wss (Rust Native WebSocket)" in out.getvalue()

    reloaded = load_config(config_path)
    assert reloaded["engine"]["mode"] == "rust_wss"


def test_cli_settings_interactive_menu_option_1(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "playwright"}}, config_path)

    monkeypatch.setattr("builtins.input", lambda _: "1")

    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(["--config", str(config_path), "settings"], stdout=out, stderr=err)
    assert code == 0
    output = out.getvalue()
    assert "Daily Streak Tool — Settings" in output
    assert "[1] Rust Native WebSocket" in output
    assert "[2] Playwright Browser" in output
    assert "Delivery engine updated to: rust_wss (Rust Native WebSocket)" in output

    reloaded = load_config(config_path)
    assert reloaded["engine"]["mode"] == "rust_wss"


def test_cli_settings_interactive_menu_empty_unchanged(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "rust_wss"}}, config_path)

    monkeypatch.setattr("builtins.input", lambda _: "")

    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(["--config", str(config_path), "settings"], stdout=out, stderr=err)
    assert code == 0
    assert "Selection unchanged: rust_wss" in out.getvalue()


def test_cli_status_displays_selected_engine(tmp_path):
    config_path = tmp_path / "config.json"
    save_config(
        {
            "engine": {"mode": "rust_wss"},
            "data_dir": str(tmp_path / "data"),
            "schedule": {"time": "08:00", "timezone": "UTC"},
        },
        config_path,
    )

    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(["--config", str(config_path), "status"], stdout=out, stderr=err)
    assert code == 0
    output = out.getvalue()
    assert "Engine        Rust Native WebSocket (rust_wss)" in output


def test_cli_send_displays_engine_banner(tmp_path):
    config_path = tmp_path / "config.json"
    save_config(
        {
            "engine": {"mode": "rust_wss"},
            "data_dir": str(tmp_path / "data"),
            "schedule": {"time": "08:00", "timezone": "UTC"},
            "recipients": [],
            "videos": [],
        },
        config_path,
    )

    out = io.StringIO()
    err = io.StringIO()
    mock_factory = MagicMock()
    mock_sender = MagicMock()
    mock_sender.send_daily_links = AsyncMock(return_value=RunSummary(started_at=datetime.now(timezone.utc)))
    mock_factory.return_value = mock_sender

    code = run_cli(["--config", str(config_path), "send"], stdout=out, stderr=err, sender_factory=mock_factory)
    assert "Selected delivery engine: rust_wss (Rust Native WebSocket)" in out.getvalue()


# ============================================================================
# 4. TUI Controller Integration Tests
# ============================================================================


def test_tui_controller_engine_accessors(tmp_path):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "playwright"}}, config_path)

    controller = TuiController(config_path=config_path)
    assert controller.get_engine_mode() == EngineMode.PLAYWRIGHT

    controller.set_engine_mode("rust_wss")
    assert controller.get_engine_mode() == EngineMode.RUST_WSS

    reloaded = load_config(config_path)
    assert reloaded["engine"]["mode"] == "rust_wss"


# ============================================================================
# 5. Doctor Engine Check Tests
# ============================================================================


def test_doctor_engine_check_playwright(tmp_path):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "playwright"}}, config_path)

    report, _ = collect_doctor_report(config_path)
    engine_check = next(c for c in report.checks if c.name == "engine")
    assert engine_check.status == CheckStatus.PASS
    assert "playwright (Playwright Browser)" in engine_check.message


def test_doctor_engine_check_rust_wss(tmp_path):
    config_path = tmp_path / "config.json"
    save_config({"engine": {"mode": "rust_wss"}}, config_path)

    report, _ = collect_doctor_report(config_path)
    engine_check = next(c for c in report.checks if c.name == "engine")
    assert engine_check.status == CheckStatus.PASS
    assert "rust_wss (Rust Native WebSocket)" in engine_check.message


# ============================================================================
# 6. Sender Factory & Engine Isolation Tests
# ============================================================================


def test_create_sender_selects_rust_adapter(tmp_path):
    config = {
        "engine": {"mode": "rust_wss"},
        "data_dir": str(tmp_path / "data"),
    }
    sender = create_sender(config)
    assert isinstance(sender, RustTikTokAdapter)
    assert sender.engine_id == "rust_wss"


def test_create_sender_selects_playwright_sender(tmp_path):
    config = {
        "engine": {"mode": "playwright"},
        "data_dir": str(tmp_path / "data"),
    }
    sender = create_sender(config)
    assert isinstance(sender, TikTokSender)
    assert sender.engine_id == "playwright"


# ============================================================================
# 7. Cross-Engine Hold Enforcement & Idempotency Tests
# ============================================================================


def test_cross_engine_hold_enforcement_prevents_duplicate_send(tmp_path):
    """If an attempt was made under Playwright and became UNCONFIRMED,
    switching config to rust_wss MUST NOT send again without --override-unresolved."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    attempt_store = AttemptStore(data_dir)
    # Simulate an earlier unresolved attempt under Playwright
    prior_attempt = AttemptState(
        attempt_id="pw_attempt_prior_01",
        recipient_username="bob",
        recipient_name="Bob Test",
        recipient_uid="60002",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/test",
        canonical_video_id="12345",
        started_at="2026-11-07T10:00:00Z",
        status="UNCONFIRMED",
        phase="POST_SEND_OBSERVATION",
        send_action_reached=True,
        terminal_delivery_status="unconfirmed",
        selected_engine="playwright",
    )
    attempt_store.save(prior_attempt)

    # Now run Rust adapter with same data_dir
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "Bob Test", "username": "bob", "user_id": "60002"}],
        "engine": {"mode": "rust_wss"},
        "data_dir": str(data_dir),
    }

    mock_client = MagicMock()
    mock_client.send_command.return_value = {"user_id": "60001", "username": "me", "is_login": True}

    mock_history_store = MagicMock()
    mock_history_store.get_all_unresolved_recipients.return_value = {}

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@test/video/7412345678901234567"

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        state_store=DailyStateStore(data_dir),
        history_store=mock_history_store,
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    # Execute send without override_unresolved
    summary = asyncio.run(adapter.send_daily_links(force=False, override_unresolved=False))

    # Recipient must be held as CONFIRMED_NOT_SENT, skipped!
    assert len(summary.results) == 1
    res = summary.results[0]
    assert res.status == RecipientStatus.SKIPPED
    assert res.delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert "unresolved" in (res.error_message or "").lower()
    # Ensure send_message was NEVER invoked on client
    assert mock_client.send_command.call_count == 1  # Only check_session, no send!


def test_cross_engine_no_fallback_on_failure(tmp_path):
    """A send failure under rust_wss must fail-closed and NEVER silently fallback to Playwright."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

    config = {
        "cookie_file": str(cookies_file),
        "recipients": [{"name": "Bob Test", "username": "bob", "user_id": "60002"}],
        "engine": {"mode": "rust_wss"},
        "data_dir": str(data_dir),
    }

    mock_client = MagicMock()
    mock_client.send_command.side_effect = [
        {"user_id": "60001", "username": "me", "is_login": True},  # check_session
        RuntimeError("WebSocket connection terminated unexpectedly"),  # send_video_card
    ]

    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://www.tiktok.com/@test/video/7412345678901234567"

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        state_store=DailyStateStore(data_dir),
        history_store=MagicMock(),
        run_lock=MagicMock(),
    )
    adapter.engine_client = mock_client

    summary = asyncio.run(adapter.send_daily_links(force=False))

    # Must be UNCONFIRMED, no Playwright invoked, fail-closed
    assert summary.unconfirmed_count == 1
    res = summary.results[0]
    assert res.status == RecipientStatus.UNCONFIRMED
    assert res.delivery_status == DeliveryStatus.UNCONFIRMED
    assert res.selected_engine == "rust_wss"

    # AttemptStore must have recorded selected_engine="rust_wss"
    attempt_store = AttemptStore(data_dir)
    attempts = attempt_store.load_all()
    assert len(attempts) == 1
    assert attempts[0].selected_engine == "rust_wss"
    assert attempts[0].terminal_delivery_status == "unconfirmed"
