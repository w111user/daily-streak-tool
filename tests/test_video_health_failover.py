"""Comprehensive mocked tests for VideoHealthManager, error classification, failover, and Telegram UI."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import stat
from tempfile import TemporaryDirectory
import threading
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from daily_streak.models import DeliveryStatus, RecipientStatus
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.state import PauseStore
from daily_streak.telegram import (
    MockSystemdAdapter,
    Role,
    TelegramControllerV2,
)
from daily_streak.video_health import (
    DeliveryErrorCategory,
    PreflightOutcome,
    PreflightResult,
    VideoHealthManager,
    VideoHealthState,
    VideoHealthStoreError,
    classify_delivery_error,
    preflight_video,
)
from daily_streak.videos import ContentItem, ContentType, VideoPool


VID_A = "https://www.tiktok.com/@a/video/1111111111"
VID_B = "https://www.tiktok.com/@b/video/2222222222"
VID_C = "https://www.tiktok.com/@c/video/3333333333"
CID_A = "1111111111"
CID_B = "2222222222"
CID_C = "3333333333"


class FakeClock:
    def __init__(self, initial: datetime | None = None) -> None:
        self.current = initial or datetime(2026, 12, 21, 6, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> None:
        self.current = self.current + timedelta(**kwargs)


class FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class FakeChat:
    def __init__(self, chat_id: str | int, chat_type: str = "group") -> None:
        self.id = chat_id
        self.type = chat_type


class FakeMessage:
    def __init__(self, text: str = "", chat_id: str | int = "-100123456789") -> None:
        self.text = text
        self.chat_id = chat_id
        self.message_id = 10
        self.reply_text = AsyncMock()


class FakeCallbackQuery:
    def __init__(self, data: str, user_id: int, chat_id: str | int) -> None:
        self.data = data
        self.from_user = FakeUser(user_id)
        self.message = FakeMessage(chat_id=chat_id)
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class FakeUpdate:
    def __init__(
        self,
        *,
        user_id: int,
        chat_id: str | int = "-100123456789",
        chat_type: str = "group",
        text: str = "",
        callback_data: str | None = None,
    ) -> None:
        self.effective_user = FakeUser(user_id)
        self.effective_chat = FakeChat(chat_id, chat_type)
        if callback_data is not None:
            self.callback_query = FakeCallbackQuery(callback_data, user_id, chat_id)
            self.message = None
            self.effective_message = self.callback_query.message
        else:
            self.callback_query = None
            self.message = FakeMessage(text=text, chat_id=chat_id)
            self.effective_message = self.message


class FakeContext:
    def __init__(self, args: list[str] | None = None) -> None:
        self.args = list(args or [])


class FakeEngineClient:
    """Scripted mock Rust engine client returning deterministic IPC responses."""

    def __init__(self, send_handler: Any) -> None:
        self.send_handler = send_handler
        self.sent_calls: list[dict[str, Any]] = []

    def send_command(self, cmd: str, **kwargs: Any) -> dict[str, Any]:
        if cmd == "check_session":
            return {"username": "sender_acct", "user_id": "999999"}
        if cmd == "resolve_recipients":
            uid_map = {"1001": "alice", "1002": "bob", "1003": "carol"}
            out: list[dict[str, Any]] = []
            for uid in kwargs.get("candidate_uids", []):
                uid_s = str(uid)
                uname = uid_map.get(uid_s, f"user_{uid_s}")
                out.append({"user_id": uid_s, "unique_id": uname, "nick_name": uname.title()})
            return out
        if cmd == "send_message":
            self.sent_calls.append(dict(kwargs))
            return self.send_handler(kwargs)
        raise AssertionError(f"Unexpected command: {cmd}")

    def resolve_recipients(
        self,
        candidate_uids: list[str],
        cookies_path: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        return self.send_command("resolve_recipients", candidate_uids=candidate_uids, cookies_path=str(cookies_path) if cookies_path else None)  # type: ignore[return-value]

    def stop(self) -> None:
        pass


class ErrorClassificationAndStoreTests(unittest.TestCase):
    def test_error_classification_matrix(self) -> None:
        # 1. Dedicated Service 609 ACK status 3 -> DELIVERY_UNCONFIRMED + video circuit breaker, NO same-recipient retry
        c609_3 = classify_delivery_error(
            "WebSocket transport failure (AmbiguousNetworkError): Delivery verification failed: Service 609 ACK status code nonzero: 3",
            delivery_status="unconfirmed",
            send_action_reached=True,
        )
        self.assertEqual(c609_3.category, DeliveryErrorCategory.DELIVERY_UNCONFIRMED)
        self.assertEqual(c609_3.fingerprint, "SERVICE_609_ACK_STATUS_3")
        self.assertTrue(c609_3.is_video_specific)
        self.assertTrue(c609_3.is_definitive_video_rejection)
        self.assertFalse(c609_3.allow_same_recipient_fallback)

        # 2. Other Service 609 status codes do NOT quarantine video
        c609_1 = classify_delivery_error(
            "Delivery verification failed: Service 609 ACK status code nonzero: 1",
            delivery_status="unconfirmed",
            send_action_reached=True,
        )
        self.assertEqual(c609_1.category, DeliveryErrorCategory.DELIVERY_UNCONFIRMED)
        self.assertEqual(c609_1.fingerprint, "SERVICE_609_ACK_OTHER")
        self.assertFalse(c609_1.is_definitive_video_rejection)
        self.assertFalse(c609_1.allow_same_recipient_fallback)

        # 3. Network/DNS, session, recipient errors are NOT video-specific
        c_net = classify_delivery_error("httpx.ConnectError: [Errno -2] Name or service not known", delivery_status="unconfirmed")
        self.assertEqual(c_net.category, DeliveryErrorCategory.NETWORK_ERROR)
        self.assertFalse(c_net.is_definitive_video_rejection)

        c_sess = classify_delivery_error("HTTP 401 unauthorized: sessionid expired", delivery_status="confirmed_not_sent", send_action_reached=False)
        self.assertEqual(c_sess.category, DeliveryErrorCategory.SESSION_ERROR)
        self.assertFalse(c_sess.is_definitive_video_rejection)

        c_rec = classify_delivery_error("Recipient resolved UID 222 does not match expected UID 111", delivery_status="confirmed_not_sent", send_action_reached=False)
        self.assertEqual(c_rec.category, DeliveryErrorCategory.RECIPIENT_ERROR)
        self.assertFalse(c_rec.is_definitive_video_rejection)

        # 4. Pre-send definitive video rejection -> VIDEO_REJECTED + allows 1 same-recipient fallback
        c_vid = classify_delivery_error(
            "Content classification rejected: photo_unsupported",
            delivery_status="confirmed_not_sent",
            send_action_reached=False,
        )
        self.assertEqual(c_vid.category, DeliveryErrorCategory.VIDEO_REJECTED)
        self.assertTrue(c_vid.is_definitive_video_rejection)
        self.assertTrue(c_vid.allow_same_recipient_fallback)

    def test_circuit_breaker_persistence_cooldown_recovery_and_corrupt_store(self) -> None:
        with TemporaryDirectory() as td:
            data_dir = Path(td)
            clock = FakeClock()
            mgr = VideoHealthManager(data_dir, cooldown_hours=6.0, quarantine_threshold=2, now_provider=clock)
            c609_3 = classify_delivery_error("Service 609 ACK status code nonzero: 3", delivery_status="unconfirmed", send_action_reached=True)

            # First recipient rejection -> SUSPECT (not yet quarantined)
            r1 = mgr.record_failure(CID_A, VID_A, c609_3, recipient_uid="1001")
            self.assertEqual(r1.state, VideoHealthState.SUSPECT)

            # Same recipient repeating does NOT double-count toward distinct threshold
            r1_dup = mgr.record_failure(CID_A, VID_A, c609_3, recipient_uid="1001")
            self.assertEqual(r1_dup.state, VideoHealthState.SUSPECT)

            # Second independent recipient -> QUARANTINED
            r2 = mgr.record_failure(CID_A, VID_A, c609_3, recipient_uid="1002")
            self.assertEqual(r2.state, VideoHealthState.QUARANTINED)
            self.assertIsNotNone(r2.cooldown_expires_at)
            self.assertEqual(stat.S_IMODE(mgr.health_path.stat().st_mode), 0o600)

            # Persists across manager restart
            mgr2 = VideoHealthManager(data_dir, cooldown_hours=6.0, quarantine_threshold=2, now_provider=clock)
            pick = mgr2.select_video([VID_A, VID_B], rng=random.Random(0))
            self.assertEqual(pick, (VID_B, CID_B))

            # Recovery blocked during cooldown
            ok, st, _ = mgr2.attempt_recovery(
                CID_A,
                availability_checker=lambda u: PreflightResult(u, u, CID_A, PreflightOutcome.AVAILABLE, "ok"),
                health_probe=lambda _: True,
            )
            self.assertFalse(ok)
            self.assertEqual(st, VideoHealthState.QUARANTINED)

            # Advance past 6h cooldown: HTTP 200 / INCONCLUSIVE does NOT restore
            clock.advance(hours=7)
            ok2, st2, _ = mgr2.attempt_recovery(
                CID_A,
                availability_checker=lambda u: PreflightResult(u, u, CID_A, PreflightOutcome.INCONCLUSIVE, "http 200 only"),
                health_probe=lambda _: True,
            )
            self.assertFalse(ok2)
            self.assertEqual(st2, VideoHealthState.QUARANTINED)

            # Probe failure keeps quarantined
            ok3, st3, _ = mgr2.attempt_recovery(
                CID_A,
                availability_checker=lambda u: PreflightResult(u, u, CID_A, PreflightOutcome.AVAILABLE, "ok"),
                health_probe=lambda _: False,
            )
            self.assertFalse(ok3)
            self.assertEqual(st3, VideoHealthState.QUARANTINED)

            # Advance past renewed cooldown: AVAILABLE + passing probe restores HEALTHY
            clock.advance(hours=7)
            ok4, st4, _ = mgr2.attempt_recovery(
                CID_A,
                availability_checker=lambda u: PreflightResult(u, u, CID_A, PreflightOutcome.AVAILABLE, "ok"),
                health_probe=lambda _: True,
            )
            self.assertTrue(ok4)
            self.assertEqual(st4, VideoHealthState.HEALTHY)

            # Corrupt JSON fails safely without truncating/overwriting
            mgr2.health_path.write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(VideoHealthStoreError):
                mgr2.select_video([VID_A, VID_B])
            self.assertEqual(mgr2.health_path.read_text(encoding="utf-8"), "{corrupt json")

    def test_duplicate_canonical_urls_and_concurrent_updates(self) -> None:
        with TemporaryDirectory() as td:
            data_dir = Path(td)
            mgr = VideoHealthManager(data_dir)
            short_1 = "https://vt.tiktok.com/SHORT1/"
            short_2 = "https://vt.tiktok.com/SHORT2/"
            resolver = lambda u: (VID_A, CID_A) if u in (short_1, short_2) else (VID_B, CID_B)

            # Quarantine canonical ID CID_A via short_1 -> short_2 must also be excluded
            c_rej = classify_delivery_error("Content classification rejected: video unavailable", delivery_status="confirmed_not_sent", send_action_reached=False)
            mgr.record_failure(CID_A, short_1, c_rej, recipient_uid="1001")
            mgr.record_failure(CID_A, short_1, c_rej, recipient_uid="1002")

            pick = mgr.select_video([short_1, short_2, VID_B], resolver=resolver)
            self.assertEqual(pick, (VID_B, CID_B))

            # Concurrent success/failure writes preserve valid JSON
            barrier = threading.Barrier(6)

            def _worker(idx: int) -> None:
                barrier.wait(timeout=5.0)
                if idx % 2 == 0:
                    mgr.record_success(CID_B, VID_B, recipient_uid=str(2000 + idx))
                else:
                    mgr.record_failure(CID_C, VID_C, classify_delivery_error("timeout", delivery_status="unconfirmed"), recipient_uid=str(3000 + idx))

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(_worker, range(6)))

            summary = mgr.get_summary([VID_B, VID_C])
            self.assertEqual(summary["counts"]["HEALTHY"], 2)

    def test_preflight_rules_http200_inconclusive_vs_unavailable(self) -> None:
        r_inc = preflight_video(VID_A, fetcher=lambda u: {"http_status": 200, "canonical_video_id": CID_A})
        self.assertEqual(r_inc.outcome, PreflightOutcome.INCONCLUSIVE)

        r_unavail = preflight_video(VID_B, fetcher=lambda u: {"http_status": 404, "canonical_video_id": CID_B})
        self.assertEqual(r_unavail.outcome, PreflightOutcome.UNAVAILABLE)

        with TemporaryDirectory() as td:
            mgr = VideoHealthManager(td)
            quarantined = mgr.apply_preflight_results({VID_A: r_inc, VID_B: r_unavail})
            self.assertEqual(quarantined, [CID_B])
            self.assertEqual(mgr.select_video([VID_A, VID_B]), (VID_A, CID_A))

    def test_short_url_matches_persisted_canonical_quarantine_offline(self) -> None:
        short_url = "https://vt.tiktok.com/ZSgMXHJB2/"
        canonical_id = "7692788440974298375"
        with TemporaryDirectory() as td:
            mgr = VideoHealthManager(td)
            c_rej = classify_delivery_error(
                "Service 609 ACK status code nonzero: 3",
                delivery_status="unconfirmed",
                send_action_reached=True,
            )
            mgr.record_failure(canonical_id, short_url, c_rej, recipient_uid="1001")
            mgr.record_failure(canonical_id, short_url, c_rej, recipient_uid="1002")

            # Offline (no network resolver): short_url must resolve to persisted canonical_id & stay excluded
            pick = mgr.select_video([short_url, VID_B])
            self.assertEqual(pick, (VID_B, CID_B))

            summary = mgr.get_summary([short_url, VID_B])
            by_url = {item["url"]: item for item in summary["videos"]}
            self.assertEqual(by_url[short_url]["canonical_video_id"], canonical_id)
            self.assertEqual(by_url[short_url]["state"], "QUARANTINED")
            self.assertEqual(by_url[VID_B]["state"], "HEALTHY")


class AdapterFailoverIntegrationTests(unittest.TestCase):
    def _make_adapter(self, root: Path, videos: list[str], recipients: list[dict[str, Any]], client: FakeEngineClient) -> RustTikTokAdapter:
        (root / "data").mkdir(parents=True, exist_ok=True)
        cookie_path = root / "cookies.json"
        cookie_path.write_text(json.dumps([{"name": "sessionid", "value": "fake_sess"}, {"name": "ttwid", "value": "fake_ttwid"}]), encoding="utf-8")
        cfg = {
            "cookie_file": str(cookie_path),
            "data_dir": str(root / "data"),
            "device_id": "7000000000000001",
            "videos": videos,
            "recipients": recipients,
            "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh"},
        }
        adapter = RustTikTokAdapter(cfg, video_selector=VideoPool(cfg))
        adapter._get_engine_client = lambda: client  # type: ignore[method-assign]
        return adapter

    def test_service_609_status_3_fails_over_subsequent_recipients_without_retrying_unconfirmed(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            recipients = [
                {"name": "Alice", "username": "alice", "user_id": "1001"},
                {"name": "Bob", "username": "bob", "user_id": "1002"},
                {"name": "Carol", "username": "carol", "user_id": "1003"},
            ]

            def _send(kwargs: dict[str, Any]) -> dict[str, Any]:
                if kwargs["video_item_id"] == CID_A:
                    return {
                        "status": "UNCONFIRMED",
                        "detail": "Delivery verification failed: Service 609 ACK status code nonzero: 3",
                        "client_message_id": "cid-1",
                    }
                return {"status": "VERIFIED", "server_message_id": "999888777", "client_message_id": "cid-ok"}

            client = FakeEngineClient(_send)
            adapter = self._make_adapter(root, [VID_A, VID_B], recipients, client)

            with patch("random.choice", side_effect=lambda seq: seq[0]):
                summary = asyncio.run(adapter.send_daily_links())

            # Alice hit Service 609 ACK status 3 on VID_A -> UNCONFIRMED, NO retry for Alice!
            # Bob & Carol automatically fail over to VID_B -> VERIFIED!
            self.assertEqual([c["target_username"] for c in client.sent_calls], ["alice", "bob", "carol"])
            self.assertEqual(client.sent_calls[0]["video_item_id"], CID_A)
            self.assertEqual(client.sent_calls[1]["video_item_id"], CID_B)
            self.assertEqual(client.sent_calls[2]["video_item_id"], CID_B)
            self.assertEqual(summary.results[0].status, RecipientStatus.UNCONFIRMED)
            self.assertEqual(summary.results[1].status, RecipientStatus.SUCCESS)
            self.assertEqual(summary.results[2].status, RecipientStatus.SUCCESS)

            # VID_A is now SUSPECT in data/video-health.json
            vh = VideoHealthManager(root / "data").get_summary([VID_A, VID_B])
            states = {v["canonical_video_id"]: v["state"] for v in vh["videos"]}
            self.assertEqual(states[CID_A], "SUSPECT")
            self.assertEqual(states[CID_B], "HEALTHY")

            # Alice remains held UNCONFIRMED in AttemptStore
            held = adapter.attempt_store.load_unresolved() if hasattr(adapter.attempt_store, "load_unresolved") else {}
            self.assertTrue(any(a.recipient_username == "alice" and a.status == "UNCONFIRMED" for a in adapter.attempt_store.load_all()))

    def test_confirmed_not_sent_video_rejection_falls_back_once_and_links_attempts(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            recipients = [{"name": "Alice", "username": "alice", "user_id": "1001"}]
            client = FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "123456", "client_message_id": "ok"})
            adapter = self._make_adapter(root, [VID_A, VID_B], recipients, client)

            def _resolve(url: str) -> ContentItem:
                if url == VID_A:
                    return ContentItem(url, url, CID_A, ContentType.PHOTO_UNSUPPORTED, False, "photo_unsupported")
                return ContentItem(url, url, CID_B, ContentType.VIDEO, True)

            with (
                patch("daily_streak.videos.resolve_content_item", side_effect=_resolve),
                patch("random.choice", side_effect=lambda seq: seq[0]),
            ):
                summary = asyncio.run(adapter.send_daily_links())

            self.assertEqual(len(summary.results), 1)
            self.assertEqual(summary.results[0].status, RecipientStatus.SUCCESS)
            self.assertEqual(summary.results[0].selected_video, VID_B)
            self.assertEqual(summary.results[0].attempts, 2)
            self.assertEqual(len(client.sent_calls), 1)
            self.assertEqual(client.sent_calls[0]["video_item_id"], CID_B)

            # AttemptStore has linked original -> fallback attempts
            attempts = sorted(adapter.attempt_store.load_all(), key=lambda a: a.started_at)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0].terminal_delivery_status, "confirmed_not_sent")
            self.assertEqual(attempts[1].case_id, attempts[0].attempt_id)

    def test_no_healthy_videos_remaining_stops_safely_and_pause_blocks_fallback(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            recipients = [{"name": "Alice", "username": "alice", "user_id": "1001"}]
            client = FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "1"})
            adapter = self._make_adapter(root, [VID_A], recipients, client)

            vh = VideoHealthManager(root / "data")
            c_rej = classify_delivery_error("Service 609 ACK status code nonzero: 3", delivery_status="unconfirmed", send_action_reached=True)
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1001")
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1002")

            summary = asyncio.run(adapter.send_daily_links())
            self.assertEqual(len(client.sent_calls), 0)
            self.assertIn("No healthy videos remaining", str(summary.setup_error))

        # PauseStore set during pre-send rejection prevents fallback send
        with TemporaryDirectory() as td:
            root = Path(td)
            recipients = [{"name": "Alice", "username": "alice", "user_id": "1001"}]
            client = FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "1"})
            adapter = self._make_adapter(root, [VID_A, VID_B], recipients, client)

            def _resolve_and_pause(url: str) -> ContentItem:
                PauseStore(root / "data").pause(reason="test")
                return ContentItem(url, url, CID_A, ContentType.PHOTO_UNSUPPORTED, False, "photo_unsupported")

            with (
                patch("daily_streak.videos.resolve_content_item", side_effect=_resolve_and_pause),
                patch("random.choice", side_effect=lambda seq: seq[0]),
            ):
                summary = asyncio.run(adapter.send_daily_links())

            self.assertEqual(len(client.sent_calls), 0)
            self.assertEqual(summary.results[0].status, RecipientStatus.FAILED)

    def test_random_video_only_pool_works_and_respects_quarantine(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            recipients = [{"name": "Alice", "username": "alice", "user_id": "1001"}]
            client = FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "123"})
            adapter = self._make_adapter(root, [VID_A], recipients, client)

            class _LegacyPool:
                def random_video(self) -> str:
                    return VID_A

            # Healthy random_video()-only pool works seamlessly
            adapter.video_pool = _LegacyPool()  # type: ignore[assignment]
            summary_ok = asyncio.run(adapter.send_daily_links())
            self.assertEqual(len(client.sent_calls), 1)
            self.assertEqual(summary_ok.results[0].status, RecipientStatus.SUCCESS)

        # Quarantined candidate from a random_video()-only pool is STILL blocked
        with TemporaryDirectory() as td:
            root = Path(td)
            recipients = [{"name": "Alice", "username": "alice", "user_id": "1001"}]
            client = FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "123"})
            adapter = self._make_adapter(root, [VID_A], recipients, client)

            class _LegacyPoolQ:
                def random_video(self) -> str:
                    return VID_A

            vh = VideoHealthManager(root / "data")
            c_rej = classify_delivery_error("Service 609 ACK status code nonzero: 3", delivery_status="unconfirmed", send_action_reached=True)
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1001")
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1002")

            adapter.video_pool = _LegacyPoolQ()  # type: ignore[assignment]
            summary_q = asyncio.run(adapter.send_daily_links())
            self.assertEqual(len(client.sent_calls), 0)
            self.assertIn("No healthy videos remaining", str(summary_q.setup_error))

    def test_unavailable_or_empty_video_pool_fails_explicitly_confirmed_not_sent(self) -> None:
        for label, pool_value, expected_msg in [
            ("none_pool", None, "Video pool is unavailable"),
            ("empty_pool", [], "No videos configured"),
        ]:
            with self.subTest(case=label), TemporaryDirectory() as td:
                root = Path(td)
                recipients = [{"name": "Alice", "username": "alice", "user_id": "1001"}]
                client = FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "123"})
                adapter = self._make_adapter(root, [VID_A], recipients, client)
                if pool_value is None:
                    adapter.video_pool = None  # type: ignore[assignment]
                else:
                    adapter.video_pool.videos = []

                summary = asyncio.run(adapter.send_daily_links())
                self.assertEqual(len(client.sent_calls), 0)
                self.assertEqual(len(summary.results), 1)
                self.assertEqual(summary.results[0].status, RecipientStatus.FAILED)
                self.assertEqual(summary.results[0].delivery_status, DeliveryStatus.CONFIRMED_NOT_SENT)
                self.assertIn(expected_msg, str(summary.results[0].error_message))

    def test_video_health_disabled_preserves_legacy_selection(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            recipients = [{"name": "Alice", "username": "alice", "user_id": "1001"}]
            client = FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "123"})
            adapter = self._make_adapter(root, [VID_A], recipients, client)
            adapter.config["video_health"] = {"enabled": False}

            # Even if VID_A is quarantined in health file, enabled=False preserves legacy random_video() behavior
            vh = VideoHealthManager(root / "data")
            c_rej = classify_delivery_error("Service 609 ACK status code nonzero: 3", delivery_status="unconfirmed", send_action_reached=True)
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1001")
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1002")

            summary = asyncio.run(adapter.send_daily_links())
            self.assertEqual(len(client.sent_calls), 1)
            self.assertEqual(summary.results[0].status, RecipientStatus.SUCCESS)


class TelegramVideoHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_videos_and_video_health_views_and_owner_reset(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (root / "cookies.json").write_text("[]", encoding="utf-8")
            cfg_path = root / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "cookie_file": str(root / "cookies.json"),
                        "data_dir": str(data_dir),
                        "videos": [VID_A, VID_B],
                        "recipients": [{"name": "Alice", "username": "alice", "user_id": 1001}],
                        "telegram": {
                            "enabled": True,
                            "bot_token": "999999999:SYNTHETIC_VH_TEST_TOKEN",
                            "chat_id": "-100123456789",
                            "commands_enabled": True,
                            "authorized_users": {"owners": [1001], "operators": [], "viewers": [2002]},
                        },
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(cfg_path, 0o600)

            vh = VideoHealthManager(data_dir)
            c_rej = classify_delivery_error("Service 609 ACK status code nonzero: 3", delivery_status="unconfirmed", send_action_reached=True)
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1001")
            vh.record_failure(CID_A, VID_A, c_rej, recipient_uid="1002")

            class _Btn:
                def __init__(self, text: str, callback_data: str) -> None:
                    self.text = text
                    self.callback_data = callback_data

            class _Markup:
                def __init__(self, inline_keyboard: list[list[Any]]) -> None:
                    self.inline_keyboard = inline_keyboard

            ctrl = TelegramControllerV2(cfg_path, systemd_adapter=MockSystemdAdapter())
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                # /videos shows QUARANTINED badge for VID_A and HEALTHY for VID_B
                vid_text, _ = await ctrl.router.render_videos(1)
                self.assertIn("QUARANTINED", vid_text)
                self.assertIn("HEALTHY", vid_text)

                # Viewer can view /video-health without reset buttons
                u_viewer = FakeUpdate(user_id=2002, text="/video-health")
                await ctrl.handle_video_health(u_viewer, FakeContext())
                viewer_markup = u_viewer.message.reply_text.call_args.kwargs["reply_markup"]
                self.assertTrue(all("reset_preview" not in b.callback_data for row in viewer_markup.inline_keyboard for b in row))

                # Viewer cannot invoke reset preview callback
                cb_v = FakeUpdate(user_id=2002, callback_data=f"video_health_reset_preview:{CID_A}")
                await ctrl.handle_callback(cb_v, FakeContext())
                self.assertEqual(vh.get_summary([VID_A])["videos"][0]["state"], "QUARANTINED")

                # Owner initiates two-step reset
                u_owner = FakeUpdate(user_id=1001, text="/video-health")
                await ctrl.handle_video_health(u_owner, FakeContext())
                owner_markup = u_owner.message.reply_text.call_args.kwargs["reply_markup"]
                preview_cb = owner_markup.inline_keyboard[0][0].callback_data
                self.assertEqual(preview_cb, f"video_health_reset_preview:{CID_A}")

                cb_prev = FakeUpdate(user_id=1001, callback_data=preview_cb)
                await ctrl.handle_callback(cb_prev, FakeContext())
                confirm_cb = cb_prev.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

                # Forged token rejected without editing message
                cb_forged = FakeUpdate(user_id=1001, callback_data="video_health_reset_confirm:deadbeef")
                await ctrl.handle_callback(cb_forged, FakeContext())
                cb_forged.callback_query.edit_message_text.assert_not_called()

                # Cross-user rejected
                cb_cross = FakeUpdate(user_id=2002, callback_data=confirm_cb)
                await ctrl.handle_callback(cb_cross, FakeContext())
                self.assertEqual(vh.get_summary([VID_A])["videos"][0]["state"], "QUARANTINED")

                # Valid Owner confirm resets VID_A to HEALTHY
                cb_ok = FakeUpdate(user_id=1001, callback_data=confirm_cb)
                await ctrl.handle_callback(cb_ok, FakeContext())
                self.assertEqual(vh.get_summary([VID_A])["videos"][0]["state"], "HEALTHY")


if __name__ == "__main__":
    unittest.main()
