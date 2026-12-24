"""Regression tests for truthful ALL-SKIPPED reporting, SkipReason, and /run_details."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock

from daily_streak.history import RunHistoryStore
from daily_streak.models import (
    DeliveryStatus,
    RecipientResult,
    RecipientStatus,
    RunOutcome,
    RunSummary,
    SkipReason,
    classify_skip_reason,
)
from daily_streak.notifications import (
    format_batch_completion_message,
    format_manual_run_notification,
)
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.state import DailyStateStore
from daily_streak.telegram.controller import TelegramControllerV2
from daily_streak.unconfirmed_resolution import UnconfirmedResolutionStore
from daily_streak.video_health import (
    DeliveryErrorCategory,
    ErrorClassification,
    VideoHealthManager,
    resolve_canonical_video_id,
)


def _skipped(username: str, reason: SkipReason | None = None, msg: str = "") -> RecipientResult:
    return RecipientResult(
        recipient_name=username,
        username=username,
        status=RecipientStatus.SKIPPED,
        delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
        attempts=0,
        error_message=msg,
        skip_reason=reason.value if reason else None,
    )


def _success(username: str) -> RecipientResult:
    return RecipientResult(
        recipient_name=username,
        username=username,
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED,
        attempts=1,
        selected_video="https://vt.tiktok.com/ZSCaGfTRS/",
        send_action_reached=True,
    )


def _failed(username: str) -> RecipientResult:
    return RecipientResult(
        recipient_name=username,
        username=username,
        status=RecipientStatus.FAILED,
        delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
        attempts=1,
        error_message="boom",
    )


def _unconfirmed(username: str) -> RecipientResult:
    return RecipientResult(
        recipient_name=username,
        username=username,
        status=RecipientStatus.UNCONFIRMED,
        delivery_status=DeliveryStatus.UNCONFIRMED,
        attempts=1,
        error_message="ambiguous",
        send_action_reached=True,
    )


class RunOutcomeReportingTests(unittest.TestCase):
    def test_case1_all_19_success(self) -> None:
        s = RunSummary(operation_id="run_c1")
        for i in range(19):
            s.add_result(_success(f"u{i}"))
        self.assertEqual(s.outcome, RunOutcome.DELIVERED)
        msg = format_manual_run_notification(s)
        self.assertIn("Hoàn tất lượt gửi", msg)
        self.assertIn("Thành công: `19`", msg)
        self.assertIn("Bỏ qua: `0`", msg)
        self.assertNotIn("không có người nhận nào được gửi", msg)

    def test_case2_mixed_success_and_skipped(self) -> None:
        s = RunSummary(operation_id="run_c2")
        for i in range(4):
            s.add_result(_success(f"ok{i}"))
        for i in range(15):
            s.add_result(_skipped(f"sk{i}", SkipReason.ALREADY_SENT_TODAY))
        self.assertEqual(s.outcome, RunOutcome.DELIVERED)
        msg = format_manual_run_notification(s)
        self.assertIn("Hoàn tất lượt gửi", msg)
        self.assertIn("Thành công: `4`", msg)
        self.assertIn("Bỏ qua: `15`", msg)
        self.assertIn("Đã gửi trong ngày: `15`", msg)
        self.assertIn("/run-details run_c2", msg)

    def test_case3_all_19_skipped_no_delivery(self) -> None:
        s = RunSummary(operation_id="run_c3")
        for i in range(4):
            s.add_result(_skipped(f"done{i}", SkipReason.ALREADY_SENT_TODAY, "Already sent successfully on 2026-12-22"))
        for i in range(15):
            s.add_result(_skipped(f"closed{i}", SkipReason.MANUALLY_CLOSED_UNKNOWN, "Manually closed (unknown) for cycle 2026-12-22"))
        self.assertEqual(s.outcome, RunOutcome.ALL_SKIPPED_NO_DELIVERY)
        self.assertEqual(
            s.skip_reason_counts(),
            {"already_sent_today": 4, "manually_closed_unknown": 15},
        )
        msg = format_manual_run_notification(s)
        self.assertIn("không có người nhận nào được gửi", msg)
        self.assertNotIn("Hoàn tất lượt gửi TikTok thủ công", msg)
        self.assertIn("Thành công: `0`", msg)
        self.assertIn("Thất bại: `0`", msg)
        self.assertIn("Chưa xác nhận: `0`", msg)
        self.assertIn("Bỏ qua: `19`", msg)
        self.assertIn("Đã gửi trong ngày: `4`", msg)
        self.assertIn("Đã đóng thủ công chưa rõ kết quả: `15`", msg)
        self.assertIn("Không có tin nhắn nào được gửi trong lượt này.", msg)
        self.assertIn("/run-details run_c3", msg)

        batch_msg = format_batch_completion_message(s)
        self.assertIn("NO DELIVERY", batch_msg)
        self.assertIn("Already sent today: 4", batch_msg)
        self.assertIn("Manually closed (unknown): 15", batch_msg)
        self.assertIn("Operation ID: run_c3", batch_msg)

    def test_case4_some_failed_remaining_skipped(self) -> None:
        s = RunSummary(operation_id="run_c4")
        s.add_result(_failed("f1"))
        s.add_result(_skipped("s1", SkipReason.ALREADY_SENT_TODAY))
        self.assertEqual(s.outcome, RunOutcome.ERROR)
        msg = format_manual_run_notification(s)
        self.assertIn("gặp lỗi", msg)
        self.assertIn("Thất bại: `1`", msg)
        self.assertIn("Bỏ qua: `1`", msg)

    def test_case5_some_unconfirmed_remaining_skipped(self) -> None:
        s = RunSummary(operation_id="run_c5")
        s.add_result(_unconfirmed("u1"))
        s.add_result(_skipped("s1", SkipReason.MANUALLY_CLOSED_UNKNOWN))
        self.assertEqual(s.outcome, RunOutcome.ERROR)
        msg = format_manual_run_notification(s)
        self.assertIn("gặp lỗi", msg)
        self.assertIn("Chưa xác nhận: `1`", msg)
        self.assertIn("Bỏ qua: `1`", msg)

    def test_case6_all_recipients_ineligible_and_empty(self) -> None:
        empty = RunSummary(operation_id="run_empty")
        self.assertEqual(empty.outcome, RunOutcome.NO_ELIGIBLE_RECIPIENTS)
        self.assertIn("NO\\_ELIGIBLE\\_RECIPIENTS", format_manual_run_notification(empty))
        self.assertIn("NO_ELIGIBLE_RECIPIENTS", format_batch_completion_message(empty))

        inel = RunSummary(operation_id="run_inel")
        inel.add_result(_skipped("x1", SkipReason.NOT_ELIGIBLE, "Recipient disabled"))
        self.assertEqual(inel.outcome, RunOutcome.NO_ELIGIBLE_RECIPIENTS)
        msg = format_manual_run_notification(inel)
        self.assertIn("NO\\_ELIGIBLE\\_RECIPIENTS", msg)
        self.assertIn("Không đủ điều kiện: `1`", msg)

    def test_case7_unknown_skip_reasons(self) -> None:
        s = RunSummary(operation_id="run_unk")
        s.add_result(_skipped("u1", None, "weird undocumented skip"))
        s.add_result(_skipped("u2", None, "another mystery"))
        self.assertEqual(s.outcome, RunOutcome.ALL_SKIPPED_NO_DELIVERY)
        self.assertEqual(s.skip_reason_counts(), {"unknown": 2})
        msg = format_manual_run_notification(s)
        self.assertIn("Không xác định: `2`", msg)

    def test_case8_sender_setup_error(self) -> None:
        s = RunSummary(operation_id="run_err", setup_error="No healthy videos remaining")
        self.assertEqual(s.outcome, RunOutcome.ERROR)
        msg = format_manual_run_notification(s)
        self.assertIn("Lỗi khởi chạy", msg)
        self.assertIn("No healthy videos remaining", msg)
        self.assertIn("batch finished with errors", format_batch_completion_message(s))

    def test_retry_rejected_escapes_underscores(self) -> None:
        s = RunSummary(setup_error="RETRY_REJECTED: Recipient is not eligible")
        msg = format_manual_run_notification(s, target_recipient="alice_1")
        self.assertIn("@alice\\_1", msg)

    def test_classify_skip_reason_fallback_from_legacy_message(self) -> None:
        self.assertEqual(
            classify_skip_reason({"error_message": "Already sent successfully on 2026-12-22; use force=True"}),
            SkipReason.ALREADY_SENT_TODAY,
        )
        self.assertEqual(
            classify_skip_reason({"error_message": "Manually closed (unknown) for cycle 2026-12-22;"}),
            SkipReason.MANUALLY_CLOSED_UNKNOWN,
        )
        self.assertEqual(
            classify_skip_reason({"error_message": "Prior submission for @x is unresolved (UNCONFIRMED)"}),
            SkipReason.UNRESOLVED_HOLD,
        )


class HistoryAndAdapterSkipTests(unittest.TestCase):
    def test_history_persists_and_finds_operation_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RunHistoryStore(Path(td))
            s = RunSummary(operation_id="run_lookup_1")
            s.add_result(_skipped("alice", SkipReason.ALREADY_SENT_TODAY, "Already sent successfully"))
            s.finish()
            store.append(s)
            found = store.find_by_operation_id("run_lookup_1")
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found["outcome"], RunOutcome.ALL_SKIPPED_NO_DELIVERY.value)
            self.assertEqual(found["results"][0]["skip_reason"], "already_sent_today")
            self.assertIsNone(store.find_by_operation_id("run_missing"))

    def test_adapter_skip_reasons_and_video_health_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data = root / "data"
            data.mkdir()
            ds_store = DailyStateStore(data)
            ds = ds_store.load("2026-12-22", "Asia/Ho_Chi_Minh")
            ds_store.record_success(
                ds,
                "done_user",
                "https://vt.tiktok.com/ZSCaGfTRS/",
                datetime(2026, 12, 22, 0, 1, 0, tzinfo=timezone.utc),
            )

            att = SimpleNamespace(
                attempt_id="att_closed_1",
                recipient_uid="1002",
                recipient_username="closed_user",
                status="UNCONFIRMED",
            )
            UnconfirmedResolutionStore(data).close_without_retry(
                att, actor_id=9001, logical_date="2026-12-22"
            )

            cfg = {
                "data_dir": str(data),
                "recipients": [
                    {"name": "Done", "username": "done_user", "uid": "1001"},
                    {"name": "Closed", "username": "closed_user", "uid": "1002"},
                ],
                "videos": [
                    "https://vt.tiktok.com/ZSgMXHJB2/",
                    "https://vt.tiktok.com/ZSCaGfTRS/",
                ],
                "schedule": {"timezone": "Asia/Ho_Chi_Minh"},
            }
            adapter = RustTikTokAdapter(
                cfg,
                notifier=SimpleNamespace(),
                video_pool=SimpleNamespace(videos=cfg["videos"]),
            )
            r1 = adapter._resume_skip_result(cfg["recipients"][0], ds, force=False, override_unresolved=False)
            self.assertIsNotNone(r1)
            assert r1 is not None
            self.assertEqual(r1.skip_reason, SkipReason.ALREADY_SENT_TODAY.value)

            r2 = adapter._resume_skip_result(cfg["recipients"][1], ds, force=False, override_unresolved=False)
            self.assertIsNotNone(r2)
            assert r2 is not None
            self.assertEqual(r2.skip_reason, SkipReason.MANUALLY_CLOSED_UNKNOWN.value)

            # VideoHealthManager quarantines ZSgMXHJB2 and stops safely when all quarantined
            vh = VideoHealthManager(data)
            rej = ErrorClassification(
                category=DeliveryErrorCategory.VIDEO_REJECTED,
                fingerprint="TEST_REJ",
                is_video_specific=True,
                is_definitive_video_rejection=True,
                allow_same_recipient_fallback=True,
                reason="rejected",
            )
            cid_bad = resolve_canonical_video_id("https://vt.tiktok.com/ZSgMXHJB2/")
            vh.record_failure(cid_bad, "https://vt.tiktok.com/ZSgMXHJB2/", rej, recipient_uid="1")
            vh.record_failure(cid_bad, "https://vt.tiktok.com/ZSgMXHJB2/", rej, recipient_uid="2")
            for _ in range(10):
                pick = vh.select_video(cfg["videos"])
                self.assertIsNotNone(pick)
                assert pick is not None
                self.assertEqual(pick[0], "https://vt.tiktok.com/ZSCaGfTRS/")

            cid_good = resolve_canonical_video_id("https://vt.tiktok.com/ZSCaGfTRS/")
            vh.record_failure(cid_good, "https://vt.tiktok.com/ZSCaGfTRS/", rej, recipient_uid="1")
            vh.record_failure(cid_good, "https://vt.tiktok.com/ZSCaGfTRS/", rej, recipient_uid="2")
            self.assertIsNone(vh.select_video(cfg["videos"]))


class RunDetailsHandlerAuthTests(unittest.TestCase):
    def test_run_details_operator_allowed_viewer_denied(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data = root / "data"
                data.mkdir()
                cfg_path = root / "config.json"
                cfg = {
                    "data_dir": str(data),
                    "recipients": [],
                    "videos": [],
                    "telegram": {
                        "enabled": True,
                        "commands_enabled": True,
                        "bot_token": "999999:SYNTHETIC",
                        "chat_id": "-100123",
                        "authorized_users": {"owners": [9001], "operators": [9002], "viewers": [9003]},
                    },
                }
                cfg_path.write_text(json.dumps(cfg))
                s = RunSummary(operation_id="run_det1")
                s.add_result(_skipped("alice_1", SkipReason.MANUALLY_CLOSED_UNKNOWN))
                s.finish()
                RunHistoryStore(data).append(s)

                ctrl = TelegramControllerV2(cfg_path, config_loader=lambda p: json.loads(Path(p).read_text()))

                # VIEWER denied
                viewer_msg = SimpleNamespace(text="/run_details run_det1", reply_text=AsyncMock())
                viewer_update = SimpleNamespace(
                    effective_user=SimpleNamespace(id=9003),
                    effective_chat=SimpleNamespace(id=-100123, type="supergroup"),
                    message=viewer_msg,
                )
                await ctrl.handle_run_details(viewer_update, SimpleNamespace(args=["run_det1"]))
                if viewer_msg.reply_text.await_count:
                    sent = viewer_msg.reply_text.call_args.args[0]
                    self.assertNotIn("alice_1", sent)

                # OPERATOR allowed
                op_msg = SimpleNamespace(text="/run-details run_det1", reply_text=AsyncMock())
                op_update = SimpleNamespace(
                    effective_user=SimpleNamespace(id=9002),
                    effective_chat=SimpleNamespace(id=-100123, type="supergroup"),
                    message=op_msg,
                )
                await ctrl.handle_run_details(op_update, SimpleNamespace(args=["run_det1"]))
                op_msg.reply_text.assert_awaited_once()
                rendered = op_msg.reply_text.call_args.args[0]
                self.assertIn("run_det1", rendered)
                self.assertIn("alice_1", rendered)
                self.assertIn("Đã đóng thủ công chưa rõ kết quả", rendered)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
