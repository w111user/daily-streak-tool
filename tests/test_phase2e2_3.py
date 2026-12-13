"""Phase 2E.2.3 — Regression and Integration Test Suite.

Covers:
1. EngineSelectModal instantiation, compose without NameError, ARM64 warning, selection and reset.
2. TUI integration: pressing 'e', engine switching, banner and dashboard synchronization.
3. Config persistence vs session-only isolation.
4. CLI override precedence and locking transparency.
5. Browser isolation under rust_wss (modal, scan 'c', resolve 'r', engine switch).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from daily_streak.delivery_engine import EngineMode, resolve_engine
from daily_streak.tui import (
    EngineSelectModal,
    TuiController,
    create_tui_app,
)


def sample_tui_config(data_dir: Path, engine: str = "rust_wss") -> dict[str, object]:
    return {
        "engine": {"mode": engine},
        "data_dir": str(data_dir),
        "schedule": {"time": "00:00", "timezone": "UTC"},
        "tiktok": {"headless": True},
        "recipients": [{"name": "Test User", "username": "testuser"}],
        "videos": ["https://vt.tiktok.com/test1"],
    }


# ===========================================================================
# 1. EngineSelectModal Unit Tests
# ===========================================================================


class TestEngineSelectModalUnit(unittest.IsolatedAsyncioTestCase):
    async def test_modal_instantiation(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            callback_called = False

            def on_complete(mode: str | None, persist: bool) -> None:
                nonlocal callback_called
                callback_called = True

            modal = EngineSelectModal(ctrl, on_complete)
            self.assertEqual(modal.tui_ctrl, ctrl)
            self.assertEqual(modal.on_complete, on_complete)

    async def test_modal_compose_completes_without_name_error(self) -> None:
        """Bug A regression: verify compose() runs without sys NameError."""
        from textual.app import App, ComposeResult

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            class ModalTestApp(App[None]):
                def compose(self) -> ComposeResult:
                    yield EngineSelectModal(ctrl)

            app = ModalTestApp()
            async with app.run_test() as pilot:
                modal = pilot.app.query_one(EngineSelectModal)
                self.assertIsNotNone(modal)
                title = modal.query_one("#engine-modal-title")
                self.assertEqual(str(title.render()), "Configure Delivery Engine")
                status = modal.query_one("#engine-modal-status")
                self.assertIn("RUST_WSS", str(status.render()))

    async def test_arm64_resource_warning_rendering(self) -> None:
        from textual.app import App, ComposeResult
        from textual.widgets import Static

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            # Case A: Simulated ARM64 Linux
            with patch.object(sys, "platform", "linux"), patch.object(platform, "machine", return_value="aarch64"):
                class Arm64App(App[None]):
                    def compose(self) -> ComposeResult:
                        yield EngineSelectModal(ctrl)

                app_arm = Arm64App()
                async with app_arm.run_test() as pilot:
                    warn = pilot.app.query_one("#engine-warning", Static)
                    rendered = str(warn.render())
                    self.assertIn("Resource Notice: Playwright requires ~350MiB+ RAM", rendered)
                    self.assertIn("SmartBox 2", rendered)

            # Case B: Simulated Desktop (x86_64)
            with patch.object(sys, "platform", "linux"), patch.object(platform, "machine", return_value="x86_64"):
                class X86App(App[None]):
                    def compose(self) -> ComposeResult:
                        yield EngineSelectModal(ctrl)

                app_x86 = X86App()
                async with app_x86.run_test() as pilot:
                    warn = pilot.app.query_one("#engine-warning", Static)
                    rendered = str(warn.render())
                    self.assertIn("Notice: Playwright runs Chromium in background", rendered)

    async def test_modal_cli_lock_warning_presence(self) -> None:
        """When CLI override is active, modal must display a clear lock notice."""
        from textual.app import App, ComposeResult
        from textual.widgets import Static

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="playwright")
            ctrl = TuiController(
                root / "config.json",
                config_loader=lambda _: cfg,
                engine_override="rust_wss",
            )
            self.assertEqual(ctrl.get_engine_resolution().source, "cli")

            class CliLockApp(App[None]):
                def compose(self) -> ComposeResult:
                    yield EngineSelectModal(ctrl)

            app = CliLockApp()
            async with app.run_test() as pilot:
                lock_notice = pilot.app.query_one("#engine-cli-warning", Static)
                self.assertIsNotNone(lock_notice)
                rendered = str(lock_notice.render())
                self.assertIn("Locked by CLI Override", rendered)
                self.assertIn("rust_wss", rendered)

    async def test_modal_selection_and_reset_callbacks(self) -> None:
        """Verify selecting options in modal invokes on_complete with expected arguments."""
        from textual.app import App
        from textual.widgets import Button, Checkbox, RadioButton

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            results: list[tuple[str | None, bool]] = []

            def on_complete(mode: str | None, persist: bool) -> None:
                results.append((mode, persist))

            class RadioTestApp(App[None]):
                def on_mount(self) -> None:
                    self.push_screen(EngineSelectModal(ctrl, on_complete=on_complete))

            app = RadioTestApp()
            async with app.run_test() as pilot:
                modal = app.screen
                radio_pw = modal.query_one("#radio-playwright", RadioButton)
                await pilot.click(radio_pw)
                await pilot.pause()

                checkbox = modal.query_one("#engine-persist-checkbox", Checkbox)
                await pilot.click(checkbox)
                await pilot.pause()

                btn_apply = modal.query_one("#btn-apply-engine", Button)
                await pilot.click(btn_apply)
                await pilot.pause()

            self.assertEqual(results, [("playwright", True)])


# ===========================================================================
# 2. TUI Integration & Engine Switching Tests
# ===========================================================================


class TestTuiEngineIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_header_engine_banner_not_blank_at_startup(self) -> None:
        """Bug B regression: Verify engine banner renders [RUST WSS] [NATIVE] and is not blank."""
        from textual.widgets import Static

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(root / "config.json", controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                banner = pilot.app.query_one("#engine-banner", Static)
                text = str(banner.render().plain)
                self.assertIn("Engine: [RUST WSS] [NATIVE]", text)
                self.assertIn("Source: config", text)
                self.assertNotIn("Engine: |", text)
                self.assertNotIn("Engine:   |", text)

    async def test_header_engine_banner_under_playwright(self) -> None:
        from textual.widgets import Static

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="playwright")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(root / "config.json", controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                banner = pilot.app.query_one("#engine-banner", Static)
                text = str(banner.render().plain)
                self.assertIn("Engine: [PLAYWRIGHT] [BROWSER]", text)
                self.assertIn("Source: config", text)

    async def test_pressing_e_opens_engine_modal(self) -> None:
        """Bug C: Keybinding 'e' must open EngineSelectModal."""
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(root / "config.json", controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.press("e")
                await pilot.pause()

                modal = pilot.app.screen
                self.assertIsInstance(modal, EngineSelectModal)

                # Press escape or cancel to dismiss
                await pilot.press("escape")
                await pilot.pause()
                self.assertNotIsInstance(pilot.app.screen, EngineSelectModal)

    async def test_session_engine_switch_updates_banner_and_dashboard_without_mutating_config(self) -> None:
        """Switching engine for session only: banner and dashboard update, config is unchanged."""
        from textual.widgets import Static

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            saved_configs: list[dict] = []

            def fake_save(saved_cfg, path):
                saved_configs.append(dict(saved_cfg))

            ctrl = TuiController(
                cfg_path,
                config_loader=lambda _: cfg,
                config_saver=fake_save,
            )
            app = create_tui_app(cfg_path, controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                # Initial state: rust_wss
                banner = pilot.app.query_one("#engine-banner", Static)
                self.assertIn("[RUST WSS] [NATIVE]", str(banner.render().plain))
                dash = pilot.app.query_one("#dashboard", Static)
                self.assertIn("Rust Native WebSocket (rust_wss) [Source: config]", str(dash.render()))

                # Switch to Playwright (unpersisted session override)
                pilot.app._on_engine_applied("playwright", persist=False)
                await pilot.pause()

                # Banner and dashboard must synchronously reflect playwright / session
                self.assertIn("[PLAYWRIGHT] [BROWSER]", str(banner.render().plain))
                self.assertIn("Source: tui session", str(banner.render().plain))
                self.assertIn("Playwright Browser (playwright) [Source: tui_session]", str(dash.render()))

                # config saver was NOT called
                self.assertEqual(len(saved_configs), 0)

                # Reset engine to default
                pilot.app._on_engine_applied(None, persist=False)
                await pilot.pause()

                # Back to rust_wss from config
                self.assertIn("[RUST WSS] [NATIVE]", str(banner.render().plain))
                self.assertIn("Source: config", str(banner.render().plain))
                self.assertIn("Rust Native WebSocket (rust_wss) [Source: config]", str(dash.render()))
                self.assertEqual(len(saved_configs), 0)

    async def test_persistent_engine_switch_updates_only_engine_mode(self) -> None:
        """Persisting engine updates only config['engine']['mode']."""
        from textual.widgets import Static

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            cfg["custom_future_flag"] = "preserved_value"
            cfg_path = root / "config.json"

            saved_configs: list[dict] = []

            def tracking_save(saved_cfg, path):
                saved_configs.append(dict(saved_cfg))

            ctrl = TuiController(
                cfg_path,
                config_loader=lambda _: cfg,
                config_saver=tracking_save,
            )
            app = create_tui_app(cfg_path, controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                pilot.app._on_engine_applied("playwright", persist=True)
                await pilot.pause()

                # Verified saved
                self.assertEqual(len(saved_configs), 1)
                self.assertEqual(saved_configs[0]["engine"]["mode"], "playwright")
                self.assertEqual(saved_configs[0]["custom_future_flag"], "preserved_value")

                # Banner shows config provenance
                banner = pilot.app.query_one("#engine-banner", Static)
                self.assertIn("[PLAYWRIGHT] [BROWSER]", str(banner.render().plain))
                self.assertIn("Source: config", str(banner.render().plain))

    async def test_cli_override_remains_authoritative_and_transparent(self) -> None:
        """CLI override --engine rust_wss cannot be bypassed by session engine switch."""
        from textual.widgets import Static

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="playwright")
            ctrl = TuiController(
                root / "config.json",
                config_loader=lambda _: cfg,
                engine_override="rust_wss",
            )
            app = create_tui_app(root / "config.json", controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                banner = pilot.app.query_one("#engine-banner", Static)
                self.assertIn("[RUST WSS] [NATIVE]", str(banner.render().plain))
                self.assertIn("Source: cli", str(banner.render().plain))

                # Attempt session change to playwright
                pilot.app._on_engine_applied("playwright", persist=False)
                await pilot.pause()

                # Must explain CLI lock in status
                self.assertIn("locked to 'rust_wss' via CLI override", pilot.app._run_status)

                # Banner and dashboard must STILL show rust_wss / cli
                self.assertIn("[RUST WSS] [NATIVE]", str(banner.render().plain))
                self.assertIn("Source: cli", str(banner.render().plain))

                dash = pilot.app.query_one("#dashboard", Static)
                self.assertIn("Rust Native WebSocket (rust_wss) [Source: cli]", str(dash.render()))

    async def test_banner_visible_and_consistent_across_all_tabs(self) -> None:
        """Verify #engine-banner is visible on Dashboard, Recipients, Videos, History, and Daemon."""
        from textual.widgets import Static, TabbedContent

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(root / "config.json", controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                tabbed = pilot.app.query_one(TabbedContent)
                banner = pilot.app.query_one("#engine-banner", Static)

                for tab_id in ("dashboard-tab", "recipients-tab", "videos-tab", "history-tab", "daemon-tab"):
                    tabbed.active = tab_id
                    await pilot.pause()
                    self.assertIn("[RUST WSS] [NATIVE]", str(banner.render().plain))

    async def test_modal_reset_callback(self) -> None:
        """Verify selecting reset option in modal invokes on_complete with (None, False)."""
        from textual.app import App
        from textual.widgets import Button, RadioButton

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)

            results: list[tuple[str | None, bool]] = []

            def on_complete(mode: str | None, persist: bool) -> None:
                results.append((mode, persist))

            class ResetTestApp(App[None]):
                def on_mount(self) -> None:
                    self.push_screen(EngineSelectModal(ctrl, on_complete=on_complete))

            app = ResetTestApp()
            async with app.run_test() as pilot:
                modal = app.screen
                radio_reset = modal.query_one("#radio-reset", RadioButton)
                await pilot.click(radio_reset)
                await pilot.pause()

                btn_apply = modal.query_one("#btn-apply-engine", Button)
                await pilot.click(btn_apply)
                await pilot.pause()

            self.assertEqual(results, [(None, False)])

    async def test_account_switch_updates_banner(self) -> None:
        """When active account switches, banner updates the account name and config path."""
        from textual.widgets import Static
        from daily_streak.accounts import AccountInstance

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg1 = sample_tui_config(root / "data", engine="rust_wss")
            cfg2 = sample_tui_config(root / "data2", engine="playwright")

            mock_acc_mgr = MagicMock()
            acc1 = AccountInstance(name="default", config_path=root / "config.json", data_dir=root / "data")
            acc2 = AccountInstance(name="alt_account", config_path=root / "alt_config.json", data_dir=root / "data2")
            mock_acc_mgr.list_accounts.return_value = [acc1, acc2]
            mock_acc_mgr.get_account.side_effect = lambda n: acc2 if n == "alt_account" else acc1

            def fake_loader(path):
                return cfg2 if "alt" in str(path) else cfg1

            ctrl = TuiController(
                root / "config.json",
                account_manager=mock_acc_mgr,
                config_loader=fake_loader,
            )
            app = create_tui_app(root / "config.json", controller=ctrl)

            async with app.run_test(size=(100, 40)) as pilot:
                banner = pilot.app.query_one("#engine-banner", Static)
                self.assertIn("Account: default", str(banner.render().plain))

                # Switch to second account
                pilot.app._switch_account_by_index(1)
                await pilot.pause()

                self.assertIn("Account: alt_account", str(banner.render().plain))
                self.assertIn("alt_config.json", str(banner.render().plain))
                self.assertIn("[PLAYWRIGHT] [BROWSER]", str(banner.render().plain))


# ===========================================================================
# 3. Browser Isolation Regression Tests
# ===========================================================================


class TestBrowserIsolationRegression(unittest.IsolatedAsyncioTestCase):
    async def test_rust_mode_opening_modal_does_not_launch_chromium(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(root / "config.json", controller=ctrl)

            with patch("daily_streak.recipient_actions.launch_browser_session") as mock_launch, \
                 patch("daily_streak.sender.TikTokSender") as mock_sender:
                async with app.run_test(size=(100, 40)) as pilot:
                    await pilot.press("e")
                    await pilot.pause()
                    await pilot.press("escape")
                    await pilot.pause()

                mock_launch.assert_not_called()
                mock_sender.assert_not_called()

    async def test_rust_mode_scan_c_does_not_launch_chromium(self) -> None:
        """In rust_wss mode, pressing 'c' runs native discovery and does NOT launch Chromium."""
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(root / "config.json", controller=ctrl)

            with patch("daily_streak.recipient_actions.launch_browser_session") as mock_launch, \
                 patch("daily_streak.recipients.scan_native_direct_message_recipients") as mock_scan:
                mock_scan.return_value = [{"username": "testuser", "display_name": "Test User", "uid": "123456"}]
                async with app.run_test(size=(100, 40)) as pilot:
                    await pilot.press("c")
                    await pilot.pause()

                    mock_launch.assert_not_called()
                    mock_scan.assert_called_once()

    async def test_rust_mode_resolve_r_does_not_launch_chromium(self) -> None:
        """In rust_wss mode, pressing 'r' runs native resolver and does NOT launch Chromium."""
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            cfg["recipients"] = [{"name": "Test User", "username": "testuser", "uid": "123456"}]
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            ctrl.select_all()
            app = create_tui_app(root / "config.json", controller=ctrl)

            with patch("daily_streak.recipient_actions.launch_browser_session") as mock_launch, \
                 patch("daily_streak.recipients.resolve_native_recipients") as mock_resolve:
                mock_resolve.return_value = [{"username": "testuser", "display_name": "Test User", "recipient_uid": "123456"}]
                async with app.run_test(size=(100, 40)) as pilot:
                    await pilot.press("r")
                    await pilot.pause()

                    mock_launch.assert_not_called()
                    mock_resolve.assert_called_once()

    async def test_switching_engines_does_not_launch_chromium(self) -> None:
        """Selecting Playwright in TUI does NOT start a browser until send/scan is requested."""
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = sample_tui_config(root / "data", engine="rust_wss")
            ctrl = TuiController(root / "config.json", config_loader=lambda _: cfg)
            app = create_tui_app(root / "config.json", controller=ctrl)

            with patch("daily_streak.recipient_actions.launch_browser_session") as mock_launch, \
                 patch("daily_streak.sender.TikTokSender") as mock_sender:
                async with app.run_test(size=(100, 40)) as pilot:
                    # Switch to Playwright
                    pilot.app._on_engine_applied("playwright", persist=False)
                    await pilot.pause()

                    # Switch back to Rust
                    pilot.app._on_engine_applied("rust_wss", persist=False)
                    await pilot.pause()

                mock_launch.assert_not_called()
                mock_sender.assert_not_called()
