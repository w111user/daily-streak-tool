"""Comprehensive automated tests for V2.6 Bulk UNCONFIRMED Management (Categories A–F)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Any
import unittest
from unittest.mock import AsyncMock, patch

from daily_streak.live_observer import AttemptState, AttemptStore
from daily_streak.lock import RunLock
from daily_streak.models import RecipientStatus
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.telegram import MockSystemdAdapter, TelegramControllerV2
from daily_streak.unconfirmed_resolution import (
    BulkScope,
    StaleBulkSelectionError,
    UNKNOWN_VIDEO_KEY,
    UnconfirmedDisposition,
    UnconfirmedResolutionStore,
    group_active_unconfirmed_by_video,
    list_active_unconfirmed,
    select_eligible_unconfirmed_for_scope,
)
from daily_streak.video_health import VideoHealthManager, classify_delivery_error
from daily_streak.videos import VideoPool


SHORT_A = "https://vt.tiktok.com/ZSgMXHJB2/"
CANON_A = "7692788440974298375"
VID_B = "https://www.tiktok.com/@creator/video/7222222222222222222"
CANON_B = "7222222222222222222"
VID_C = "https://www.tiktok.com/@creator/video/7333333333333333333"
CANON_C = "7333333333333333333"


class _User:
    def __init__(self, uid: int) -> None:
        self.id = uid


class _Chat:
    def __init__(self, cid: str = "-100123456", ctype: str = "group") -> None:
        self.id = cid
        self.type = ctype


class _Msg:
    def __init__(
        self,
        text: str = "",
        cid: str = "-100123456",
        *,
        message_id: int = 1,
        reply_to_message: Any = None,
    ) -> None:
        self.text = text
        self.chat_id = cid
        self.message_id = message_id
        self.reply_to_message = reply_to_message
        sent_msg = type("_SentPrompt", (), {"message_id": 777})()
        self.reply_text = AsyncMock(return_value=sent_msg)


class _CbQ:
    def __init__(self, data: str, uid: int, cid: str = "-100123456") -> None:
        self.data = data
        self.from_user = _User(uid)
        self.message = _Msg(cid=cid)
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


class _Update:
    def __init__(
        self,
        uid: int,
        *,
        text: str = "",
        cb: str | None = None,
        cid: str = "-100123456",
        ctype: str = "group",
        message_id: int = 1,
        reply_to_message: Any = None,
    ) -> None:
        self.effective_user = _User(uid)
        self.effective_chat = _Chat(cid, ctype)
        if cb is not None:
            self.callback_query = _CbQ(cb, uid, cid)
            self.message = None
            self.effective_message = self.callback_query.message
        else:
            self.callback_query = None
            self.message = _Msg(text=text, cid=cid, message_id=message_id, reply_to_message=reply_to_message)
            self.effective_message = self.message


class _Ctx:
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
            m = {"1001": "alice", "1002": "bob", "1003": "carol"}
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


def _seed_env(root: Path) -> tuple[Path, Path, dict[str, Any]]:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cookie_p = root / "cookies.json"
    cookie_p.write_text(json.dumps([{"name": "sessionid", "value": "fake"}, {"name": "ttwid", "value": "fake"}]), encoding="utf-8")
    cfg = {
        "cookie_file": str(cookie_p),
        "data_dir": str(data_dir),
        "device_id": "7000000000000001",
        "videos": [VID_B, VID_C],
        "recipients": [
            {"name": "Alice", "username": "alice", "user_id": "1001"},
            {"name": "Bob", "username": "bob", "user_id": "1002"},
            {"name": "Carol", "username": "carol", "user_id": "1003"},
        ],
        "schedule": {"time": "00:00", "timezone": "Asia/Ho_Chi_Minh"},
        "telegram": {
            "enabled": False,
            "bot_token": "999999999:SYNTHETIC_BULK_TOKEN",
            "chat_id": "-100123456",
            "commands_enabled": True,
            "authorized_users": {"owners": [9001], "operators": [8001], "viewers": [7001]},
        },
    }
    cfg_p = root / "config.json"
    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
    os.chmod(cfg_p, 0o600)
    return cfg_p, data_dir, cfg


def _seed_attempt(
    data_dir: Path,
    attempt_id: str,
    *,
    username: str = "alice",
    uid: str = "1001",
    video_url: str | None = SHORT_A,
    canonical_video_id: str | None = CANON_A,
    status: str = "UNCONFIRMED",
    terminal_status: str = "unconfirmed",
    minutes_ago: int = 10,
    now: datetime | None = None,
) -> AttemptState:
    ref = now or datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
    ts = (ref - timedelta(minutes=minutes_ago)).isoformat()
    att = AttemptState(
        attempt_id=attempt_id,
        recipient_username=username,
        recipient_name=username.title(),
        recipient_uid=uid,
        sender_account="sender_acct",
        selected_video_url=video_url or "",
        canonical_video_id=canonical_video_id or "",
        started_at=ts,
        finished_at=ts,
        status=status,
        phase="MUTATION",
        send_action_reached=(status != "CONFIRMED_NOT_SENT"),
        selected_engine="rust_wss",
        terminal_delivery_status=terminal_status,
        error_message="Service 609 ACK status code nonzero: 3" if status == "UNCONFIRMED" else status,
        error_classification="SERVICE_609_ACK_STATUS_3" if status == "UNCONFIRMED" else status,
    )
    AttemptStore(data_dir).save(att)
    return att


def _seed_multi_page_dataset(data_dir: Path, now: datetime) -> None:
    """Seed 12 active UNCONFIRMED across 3 pages + 2 resolved/excluded records."""
    vh = VideoHealthManager(data_dir, now_provider=lambda: now)
    c609 = classify_delivery_error("Service 609 ACK status code nonzero: 3", delivery_status="unconfirmed", send_action_reached=True)
    vh.record_failure(CANON_A, SHORT_A, c609, recipient_uid="1001")

    # 6 for Video A (mix of canonical ID and short URL only!)
    for i in range(4):
        _seed_attempt(data_dir, f"a_{i}", username="alice", uid="1001", video_url=SHORT_A, canonical_video_id=CANON_A, minutes_ago=i + 1, now=now)
    for i in range(4, 6):
        _seed_attempt(data_dir, f"a_{i}", username="bob", uid="1002", video_url=SHORT_A, canonical_video_id="", minutes_ago=i + 1, now=now)
    # 3 for Video B
    for i in range(3):
        _seed_attempt(data_dir, f"b_{i}", username="bob", uid="1002", video_url=VID_B, canonical_video_id=CANON_B, minutes_ago=20 + i, now=now)
    # 2 for Video C
    for i in range(2):
        _seed_attempt(data_dir, f"c_{i}", username="carol", uid="1003", video_url=VID_C, canonical_video_id=CANON_C, minutes_ago=30 + i, now=now)
    # 1 Unknown video
    _seed_attempt(data_dir, "u_0", username="alice", uid="1001", video_url="", canonical_video_id="", minutes_ago=40, now=now)
    # Excluded records: VERIFIED, CONFIRMED_NOT_SENT, and previously closed UNCONFIRMED
    _seed_attempt(data_dir, "v_0", status="VERIFIED", terminal_status="verified", video_url=VID_B, canonical_video_id=CANON_B, now=now)
    _seed_attempt(data_dir, "ns_0", status="CONFIRMED_NOT_SENT", terminal_status="confirmed_not_sent", video_url=VID_C, canonical_video_id=CANON_C, now=now)
    closed_att = _seed_attempt(data_dir, "closed_0", video_url=VID_B, canonical_video_id=CANON_B, now=now)
    UnconfirmedResolutionStore(data_dir, now_provider=lambda: now).close_without_retry(closed_att, actor_id=9001, logical_date="2026-12-20")


class BulkUnconfirmedManagementTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_b_grouping_and_all_scope_across_all_pages(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td))
            _seed_multi_page_dataset(data_dir, now)

            groups = group_active_unconfirmed_by_video(data_dir)
            by_key = {g.group_key: len(g.attempt_ids) for g in groups}
            # Short URL + canonical ID merged into CANON_A (6); B (3), C (2), Unknown (1) separate
            self.assertEqual(by_key, {CANON_A: 6, CANON_B: 3, CANON_C: 2, UNKNOWN_VIDEO_KEY: 1})
            self.assertEqual(groups[-1].group_key, UNKNOWN_VIDEO_KEY)

            # ALL scope selects all 12 active across all pages, excluding VERIFIED/CONFIRMED_NOT_SENT/closed
            all_atts, all_ids = select_eligible_unconfirmed_for_scope(data_dir, scope=BulkScope.ALL)
            self.assertEqual(len(all_atts), 12)
            self.assertEqual(len(all_ids), 12)
            for excluded in ("v_0", "ns_0", "closed_0"):
                self.assertNotIn(excluded, all_ids)

            # Check /unconfirmed ALL preview text reflects dynamic total 12 and all groups
            ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                txt, markup = await ctrl.router.render_unconfirmed_all_preview(token="tok123", role=ctrl.auth_manager.get_role(9001, "-100123456"))
                self.assertIn("Total affected attempts:* `12`", txt)
                self.assertIn(CANON_A, txt)
                self.assertIn("Unknown video", txt)
                all_btns = [b.callback_data for r in markup.inline_keyboard for b in r]
                self.assertNotIn("retry", " ".join(all_btns).lower())

                # Viewer/Operator see read-only preview without CONTINUE button
                _, v_markup = await ctrl.router.render_unconfirmed_all_preview(token=None, role=ctrl.auth_manager.get_role(7001, "-100123456"))
                v_btns = [b.callback_data for r in v_markup.inline_keyboard for b in r]
                self.assertFalse(any("continue" in b for b in v_btns))

    async def test_c_confirmation_binding_expiry_stale_and_phrase_rejection(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td))
            _seed_multi_page_dataset(data_dir, now)
            ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())

            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                # 1. Viewer & Operator cannot start or confirm bulk group close/reconcile
                for uid in (7001, 8001):
                    await ctrl.handle_callback(_Update(uid, cb=f"unconf_grp_close_preview:{CANON_B}"), _Ctx())
                    await ctrl.handle_callback(_Update(uid, cb=f"unconf_grp_reconcile_preview:{CANON_B}"), _Ctx())
                self.assertEqual(len(list_active_unconfirmed(data_dir)), 12)

                # 2. Owner previews ALL -> CONTINUE -> CLOSE ALL phrase
                p = _Update(9001, cb="unconf_all_preview")
                await ctrl.handle_callback(p, _Ctx())
                cont_cb = p.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                self.assertTrue(cont_cb.startswith("unconf_all_continue:"))

                # Cross-user and cross-chat cannot use Owner token
                await ctrl.handle_callback(_Update(8001, cb=cont_cb), _Ctx())
                await ctrl.handle_callback(_Update(9001, cb=cont_cb, cid="-999999"), _Ctx())

                # Wrong action cannot reuse token
                tok = cont_cb.split(":", 1)[1]
                await ctrl.handle_callback(_Update(9001, cb=f"unconf_all_reconcile_confirm:{tok}"), _Ctx())
                self.assertIn(tok, ctrl._confirmations)

                # Valid CONTINUE -> ensure NO bulk retry option exists
                u_cont = _Update(9001, cb=cont_cb)
                await ctrl.handle_callback(u_cont, _Ctx())
                act_btns = [b.callback_data for r in u_cont.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in r]
                self.assertEqual(len(act_btns), 3)
                self.assertFalse(any("retry" in b.lower() for b in act_btns))
                phrase_cb = [b for b in act_btns if b.startswith("unconf_all_close_phrase:")][0]

                # Click CLOSE WITHOUT RETRY — ALL -> sends ForceReply prompt bound to msg_id=777 + explicit CANCEL button
                u_ph = _Update(9001, cb=phrase_cb)
                await ctrl.handle_callback(u_ph, _Ctx())
                self.assertIn("CLOSE ALL 12", u_ph.callback_query.edit_message_text.call_args.args[0])
                final_markup = u_ph.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
                self.assertTrue(
                    any("unconf_all_cancel:" in b.callback_data for r in final_markup.inline_keyboard for b in r)
                )
                prompt_msg = u_ph.callback_query.message.reply_text.return_value
                fr_kw = u_ph.callback_query.message.reply_text.call_args.kwargs
                self.assertIsNotNone(fr_kw.get("reply_markup"))  # ForceReply enabled

                # Non-reply plain text "CLOSE ALL 12" -> guidance message (not silently ignored!)
                u_noreply = _Update(9001, text="CLOSE ALL 12")
                await ctrl.handle_bulk_close_all_phrase(u_noreply, _Ctx())
                self.assertIn("reply directly", u_noreply.message.reply_text.call_args.args[0].lower())
                self.assertEqual(len(list_active_unconfirmed(data_dir)), 12)

                # Wrong phrase replying to exact prompt rejected without closing anything
                u_bad = _Update(9001, text="CLOSE ALL 5", reply_to_message=prompt_msg)
                await ctrl.handle_bulk_close_all_phrase(u_bad, _Ctx())
                self.assertIn("Invalid confirmation phrase", u_bad.message.reply_text.call_args.args[0])
                self.assertIn("Expected: CLOSE ALL 12", u_bad.message.reply_text.call_args.args[0])
                self.assertEqual(len(list_active_unconfirmed(data_dir)), 12)

                # Dataset mutation invalidates confirmation!
                _seed_attempt(data_dir, "extra_99", video_url=VID_B, canonical_video_id=CANON_B, now=now)
                u_stale = _Update(9001, text="CLOSE ALL 12", reply_to_message=prompt_msg)
                await ctrl.handle_bulk_close_all_phrase(u_stale, _Ctx())
                self.assertIn("thay đổi", u_stale.message.reply_text.call_args.args[0])
                self.assertEqual(len(list_active_unconfirmed(data_dir)), 13)

                # Expired token rejected
                exp_conf = ctrl.confirmation_manager.create(
                    "unconfirmed_group_close",
                    9001,
                    "-100123456",
                    target=CANON_C,
                    ttl_seconds=0.01,
                    metadata={"scope": "VIDEO_GROUP", "video_key": CANON_C, "attempt_ids": ["c_0", "c_1"]},
                )
                time.sleep(0.05)
                cb_exp = _Update(9001, cb=f"unconf_grp_close_confirm:{exp_conf.token}")
                await ctrl.handle_callback(cb_exp, _Ctx())
                self.assertEqual(len(list_active_unconfirmed(data_dir)), 13)

    async def test_d_bulk_close_preserves_history_partial_failure_runlock_and_audit(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td))
            _seed_multi_page_dataset(data_dir, now)
            res_store = UnconfirmedResolutionStore(data_dir, now_provider=lambda: now)

            # Partial failure test: b_1 throws error, b_0 and b_2 still close cleanly
            def _hook(aid: str) -> None:
                if aid == "b_1":
                    raise RuntimeError("disk hiccup simulated")

            report = res_store.bulk_close_without_retry(
                ["b_0", "b_1", "b_2"],
                actor_id=9001,
                chat_id="-100123456",
                scope=BulkScope.VIDEO_GROUP,
                canonical_video_id=CANON_B,
                logical_date="2026-12-21",
                operation_id="op_partial_1",
                per_attempt_hook=_hook,
            )
            self.assertEqual((report.requested, report.closed, report.failed), (3, 2, 1))
            self.assertEqual(res_store.get("b_0").disposition, UnconfirmedDisposition.MANUALLY_CLOSED_UNKNOWN)  # type: ignore[union-attr]
            self.assertFalse(res_store.get("b_0").retry_auth_consumed)  # type: ignore[union-attr]
            self.assertIsNone(res_store.get("b_1"))  # Failed record untouched
            # Original UNCONFIRMED attempt files preserved permanently
            for aid in ("b_0", "b_1", "b_2"):
                self.assertEqual(AttemptStore(data_dir).load(aid).status, "UNCONFIRMED")  # type: ignore[union-attr]

            # Stale selection raises before modifying anything
            with self.assertRaises(StaleBulkSelectionError):
                res_store.bulk_close_without_retry(
                    ["b_0", "b_1", "b_2"],
                    actor_id=9001,
                    chat_id="-100123456",
                    scope=BulkScope.VIDEO_GROUP,
                    canonical_video_id=CANON_B,
                    logical_date="2026-12-21",
                    operation_id="op_stale",
                )

            # RunLock blocks controller bulk close
            ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                p = _Update(9001, cb=f"unconf_grp_close_preview:{CANON_C}")
                await ctrl.handle_callback(p, _Ctx())
                c_cb = p.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                lk = RunLock(data_dir)
                lk.acquire()
                try:
                    cb_busy = _Update(9001, cb=c_cb)
                    await ctrl.handle_callback(cb_busy, _Ctx())
                    self.assertIsNone(res_store.get("c_0"))
                finally:
                    lk.release()

            # Bulk audit record exists and captures operation_id, scope, counts, closed/failed
            audit_lines = [json.loads(line) for line in res_store.audit_path.read_text(encoding="utf-8").splitlines()]
            bulk_events = [e for e in audit_lines if e.get("event_type") == "bulk_unconfirmed_operation"]
            self.assertGreaterEqual(len(bulk_events), 1)
            self.assertEqual(bulk_events[0]["operation_id"], "op_partial_1")
            self.assertEqual(bulk_events[0]["closed_attempt_ids"], ["b_0", "b_2"])
            self.assertEqual(bulk_events[0]["failed_attempts"][0]["attempt_id"], "b_1")

    async def test_e_bulk_reconcile_outcomes_and_no_auto_retry(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td))
            _seed_attempt(data_dir, "r_ver", video_url=VID_B, canonical_video_id=CANON_B, now=now)
            _seed_attempt(data_dir, "r_ns", video_url=VID_B, canonical_video_id=CANON_B, now=now)
            _seed_attempt(data_dir, "r_amb", video_url=VID_B, canonical_video_id=CANON_B, now=now)

            outcomes = {
                "r_ver": {"outcome": "verified", "evidence": "dm_id=77"},
                "r_ns": {"outcome": "confirmed_not_sent", "evidence": "reject=9"},
                "r_amb": {"outcome": "inconclusive", "evidence": "missing_dm"},
            }
            ctrl = TelegramControllerV2(
                cfg_p,
                now_provider=lambda: now,
                systemd_adapter=MockSystemdAdapter(),
                unconfirmed_reconciler=lambda _c, att: outcomes[att.attempt_id],
            )
            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                p = _Update(9001, cb=f"unconf_grp_reconcile_preview:{CANON_B}")
                await ctrl.handle_callback(p, _Ctx())
                c_cb = p.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                u_ok = _Update(9001, cb=c_cb)
                await ctrl.handle_callback(u_ok, _Ctx())
                txt = u_ok.callback_query.edit_message_text.call_args.args[0]
                self.assertIn("Checked:* `3`", txt)
                self.assertIn("Verified delivered:* `1`", txt)
                self.assertIn("Verified not sent:* `1`", txt)
                self.assertIn("Still ambiguous:* `1`", txt)
                self.assertIn("No automatic retry performed.", txt)

            rs = UnconfirmedResolutionStore(data_dir)
            self.assertEqual(rs.get("r_ver").disposition, UnconfirmedDisposition.VERIFIED)  # type: ignore[union-attr]
            self.assertEqual(rs.get("r_ns").disposition, UnconfirmedDisposition.CONFIRMED_NOT_SENT)  # type: ignore[union-attr]
            self.assertIsNone(rs.get("r_amb"))

    async def test_f_bulk_close_does_not_affect_unrelated_sender_delivery(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            _, data_dir, cfg = _seed_env(Path(td))
            _seed_attempt(data_dir, "a_only", username="alice", uid="1001", video_url=SHORT_A, canonical_video_id=CANON_A, now=now)
            UnconfirmedResolutionStore(data_dir, now_provider=lambda: now).bulk_close_without_retry(
                ["a_only"],
                actor_id=9001,
                chat_id="-100123456",
                scope=BulkScope.VIDEO_GROUP,
                canonical_video_id=CANON_A,
                logical_date="2026-12-21",
                operation_id="op_sender_check",
            )
            # Alice is blocked from same-day resend, while unrelated Bob & Carol send normally!
            client = _FakeEngineClient(lambda kw: {"status": "VERIFIED", "server_message_id": "888"})
            ad = RustTikTokAdapter(cfg, video_selector=VideoPool(cfg), now_provider=lambda: now)
            ad._get_engine_client = lambda: client  # type: ignore[method-assign]
            summ = await ad.send_daily_links(force=False, override_unresolved=False)
            sent_targets = [c["target_username"] for c in client.sent_calls]
            self.assertEqual(sent_targets, ["bob", "carol"])
            by_user = {r.username: r.status for r in summ.results}
            self.assertEqual(by_user["alice"], RecipientStatus.SKIPPED)
            self.assertEqual(by_user["bob"], RecipientStatus.SUCCESS)
            self.assertEqual(by_user["carol"], RecipientStatus.SUCCESS)

    async def test_hotfix_all_cancel_paths_and_stale_isolation(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as td:
            cfg_p, data_dir, _ = _seed_env(Path(td))
            _seed_multi_page_dataset(data_dir, now)
            ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())

            with (
                patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
            ):
                # Snapshot resolution store before all cancel paths (seeded by closed_0 fixture)
                res_path = UnconfirmedResolutionStore(data_dir).path
                res_before = res_path.read_bytes() if res_path.exists() else None
                # 1. Cancel ALL preview clears buttons and token
                p = _Update(9001, cb="unconf_all_preview")
                await ctrl.handle_callback(p, _Ctx())
                cancel_prev = p.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
                prev_tok = cancel_prev.split(":", 1)[1]

                # Cross-user and cross-chat cancel MUST fail without removing Owner token
                await ctrl.handle_callback(_Update(8001, cb=cancel_prev), _Ctx())
                await ctrl.handle_callback(_Update(9001, cb=cancel_prev, cid="-999999"), _Ctx())
                self.assertIn(prev_tok, ctrl._confirmations)

                # Valid Owner cancel
                c_up = _Update(9001, cb=cancel_prev)
                await ctrl.handle_callback(c_up, _Ctx())
                self.assertNotIn(prev_tok, ctrl._confirmations)
                self.assertIn("CANCELLED", c_up.callback_query.edit_message_text.call_args.args[0])
                self.assertIsNone(c_up.callback_query.edit_message_text.call_args.kwargs.get("reply_markup"))

                # Duplicate cancel is harmless and returns CANCELLED with cleared buttons
                c_dup = _Update(9001, cb=cancel_prev)
                await ctrl.handle_callback(c_dup, _Ctx())
                self.assertIn("CANCELLED", c_dup.callback_query.edit_message_text.call_args.args[0])

                # 2. Cancel ALL action selection
                p2 = _Update(9001, cb="unconf_all_preview")
                await ctrl.handle_callback(p2, _Ctx())
                cont2 = p2.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                u_cont2 = _Update(9001, cb=cont2)
                await ctrl.handle_callback(u_cont2, _Ctx())
                cancel_act = u_cont2.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[2][0].callback_data
                u_ca = _Update(9001, cb=cancel_act)
                await ctrl.handle_callback(u_ca, _Ctx())
                self.assertIn("CANCELLED", u_ca.callback_query.edit_message_text.call_args.args[0])

                # 3. Cancel video-group confirmation + expired cancel
                pg = _Update(9001, cb=f"unconf_grp_close_preview:{CANON_B}")
                await ctrl.handle_callback(pg, _Ctx())
                cancel_g = pg.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][1].callback_data
                u_cg = _Update(9001, cb=cancel_g)
                await ctrl.handle_callback(u_cg, _Ctx())
                self.assertIn("CANCELLED", u_cg.callback_query.edit_message_text.call_args.args[0])

                # 4. Stale cancel button must NOT affect a newer confirmation
                p_old = _Update(9001, cb="unconf_all_preview")
                await ctrl.handle_callback(p_old, _Ctx())
                stale_cancel = p_old.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
                p_new = _Update(9001, cb="unconf_all_preview")
                await ctrl.handle_callback(p_new, _Ctx())
                new_cont = p_new.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                new_tok = new_cont.split(":", 1)[1]
                await ctrl.handle_callback(_Update(9001, cb=stale_cancel), _Ctx())
                self.assertIn(new_tok, ctrl._confirmations)

                # Zero mutations across all cancel paths
                self.assertEqual(len(list_active_unconfirmed(data_dir)), 12)
                res_after = res_path.read_bytes() if res_path.exists() else None
                self.assertEqual(res_after, res_before)

    async def test_hotfix_e2e_forcereply_group_and_private_and_guards(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        for chat_label, chat_id, chat_type in [("group", "-100123456", "group"), ("private", "9001", "private")]:
            with self.subTest(chat=chat_label), TemporaryDirectory() as td:
                cfg_p, data_dir, cfg = _seed_env(Path(td))
                if chat_type == "private":
                    cfg["telegram"]["chat_id"] = "9001"
                    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
                _seed_multi_page_dataset(data_dir, now)
                ctrl = TelegramControllerV2(cfg_p, now_provider=lambda: now, systemd_adapter=MockSystemdAdapter())

                with (
                    patch("daily_streak.telegram.keyboards.InlineKeyboardButton", _Btn),
                    patch("daily_streak.telegram.keyboards.InlineKeyboardMarkup", _Markup),
                ):
                    # Flow 1: preview -> continue -> final prompt -> CANCEL -> reply rejected
                    p1 = _Update(9001, cb="unconf_all_preview", cid=chat_id, ctype=chat_type)
                    await ctrl.handle_callback(p1, _Ctx())
                    c1 = p1.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                    uc1 = _Update(9001, cb=c1, cid=chat_id, ctype=chat_type)
                    await ctrl.handle_callback(uc1, _Ctx())
                    ph1 = uc1.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
                    uph1 = _Update(9001, cb=ph1, cid=chat_id, ctype=chat_type)
                    await ctrl.handle_callback(uph1, _Ctx())
                    prompt1 = uph1.callback_query.message.reply_text.return_value
                    cancel_final = uph1.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

                    # Cancel final confirmation
                    u_cf = _Update(9001, cb=cancel_final, cid=chat_id, ctype=chat_type)
                    await ctrl.handle_callback(u_cf, _Ctx())
                    self.assertIn("CANCELLED", u_cf.callback_query.edit_message_text.call_args.args[0])

                    # Reply to cancelled prompt MUST be rejected with explicit feedback
                    u_late = _Update(9001, text="CLOSE ALL 12", cid=chat_id, ctype=chat_type, reply_to_message=prompt1)
                    await ctrl.handle_bulk_close_all_phrase(u_late, _Ctx())
                    self.assertIn("already cancelled", u_late.message.reply_text.call_args.args[0].lower())
                    self.assertEqual(len(list_active_unconfirmed(data_dir)), 12)

                    # Ordinary unrelated text is silently ignored
                    u_chat = _Update(9001, text="hello team", cid=chat_id, ctype=chat_type)
                    await ctrl.handle_bulk_close_all_phrase(u_chat, _Ctx())
                    u_chat.message.reply_text.assert_not_called()

                    # Flow 2: fresh preview -> continue -> final prompt -> auth/chat guards -> valid ForceReply succeeds ONCE -> replay rejected
                    p2 = _Update(9001, cb="unconf_all_preview", cid=chat_id, ctype=chat_type)
                    await ctrl.handle_callback(p2, _Ctx())
                    c2 = p2.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                    uc2 = _Update(9001, cb=c2, cid=chat_id, ctype=chat_type)
                    await ctrl.handle_callback(uc2, _Ctx())
                    ph2 = uc2.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
                    uph2 = _Update(9001, cb=ph2, cid=chat_id, ctype=chat_type)
                    await ctrl.handle_callback(uph2, _Ctx())
                    prompt2 = uph2.callback_query.message.reply_text.return_value

                    # Unauthorized user replying to Owner's prompt rejected; Owner token preserved
                    u_unauth = _Update(7001, text="CLOSE ALL 12", cid=chat_id, ctype=chat_type, reply_to_message=prompt2)
                    await ctrl.handle_bulk_close_all_phrase(u_unauth, _Ctx())
                    self.assertIn("not authorized", u_unauth.message.reply_text.call_args.args[0].lower())
                    self.assertEqual(len(list_active_unconfirmed(data_dir)), 12)

                    # Different chat replying to Owner's prompt rejected
                    u_xchat = _Update(9001, text="CLOSE ALL 12", cid="-999888", ctype="group", reply_to_message=prompt2)
                    await ctrl.handle_bulk_close_all_phrase(u_xchat, _Ctx())
                    self.assertIn("not authorized", u_xchat.message.reply_text.call_args.args[0].lower())
                    self.assertEqual(len(list_active_unconfirmed(data_dir)), 12)

                    # Valid ForceReply succeeds once and returns BULK CLOSE SUMMARY
                    u_ok = _Update(9001, text="CLOSE ALL 12", cid=chat_id, ctype=chat_type, reply_to_message=prompt2)
                    await ctrl.handle_bulk_close_all_phrase(u_ok, _Ctx())
                    summary = u_ok.message.reply_text.call_args.args[0]
                    self.assertIn("BULK CLOSE SUMMARY", summary)
                    self.assertIn("Closed:* `12`", summary)
                    self.assertEqual(len(list_active_unconfirmed(data_dir)), 0)

                    # Replayed phrase / duplicate update rejected cleanly
                    u_rep = _Update(9001, text="CLOSE ALL 12", cid=chat_id, ctype=chat_type, reply_to_message=prompt2)
                    await ctrl.handle_bulk_close_all_phrase(u_rep, _Ctx())
                    self.assertIn("expired", u_rep.message.reply_text.call_args.args[0].lower())

                    # Existing commands still work
                    u_stats = _Update(9001, text="/unconfirmed stats", cid=chat_id, ctype=chat_type)
                    await ctrl.handle_unconfirmed(u_stats, _Ctx(["stats"]))
                    self.assertIn("0", u_stats.message.reply_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
