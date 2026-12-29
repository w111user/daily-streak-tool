"""Phase 2E.2 Regression Tests: TUI Engine Awareness, Unified Resolution & Browser Isolation."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from daily_streak.accounts import AccountManager
from daily_streak.cli import main
from daily_streak.daemon import DaemonManager, DaemonRunner
from daily_streak.delivery_engine import (
    BackendType,
    CapabilityStatus,
    EngineMode,
    EngineResolution,
    UnsupportedCapabilityError,
    get_engine_capability,
    get_operation_capability,
    resolve_engine,
    resolve_engine_mode,
)
from daily_streak.doctor import CheckStatus, collect_doctor_report
from daily_streak.recipient_actions import resolve_recipients, scan_recipients
from daily_streak.tui import TuiController, TuiInputError


# ---------------------------------------------------------------------------
# 1. Engine Resolution & Provenance Tests
# ---------------------------------------------------------------------------


def test_engine_resolution_precedence(monkeypatch):
    config = {
        "engine": {"mode": "playwright"},
        "runtime": {"engine": "rust"},
    }

    # 1. Config takes precedence over legacy runtime
    res = resolve_engine(config)
    assert res.mode == EngineMode.PLAYWRIGHT.value
    assert res.source == "config"

    # 2. Environment variable overrides config
    monkeypatch.setenv("DAILY_STREAK_ENGINE", "rust")
    res = resolve_engine(config)
    assert res.mode == EngineMode.RUST_WSS.value
    assert res.source == "env"

    # 3. TUI session override overrides environment variable
    res = resolve_engine(config, session_override="playwright")
    assert res.mode == EngineMode.PLAYWRIGHT.value
    assert res.source == "tui_session"

    # 4. CLI override has highest precedence
    res = resolve_engine(config, cli_override="rust_wss", session_override="playwright")
    assert res.mode == EngineMode.RUST_WSS.value
    assert res.source == "cli"


def test_engine_resolution_legacy_and_defaults(monkeypatch):
    monkeypatch.delenv("DAILY_STREAK_ENGINE", raising=False)

    # Empty config falls back to default
    res = resolve_engine({})
    assert res.mode == EngineMode.PLAYWRIGHT.value
    assert res.source == "default"

    # Legacy config layout (runtime.engine)
    res = resolve_engine({"runtime": {"engine": "rust"}})
    assert res.mode == EngineMode.RUST_WSS.value
    assert res.source == "legacy_config"

    # Legacy alias normalization: "rust" -> "rust_wss"
    res = resolve_engine({"engine": {"mode": "rust"}})
    assert res.mode == EngineMode.RUST_WSS.value
    assert res.source == "config"


def test_engine_resolution_invalid_rejected():
    with pytest.raises(ValueError, match="Invalid engine override"):
        resolve_engine({}, cli_override="nonexistent_engine")

    with pytest.raises(ValueError, match="Invalid session engine override"):
        resolve_engine({}, session_override="bogus")

    with pytest.raises(ValueError, match="Invalid engine.mode"):
        resolve_engine({"engine": {"mode": "invalid"}})


# ---------------------------------------------------------------------------
# 2. Capability Registry Tests
# ---------------------------------------------------------------------------


def test_capability_registry_declared_matrix():
    # Video delivery
    cap_video_rust = get_operation_capability("video_delivery", "rust_wss")
    assert cap_video_rust.status == CapabilityStatus.AVAILABLE
    assert cap_video_rust.backend == BackendType.RUST_WSS
    assert not cap_video_rust.requires_browser

    cap_video_pw = get_operation_capability("video_delivery", "playwright")
    assert cap_video_pw.status == CapabilityStatus.AVAILABLE
    assert cap_video_pw.backend == BackendType.PLAYWRIGHT
    assert cap_video_pw.requires_browser

    # Recipient scan
    cap_scan_rust = get_operation_capability("recipient_scan", "rust_wss")
    assert cap_scan_rust.status == CapabilityStatus.AVAILABLE
    assert not cap_scan_rust.requires_browser

    cap_scan_pw = get_operation_capability("recipient_scan", "playwright")
    assert cap_scan_pw.status == CapabilityStatus.AVAILABLE
    assert cap_scan_pw.requires_browser

    # Recipient resolve
    cap_res_rust = get_operation_capability("recipient_resolve", "rust_wss")
    assert cap_res_rust.status == CapabilityStatus.AVAILABLE
    assert cap_res_rust.backend == BackendType.RUST_IPC
    assert not cap_res_rust.requires_browser

    # Streak refresh
    cap_streak_rust = get_operation_capability("streak_refresh", "rust_wss")
    assert cap_streak_rust.status == CapabilityStatus.AVAILABLE
    assert cap_streak_rust.backend == BackendType.PYTHON_HTTP
    assert not cap_streak_rust.requires_browser
    assert not cap_streak_rust.requires_browser


# ---------------------------------------------------------------------------
# 3. CLI to TUI and Daemon Forwarding Tests
# ---------------------------------------------------------------------------


def test_cli_engine_override_reaches_tui(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"schedule": {"time": "08:00", "timezone": "UTC"}}), encoding="utf-8")

    with patch("daily_streak.tui.run_tui", return_value=0) as mock_run_tui:
        exit_code = main(["--engine", "rust", "--config", str(config_path), "tui"])
        assert exit_code == 0
        mock_run_tui.assert_called_once()
        _, kwargs = mock_run_tui.call_args
        assert kwargs.get("engine_override") == "rust"


def test_cli_engine_override_reaches_daemon(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"schedule": {"time": "08:00", "timezone": "UTC"}}), encoding="utf-8")

    with patch("daily_streak.cli._run_daemon", new_callable=AsyncMock) as mock_run_daemon:
        mock_run_daemon.return_value = 0
        exit_code = main(["--engine", "rust_wss", "--config", str(config_path), "daemon"])
        assert exit_code == 0
        mock_run_daemon.assert_called_once()
        _, kwargs = mock_run_daemon.call_args
        assert kwargs.get("engine_override") == "rust_wss"


# ---------------------------------------------------------------------------
# 4. TUI Controller Engine Awareness & Session Switching Tests
# ---------------------------------------------------------------------------


def test_tui_controller_session_switching_does_not_mutate_config(tmp_path):
    config_path = tmp_path / "config.json"
    initial_config = {
        "engine": {"mode": "rust_wss"},
        "schedule": {"time": "08:00", "timezone": "UTC"},
        "recipients": [{"name": "alice", "username": "alice"}],
    }
    config_path.write_text(json.dumps(initial_config), encoding="utf-8")

    ctrl = TuiController(config_path)
    res = ctrl.get_engine_resolution()
    assert res.mode == "rust_wss"
    assert res.source == "config"

    # Session switch to playwright
    ctrl.set_session_engine_mode("playwright")
    res2 = ctrl.get_engine_resolution()
    assert res2.mode == "playwright"
    assert res2.source == "tui_session"

    # Verify config on disk was NOT mutated
    disk_data = json.loads(config_path.read_text(encoding="utf-8"))
    assert disk_data["engine"]["mode"] == "rust_wss"

    # Explicit persist
    ctrl.persist_engine_mode("playwright")
    res3 = ctrl.get_engine_resolution()
    assert res3.mode == "playwright"
    assert res3.source == "config"

    disk_data2 = json.loads(config_path.read_text(encoding="utf-8"))
    assert disk_data2["engine"]["mode"] == "playwright"


# ---------------------------------------------------------------------------
# 5. Browser Isolation under rust_wss Tests
# ---------------------------------------------------------------------------


def test_recipient_scan_rejects_under_rust_wss_without_browser(monkeypatch):
    monkeypatch.delenv("DAILY_STREAK_ENGINE", raising=False)
    config = {"engine": {"mode": "rust_wss"}}

    with patch("daily_streak.recipient_actions.launch_browser_session") as mock_launch:
        with pytest.raises(UnsupportedCapabilityError, match="Recipient scanning requires Playwright"):
            asyncio.run(scan_recipients(config))
        mock_launch.assert_not_called()


def test_recipient_resolve_rejects_under_rust_wss_without_browser(monkeypatch):
    monkeypatch.delenv("DAILY_STREAK_ENGINE", raising=False)
    config = {"engine": {"mode": "rust_wss"}}
    recipients = [{"name": "Alice", "username": ""}]

    with patch("daily_streak.recipient_actions.launch_browser_session") as mock_launch:
        with pytest.raises(UnsupportedCapabilityError, match="DOM-based recipient resolution requires Playwright"):
            asyncio.run(resolve_recipients(config, recipients))
        mock_launch.assert_not_called()


def test_tui_scan_and_resolve_isolated_under_rust_wss(tmp_path):
    config_path = tmp_path / "config.json"
    config_data = {
        "engine": {"mode": "rust_wss"},
        "schedule": {"time": "08:00", "timezone": "UTC"},
        "recipients": [{"name": "alice", "username": "alice", "uid": "123456789"}],
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    ctrl = TuiController(config_path)

    # In rust_wss mode, scan and resolve execute natively without launching Chromium
    with patch("daily_streak.recipients.scan_native_direct_message_recipients") as mock_scan, \
         patch("daily_streak.recipients.resolve_native_recipients") as mock_resolve, \
         patch("daily_streak.recipient_actions.launch_browser_session") as mock_browser:
        mock_scan.return_value = [{"username": "alice", "display_name": "Alice", "uid": "123456789"}]
        mock_resolve.return_value = [{"username": "alice", "display_name": "Alice", "recipient_uid": "123456789"}]

        rows = asyncio.run(ctrl.scan())
        assert len(rows) == 1
        mock_scan.assert_called_once()
        mock_browser.assert_not_called()

        ctrl.select_all()
        res = asyncio.run(ctrl.resolve())
        assert len(res) == 1
        mock_resolve.assert_called_once()
        mock_browser.assert_not_called()


def test_tui_send_routes_to_rust_adapter_without_browser(tmp_path):
    config_path = tmp_path / "config.json"
    config_data = {
        "engine": {"mode": "rust_wss"},
        "schedule": {"time": "08:00", "timezone": "UTC"},
        "recipients": [{"name": "alice", "username": "alice"}],
        "videos": ["https://vt.tiktok.com/test1"],
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    ctrl = TuiController(config_path)

    with patch("daily_streak.rust_adapter.RustTikTokAdapter") as mock_rust_adapter, \
         patch("daily_streak.sender.TikTokSender") as mock_pw_sender:
        instance = MagicMock()
        instance.send_daily_links = AsyncMock(return_value=MagicMock(results=[]))
        mock_rust_adapter.return_value = instance

        asyncio.run(ctrl.send(force=False))

        mock_rust_adapter.assert_called_once()
        mock_pw_sender.assert_not_called()


# ---------------------------------------------------------------------------
# 6. Doctor Engine-Aware Diagnostics Tests
# ---------------------------------------------------------------------------


def test_doctor_skips_browser_checks_under_rust_wss(tmp_path, monkeypatch):
    monkeypatch.delenv("DAILY_STREAK_ENGINE", raising=False)
    config_path = tmp_path / "config.json"
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text(json.dumps([{"name": "sessionid", "value": "xyz"}, {"name": "ttwid", "value": "abc"}]), encoding="utf-8")

    config_data = {
        "engine": {"mode": "rust_wss"},
        "cookie_file": str(cookie_path),
        "schedule": {"time": "08:00", "timezone": "UTC"},
        "recipients": [{"name": "alice", "username": "alice"}],
        "videos": ["https://vt.tiktok.com/test1"],
        "data_dir": str(tmp_path / "data"),
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    report, _ = collect_doctor_report(config_path)
    check_names = {c.name for c in report.checks}

    # Rust checks present
    assert "engine" in check_names
    assert "browser_isolation" in check_names

    # Browser checks SKIPPED because rust_wss does not require browser
    assert "browser" not in check_names
    assert "playwright" not in check_names


def test_doctor_includes_browser_checks_under_playwright(tmp_path, monkeypatch):
    monkeypatch.delenv("DAILY_STREAK_ENGINE", raising=False)
    config_path = tmp_path / "config.json"
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text(json.dumps([{"name": "sessionid", "value": "xyz"}]), encoding="utf-8")

    config_data = {
        "engine": {"mode": "playwright"},
        "cookie_file": str(cookie_path),
        "schedule": {"time": "08:00", "timezone": "UTC"},
        "recipients": [{"name": "alice", "username": "alice"}],
        "videos": ["https://vt.tiktok.com/test1"],
        "data_dir": str(tmp_path / "data"),
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    report, _ = collect_doctor_report(config_path)
    check_names = {c.name for c in report.checks}

    # Browser checks PRESENT under playwright
    assert "browser" in check_names
    assert "playwright" in check_names
    assert "browser_isolation" not in check_names


# ---------------------------------------------------------------------------
# 7. Daemon Propagation Tests
# ---------------------------------------------------------------------------


def test_daemon_manager_start_propagates_engine_override(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"schedule": {"time": "08:00", "timezone": "UTC"}}), encoding="utf-8")

    mock_popen = MagicMock()
    proc = MagicMock()
    proc.pid = 12345
    proc.poll.return_value = None
    mock_popen.return_value = proc

    mgr = DaemonManager(config_path, engine_override="rust_wss", popen_factory=mock_popen)

    with patch.object(DaemonManager, "get_status", return_value={"is_running": False, "pid": None}):
        pid = mgr.start(engine_override="rust_wss")
        assert pid == 12345
        cmd = mock_popen.call_args[0][0]
        assert "--engine" in cmd
        idx = cmd.index("--engine")
        assert cmd[idx + 1] == "rust_wss"
