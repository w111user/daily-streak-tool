"""Regression tests for V2.6.2 eligibility rollover, Guard 1b parity, /status, and /videos badge."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from daily_streak.history import HistoryReadError, RunHistoryStore
from daily_streak.models import (
    DeliveryStatus,
    RecipientResult,
    RecipientStatus,
    RunSummary,
    SkipReason,
    classify_skip_reason,
)
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.sender import TikTokSender
from daily_streak.state import DailyStateStore, logical_date
from daily_streak.telegram.controller import TelegramControllerV2
from daily_streak.telegram.router import TelegramRouter
from daily_streak.telegram.systemd import MockSystemdAdapter
from daily_streak.unconfirmed_resolution import UnconfirmedResolutionStore
from daily_streak.video_health import (
    DeliveryErrorCategory,
    ErrorClassification,
    VideoHealthManager,
)


def _seed_unconfirmed_history(
    data_dir: Path,
    username: str,
    uid: str,
    started_at: datetime,
    finished_at: datetime | None = None,
) -> None:
    s = RunSummary(started_at=started_at, finished_at=finished_at or started_at)
    s.add_result(
        RecipientResult(
            recipient_name=username,
            username=username,
            recipient_uid=uid,
            status=RecipientStatus.UNCONFIRMED,
            delivery_status=DeliveryStatus.UNCONFIRMED,
            attempts=1,
            error_message="Service 609 ACK status code nonzero: 3",
            send_action_reached=True,
        )
    )
    RunHistoryStore(data_dir).append(s)


class HistoryResolutionRolloverTests(unittest.TestCase):
    def test_dec22_close_blocks_dec22_and_unblocks_dec23_dec24_rust_and_playwright(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()

            # Dec 22 00:01 +07 (Dec 21 17:01 UTC) UNCONFIRMED
            t_attempt = datetime(2026, 12, 21, 17, 1, 0, tzinfo=timezone.utc)
            _seed_unconfirmed_history(data, "alice_1", "1001", t_attempt)

            # Dec 22 05:35 +07 (Dec 21 22:35 UTC) MANUALLY_CLOSED_UNKNOWN for 2026-12-22
            t_close = datetime(2026, 12, 21, 22, 35, 0, tzinfo=timezone.utc)
            att = SimpleNamespace(
                attempt_id="rust_wss_dec22_1",
                recipient_uid="1001",
                recipient_username="alice_1",
                status="UNCONFIRMED",
            )
            UnconfirmedResolutionStore(data, now_provider=lambda: t_close).close_without_retry(
                att,
                actor_id=9001,
                logical_date="2026-12-22",
            )

            # History unresolved map is cleared because close timestamp >= unconfirmed timestamp
            hist = RunHistoryStore(data)
            self.assertEqual(hist.get_all_unresolved_recipients(strict=True), {})

            cfg = {
                "data_dir": str(data),
                "recipients": [{"name": "Alice", "username": "alice_1", "uid": "1001"}],
                "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
                "schedule": {"timezone": "Asia/Ho_Chi_Minh"},
            }
            rust_adapter = RustTikTokAdapter(
                cfg,
                notifier=SimpleNamespace(),
                video_pool=SimpleNamespace(videos=cfg["videos"]),
            )
            pw_sender = TikTokSender(
                cfg,
                notifier=SimpleNamespace(),  # type: ignore[arg-type]
                video_pool=SimpleNamespace(videos=cfg["videos"]),  # type: ignore[arg-type]
            )
            ds_store = DailyStateStore(data)

            # Same cycle (2026-12-22): BOTH Rust & Playwright skip via Guard 1b
            ds22 = ds_store.load("2026-12-22", "Asia/Ho_Chi_Minh")
            r_rust_22 = rust_adapter._resume_skip_result(cfg["recipients"][0], ds22, force=False)
            r_pw_22 = pw_sender._resume_skip_result(cfg["recipients"][0], ds22, force=False)
            assert r_rust_22 is not None and r_pw_22 is not None
            self.assertEqual(r_rust_22.skip_reason, SkipReason.MANUALLY_CLOSED_UNKNOWN.value)
            self.assertEqual(r_pw_22.skip_reason, SkipReason.MANUALLY_CLOSED_UNKNOWN.value)

            # Next cycles (2026-12-23 & 2026-12-24): BOTH Rust & Playwright allow normal evaluation
            for future_date in ("2026-12-23", "2026-12-24"):
                ds_fut = ds_store.load(future_date, "Asia/Ho_Chi_Minh")
                self.assertIsNone(rust_adapter._resume_skip_result(cfg["recipients"][0], ds_fut, force=False))
                self.assertIsNone(pw_sender._resume_skip_result(cfg["recipients"][0], ds_fut, force=False))

    def test_newer_unconfirmed_after_older_close_stays_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()

            t_old_unconf = datetime(2026, 12, 21, 17, 1, 0, tzinfo=timezone.utc)
            _seed_unconfirmed_history(data, "bob_1", "1002", t_old_unconf)
            t_close = datetime(2026, 12, 21, 22, 35, 0, tzinfo=timezone.utc)
            UnconfirmedResolutionStore(data, now_provider=lambda: t_close).close_without_retry(
                SimpleNamespace(
                    attempt_id="att_old",
                    recipient_uid="1002",
                    recipient_username="bob_1",
                    status="UNCONFIRMED",
                ),
                actor_id=9001,
                logical_date="2026-12-22",
            )
            # Newer Dec 23 unconfirmed attempt AFTER the Dec 22 close
            t_new_unconf = datetime(2026, 12, 22, 17, 1, 0, tzinfo=timezone.utc)
            _seed_unconfirmed_history(data, "bob_1", "1002", t_new_unconf)

            unresolved = RunHistoryStore(data).get_all_unresolved_recipients(strict=True)
            self.assertIn("bob_1", unresolved)

    def test_retry_authorized_does_not_clear_history_hold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            t_unconf = datetime(2026, 12, 21, 17, 1, 0, tzinfo=timezone.utc)
            _seed_unconfirmed_history(data, "carol", "1003", t_unconf)
            t_auth = datetime(2026, 12, 21, 22, 0, 0, tzinfo=timezone.utc)
            UnconfirmedResolutionStore(data, now_provider=lambda: t_auth).authorize_and_consume_one_retry(
                SimpleNamespace(
                    attempt_id="att_carol",
                    recipient_uid="1003",
                    recipient_username="carol",
                    status="UNCONFIRMED",
                ),
                actor_id=9001,
            )
            self.assertIn("carol", RunHistoryStore(data).get_all_unresolved_recipients(strict=True))

    def test_corrupt_resolution_store_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            _seed_unconfirmed_history(data, "dave", "1004", datetime(2026, 12, 21, 17, 1, 0, tzinfo=timezone.utc))
            (data / "unconfirmed-resolutions.json").write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(HistoryReadError):
                RunHistoryStore(data).get_all_unresolved_recipients(strict=True)

    def test_asia_ho_chi_minh_midnight_boundaries(self) -> None:
        tz_name = "Asia/Ho_Chi_Minh"
        self.assertEqual(logical_date(tz_name, datetime(2026, 12, 22, 16, 59, 59, tzinfo=timezone.utc)), "2026-12-22")
        self.assertEqual(logical_date(tz_name, datetime(2026, 12, 22, 17, 0, 0, tzinfo=timezone.utc)), "2026-12-23")
        self.assertEqual(logical_date(tz_name, datetime(2026, 12, 22, 17, 0, 1, tzinfo=timezone.utc)), "2026-12-23")

    def test_cross_uid_username_reuse_does_not_clear_hold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            data.mkdir()
            # Old user A (@shared_name, UID 1001) closed on Dec 22
            t_close = datetime(2026, 12, 21, 22, 35, 0, tzinfo=timezone.utc)
            UnconfirmedResolutionStore(data, now_provider=lambda: t_close).close_without_retry(
                SimpleNamespace(
                    attempt_id="att_old_uid",
                    recipient_uid="1001",
                    recipient_username="shared_name",
                    status="UNCONFIRMED",
                ),
                actor_id=9001,
                logical_date="2026-12-22",
            )
            # Different user B (@shared_name, UID 9999) has an unconfirmed history record
            _seed_unconfirmed_history(
                data,
                "shared_name",
                "9999",
                datetime(2026, 12, 21, 17, 1, 0, tzinfo=timezone.utc),
            )
            self.assertIn("shared_name", RunHistoryStore(data).get_all_unresolved_recipients(strict=True))

    def test_classify_username_is_missing(self) -> None:
        self.assertEqual(
            classify_skip_reason({"error_message": "Username is missing."}),
            SkipReason.NOT_ELIGIBLE,
        )


class StatusAndVideosBadgeTests(unittest.TestCase):
    def test_status_delegates_to_dashboard_when_no_legacy_daemon(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data = root / "data"
                data.mkdir()
                cfg_path = root / "config.json"
                cfg = {
                    "data_dir": str(data),
                    "recipients": [{"name": "A", "username": "alice", "uid": "1001"}],
                    "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
                    "telegram": {
                        "enabled": True,
                        "commands_enabled": True,
                        "bot_token": "999999:SYNTHETIC",
                        "chat_id": "-100123",
                        "authorized_users": {"owners": [9001], "operators": [], "viewers": [9003]},
                    },
                }
                cfg_path.write_text(json.dumps(cfg))
                mock_sd = MockSystemdAdapter()
                ctrl = TelegramControllerV2(
                    cfg_path,
                    config_loader=lambda p: json.loads(Path(p).read_text()),
                    daemon_service=None,
                    systemd_adapter=mock_sd,
                )
                msg = SimpleNamespace(text="/status", reply_text=AsyncMock())
                upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=9003),
                    effective_chat=SimpleNamespace(id=-100123, type="supergroup"),
                    message=msg,
                )
                await ctrl.handle_status(upd, None)
                msg.reply_text.assert_awaited_once()
                rendered = msg.reply_text.call_args.args[0]
                self.assertIn("Systemd Timer", rendered)
                self.assertNotIn("Daemon scheduler:", rendered)

        asyncio.run(_run())

    def test_videos_shows_quarantined_badge_for_short_url_mapped_to_canonical_id(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                data = Path(td) / "data"
                data.mkdir()
                short_url = "https://vt.tiktok.com/ZSgMXHJB2/"
                vh = VideoHealthManager(data)
                rej = ErrorClassification(
                    category=DeliveryErrorCategory.VIDEO_REJECTED,
                    fingerprint="MIGRATION_UNAVAILABLE_ZSgMXHJB2",
                    is_video_specific=True,
                    is_definitive_video_rejection=True,
                    allow_same_recipient_fallback=True,
                    reason="video unavailable",
                )
                vh.record_failure("7692788440974298375", short_url, rej, recipient_uid="m1")
                vh.record_failure("7692788440974298375", short_url, rej, recipient_uid="m2")

                cfg = {
                    "data_dir": str(data),
                    "videos": [short_url, "https://vt.tiktok.com/ZSCaGfTRS/"],
                    "recipients": [],
                }
                cfg_path = Path(td) / "config.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                router = TelegramRouter(
                    config=cfg,
                    config_path=cfg_path,
                    auth_manager=SimpleNamespace(),  # type: ignore[arg-type]
                    systemd_adapter=MockSystemdAdapter(),
                    confirmation_manager=SimpleNamespace(),  # type: ignore[arg-type]
                    health_checker=SimpleNamespace(),  # type: ignore[arg-type]
                    log_reader=SimpleNamespace(),  # type: ignore[arg-type]
                    backup_manager=SimpleNamespace(),  # type: ignore[arg-type]
                )
                text, _ = await router.render_videos(page=1)
                self.assertIn("QUARANTINED", text)
                self.assertIn("7692788440974298375", text)
                self.assertIn(short_url, text)
                self.assertIn("ZSCaGfTRS", text)
                self.assertIn("HEALTHY", text)

                # Trailing-slash difference must still match QUARANTINED
                router.config = {**cfg, "videos": [short_url.rstrip("/")]}
                text_noslash, _ = await router.render_videos(page=1)
                self.assertIn("QUARANTINED", text_noslash)
                self.assertIn("7692788440974298375", text_noslash)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
