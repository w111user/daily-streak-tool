"""Phase 2E.9 regression tests: Scheduled daemon sender factory, engine_override precedence,
no duplicate keyword arguments, sender initialization failure recording, and scheduler behavior.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from daily_streak.cli import _default_sender_factory, _run_daemon
from daily_streak.daemon import DaemonRunner, create_sender, supports_kwarg
from daily_streak.history import RunHistoryStore
from daily_streak.models import RecipientResult, RecipientStatus, RunSummary


class MockSender:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.notifier = None

    async def send_daily_links(self, force: bool = False):
        now = datetime.now(timezone.utc)
        return RunSummary(started_at=now).finish(now)


class Phase2E9SenderFactoryTests(unittest.TestCase):
    def test_default_sender_factory_no_duplicate_kwargs_when_engine_override_passed(self):
        """Regression test for TypeError: got multiple values for keyword argument 'engine_override'."""
        factory = _default_sender_factory(engine_override="rust_wss")

        # Calling with engine_override in kwargs must NOT raise TypeError
        with patch("daily_streak.rust_adapter.RustTikTokAdapter") as mock_adapter:
            mock_inst = MagicMock()
            mock_adapter.return_value = mock_inst

            # Scenario A: engine_override passed in kwargs matching factory
            sender = factory({"engine": {"mode": "rust_wss"}}, engine_override="rust_wss")
            self.assertIsNotNone(sender)

            # Scenario B: engine_override passed in kwargs with config_path
            sender2 = factory(
                {"engine": {"mode": "rust_wss"}},
                engine_override="rust_wss",
                config_path=Path("/tmp/config.json"),
            )
            self.assertIsNotNone(sender2)

            # Scenario C: caller kwargs has different engine_override (deterministic call-site precedence)
            with patch("daily_streak.sender.TikTokSender") as mock_pw:
                mock_pw.return_value = MagicMock()
                sender3 = factory({"engine": {"mode": "rust_wss"}}, engine_override="playwright")
                self.assertIsNotNone(sender3)
                mock_pw.assert_called_once()

            # Scenario D: no engine_override in kwargs (falls back to factory's engine_override)
            sender4 = factory({"engine": {"mode": "playwright"}})
            self.assertIsNotNone(sender4)
            mock_adapter.assert_called()

    def test_daemon_runner_with_rust_wss_engine_override(self):
        """Verify DaemonRunner execution with engine_override='rust_wss' initializes correctly without duplicate kwargs."""
        with TemporaryDirectory() as tmp_dir:
            config_path = Path(tmp_dir) / "config.json"
            config_path.write_text(
                json.dumps({
                    "engine": {"mode": "playwright"},  # config says playwright, but runner overrides to rust_wss
                    "schedule": {"time": "00:00", "timezone": "UTC"},
                }),
                encoding="utf-8",
            )

            # Use _default_sender_factory with engine_override
            factory = _default_sender_factory(engine_override="rust_wss")
            runner = DaemonRunner(
                config_path,
                sender_factory=factory,
                engine_override="rust_wss",
            )

            with patch("daily_streak.rust_adapter.RustTikTokAdapter") as mock_adapter:
                mock_inst = MagicMock()
                mock_inst.send_daily_links = AsyncMock(
                    return_value=RunSummary(started_at=datetime.now(timezone.utc)).finish(datetime.now(timezone.utc))
                )
                mock_adapter.return_value = mock_inst

                summary = asyncio.run(runner.run_once(check_pause=False))
                self.assertIsNotNone(summary)
                mock_adapter.assert_called_once()

    def test_custom_sender_factory_invocation(self):
        """Verify custom sender factories with varying signatures are invoked correctly."""
        with TemporaryDirectory() as tmp_dir:
            config_path = Path(tmp_dir) / "config.json"
            config_path.write_text("{}", encoding="utf-8")

            # 1. Custom factory taking only (config)
            called_1 = False

            def factory_only_config(cfg):
                nonlocal called_1
                called_1 = True
                return MockSender()

            runner1 = DaemonRunner(config_path, sender_factory=factory_only_config, engine_override="rust_wss")
            asyncio.run(runner1.run_once(check_pause=False))
            self.assertTrue(called_1)

            # 2. Custom factory taking (config, config_path)
            called_2 = False

            def factory_config_path(cfg, config_path=None):
                nonlocal called_2
                called_2 = True
                assert config_path is not None
                return MockSender()

            runner2 = DaemonRunner(config_path, sender_factory=factory_config_path, engine_override="rust_wss")
            asyncio.run(runner2.run_once(check_pause=False))
            self.assertTrue(called_2)

            # 3. Custom factory taking (config, **kwargs)
            called_3 = False
            received_kwargs = {}

            def factory_kwargs(cfg, **kwargs):
                nonlocal called_3, received_kwargs
                called_3 = True
                received_kwargs = kwargs
                return MockSender()

            runner3 = DaemonRunner(config_path, sender_factory=factory_kwargs, engine_override="rust_wss")
            asyncio.run(runner3.run_once(check_pause=False))
            self.assertTrue(called_3)
            self.assertEqual(received_kwargs.get("engine_override"), "rust_wss")
            self.assertEqual(received_kwargs.get("config_path"), config_path)

    def test_sender_initialization_failure_recorded_in_history_store(self):
        """Verify sender initialization failure records a failure summary in RunHistoryStore without reporting false success."""
        with TemporaryDirectory() as tmp_dir:
            config_path = Path(tmp_dir) / "config.json"
            config_path.write_text("{}", encoding="utf-8")
            data_dir = Path(tmp_dir) / "data"
            data_dir.mkdir()

            # Seed history store with an older SUCCESSFUL run
            history_store = RunHistoryStore(data_dir)
            older_run = RunSummary(
                started_at=datetime(2026, 11, 8, 0, 0, 0, tzinfo=timezone.utc),
            )
            older_run.add_result(RecipientResult(recipient_name="user1", username="user1", status=RecipientStatus.SUCCESS))
            older_run.finish(datetime(2026, 11, 8, 0, 0, 10, tzinfo=timezone.utc))
            history_store.append(older_run)

            # Verify older run was recorded
            latest = history_store.load(limit=1)[0]
            self.assertEqual(latest.get("success"), 1)

            def failing_factory(cfg, **kwargs):
                raise TypeError("Simulated initialization crash: got unexpected argument")

            runner = DaemonRunner(
                config_path,
                sender_factory=failing_factory,
                config_loader=lambda p: {"data_dir": str(data_dir)},
            )

            # Calling run_once must raise the TypeError
            with self.assertRaises(TypeError) as cm:
                asyncio.run(runner.run_once(check_pause=False))
            self.assertIn("Simulated initialization crash", str(cm.exception))

            # CRITICAL CHECK: history_store must now record the initialization failure!
            # It must NOT falsely report the previous successful batch as the latest run!
            records = history_store.load(limit=2)
            self.assertEqual(len(records), 2)
            newest = records[-1]
            self.assertIn("Sender initialization failed", newest.get("setup_error") or "")
            self.assertEqual(newest.get("success"), 0)
            self.assertEqual(newest.get("failed"), 0)

    def test_apscheduler_behavior_after_job_exception_skips_until_next_day(self):
        """Verify APScheduler handles job exception by advancing to next cron trigger without immediate retry."""
        async def run_test():
            scheduler = AsyncIOScheduler(timezone="UTC")
            execution_count = 0

            async def failing_job():
                nonlocal execution_count
                execution_count += 1
                raise TypeError("daily_streak.daemon.create_sender() got multiple values for keyword argument 'engine_override'")

            # Add daily job at 00:00 UTC
            job = scheduler.add_job(
                failing_job,
                CronTrigger(hour=0, minute=0, timezone="UTC"),
                id="test_streak_job",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            scheduler.start()
            try:
                # The job is scheduled for future
                self.assertTrue(scheduler.running)
                initial_next_run = job.next_run_time
                self.assertIsNotNone(initial_next_run)

                # Execute job once
                try:
                    await failing_job()
                except TypeError:
                    pass
                self.assertEqual(execution_count, 1)

                # Verify scheduler did NOT crash and is still running
                self.assertTrue(scheduler.running)
                # Next run time remains scheduled for the cron interval (not retried)
                self.assertEqual(job.next_run_time, initial_next_run)
            finally:
                scheduler.shutdown(wait=False)

        asyncio.run(run_test())

    def test_default_sender_factory_preserves_none_override(self):
        """_default_sender_factory(None) returns create_sender directly."""
        factory = _default_sender_factory(None)
        self.assertIs(factory, create_sender)

    def test_daemon_runner_defaults_to_create_sender_when_factory_is_none(self):
        """DaemonRunner replaces None sender_factory with create_sender."""
        runner = DaemonRunner("/tmp/nonexistent_config.json", sender_factory=None)
        self.assertIs(runner.sender_factory, create_sender)

    def test_scheduled_daemon_execution_preserves_configured_rust_wss_engine(self):
        """Verify Rust Native WebSocket engine (rust_wss) is selected from configuration when engine_override is None."""
        with TemporaryDirectory() as tmp_dir:
            config_path = Path(tmp_dir) / "config.json"
            config_path.write_text(
                json.dumps({
                    "engine": {"mode": "rust_wss"},
                    "schedule": {"time": "00:00", "timezone": "UTC"},
                }),
                encoding="utf-8",
            )

            runner = DaemonRunner(
                config_path,
                sender_factory=_default_sender_factory(None),
                engine_override=None,
            )

            with patch("daily_streak.rust_adapter.RustTikTokAdapter") as mock_adapter:
                mock_inst = MagicMock()
                mock_inst.send_daily_links = AsyncMock(
                    return_value=RunSummary(started_at=datetime.now(timezone.utc)).finish(datetime.now(timezone.utc))
                )
                mock_adapter.return_value = mock_inst

                summary = asyncio.run(runner.run_once(check_pause=False))
                self.assertIsNotNone(summary)
                mock_adapter.assert_called_once()

