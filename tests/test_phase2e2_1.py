"""Regression and integration tests for Phase 2E.2.1:
AttemptStore Terminal-State Reconciliation Fix & Dry-Run Semantics.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from daily_streak.history import HistoryReadError, RunHistoryStore
from daily_streak.live_observer import (
    AttemptPhase,
    AttemptState,
    AttemptStore,
)
from daily_streak.models import DeliveryStatus, RecipientResult, RecipientStatus, RunSummary
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.sender import TikTokSender
from daily_streak.state import DailyState, DailyStateStore


# ---------------------------------------------------------------------------
# Core Regression Tests: Terminal States (Requirements 1 - 9)
# ---------------------------------------------------------------------------


def test_skipped_send_action_reached_not_unresolved(tmp_path: Path):
    """1. SKIPPED + send_action_reached=True + terminal_delivery_status=skipped -> NOT unresolved."""
    store = AttemptStore(tmp_path)
    attempt = AttemptState(
        attempt_id="rust_wss_1794095640_d2e128",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T23:54:00.264988+00:00",
        status="SKIPPED",
        phase="MUTATION",
        send_action_reached=True,
        send_action_at="2026-11-07T23:54:00.265111+00:00",
        finished_at="2026-11-07T23:54:06.943891+00:00",
        terminal_delivery_status="skipped",
    )
    store.save(attempt)

    unresolved = store.get_unresolved_recipients()
    assert "huylong276" not in unresolved
    assert unresolved == {}


def test_confirmed_not_sent_send_action_reached_not_unresolved(tmp_path: Path):
    """2. CONFIRMED_NOT_SENT + send_action_reached=True -> NOT unresolved."""
    store = AttemptStore(tmp_path)
    attempt = AttemptState(
        attempt_id="rust_wss_1794092602_bce16f",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T23:03:22.718496+00:00",
        status="CONFIRMED_NOT_SENT",
        phase="MUTATION",
        send_action_reached=True,
        send_action_at="2026-11-07T23:03:22.718564+00:00",
        finished_at="2026-11-07T23:03:29.425400+00:00",
        terminal_delivery_status="confirmed_not_sent",
    )
    store.save(attempt)

    unresolved = store.get_unresolved_recipients()
    assert "huylong276" not in unresolved
    assert unresolved == {}


def test_verified_manual_with_sidecar_not_unresolved(tmp_path: Path):
    """3. VERIFIED_MANUAL with valid verification sidecar -> NOT unresolved."""
    store = AttemptStore(tmp_path)
    attempt_id = "phase2d2_live_smb2_huylong276_01"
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
        send_action_reached=True,
        finished_at="2026-11-07T13:22:29.156727+00:00",
        terminal_delivery_status="acknowledged_unconfirmed",
    )
    store.save(attempt)

    # Before sidecar: active hold
    assert "huylong276" in store.get_unresolved_recipients()

    # Add sidecar
    sidecar_path = store._verification_file_path(attempt_id)
    sidecar_data = {
        "attempt_id": attempt_id,
        "recipient_username": "huylong276",
        "status": "verified_manual",
        "delivery_status": "verified_manual",
        "verification_source": "operator_manual_ui_confirmation",
    }
    sidecar_path.write_text(json.dumps(sidecar_data), encoding="utf-8")

    # After sidecar: NOT unresolved
    unresolved = store.get_unresolved_recipients()
    assert "huylong276" not in unresolved
    assert unresolved == {}


def test_acknowledged_unconfirmed_without_verification_is_unresolved(tmp_path: Path):
    """4. ACKNOWLEDGED_UNCONFIRMED without verification -> unresolved."""
    store = AttemptStore(tmp_path)
    attempt = AttemptState(
        attempt_id="ack_unconf_test",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/video1",
        canonical_video_id="12345",
        started_at="2026-11-07T13:22:09+00:00",
        status="acknowledged_unconfirmed",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="acknowledged_unconfirmed",
    )
    store.save(attempt)

    unresolved = store.get_unresolved_recipients()
    assert unresolved.get("huylong276") == "unconfirmed"


def test_in_progress_with_possible_dispatch_is_unresolved(tmp_path: Path):
    """5. IN_PROGRESS with possible dispatch -> unresolved (stale default terminal status does not clear it)."""
    store = AttemptStore(tmp_path)
    attempt = AttemptState(
        attempt_id="crashed_mid_flight",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/video1",
        canonical_video_id="12345",
        started_at="2026-11-07T13:22:09+00:00",
        status="IN_PROGRESS",
        phase="MUTATION",
        send_action_reached=True,
        terminal_delivery_status="confirmed_not_sent",  # Initial default before completion
    )
    store.save(attempt)

    unresolved = store.get_unresolved_recipients()
    assert unresolved.get("huylong276") == "unconfirmed"


def test_unconfirmed_is_unresolved(tmp_path: Path):
    """6. UNCONFIRMED -> unresolved."""
    store = AttemptStore(tmp_path)
    attempt = AttemptState(
        attempt_id="unconf_test",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/video1",
        canonical_video_id="12345",
        started_at="2026-11-07T13:22:09+00:00",
        status="UNCONFIRMED",
        phase="FAILED",
        send_action_reached=True,
        terminal_delivery_status="unconfirmed",
    )
    store.save(attempt)

    unresolved = store.get_unresolved_recipients()
    assert unresolved.get("huylong276") == "unconfirmed"


def test_unconfirmed_other_recipient_does_not_affect_huylong(tmp_path: Path):
    """7. Unconfirmed attempts for another recipient do not affect HuyLong."""
    store = AttemptStore(tmp_path)
    # HuyLong has SKIPPED attempt
    att_huylong = AttemptState(
        attempt_id="hl_skipped",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T23:54:00+00:00",
        status="SKIPPED",
        phase="MUTATION",
        send_action_reached=True,
        terminal_delivery_status="skipped",
    )
    # Another user has UNCONFIRMED attempt
    att_other = AttemptState(
        attempt_id="other_unconfirmed",
        recipient_username="huynsiucapkhaai",
        recipient_name="huynsiucapkhaai",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at="2026-11-06T08:02:17+00:00",
        status="unconfirmed",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="unconfirmed",
    )
    store.save(att_huylong)
    store.save(att_other)

    unresolved = store.get_unresolved_recipients()
    assert "huylong276" not in unresolved
    assert unresolved.get("huynsiucapkhaai") == "unconfirmed"


def test_dry_run_does_not_create_unresolved_hold(tmp_path: Path):
    """8. Dry-run does not create unresolved holds."""
    store = AttemptStore(tmp_path)
    attempt = AttemptState(
        attempt_id="rust_wss_dry_run_123",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-08T00:00:00+00:00",
        status="SKIPPED",
        phase="DRY_RUN",
        send_action_reached=False,
        is_dry_run=True,
        terminal_delivery_status="skipped",
    )
    store.save(attempt)

    unresolved = store.get_unresolved_recipients()
    assert "huylong276" not in unresolved
    assert unresolved == {}


def test_malformed_attempt_data_preserves_strict_fail_closed(tmp_path: Path):
    """9. Malformed attempt data preserves strict fail-closed behavior."""
    store = AttemptStore(tmp_path)

    # 9a. Corrupt JSON
    bad_file = tmp_path / "observer_attempt_corrupt.json"
    bad_file.write_text("{not-valid-json", encoding="utf-8")

    with pytest.raises(HistoryReadError):
        store.get_unresolved_recipients(strict=True)

    # With strict=False, it ignores corrupted files
    assert store.get_unresolved_recipients(strict=False) == {}
    bad_file.unlink()

    # 9b. Non-dict root
    bad_file.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(HistoryReadError):
        store.get_unresolved_recipients(strict=True)
    bad_file.unlink()

    # 9c. Missing recipient username with active send reached
    bad_file.write_text(
        json.dumps({"attempt_id": "bad_user", "send_action_reached": True, "status": "failed"}),
        encoding="utf-8",
    )
    with pytest.raises(HistoryReadError):
        store.get_unresolved_recipients(strict=True)
    bad_file.unlink()

    # 9d. Ambiguous unknown status with send_action_reached=True fails closed as unresolved
    ambig_file = tmp_path / "observer_attempt_ambiguous.json"
    ambig_file.write_text(
        json.dumps({
            "attempt_id": "ambig_01",
            "recipient_username": "huylong276",
            "send_action_reached": True,
            "status": "some_unrecognized_network_drop",
            "terminal_delivery_status": "some_unrecognized_network_drop",
        }),
        encoding="utf-8",
    )
    unresolved = store.get_unresolved_recipients(strict=True)
    assert unresolved.get("huylong276") == "unconfirmed"


# ---------------------------------------------------------------------------
# Section 5: SmartBox 2 Staging Evidence Mirror
# ---------------------------------------------------------------------------


def test_staging_synthetic_mirror_verifies_staging_invariants(tmp_path: Path):
    """Reproduce exact SmartBox 2 staging directory structure.

    Verifies:
    - huylong276 has NO unresolved hold from Phase 2D.2 verified attempt, confirmed-not-sent, or dry-run skipped.
    - huynsiucapkhaai remains unresolved due to genuinely unconfirmed matrix attempt.
    """
    store = AttemptStore(tmp_path)

    # 1. 6eab39c0 (huylong276, verified)
    store.save(AttemptState(
        attempt_id="6eab39c0-4c5e-459c-8946-e0a098695716",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-06T12:12:00+00:00",
        status="verified",
        phase="COMPLETED",
        terminal_delivery_status="verified",
    ))

    # 2. rust_live_smb2_huylong276_01 (huylong276, confirmed_not_sent)
    store.save(AttemptState(
        attempt_id="rust_live_smb2_huylong276_01",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-06T12:27:44+00:00",
        status="confirmed_not_sent",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="confirmed_not_sent",
    ))

    # 3. phase2d2_live_smb2_huylong276_01 (huylong276, acknowledged_unconfirmed + sidecar)
    store.save(AttemptState(
        attempt_id="phase2d2_live_smb2_huylong276_01",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T13:22:09+00:00",
        status="acknowledged_unconfirmed",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="acknowledged_unconfirmed",
    ))
    # Sidecar for phase2d2:
    sidecar_path = store._verification_file_path("phase2d2_live_smb2_huylong276_01")
    sidecar_path.write_text(json.dumps({
        "attempt_id": "phase2d2_live_smb2_huylong276_01",
        "recipient_username": "huylong276",
        "status": "verified_manual",
        "delivery_status": "verified_manual",
    }), encoding="utf-8")

    # 4. rust_wss_1794092602_bce16f (huylong276, CONFIRMED_NOT_SENT)
    store.save(AttemptState(
        attempt_id="rust_wss_1794092602_bce16f",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T23:03:22+00:00",
        status="CONFIRMED_NOT_SENT",
        phase="MUTATION",
        send_action_reached=True,
        terminal_delivery_status="confirmed_not_sent",
    ))

    # 5. rust_wss_1794092646_c5638b (huylong276, CONFIRMED_NOT_SENT)
    store.save(AttemptState(
        attempt_id="rust_wss_1794092646_c5638b",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T23:04:06+00:00",
        status="CONFIRMED_NOT_SENT",
        phase="MUTATION",
        send_action_reached=True,
        terminal_delivery_status="confirmed_not_sent",
    ))

    # 6. rust_wss_1794095640_d2e128 (huylong276, SKIPPED dry-run)
    store.save(AttemptState(
        attempt_id="rust_wss_1794095640_d2e128",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSCaGfTRS/",
        canonical_video_id="7657120027820264711",
        started_at="2026-11-07T23:54:00+00:00",
        status="SKIPPED",
        phase="MUTATION",
        send_action_reached=True,
        terminal_delivery_status="skipped",
    ))

    # 7. matrix_sess_2eadf7cb_observer-matrix-02_961150 (huynsiucapkhaai, unconfirmed)
    store.save(AttemptState(
        attempt_id="matrix_matrix_sess_2eadf7cb_observer-matrix-02_961150",
        recipient_username="huynsiucapkhaai",
        recipient_name="huynsiucapkhaai",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at="2026-11-06T08:02:17+00:00",
        status="unconfirmed",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="unconfirmed",
    ))

    # Run check
    unresolved = store.get_unresolved_recipients(strict=True)

    # Invariant assertions
    assert "huylong276" not in unresolved, "huylong276 must NOT be in unresolved hold!"
    assert unresolved.get("huynsiucapkhaai") == "unconfirmed", "huynsiucapkhaai must remain in unresolved hold!"
    assert len(unresolved) == 1


# ---------------------------------------------------------------------------
# Integration Tests: RustTikTokAdapter & HistoryStore / AttemptStore Merging
# ---------------------------------------------------------------------------


def test_rust_adapter_blocks_on_attempt_store_unresolved(tmp_path: Path):
    """RustTikTokAdapter checks AttemptStore and blocks send if recipient is unresolved in AttemptStore."""
    config = {
        "recipients": [{"name": "HuyLong", "username": "huylong276"}],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "data_dir": str(tmp_path),
        "engine": {"mode": "rust_wss"},
    }
    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)
    attempt_store = AttemptStore(tmp_path)

    # Place an unconfirmed attempt in AttemptStore
    attempt_store.save(AttemptState(
        attempt_id="unconf_smb2_test",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/video",
        canonical_video_id="12345",
        started_at="2026-11-08T00:00:00+00:00",
        status="unconfirmed",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="unconfirmed",
    ))

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        MagicMock(),
        history_store=history_store,
        state_store=state_store,
    )

    daily_state = DailyState(date="2026-11-08", timezone="UTC")
    rec = {"name": "HuyLong", "username": "huylong276"}

    # Attempt to send WITHOUT override_unresolved -> must be blocked
    res = adapter._resume_skip_result(rec, daily_state, force=False, override_unresolved=False)
    assert res is not None
    assert res.status == RecipientStatus.SKIPPED
    assert res.delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert "is unresolved" in (res.error_message or "").lower()


def test_rust_adapter_allows_send_with_override_unresolved_from_attempt_store(tmp_path: Path):
    """RustTikTokAdapter respects override_unresolved=True when unresolved is only in AttemptStore."""
    config = {
        "recipients": [{"name": "HuyLong", "username": "huylong276"}],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "data_dir": str(tmp_path),
        "engine": {"mode": "rust_wss"},
    }
    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)
    attempt_store = AttemptStore(tmp_path)

    # Place an unconfirmed attempt in AttemptStore
    attempt_store.save(AttemptState(
        attempt_id="unconf_smb2_test_override",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/video",
        canonical_video_id="12345",
        started_at="2026-11-08T00:00:00+00:00",
        status="unconfirmed",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="unconfirmed",
    ))

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        MagicMock(),
        history_store=history_store,
        state_store=state_store,
    )

    daily_state = DailyState(date="2026-11-08", timezone="UTC")
    rec = {"name": "HuyLong", "username": "huylong276"}

    # With override_unresolved=True, _resume_skip_result does not block
    res = adapter._resume_skip_result(rec, daily_state, force=False, override_unresolved=True)
    assert res is None, "Should pass preflight checks and proceed to send pipeline"


def test_rust_adapter_dry_run_creates_consistent_skipped_state(tmp_path: Path):
    """RustTikTokAdapter in dry-run mode sets is_dry_run=True, send_action_reached=False, status=SKIPPED."""
    config = {
        "recipients": [{"name": "HuyLong", "username": "huylong276", "uid": "6790873866824434689"}],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "data_dir": str(tmp_path),
        "engine": {"mode": "rust_wss"},
        "dry_run": True,
        "tiktok": {
            "cookies_file": str(tmp_path / "cookies.json"),
        },
    }
    # Create fake cookies file
    (tmp_path / "cookies.json").write_text(json.dumps([{"name": "sessionid", "value": "test_session_id_123"}]), encoding="utf-8")

    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)
    mock_pool = MagicMock()
    mock_pool.random_video.return_value = "https://vt.tiktok.com/ZSCaGfTRS/"

    adapter = RustTikTokAdapter(
        config,
        MagicMock(),
        mock_pool,
        history_store=history_store,
        state_store=state_store,
    )
    assert adapter.dry_run is True

    mock_client = MagicMock()
    mock_client.send_command.return_value = {
        "status": "SKIPPED",
        "detail": "Dry-run send skipped actual WebSocket mutation",
        "recipient_uid": "6790873866824434689",
    }
    adapter.engine_client = mock_client

    import asyncio
    summary = asyncio.run(adapter.send_daily_links())

    assert len(summary.results) == 1
    assert summary.results[0].status == RecipientStatus.SKIPPED
    assert summary.results[0].delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT

    # Inspect created AttemptState
    unresolved = adapter.attempt_store.get_unresolved_recipients()
    assert unresolved == {}, "Dry run must never leave an unresolved hold!"


def test_playwright_sender_merges_attempt_store_correctly(tmp_path: Path):
    """TikTokSender checks AttemptStore cross-engine and blocks if recipient is unresolved in AttemptStore."""
    config = {
        "recipients": [{"name": "HuyLong", "username": "huylong276"}],
        "videos": ["https://vt.tiktok.com/ZSCaGfTRS/"],
        "data_dir": str(tmp_path),
        "tiktok": {"cookies_file": str(tmp_path / "cookies.json")},
    }
    (tmp_path / "cookies.json").write_text("[]", encoding="utf-8")

    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)
    attempt_store = AttemptStore(tmp_path)

    # Place an unconfirmed attempt in AttemptStore
    attempt_store.save(AttemptState(
        attempt_id="unconf_cross_engine",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/video",
        canonical_video_id="12345",
        started_at="2026-11-08T00:00:00+00:00",
        status="unconfirmed",
        phase="COMPLETED",
        send_action_reached=True,
        terminal_delivery_status="unconfirmed",
    ))

    sender = TikTokSender(
        config=config,
        notifier=MagicMock(),
        video_pool=MagicMock(),
        history_store=history_store,
        state_store=state_store,
    )

    daily_state = DailyState(date="2026-11-08", timezone="UTC")
    rec = {"name": "HuyLong", "username": "huylong276"}

    res = sender._resume_skip_result(rec, daily_state, force=False, override_unresolved=False)
    assert res is not None
    assert res.status == RecipientStatus.SKIPPED
    assert res.delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert "is unresolved" in (res.error_message or "")
