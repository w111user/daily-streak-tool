"""Comprehensive regression tests for Telegram UNCONFIRMED Management & resolution invariants."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import time
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from daily_streak.live_observer import AttemptState, AttemptStore
from daily_streak.lock import RunLock
from daily_streak.history import HistoryReadError
from daily_streak.models import DeliveryStatus, RecipientStatus
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.state import PauseStore
from daily_streak.telegram import MockSystemdAdapter, Role, TelegramControllerV2
from daily_streak.unconfirmed_resolution import (
    UnconfirmedDisposition,
    UnconfirmedResolutionStore,
    UnconfirmedStoreError,
    compute_unconfirmed_stats,
    list_active_unconfirmed,
)
from daily_streak.videos import VideoPool


VID_A = "https://www.tiktok.com/@creator/video/7111111111111111111"
VID_B = "https://www.tiktok.com/@creator/video/7222222222222222222"


class _FakeUser:
    def __init__(self, uid: int) -> None:
        self.id = uid


class _FakeChat:
    def __init__(self, cid: str = "-100123456", ctype: str = "group") -> None:
        self.id = cid
        self.type = ctype


class _FakeMsg:
    def __init__(self, text: str = "", cid: str = "-100123456") -> None:
        self.text = text
        self.chat_id = cid
        self.message_id = 1
        self.reply_text = AsyncMock()


class _FakeCbQ:
    def __init__(self, data: str, uid: int, cid: str = "-100123456") -> None:
        self.data = data
        self.from_user = _FakeUser(uid)
        self.message = _FakeMsg(cid=cid)
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class _FakeUpdate:
    def __init__(
        self,
        uid: int,
        *,
        text: str = "",
        cb: str | None = None,
        cid: str = "-100123456",
        ctype: str = "group",
    ) -> None:
        self.effective_user = _FakeUser(uid)
        self.effective_chat = _FakeChat(cid, ctype)
        if cb is not None:
            self.callback_query = _FakeCbQ(cb, uid, cid)
            self.message = None
            self.effective_message = self.callback_query.message
        else:
            self.callback_query = None
            self.message = _FakeMsg(text=text, cid=cid)
            self.effective_message = self.message


class _FakeCtx:
    def __init__(self, args: list[str] | None = None) -> None:
        self.args = list(args or [])


class _Btn:
    def __init__(self, text: str, callback_data: str) -> None:
        self.text = text
        self.callback_data = callback_data


class _Markup:
    def __init__(self, inline_keyboard: list[list[Any]]) -> None:
        self.inline_keyboard = inline_keyboard


class _FakeEngineClient:
    def __init__(self, send_handler: Any) -> None:
        self.send_handler = send_handler
        self.sent_calls: list[dict[str, Any]] = []

    def send_command(self, cmd: str, **kwargs: Any) -> dict[str, Any]:
        if cmd == "check_session":
            return {"username": "sender_acct", "user_id": "999999"}
        if cmd == "resolve_recipients":
            m = {"1001": "alice", "1002": "bob"}
            return [
                {"user_id": str(u), "unique_id": m.get(str(u), f"u_{u}"), "nick_name": m.get(str(u), f"u_{u}").title()}
                for u in kwargs.get("candidate_uids", [])
            ]
        if cmd == "send_message":
            self.sent_calls.append(dict(kwargs))
            return self.send_handler(kwargs)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    def resolve_recipients(self, candidate_uids: list[str], cookies_path: Any = None) -> list[dict[str, Any]]:
        return self.send_command("resolve_recipients", candidate_uids=candidate_uids)  # type: ignore[return-value]

    def stop(self) -> None:
        pass


def _seed_env(root: Path, *, now: datetime | None = None) -> tuple[Path, Path, dict[str, Any]]:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cookie_p = root / "cookies.json"
    cookie_p.write_text(json.dumps([{"name": "sessionid", "value": "fake"}, {"name": "ttwid", "value": "fake"}]), encoding="utf-8")
    cfg = {
        "cookie_file": str(cookie_p),
        "data_dir": str(data_dir),
        "device_id": "7000000000000001",
        "videos": [VID_A, VID_B],
        "recipients": [
            {"name": "Alice", "username": "alice", "user_id": "1001"},
            {"name": "Bob", "username": "bob", "user_id": "1002"},
        ],
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh"},
        "telegram": {
            "enabled": False,
            "bot_token": "999999999:SYNTHETIC_UNCONF_TEST_TOKEN",
            "chat_id": "-100123456",
            "commands_enabled": True,
            "authorized_users": {
                "owners": [9001],
                "operators": [8001],
                "viewers": [7001],
            },
        },
    }
    cfg_p = root / "config.json"
    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
    os.chmod(cfg_p, 0o600)
    return cfg_p, data_dir, cfg


def _seed_unconfirmed_attempt(
    data_dir: Path,
    attempt_id: str,
    *,
    username: str = "alice",
    uid: str = "1001",
    hours_ago: float = 12.0,
    error_classification: str = "SERVICE_609_ACK_STATUS_3",
    now: datetime | None = None,
) -> AttemptState:
    ref = now or datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
    ts = (ref - timedelta(hours=hours_ago)).isoformat()
    att = AttemptState(
        attempt_id=attempt_id,
        recipient_username=username,
        recipient_name=username.title(),
        recipient_uid=uid,
        sender_account="sender_acct",
        selected_video_url=VID_A,
        canonical_video_id="7111111111111111111",
        started_at=ts,
        finished_at=ts,
        status="UNCONFIRMED",
        phase="MUTATION",
        send_action_reached=True,
        selected_engine="rust_wss",
        terminal_delivery_status="unconfirmed",
        error_message="Service 609 ACK status code nonzero: 3",
        error_classification=error_classification,
    )
    AttemptStore(data_dir).save(att)
    return att


class UnconfirmedManagementTests(unittest.IsolatedAsyncioTestCase):
    async def test_viewer_and_operator_read_only_and_denied_resolution(self) -> None:
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td), now=now)
            _seed_unconfirmed_attempt(data_dir, "att_1", hours_ago=5, now=now)
            _seed_unconfirmed_attempt(data_dir, "att_2", username="bob", uid="1002", hours_ago=40, error_classification="WS_TIMEOUT", now=now)
            _seed_unconfirmed_attempt(data_dir, "att_3", username="bob", uid="1002", hours_ago=96, now=now)

            ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                # Viewer & Operator can inspect list, detail, stats
                for uid in (7001, 8001):
                    u_list = _FakeUpdate(uid, text="/unconfirmed")
                    await ctrl.handle_unconfirmed(u_list, _FakeCtx())
                    txt = u_list.message.reply_text.call_args.args[0]
                    self.assertIn("UNCONFIRMED", txt)
                    self.assertIn("confirmed_not_sent", txt)

                    u_det = _FakeUpdate(uid, text="/unconfirmed att_1")
                    await ctrl.handle_unconfirmed(u_det, _FakeCtx(["att_1"]))
                    dtxt = u_det.message.reply_text.call_args.args[0]
                    self.assertIn("KHÔNG chứng minh chưa gửi", dtxt)

                    u_stats = _FakeUpdate(uid, text="/unconfirmed stats")
                    await ctrl.handle_unconfirmed(u_stats, _FakeCtx(["stats"]))
                    stxt = u_stats.message.reply_text.call_args.args[0]
                    self.assertIn("3", stxt)
                    self.assertIn("SERVICE_609_ACK_STATUS_3", stxt)

                    # Denied on resolve command and every mutating callback
                    u_res = _FakeUpdate(uid, text="/unconfirmed resolve att_1")
                    await ctrl.handle_unconfirmed(u_res, _FakeCtx(["resolve", "att_1"]))
                    self.assertIn("quyền", u_res.message.reply_text.call_args.args[0].lower())

                    for cb_data in (
                        "unconf_reconcile:att_1",
                        "unconf_close_preview:att_1",
                        "unconf_retry_preview:att_1",
                    ):
                        cb_up = _FakeUpdate(uid, cb=cb_data)
                        await ctrl.handle_callback(cb_up, _FakeCtx())
                        self.assertIsNone(UnconfirmedResolutionStore(data_dir).get("att_1"))

            # Verify stats helper buckets
            active = list_active_unconfirmed(data_dir)
            stats = compute_unconfirmed_stats(active, now=now)
            self.assertEqual(stats["total"], 3)
            self.assertEqual(stats["by_age"]["<24h"], 1)
            self.assertEqual(stats["by_age"]["24h-72h"], 1)
            self.assertEqual(stats["by_age"][">72h"], 1)

    async def test_owner_reconcile_verified_not_sent_and_inconclusive(self) -> None:
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td), now=now)
            _seed_unconfirmed_attempt(data_dir, "att_ver", now=now)
            _seed_unconfirmed_attempt(data_dir, "att_ns", now=now)
            _seed_unconfirmed_attempt(data_dir, "att_inc", now=now)

            outcomes = {
                "att_ver": {"outcome": "verified", "evidence": "dm_msg_id=888"},
                "att_ns": {"outcome": "confirmed_not_sent", "evidence": "server_reject_code=10"},
                "att_inc": {"outcome": "inconclusive", "evidence": "no_match_found"},
            }

            async def _recon(_cfg: Any, att: AttemptState) -> dict[str, Any]:
                return outcomes[att.attempt_id]

            ctrl = TelegramControllerV2(
                cfg_p,
                now_provider=lambda: now,
                systemd_adapter=MockSystemdAdapter(),
                unconfirmed_reconciler=_recon,
            )
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                await ctrl.handle_callback(_FakeUpdate(9001, cb="unconf_reconcile:att_ver"), _FakeCtx())
                await ctrl.handle_callback(_FakeUpdate(9001, cb="unconf_reconcile:att_ns"), _FakeCtx())
                await ctrl.handle_callback(_FakeUpdate(9001, cb="unconf_reconcile:att_inc"), _FakeCtx())

            res_store = UnconfirmedResolutionStore(data_dir)
            self.assertEqual(res_store.get("att_ver").disposition, UnconfirmedDisposition.VERIFIED)  # type: ignore[union-attr]
            self.assertIsNotNone(AttemptStore(data_dir).get_manual_verification("att_ver"))
            self.assertEqual(res_store.get("att_ns").disposition, UnconfirmedDisposition.CONFIRMED_NOT_SENT)  # type: ignore[union-attr]
            self.assertIsNone(res_store.get("att_inc"))  # Inconclusive stays UNCONFIRMED
            # Original attempts remain UNCONFIRMED
            for aid in ("att_ver", "att_ns", "att_inc"):
                self.assertEqual(AttemptStore(data_dir).load(aid).status, "UNCONFIRMED")  # type: ignore[union-attr]
            # Audit log written with 0600 permissions
            self.assertEqual(stat.S_IMODE(res_store.audit_path.stat().st_mode), 0o600)
            self.assertEqual(len(res_store.audit_path.read_text(encoding="utf-8").splitlines()), 3)

    async def test_close_without_retry_preserves_original_and_blocks_same_day_resend(self) -> None:
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, cfg = _seed_env(Path(td), now=now)
            _seed_unconfirmed_attempt(data_dir, "att_close", now=now)

            ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                cb_prev = _FakeUpdate(9001, cb="unconf_close_preview:att_close")
                await ctrl.handle_callback(cb_prev, _FakeCtx())
                confirm_cb = cb_prev.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                await ctrl.handle_callback(_FakeUpdate(9001, cb=confirm_cb), _FakeCtx())

            res_store = UnconfirmedResolutionStore(data_dir)
            rec = res_store.get("att_close")
            self.assertIsNotNone(rec)
            self.assertEqual(rec.disposition, UnconfirmedDisposition.MANUALLY_CLOSED_UNKNOWN)  # type: ignore[union-attr]
            self.assertFalse(rec.retry_auth_consumed)  # type: ignore[union-attr]
            # Original attempt permanently preserved as UNCONFIRMED
            self.assertEqual(AttemptStore(data_dir).load("att_close").status, "UNCONFIRMED")  # type: ignore[union-attr]
            # Active unresolved list excludes closed hold
            self.assertEqual(list_active_unconfirmed(data_dir), [])
            # Same-day resend blocked by RustTikTokAdapter._resume_skip_result
            client = _FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "1"})
            ad = RustTikTokAdapter(cfg, video_selector=VideoPool(cfg), now_provider=lambda: now)
            ad._get_engine_client = lambda: client  # type: ignore[method-assign]
            summ = await ad.send_daily_links(target_recipient="alice", force=True, override_unresolved=False)
            self.assertEqual(len(client.sent_calls), 0)
            self.assertEqual(summ.results[0].status, RecipientStatus.SKIPPED)
            self.assertIn("Manually closed (unknown)", str(summ.results[0].error_message))

    async def test_one_time_retry_two_step_token_replay_reconcile_abort_and_no_second_retry(self) -> None:
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, cfg = _seed_env(Path(td), now=now)
            _seed_unconfirmed_attempt(data_dir, "att_orig", now=now)

            # Sub-case 1: pre-dispatch reconciliation finds positive evidence -> aborts retry & marks VERIFIED
            client_abort = _FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "1"})

            def _factory_abort(c: Any, **kw: Any) -> RustTikTokAdapter:
                ad = RustTikTokAdapter(c, video_selector=VideoPool(c), now_provider=lambda: now)
                ad._get_engine_client = lambda: client_abort  # type: ignore[method-assign]
                return ad

            ctrl_abort = TelegramControllerV2(
                cfg_p,
                now_provider=lambda: now,
                sender_factory=_factory_abort,
                systemd_adapter=MockSystemdAdapter(),
                unconfirmed_reconciler=lambda _c, _a: {"outcome": "verified", "evidence": "dm_found_99"},
            )
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                p1 = _FakeUpdate(9001, cb="unconf_retry_preview:att_orig")
                await ctrl_abort.handle_callback(p1, _FakeCtx())
                c1 = p1.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                # Cross-user rejected
                await ctrl_abort.handle_callback(_FakeUpdate(8001, cb=c1), _FakeCtx())
                self.assertEqual(len(client_abort.sent_calls), 0)
                # Owner confirm triggers pre-retry reconcile -> aborts send & marks VERIFIED
                await ctrl_abort.handle_callback(_FakeUpdate(9001, cb=c1), _FakeCtx())
                self.assertEqual(len(client_abort.sent_calls), 0)
                self.assertEqual(UnconfirmedResolutionStore(data_dir).get("att_orig").disposition, UnconfirmedDisposition.VERIFIED)  # type: ignore[union-attr]

        # Sub-case 2: inconclusive -> 1 retry executes, linked to original, replay rejected, 2nd UNCONFIRMED blocks auto/second retry
        with TemporaryDirectory() as td:
            cfg_p, data_dir, cfg = _seed_env(Path(td), now=now)
            _seed_unconfirmed_attempt(data_dir, "att_r1", now=now)
            client_r = _FakeEngineClient(lambda kw: {"status": "UNCONFIRMED", "detail": "WS timeout again"})

            def _factory_r(c: Any, **kw: Any) -> RustTikTokAdapter:
                ad = RustTikTokAdapter(c, video_selector=VideoPool(c), now_provider=lambda: now)
                ad._get_engine_client = lambda: client_r  # type: ignore[method-assign]
                return ad

            ctrl_r = TelegramControllerV2(
                cfg_p,
                now_provider=lambda: now,
                sender_factory=_factory_r,
                systemd_adapter=MockSystemdAdapter(),
                unconfirmed_reconciler=lambda _c, _a: {"outcome": "inconclusive", "evidence": "no_match"},
            )
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                p2 = _FakeUpdate(9001, cb="unconf_retry_preview:att_r1")
                await ctrl_r.handle_callback(p2, _FakeCtx())
                c2 = p2.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                # Valid confirm -> executes EXACTLY 1 retry
                await ctrl_r.handle_callback(_FakeUpdate(9001, cb=c2), _FakeCtx())
                # Replay same token -> rejected
                await ctrl_r.handle_callback(_FakeUpdate(9001, cb=c2), _FakeCtx())
                # New preview on same original attempt -> rejected (retry_auth_consumed=True)
                p3 = _FakeUpdate(9001, cb="unconf_retry_preview:att_r1")
                await ctrl_r.handle_callback(p3, _FakeCtx())
                self.assertIn("đã sử dụng quyền retry", p3.callback_query.answer.call_args.args[0])

            self.assertEqual(len(client_r.sent_calls), 1)
            # Original attempt untouched as UNCONFIRMED
            self.assertEqual(AttemptStore(data_dir).load("att_r1").status, "UNCONFIRMED")  # type: ignore[union-attr]
            rec = UnconfirmedResolutionStore(data_dir).get("att_r1")
            self.assertIsNotNone(rec)
            self.assertTrue(rec.retry_auth_consumed)  # type: ignore[union-attr]
            self.assertIsNotNone(rec.new_attempt_id)  # type: ignore[union-attr]
            # New attempt linked via case_id to original attempt
            new_att = AttemptStore(data_dir).load(rec.new_attempt_id)  # type: ignore[arg-type, union-attr]
            self.assertEqual(new_att.case_id, "att_r1")  # type: ignore[union-attr]
            self.assertEqual(new_att.status, "UNCONFIRMED")  # type: ignore[union-attr]

    async def test_concurrent_runlock_and_corrupt_store_fail_closed(self) -> None:
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td), now=now)
            _seed_unconfirmed_attempt(data_dir, "att_lock", now=now)
            ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())

            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                p_close = _FakeUpdate(9001, cb="unconf_close_preview:att_lock")
                await ctrl.handle_callback(p_close, _FakeCtx())
                c_close = p_close.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

                # Acquire RunLock -> close MUST be refused
                lock = RunLock(data_dir)
                lock.acquire()
                try:
                    cb_busy = _FakeUpdate(9001, cb=c_close)
                    await ctrl.handle_callback(cb_busy, _FakeCtx())
                    self.assertIn("send.lock", cb_busy.callback_query.answer.call_args.args[0])
                    self.assertIsNone(UnconfirmedResolutionStore(data_dir).get("att_lock"))
                finally:
                    lock.release()

            # Corrupt store fails closed across AttemptStore, list_active_unconfirmed, and Telegram UI
            res_store = UnconfirmedResolutionStore(data_dir)
            res_store.path.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(UnconfirmedStoreError):
                res_store.load_all(strict=True)
            with self.assertRaises(HistoryReadError):
                AttemptStore(data_dir).get_unresolved_recipients(strict=True)
            u_err = _FakeUpdate(9001, text="/unconfirmed")
            await ctrl.handle_unconfirmed(u_err, _FakeCtx())
            self.assertIn("Fail-Closed", u_err.message.reply_text.call_args.args[0])
            # Corrupt file is NOT overwritten/truncated
            self.assertEqual(res_store.path.read_text(encoding="utf-8"), "{corrupt")


if __name__ == "__main__":
    unittest.main()
