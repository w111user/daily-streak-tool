"""Tests for manual verification annotation, hold resolution, and duplicate prevention."""

from datetime import datetime, timezone
import json
from pathlib import Path
import pytest

from daily_streak.history import RunHistoryStore
from daily_streak.live_observer import AttemptState, AttemptStore
from daily_streak.models import DeliveryStatus, RecipientResult, RecipientStatus, RunSummary
from daily_streak.state import DailyStateStore


def test_delivery_status_verified_manual_model():
    """Verify VERIFIED_MANUAL enum and RecipientResult serialization."""
    res = RecipientResult(
        recipient_name="HuyLong",
        username="huylong276",
        selected_video="https://vt.tiktok.com/ZSCaGfTRS/",
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED_MANUAL,
        verification_source="operator_manual_ui",
        manual_confirmation={
            "ui_text": "You shared a video",
            "ui_time": "20:22",
            "attempt_id": "phase2d2_live_smb2_huylong276_01",
            "server_message_id": 7705419313172186644,
            "client_message_id": "ff4ee0c7-e799-48d1-8b58-184a170ee71d",
            "video_item_id": "7657120027820264711",
        },
    )
    assert res.succeeded is True
    d = res.to_dict()
    assert d["delivery_status"] == "verified_manual"
    assert d["verification_source"] == "operator_manual_ui"
    assert d["manual_confirmation"]["server_message_id"] == 7705419313172186644


def test_run_history_store_clears_hold_on_verified_manual(tmp_path: Path):
    """Verify that a verified_manual record clears an active unresolved hold in history."""
    history_file = tmp_path / "history.jsonl"
    store = RunHistoryStore(history_file)

    # 1. Unconfirmed attempt puts huylong276 on hold
    summary_unconfirmed = RunSummary(
        started_at=datetime(2026, 11, 7, 13, 22, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 7, 13, 22, 29, tzinfo=timezone.utc),
    )
    summary_unconfirmed.add_result(
        RecipientResult(
            recipient_name="HuyLong",
            username="huylong276",
            selected_video="https://vt.tiktok.com/ZSCaGfTRS/",
            status=RecipientStatus.UNCONFIRMED,
            delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED,
            error_message="Server ACK received, history unconfirmed",
        )
    )
    store.append(summary_unconfirmed)

    unresolved = store.get_all_unresolved_recipients()
    assert "huylong276" in unresolved
    assert unresolved["huylong276"] == "acknowledged_unconfirmed"

    # 2. Append reconciliation record with verified_manual
    summary_reconciled = RunSummary(
        started_at=datetime(2026, 11, 7, 13, 30, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 7, 13, 30, 5, tzinfo=timezone.utc),
    )
    summary_reconciled.add_result(
        RecipientResult(
            recipient_name="HuyLong",
            username="huylong276",
            selected_video="https://vt.tiktok.com/ZSCaGfTRS/",
            status=RecipientStatus.SUCCESS,
            delivery_status=DeliveryStatus.VERIFIED_MANUAL,
            verification_source="operator_manual_ui",
            manual_confirmation={
                "ui_text": "You shared a video",
                "ui_time": "20:22",
                "attempt_id": "phase2d2_live_smb2_huylong276_01",
            },
        )
    )
    store.append(summary_reconciled)

    # 3. Hold should now be cleared
    unresolved_after = store.get_all_unresolved_recipients()
    assert "huylong276" not in unresolved_after

    # 4. Verified recipients for date should include huylong276
    verified = store.get_verified_recipients_for_date("2026-11-07", "Asia/Ho_Chi_Minh")
    assert "huylong276" in verified
    assert verified["huylong276"]["video"] == "https://vt.tiktok.com/ZSCaGfTRS/"


def test_attempt_store_manual_verification_annotation(tmp_path: Path):
    """Verify that AttemptStore supports non-mutating manual verification annotations."""
    store = AttemptStore(tmp_path)
    attempt_id = "phase2d2_live_smb2_huylong276_01"

    # 1. Save original attempt
    attempt = AttemptState(
        attempt_id=attempt_id,
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T13:22:09.862290+00:00",
        status="acknowledged_unconfirmed",
        phase="COMPLETED",
        finished_at="2026-11-07T13:22:29.156727+00:00",
        terminal_delivery_status="acknowledged_unconfirmed",
    )
    store.save(attempt)

    # Active hold
    unresolved = store.get_unresolved_recipients()
    assert "huylong276" in unresolved

    # 2. Add manual verification annotation
    annotation = {
        "attempt_id": attempt_id,
        "recipient_username": "huylong276",
        "status": "verified_manual",
        "delivery_status": "verified_manual",
        "verification_source": "operator_manual_ui",
        "verified_at": "2026-11-07T13:35:00+00:00",
        "ui_confirmation": {
            "ui_text": "You shared a video",
            "ui_time": "20:22",
            "server_message_id": 7705419313172186644,
            "client_message_id": "ff4ee0c7-e799-48d1-8b58-184a170ee71d",
            "canonical_video_id": "7657120027820264711",
        },
    }
    vpath = store.save_manual_verification(attempt_id, annotation)
    assert vpath.exists()

    # Original attempt file remains completely unchanged
    orig_file = store._file_path(attempt_id)
    orig_data = json.loads(orig_file.read_text(encoding="utf-8"))
    assert orig_data["status"] == "acknowledged_unconfirmed"
    assert orig_data["terminal_delivery_status"] == "acknowledged_unconfirmed"

    # Hold is cleared in AttemptStore
    unresolved_after = store.get_unresolved_recipients()
    assert "huylong276" not in unresolved_after

    # Verified attempts for date includes it
    verified = store.get_verified_attempts_for_date("2026-11-07", "Asia/Ho_Chi_Minh")
    assert "huylong276" in verified
    assert verified["huylong276"]["video"] == "https://vt.tiktok.com/ZSCaGfTRS/"


def test_daily_state_store_reconciliation_and_duplicate_prevention(tmp_path: Path):
    """Verify DailyStateStore reconciliation records verified_manual and prevents duplicate sending."""
    state_file = tmp_path / "daily-state.json"
    history_file = tmp_path / "history.jsonl"

    state_store = DailyStateStore(state_file)
    history_store = RunHistoryStore(history_file)
    attempt_store = AttemptStore(tmp_path / "attempts")

    # Seed attempt and manual verification in attempt store
    attempt_id = "test_attempt_01"
    attempt = AttemptState(
        attempt_id=attempt_id,
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T13:22:09+00:00",
        finished_at="2026-11-07T13:22:29+00:00",
        status="acknowledged_unconfirmed",
        phase="COMPLETED",
        terminal_delivery_status="acknowledged_unconfirmed",
    )
    attempt_store.save(attempt)
    attempt_store.save_manual_verification(
        attempt_id,
        {
            "attempt_id": attempt_id,
            "recipient_username": "huylong276",
            "status": "verified_manual",
            "delivery_status": "verified_manual",
        },
    )

    # Seed history store with verified_manual
    summary = RunSummary(
        started_at=datetime(2026, 11, 7, 13, 22, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 7, 13, 22, 29, tzinfo=timezone.utc),
    )
    summary.add_result(
        RecipientResult(
            recipient_name="HuyLong",
            username="huylong276",
            selected_video="https://vt.tiktok.com/ZSCaGfTRS/",
            status=RecipientStatus.SUCCESS,
            delivery_status=DeliveryStatus.VERIFIED_MANUAL,
        )
    )
    history_store.append(summary)

    # Initial state is empty for 2026-11-07
    state = state_store.load("2026-11-07", "Asia/Ho_Chi_Minh")
    assert state.is_completed("huylong276") is False

    # Reconcile state with history and attempt store
    reconciled_state = state_store.reconcile_with_history(
        state,
        history_store=history_store,
        attempt_store=attempt_store,
        strict=True,
    )

    # State now records huylong276 as completed
    assert reconciled_state.is_completed("huylong276") is True
    assert reconciled_state.recipients["huylong276"].video == "https://vt.tiktok.com/ZSCaGfTRS/"

    # Restart recovery: reload from disk
    recovered_state = state_store.load("2026-11-07", "Asia/Ho_Chi_Minh")
    assert recovered_state.is_completed("huylong276") is True
