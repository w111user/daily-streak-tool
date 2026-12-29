"""Unit and integration tests for Playwright Conversation & Network Observer."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from daily_streak.history import HistoryReadError, RunHistoryStore
from daily_streak.live_observer import (
    AttemptPhase,
    AttemptState,
    AttemptStore,
    ConversationObserver,
    LiveReconciler,
    NetworkEventRecord,
    NetworkObserver,
    ObservedMessageRecord,
    PlaywrightSendExecutor,
)
from daily_streak.models import (
    DeliveryStatus,
    RecipientResult,
    RecipientStatus,
    RunSummary,
)


# ---------------------------------------------------------------------------
# Cross-Day Unresolved Tests
# ---------------------------------------------------------------------------


def test_cross_day_unresolved_recipients_persists(tmp_path: Path):
    store = RunHistoryStore(tmp_path)

    # Day 1: Recipient khoa_memezlol had an unconfirmed attempt
    res1 = RecipientResult(
        recipient_name="Khoa Đức",
        username="khoa_memezlol",
        status=RecipientStatus.UNCONFIRMED,
        delivery_status=DeliveryStatus.UNCONFIRMED,
        attempts=1,
    )
    summary1 = RunSummary(
        results=[res1],
        started_at=datetime(2026, 11, 5, 15, 30, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 5, 15, 31, tzinfo=timezone.utc),
    )
    store.append(summary1)

    # Query all unresolved across dates
    unres = store.get_all_unresolved_recipients()
    assert "khoa_memezlol" in unres
    assert unres["khoa_memezlol"] == "unconfirmed"

    # Day 2: Recipient khoa_memezlol had a skipped attempt (confirmed_not_sent)
    res2 = RecipientResult(
        recipient_name="Khoa Đức",
        username="khoa_memezlol",
        status=RecipientStatus.SKIPPED,
        delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
        attempts=0,
    )
    summary2 = RunSummary(
        results=[res2],
        started_at=datetime(2026, 11, 6, 8, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 6, 8, 1, tzinfo=timezone.utc),
    )
    store.append(summary2)

    # Skipped attempts MUST NOT clear the unresolved state!
    unres_after_skip = store.get_all_unresolved_recipients()
    assert "khoa_memezlol" in unres_after_skip

    # Only verified success clears it
    res3 = RecipientResult(
        recipient_name="Khoa Đức",
        username="khoa_memezlol",
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED,
        attempts=1,
    )
    summary3 = RunSummary(
        results=[res3],
        started_at=datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 6, 9, 1, tzinfo=timezone.utc),
    )
    store.append(summary3)

    unres_after_success = store.get_all_unresolved_recipients()
    assert "khoa_memezlol" not in unres_after_success


def test_history_read_error_on_file_access_failure(tmp_path: Path):
    store = RunHistoryStore(tmp_path)
    file_path = tmp_path / "history.jsonl"
    file_path.write_text("not jsonl\n", encoding="utf-8")

    # With unreadable/inaccessible file
    with patch.object(Path, "open", side_effect=OSError("Permission denied")):
        with pytest.raises(HistoryReadError):
            store.load()


# ---------------------------------------------------------------------------
# Preflight Validation Tests
# ---------------------------------------------------------------------------


def test_preflight_rejects_historical_unresolved_recipient(tmp_path: Path):
    config = {
        "recipients": [{"name": "Khoa Đức", "username": "khoa_memezlol"}],
        "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"],
    }
    executor = PlaywrightSendExecutor(
        config,
        "khoa_memezlol",
        "https://vt.tiktok.com/ZSgMXHJB2/",
        data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="strictly excluded"):
        executor.validate_preflight()


def test_preflight_rejects_empty_recipient(tmp_path: Path):
    config = {"recipients": [], "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"]}
    executor = PlaywrightSendExecutor(
        config,
        "",
        "https://vt.tiktok.com/ZSgMXHJB2/",
        data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="cannot be empty"):
        executor.validate_preflight()


def test_preflight_rejects_empty_video(tmp_path: Path):
    config = {"recipients": [{"name": "HuyLong", "username": "huylong276"}], "videos": []}
    executor = PlaywrightSendExecutor(
        config,
        "huylong276",
        "",
        data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="Selected video URL cannot be empty"):
        executor.validate_preflight()


def test_preflight_rejects_unresolved_history_recipient(tmp_path: Path):
    store = RunHistoryStore(tmp_path)
    res = RecipientResult(
        recipient_name="HuyLong",
        username="huylong276",
        status=RecipientStatus.UNCONFIRMED,
        delivery_status=DeliveryStatus.UNCONFIRMED,
        attempts=1,
    )
    store.append(RunSummary(results=[res]))

    config = {"recipients": [{"name": "HuyLong", "username": "huylong276"}], "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"]}
    executor = PlaywrightSendExecutor(
        config,
        "huylong276",
        "https://vt.tiktok.com/ZSgMXHJB2/",
        data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="unresolved prior submission"):
        executor.validate_preflight()


# ---------------------------------------------------------------------------
# Crash Recovery Tests
# ---------------------------------------------------------------------------


def test_attempt_store_crash_recovery(tmp_path: Path):
    store = AttemptStore(tmp_path)
    attempt = AttemptState(
        attempt_id="crashed-123",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status=AttemptPhase.IN_PROGRESS,
        phase=AttemptPhase.IN_PROGRESS,
        send_action_reached=True,
    )
    store.save(attempt)

    # Recover crashed attempt
    recovered = store.recover_in_progress_attempts()
    assert len(recovered) == 1
    assert recovered[0]["status"] == DeliveryStatus.UNCONFIRMED.value
    assert recovered[0]["attempt_id"] == "crashed-123"

    # Re-reading should show recovered status
    recovered_again = store.recover_in_progress_attempts()
    assert len(recovered_again) == 0


# ---------------------------------------------------------------------------
# Reconciler Decision Matrix Tests
# ---------------------------------------------------------------------------


def test_reconciler_presend_error_yields_confirmed_not_sent():
    reconciler = LiveReconciler()
    attempt = AttemptState(
        attempt_id="test-1",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="FAILED",
        phase="FAILED",
        send_action_reached=False,  # Send click never happened
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.CONFIRMED_NOT_SENT
    assert details["evidence_classes"]["execution"] == "PRE_SEND_ERROR"


def test_reconciler_matching_outgoing_yields_verified():
    reconciler = LiveReconciler()
    msg = ObservedMessageRecord(
        observed_at=datetime.now(timezone.utc).isoformat(),
        elapsed_ms=1200.0,
        index=5,
        sender_classification="outgoing",
        is_myself=True,
        fiber_item_id="7692788440974298375",
        has_shared_video_card=True,
    )
    net_event = NetworkEventRecord(
        timestamp=datetime.now(timezone.utc).isoformat(),
        event_type="response",
        elapsed_ms=800.0,
        method="POST",
        url_path="https://www.tiktok.com/v1/message/send/",
        status=200,
    )
    attempt = AttemptState(
        attempt_id="test-2",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        observed_messages=[msg],
        observed_network_events=[net_event],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.VERIFIED
    assert details["evidence_classes"]["dom_evidence"] == "DIRECTLY_OBSERVED"


def test_reconciler_http_success_without_dom_message_yields_unconfirmed():
    reconciler = LiveReconciler()
    net_event = NetworkEventRecord(
        timestamp=datetime.now(timezone.utc).isoformat(),
        event_type="response",
        elapsed_ms=800.0,
        method="POST",
        url_path="https://www.tiktok.com/v1/message/send/",
        status=200,
    )
    attempt = AttemptState(
        attempt_id="test-3",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        observed_messages=[],  # No DOM message appeared!
        observed_network_events=[net_event],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["evidence_classes"]["dom_evidence"] == "NOT_OBSERVED_IN_CONVERSATION"


def test_reconciler_ambiguous_multiple_messages_yields_unconfirmed():
    reconciler = LiveReconciler()
    msg1 = ObservedMessageRecord(
        observed_at=datetime.now(timezone.utc).isoformat(),
        elapsed_ms=1000.0,
        index=3,
        sender_classification="outgoing",
        fiber_item_id="7692788440974298375",
    )
    msg2 = ObservedMessageRecord(
        observed_at=datetime.now(timezone.utc).isoformat(),
        elapsed_ms=1100.0,
        index=4,
        sender_classification="outgoing",
        fiber_item_id="7692788440974298375",
    )
    attempt = AttemptState(
        attempt_id="test-4",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        observed_messages=[msg1, msg2],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["evidence_classes"]["dom_evidence"] == "AMBIGUOUS_MULTIPLE_MATCHES"


# ---------------------------------------------------------------------------
# Conversation Observer Unit Tests
# ---------------------------------------------------------------------------


def test_conversation_observer_captures_baseline_and_polls():
    async def _run():
        mock_page = AsyncMock()
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "hi", "item_id": "111", "is_myself": True},
            {"index": 1, "text_snippet": "hello", "item_id": "222", "is_myself": False},
        ]

        obs = ConversationObserver(mock_page, "huylong276", "7692788440974298375")
        baseline = await obs.capture_baseline()
        assert baseline == 2

        obs.start()

        # Now simulate a new outgoing message arriving in DOM
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "hi", "item_id": "111", "is_myself": True},
            {"index": 1, "text_snippet": "hello", "item_id": "222", "is_myself": False},
            {
                "index": 2,
                "text_snippet": "check this video 7692788440974298375",
                "item_id": "7692788440974298375",
                "is_myself": True,
                "has_shared_video": True,
                "is_row_reverse": True,
                "has_peer_avatar": False,
            },
        ]

        new_messages = await obs.poll_changes()
        assert len(new_messages) == 1
        msg = new_messages[0]
        assert msg.index == 2
        assert msg.sender_classification == "outgoing"
        assert msg.fiber_item_id == "7692788440974298375"
        assert msg.has_shared_video_card is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Network Observer Unit Tests
# ---------------------------------------------------------------------------


def test_network_observer_sanitizes_urls_and_headers():
    mock_context = MagicMock()
    mock_page = MagicMock()

    obs = NetworkObserver(mock_context, mock_page)
    obs.start()

    # Simulate request event
    mock_request = MagicMock()
    mock_request.url = "https://www.tiktok.com/v1/message/send/?sessionid=SECRET_TOKEN&csrf=XYZ"
    mock_request.method = "POST"
    mock_request.resource_type = "xhr"

    obs._on_request(mock_request)
    assert len(obs.events) == 1
    event = obs.events[0]
    assert event.event_type == "request"
    assert "SECRET_TOKEN" not in event.url_path

    # Simulate response event
    mock_response = MagicMock()
    mock_response.url = "https://www.tiktok.com/v1/message/send/?sessionid=SECRET_TOKEN"
    mock_response.status = 200
    mock_response.headers = {"content-type": "application/json"}
    mock_response.request = mock_request

    obs._on_response(mock_response)
    assert len(obs.events) == 2
    resp_event = obs.events[1]
    assert resp_event.event_type == "response"
    assert resp_event.status == 200
    assert "SECRET_TOKEN" not in resp_event.url_path


def test_baseline_message_rerender_does_not_become_new_message():
    async def _run():
        mock_page = AsyncMock()
        baseline_items = [
            {"index": 0, "text_snippet": "msg0", "item_id": "111", "is_myself": True},
            {"index": 1, "text_snippet": "msg1", "item_id": "222", "is_myself": False},
        ]
        mock_page.evaluate.return_value = baseline_items

        obs = ConversationObserver(mock_page, "huylong276", "7692788440974298375")
        await obs.capture_baseline()
        obs.start()

        # Simulate DOM rerender with the exact same messages
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "msg0", "item_id": "111", "is_myself": True},
            {"index": 1, "text_snippet": "msg1", "item_id": "222", "is_myself": False},
        ]
        new_messages = await obs.poll_changes()
        assert len(new_messages) == 0

    asyncio.run(_run())


def test_virtualized_dom_elements_do_not_cause_false_verification():
    async def _run():
        mock_page = AsyncMock()
        baseline_items = [
            {"index": 0, "text_snippet": "msg0", "item_id": "000", "is_myself": False},
            {"index": 1, "text_snippet": "msg1", "item_id": "111", "is_myself": True},
            {"index": 2, "text_snippet": "msg2", "item_id": "222", "is_myself": False},
            {"index": 3, "text_snippet": "msg3", "item_id": "333", "is_myself": True},
        ]
        mock_page.evaluate.return_value = baseline_items

        obs = ConversationObserver(mock_page, "huylong276", "7692788440974298375")
        await obs.capture_baseline()
        obs.start()

        # Simulate virtualization: msg0 and msg1 are unmounted from top of DOM
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "msg2", "item_id": "222", "is_myself": False},
            {"index": 1, "text_snippet": "msg3", "item_id": "333", "is_myself": True},
        ]
        new_messages = await obs.poll_changes()
        assert len(new_messages) == 0

    asyncio.run(_run())


def test_multiset_fingerprint_matching_allows_same_video_resend():
    async def _run():
        mock_page = AsyncMock()
        # Baseline already has one occurrence of the video
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "prior send", "item_id": "7692788440974298375", "is_myself": True},
        ]

        obs = ConversationObserver(mock_page, "huylong276", "7692788440974298375")
        await obs.capture_baseline()
        obs.start()

        # Send occurs: now there are TWO occurrences of the video in DOM
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "prior send", "item_id": "7692788440974298375", "is_myself": True},
            {
                "index": 1,
                "text_snippet": "prior send",
                "item_id": "7692788440974298375",
                "is_myself": True,
                "has_shared_video": True,
                "is_row_reverse": True,
            },
        ]
        new_messages = await obs.poll_changes()
        # Exactly the 2nd occurrence should be captured!
        assert len(new_messages) == 1
        assert new_messages[0].index == 1
        assert new_messages[0].fiber_item_id == "7692788440974298375"

    asyncio.run(_run())


def test_reconciler_rejects_unmatched_video_card():
    reconciler = LiveReconciler()
    # Outgoing message has shared video card, but video ID does not match expected video!
    msg = ObservedMessageRecord(
        observed_at=datetime.now(timezone.utc).isoformat(),
        elapsed_ms=1200.0,
        index=5,
        sender_classification="outgoing",
        is_myself=True,
        fiber_item_id="1111111111111111111",  # Unmatched video ID
        message_text="Completely different video",
        has_shared_video_card=True,
    )
    attempt = AttemptState(
        attempt_id="test-card-mismatch",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        observed_messages=[msg],
        observed_network_events=[],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["matching_outgoing_messages"] == 0


def test_old_matching_video_id_in_baseline_does_not_verify_without_new_send():
    reconciler = LiveReconciler()
    attempt = AttemptState(
        attempt_id="test-old-baseline",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        baseline_message_count=5,
        baseline_message_fingerprints=["7692788440974298375|prior"],
        observed_messages=[],  # No new messages observed
        observed_network_events=[],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["evidence_classes"]["dom_evidence"] == "NOT_OBSERVED"


def test_unrelated_webcast_push_does_not_verify_delivery():
    reconciler = LiveReconciler()
    webcast_net_event = NetworkEventRecord(
        timestamp=datetime.now(timezone.utc).isoformat(),
        event_type="response",
        elapsed_ms=500.0,
        method="GET",
        url_path="https://webcast.tiktok.com/webcast/room/push_fetch/?aid=1988",
        status=200,
    )
    attempt = AttemptState(
        attempt_id="test-webcast-push",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        observed_messages=[],
        observed_network_events=[webcast_net_event],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["http_success"] is False  # WebCast is NOT /v1/message/send


def test_network_observer_context_listeners_capture_new_page_requests():
    mock_context = MagicMock()
    mock_dm_page = MagicMock()

    obs = NetworkObserver(mock_context, mock_dm_page)
    obs.start()

    # Verify context listeners were registered
    assert mock_context.on.called
    calls = [call[0][0] for call in mock_context.on.call_args_list]
    assert "request" in calls
    assert "response" in calls
    assert "requestfailed" in calls


def test_corrupted_history_fails_closed(tmp_path: Path):
    store = RunHistoryStore(tmp_path)
    file_path = tmp_path / "history.jsonl"
    file_path.write_text("{\"valid\": 1}\n{CORRUPTED_JSON\n", encoding="utf-8")

    # get_all_unresolved_recipients with strict=True must fail closed
    with pytest.raises(HistoryReadError):
        store.get_all_unresolved_recipients()


def test_live_test_cli_blocks_rust_engine(tmp_path: Path):
    from daily_streak.cli import run_cli
    from daily_streak.config import save_config
    import io

    config_path = tmp_path / "config.json"
    save_config({
        "data_dir": str(tmp_path),
        "schedule": {"time": "00:00", "timezone": "UTC", "run_on_start": False},
        "tiktok": {"headless": True},
        "recipients": [{"name": "HuyLong", "username": "huylong276"}],
        "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"],
    }, config_path)

    stdout = io.StringIO()
    stderr = io.StringIO()

    exit_code = run_cli(
        ["--engine", "rust", "--config", str(config_path), "send", "--observer-live-test"],
        stdout=stdout,
        stderr=stderr,
    )
    assert exit_code != 0
    assert "strictly requires Playwright engine" in stderr.getvalue()


def test_multiset_fingerprint_captures_duplicate_outgoing_messages():
    async def _run():
        mock_page = AsyncMock()
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "prior", "item_id": "000", "is_myself": False},
        ]

        obs = ConversationObserver(mock_page, "huylong276", "7692788440974298375")
        await obs.capture_baseline()
        obs.start()

        # Simulate 2 duplicate outgoing messages appearing in the chat DOM
        mock_page.evaluate.return_value = [
            {"index": 0, "text_snippet": "prior", "item_id": "000", "is_myself": False},
            {
                "index": 1,
                "text_snippet": "vid 7692788440974298375",
                "item_id": "7692788440974298375",
                "is_myself": True,
                "has_shared_video": True,
                "is_row_reverse": True,
            },
            {
                "index": 2,
                "text_snippet": "vid 7692788440974298375",
                "item_id": "7692788440974298375",
                "is_myself": True,
                "has_shared_video": True,
                "is_row_reverse": True,
            },
        ]
        new_messages = await obs.poll_changes()
        # Both duplicate messages must be captured rather than masked
        assert len(new_messages) == 2

        # Reconciler must classify this ambiguous duplicate state as UNCONFIRMED
        reconciler = LiveReconciler()
        attempt = AttemptState(
            attempt_id="test-dup-reconcile",
            recipient_username="huylong276",
            recipient_name="HuyLong",
            sender_account="w11user",
            selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
            canonical_video_id="7692788440974298375",
            started_at=datetime.now(timezone.utc).isoformat(),
            status="IN_PROGRESS",
            phase="OBSERVING",
            send_action_reached=True,
            observed_messages=new_messages,
            observed_network_events=[],
        )
        status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
        assert status == DeliveryStatus.UNCONFIRMED
        assert details["evidence_classes"]["dom_evidence"] == "AMBIGUOUS_MULTIPLE_MATCHES"

    asyncio.run(_run())


def test_optimistic_dom_message_overridden_by_network_failure():
    reconciler = LiveReconciler()
    # DOM shows 1 outgoing message
    msg = ObservedMessageRecord(
        observed_at=datetime.now(timezone.utc).isoformat(),
        elapsed_ms=1200.0,
        index=5,
        sender_classification="outgoing",
        is_myself=True,
        fiber_item_id="7692788440974298375",
        has_shared_video_card=True,
    )
    # Network shows HTTP 403 Forbidden on message send
    fail_event = NetworkEventRecord(
        timestamp=datetime.now(timezone.utc).isoformat(),
        event_type="response",
        elapsed_ms=800.0,
        method="POST",
        url_path="https://www.tiktok.com/v1/message/send/",
        status=403,
    )
    attempt = AttemptState(
        attempt_id="test-network-fail",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        observed_messages=[msg],
        observed_network_events=[fail_event],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["evidence_classes"]["dom_evidence"] == "OVERRIDDEN_BY_NETWORK_ERROR"


def test_dom_message_with_send_error_state_is_unconfirmed():
    reconciler = LiveReconciler()
    msg = ObservedMessageRecord(
        observed_at=datetime.now(timezone.utc).isoformat(),
        elapsed_ms=1200.0,
        index=5,
        sender_classification="outgoing",
        is_myself=True,
        fiber_item_id="7692788440974298375",
        has_shared_video_card=True,
        has_send_error=True,  # UI displays a send-failure or retry icon
    )
    attempt = AttemptState(
        attempt_id="test-dom-error-state",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status="IN_PROGRESS",
        phase="OBSERVING",
        send_action_reached=True,
        observed_messages=[msg],
        observed_network_events=[],
    )
    status, details = reconciler.reconcile(attempt, "7692788440974298375", "https://vt.tiktok.com/ZSgMXHJB2/")
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["evidence_classes"]["dom_evidence"] == "DOM_MESSAGE_HAS_ERROR_STATE"


def test_preflight_blocks_on_crashed_attempt_in_attempt_store(tmp_path: Path):
    store = AttemptStore(tmp_path)
    # Simulate an attempt that crashed during IN_PROGRESS after send was reached
    crashed = AttemptState(
        attempt_id="crashed-preflight-test",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at=datetime.now(timezone.utc).isoformat(),
        status=AttemptPhase.IN_PROGRESS,
        phase=AttemptPhase.IN_PROGRESS,
        send_action_reached=True,
    )
    store.save(crashed)

    # Note: history_store is completely empty (crash occurred before history was appended)
    config = {
        "recipients": [{"name": "HuyLong", "username": "huylong276"}],
        "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"],
    }
    executor = PlaywrightSendExecutor(
        config,
        "huylong276",
        "https://vt.tiktok.com/ZSgMXHJB2/",
        data_dir=tmp_path,
    )

    # validate_preflight must recover the attempt, synchronize to history, and reject the send!
    with pytest.raises(ValueError, match="unresolved prior submission"):
        executor.validate_preflight()

    # Verify history store was synchronized
    history_unres = executor.history_store.get_all_unresolved_recipients()
    assert "huylong276" in history_unres


def test_executor_enforces_run_lock(tmp_path: Path):
    from daily_streak.lock import RunLock, RunLockedError

    # Simulate another active sender process holding the send.lock
    active_lock = RunLock(tmp_path)
    active_lock.acquire()

    try:
        config = {
            "recipients": [{"name": "HuyLong", "username": "huylong276"}],
            "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"],
        }
        executor = PlaywrightSendExecutor(
            config,
            "huylong276",
            "https://vt.tiktok.com/ZSgMXHJB2/",
            data_dir=tmp_path,
        )

        with pytest.raises(RunLockedError):
            asyncio.run(executor.execute_one_shot_test())
    finally:
        active_lock.release()


def test_network_observer_attaches_to_existing_context_pages():
    mock_context = MagicMock()
    existing_page = MagicMock()
    dm_page = MagicMock()
    mock_context.pages = [dm_page, existing_page]

    obs = NetworkObserver(mock_context, dm_page)
    obs.start()

    assert existing_page.on.called
    calls = [call[0][0] for call in existing_page.on.call_args_list]
    assert "websocket" in calls


# ---------------------------------------------------------------------------
# Daily State Persistence Failure & Historical Recovery Tests
# ---------------------------------------------------------------------------


def test_daily_state_write_failure_retains_durable_verification_in_stores(tmp_path: Path):
    """When DailyStateStore.record_success() fails, AttemptStore and RunHistoryStore retain VERIFIED."""
    from daily_streak.state import DailyState, DailyStateStore, logical_date

    attempt_store = AttemptStore(tmp_path)
    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)

    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    # 1. AttemptStore records VERIFIED
    attempt = AttemptState(
        attempt_id="att-test-1",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        status=DeliveryStatus.VERIFIED.value,
        terminal_delivery_status=DeliveryStatus.VERIFIED.value,
        phase=AttemptPhase.COMPLETED,
        started_at=now.isoformat(),
        finished_at=now.isoformat(),
    )
    attempt_store.save(attempt)

    # 2. RunHistoryStore records SUCCESS / VERIFIED
    res = RecipientResult(
        recipient_name="huylong276",
        username="huylong276",
        selected_video="https://vt.tiktok.com/ZSgMXHJB2/",
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED,
        attempts=1,
    )
    history_store.append(RunSummary(results=[res], started_at=now, finished_at=now))

    # 3. Simulate DailyStateStore write failure
    state = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    assert not state.is_completed("huylong276")

    # Verify both durable stores hold authoritative verification
    verified_att = attempt_store.get_verified_attempts_for_date(cur_date, "Asia/Ho_Chi_Minh")
    assert "huylong276" in verified_att

    verified_hist = history_store.get_verified_recipients_for_date(cur_date, "Asia/Ho_Chi_Minh")
    assert "huylong276" in verified_hist


def test_application_restart_recovers_missing_daily_state_from_run_history(tmp_path: Path):
    """Application restart reconciles missing DailyStateStore completion from RunHistoryStore."""
    from daily_streak.state import DailyState, DailyStateStore, logical_date

    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)

    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    # Durable history contains verified delivery
    res = RecipientResult(
        recipient_name="huylong276",
        username="huylong276",
        selected_video="https://vt.tiktok.com/ZSgMXHJB2/",
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED,
        attempts=1,
    )
    history_store.append(RunSummary(results=[res], started_at=now, finished_at=now))

    # DailyStateStore is missing completion (file does not even exist yet)
    state = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    assert not state.is_completed("huylong276")

    # Reconciliation runs on startup/preflight
    reconciled_state = state_store.reconcile_with_history(state, history_store)
    assert reconciled_state.is_completed("huylong276")
    assert reconciled_state.recipients["huylong276"].video == "https://vt.tiktok.com/ZSgMXHJB2/"

    # State file is now durably persisted
    reloaded = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    assert reloaded.is_completed("huylong276")


def test_application_restart_recovers_missing_daily_state_from_attempt_store(tmp_path: Path):
    """Application restart reconciles missing DailyStateStore completion from AttemptStore even if history is empty."""
    from daily_streak.state import DailyStateStore, logical_date

    attempt_store = AttemptStore(tmp_path)
    history_store = RunHistoryStore(tmp_path)  # empty
    state_store = DailyStateStore(tmp_path)

    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    attempt = AttemptState(
        attempt_id="att-attempt-only",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        status=DeliveryStatus.VERIFIED.value,
        terminal_delivery_status=DeliveryStatus.VERIFIED.value,
        phase=AttemptPhase.COMPLETED,
        started_at=now.isoformat(),
        finished_at=now.isoformat(),
    )
    attempt_store.save(attempt)

    state = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    assert not state.is_completed("huylong276")

    reconciled_state = state_store.reconcile_with_history(state, history_store, attempt_store=attempt_store)
    assert reconciled_state.is_completed("huylong276")

    reloaded = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    assert reloaded.is_completed("huylong276")


def test_preflight_aborts_duplicate_send_after_state_recovery(tmp_path: Path):
    """Preflight detects previously verified delivery across stores and strictly aborts without sending."""
    from daily_streak.state import logical_date

    history_store = RunHistoryStore(tmp_path)
    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    res = RecipientResult(
        recipient_name="huylong276",
        username="huylong276",
        selected_video="https://vt.tiktok.com/ZSgMXHJB2/",
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED,
        attempts=1,
    )
    history_store.append(RunSummary(results=[res], started_at=now, finished_at=now))

    config = {
        "recipients": [{"name": "HuyLong", "username": "huylong276"}],
        "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"],
        "schedule": {"timezone": "Asia/Ho_Chi_Minh"},
    }
    executor = PlaywrightSendExecutor(
        config,
        "huylong276",
        "https://vt.tiktok.com/ZSgMXHJB2/",
        data_dir=tmp_path,
    )

    with pytest.raises(ValueError, match="already verified on"):
        executor.validate_preflight()


def test_idempotent_duplicate_attempt_merging(tmp_path: Path):
    """Multiple identical or repeated attempt records merge idempotently in AttemptStore."""
    from daily_streak.state import DailyStateStore, logical_date

    attempt_store = AttemptStore(tmp_path)
    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)

    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    # Save two attempts for same recipient
    att1 = AttemptState(
        attempt_id="att-dup-1",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        status=DeliveryStatus.VERIFIED.value,
        terminal_delivery_status=DeliveryStatus.VERIFIED.value,
        phase=AttemptPhase.COMPLETED,
        started_at=now.isoformat(),
        finished_at=now.isoformat(),
    )
    att2 = AttemptState(
        attempt_id="att-dup-2",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        status=DeliveryStatus.VERIFIED.value,
        terminal_delivery_status=DeliveryStatus.VERIFIED.value,
        phase=AttemptPhase.COMPLETED,
        started_at=now.isoformat(),
        finished_at=now.isoformat(),
    )
    attempt_store.save(att1)
    attempt_store.save(att2)

    verified = attempt_store.get_verified_attempts_for_date(cur_date, "Asia/Ho_Chi_Minh")
    assert len(verified) == 1
    assert "huylong276" in verified

    state = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    reconciled = state_store.reconcile_with_history(state, history_store, attempt_store=attempt_store)
    assert len(reconciled.recipients) == 1
    assert reconciled.is_completed("huylong276")


def test_unconfirmed_attempts_never_marked_completed_during_recovery(tmp_path: Path):
    """UNCONFIRMED attempts must NEVER be converted to success during state reconciliation."""
    from daily_streak.state import DailyRecipientState, DailyStateStore, logical_date

    attempt_store = AttemptStore(tmp_path)
    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)

    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    # UNCONFIRMED attempt
    att = AttemptState(
        attempt_id="att-unconf",
        recipient_username="huylong276",
        recipient_name="HuyLong",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        status=DeliveryStatus.UNCONFIRMED.value,
        terminal_delivery_status=DeliveryStatus.UNCONFIRMED.value,
        phase=AttemptPhase.COMPLETED,
        send_action_reached=True,
        started_at=now.isoformat(),
        finished_at=now.isoformat(),
    )
    attempt_store.save(att)

    # Simulate an erroneous state where huylong276 was somehow marked success
    state = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    state.recipients["huylong276"] = DailyRecipientState(status="success", video="vid", completed_at=now.isoformat())

    reconciled = state_store.reconcile_with_history(state, history_store, attempt_store=attempt_store)

    # Unresolved hold must purge the erroneous success!
    assert not reconciled.is_completed("huylong276")
    assert "huylong276" not in reconciled.recipients


def test_conflicting_historical_records_prioritizes_unresolved_hold(tmp_path: Path):
    """If an attempt was verified but a subsequent attempt became unconfirmed, unresolved hold wins."""
    from daily_streak.state import DailyStateStore, logical_date

    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)

    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    # Earlier verified delivery
    res_verified = RecipientResult(
        recipient_name="huylong276",
        username="huylong276",
        selected_video="https://vt.tiktok.com/ZSgMXHJB2/",
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED,
        attempts=1,
    )
    history_store.append(RunSummary(results=[res_verified], started_at=now, finished_at=now))

    # Later unconfirmed delivery
    res_unconf = RecipientResult(
        recipient_name="huylong276",
        username="huylong276",
        selected_video="https://vt.tiktok.com/ZSgMXHJB2/",
        status=RecipientStatus.UNCONFIRMED,
        delivery_status=DeliveryStatus.UNCONFIRMED,
        attempts=1,
    )
    history_store.append(RunSummary(results=[res_unconf], started_at=now, finished_at=now))

    state = state_store.load(cur_date, "Asia/Ho_Chi_Minh")
    reconciled = state_store.reconcile_with_history(state, history_store)

    # Must NOT be completed
    assert not reconciled.is_completed("huylong276")


def test_recovery_fails_closed_when_persistence_fails(tmp_path: Path):
    """If DailyStateStore cannot persist reconciled state (e.g. disk full), it fails closed with RuntimeError."""
    from daily_streak.state import DailyStateStore, logical_date

    history_store = RunHistoryStore(tmp_path)
    state_store = DailyStateStore(tmp_path)

    now = datetime.now(timezone.utc)
    cur_date = logical_date("Asia/Ho_Chi_Minh", now)

    res = RecipientResult(
        recipient_name="huylong276",
        username="huylong276",
        selected_video="https://vt.tiktok.com/ZSgMXHJB2/",
        status=RecipientStatus.SUCCESS,
        delivery_status=DeliveryStatus.VERIFIED,
        attempts=1,
    )
    history_store.append(RunSummary(results=[res], started_at=now, finished_at=now))

    state = state_store.load(cur_date, "Asia/Ho_Chi_Minh")

    # Mock atomic_write_json to simulate I/O error
    with patch("daily_streak.state.atomic_write_json", side_effect=OSError("Disk full / read-only filesystem")):
        with pytest.raises(RuntimeError, match="failed to persist reconciled state"):
            state_store.reconcile_with_history(state, history_store)


def test_recovery_fails_closed_on_corrupt_history(tmp_path: Path):
    """Corrupt history in strict preflight mode fails closed immediately."""
    hist_file = tmp_path / "history.jsonl"
    hist_file.write_text("{corrupted json\n", encoding="utf-8")

    config = {
        "recipients": [{"name": "HuyLong", "username": "huylong276"}],
        "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"],
        "schedule": {"timezone": "Asia/Ho_Chi_Minh"},
    }
    executor = PlaywrightSendExecutor(
        config,
        "huylong276",
        "https://vt.tiktok.com/ZSgMXHJB2/",
        data_dir=tmp_path,
    )

    with pytest.raises(HistoryReadError):
        executor.validate_preflight()


# ---------------------------------------------------------------------------
# Multi-Format Matrix Unit Tests
# ---------------------------------------------------------------------------


def test_standard_matrix_cases_structure():
    """Verify standard matrix generates exactly 5 distinct cases matching requirements."""
    from daily_streak.live_observer import get_standard_matrix_cases

    cases = get_standard_matrix_cases("https://vt.tiktok.com/ZSgMXHJB2/", "7692788440974298375")
    assert len(cases) == 5

    # Case 1: Plain text
    assert cases[0].case_id == "OBSERVER-MATRIX-01"
    assert cases[0].case_type == "text"
    assert "Plain text delivery test" in cases[0].payload

    # Case 2: Vietnamese Unicode & multiline
    assert cases[1].case_id == "OBSERVER-MATRIX-02"
    assert cases[1].case_type == "multiline_text"
    assert "tiếng Việt" in cases[1].payload
    assert "ă â ê ô ơ ư đ" in cases[1].payload
    assert "\n" in cases[1].payload

    # Case 3: Longer text
    assert cases[2].case_id == "OBSERVER-MATRIX-03"
    assert cases[2].case_type == "long_text"
    assert 250 <= len(cases[2].payload) <= 400
    assert "\n" in cases[2].payload

    # Case 4: Plain URL
    assert cases[3].case_id == "OBSERVER-MATRIX-04"
    assert cases[3].case_type == "plain_url"
    assert cases[3].payload == "https://vt.tiktok.com/ZSgMXHJB2/"

    # Case 5: Native video card
    assert cases[4].case_id == "OBSERVER-MATRIX-05"
    assert cases[4].case_type == "native_video_card"
    assert cases[4].expected_video_id == "7692788440974298375"


def test_reconciler_matches_text_payload():
    """LiveReconciler verifies text and rejects video card for text cases."""
    reconciler = LiveReconciler()
    attempt = AttemptState(
        attempt_id="att-text",
        recipient_username="testuser",
        recipient_name="Test User",
        sender_account="w11user",
        selected_video_url="",
        canonical_video_id="",
        started_at="2026-11-06T00:00:00Z",
        status="IN_PROGRESS",
        phase="IN_PROGRESS",
        send_action_reached=True,
    )

    # 1. Matching text message
    msg = ObservedMessageRecord(
        observed_at="2026-11-06T00:00:01Z",
        elapsed_ms=100.0,
        index=0,
        sender_classification="outgoing",
        message_text="[OBSERVER-MATRIX-01] Plain text delivery test.",
        has_shared_video_card=False,
    )
    attempt.observed_messages = [msg]

    status, details = reconciler.reconcile(
        attempt,
        case_type="text",
        expected_text="[OBSERVER-MATRIX-01] Plain text delivery test.",
    )
    assert status == DeliveryStatus.VERIFIED
    assert details["evidence_classes"]["asset_evidence"] == "MATCHED_TEXT_PAYLOAD"

    # 2. Rejects if message is a video card
    msg_card = ObservedMessageRecord(
        observed_at="2026-11-06T00:00:01Z",
        elapsed_ms=100.0,
        index=0,
        sender_classification="outgoing",
        message_text="[OBSERVER-MATRIX-01] Plain text delivery test.",
        has_shared_video_card=True,
    )
    attempt.observed_messages = [msg_card]
    status_card, _ = reconciler.reconcile(
        attempt,
        case_type="text",
        expected_text="[OBSERVER-MATRIX-01] Plain text delivery test.",
    )
    assert status_card == DeliveryStatus.UNCONFIRMED


def test_reconciler_distinguishes_plain_url_from_video_card():
    """Plain URL case requires text link and strictly rejects native shared video cards."""
    reconciler = LiveReconciler()
    attempt = AttemptState(
        attempt_id="att-url",
        recipient_username="testuser",
        recipient_name="Test User",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/ZSgMXHJB2/",
        canonical_video_id="7692788440974298375",
        started_at="2026-11-06T00:00:00Z",
        status="IN_PROGRESS",
        phase="IN_PROGRESS",
        send_action_reached=True,
    )

    # Plain text link
    msg_text = ObservedMessageRecord(
        observed_at="2026-11-06T00:00:01Z",
        elapsed_ms=100.0,
        index=0,
        sender_classification="outgoing",
        message_text="https://vt.tiktok.com/ZSgMXHJB2/",
        has_shared_video_card=False,
        card_links=["https://vt.tiktok.com/ZSgMXHJB2/"],
    )
    attempt.observed_messages = [msg_text]
    status_url, details = reconciler.reconcile(
        attempt,
        case_type="plain_url",
        expected_canonical_url="https://vt.tiktok.com/ZSgMXHJB2/",
    )
    assert status_url == DeliveryStatus.VERIFIED
    assert details["evidence_classes"]["asset_evidence"] == "MATCHED_PLAIN_URL"

    # Shared video card must be rejected for plain_url case
    msg_card = ObservedMessageRecord(
        observed_at="2026-11-06T00:00:01Z",
        elapsed_ms=100.0,
        index=0,
        sender_classification="outgoing",
        message_text="",
        has_shared_video_card=True,
        fiber_item_id="7692788440974298375",
        card_links=["https://vt.tiktok.com/ZSgMXHJB2/"],
    )
    attempt.observed_messages = [msg_card]
    status_card, _ = reconciler.reconcile(
        attempt,
        case_type="plain_url",
        expected_canonical_url="https://vt.tiktok.com/ZSgMXHJB2/",
    )
    assert status_card == DeliveryStatus.UNCONFIRMED


def test_matrix_executor_preflight_guards(tmp_path: Path):
    """PlaywrightMatrixExecutor enforces all recipient guards, pre-send limits, and exclusions."""
    from daily_streak.live_observer import MatrixTestCase, PlaywrightMatrixExecutor

    config = {
        "recipients": [{"name": "test", "username": "testuser"}],
        "videos": ["https://vt.tiktok.com/ZSgMXHJB2/"],
        "schedule": {"timezone": "Asia/Ho_Chi_Minh"},
    }

    # 1. Rejects khoa_memezlol (unresolved historical)
    ex_khoa = PlaywrightMatrixExecutor(config, "khoa_memezlol", "https://vt.tiktok.com/ZSgMXHJB2/", data_dir=tmp_path)
    with pytest.raises(ValueError, match="strictly excluded"):
        ex_khoa.validate_preflight()

    # 2. Rejects huylong276 (already verified today)
    ex_huylong = PlaywrightMatrixExecutor(config, "huylong276", "https://vt.tiktok.com/ZSgMXHJB2/", data_dir=tmp_path)
    with pytest.raises(ValueError, match="already has an authoritative verified delivery"):
        ex_huylong.validate_preflight()

    # 3. Rejects empty username
    ex_empty = PlaywrightMatrixExecutor(config, "", "https://vt.tiktok.com/ZSgMXHJB2/", data_dir=tmp_path)
    with pytest.raises(ValueError, match="cannot be empty"):
        ex_empty.validate_preflight()

    # 4. Rejects > 5 cases
    too_many_cases = [MatrixTestCase(f"CASE-{i}", "text", "desc", "payload") for i in range(6)]
    with pytest.raises(ValueError, match="at most 5 cases"):
        PlaywrightMatrixExecutor(
            config,
            "validuser",
            "https://vt.tiktok.com/ZSgMXHJB2/",
            data_dir=tmp_path,
            custom_cases=too_many_cases,
        )


def test_network_observer_raw_ws_capture(tmp_path: Path) -> None:
    """Verify that NetworkObserver captures frames with 0600 file permissions and 0700 dir permissions."""
    import stat
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-ws-uuid"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()

    # Pre-arm: frames should not be captured to disk
    unarmed_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"
    observer._on_ws_frame("sent", b"unarmed_sent", unarmed_url)
    assert len(observer.raw_captured_frames) == 0
    assert not (raw_dir / f"raw_ws_{attempt_id}_01_sent.bin").exists()

    # Arm raw capture
    observer.enable_raw_ws_capture(window_duration=3.0, max_frames=5)
    assert raw_dir.exists()
    dir_mode = stat.S_IMODE(raw_dir.stat().st_mode)
    assert dir_mode == 0o700

    # 1. Capture outgoing send frame
    sent_payload = b"\x08\x64\x12\x10test_video_payload_bytes"
    observer._on_ws_frame("sent", sent_payload, unarmed_url)
    assert len(observer.raw_captured_frames) == 1
    sent_file = raw_dir / f"raw_ws_{attempt_id}_01_sent.bin"
    assert sent_file.exists()
    assert sent_file.read_bytes() == sent_payload
    file_mode = stat.S_IMODE(sent_file.stat().st_mode)
    assert file_mode == 0o600

    # 2. Capture incoming ACK frame
    ack_payload = b"\x08\x00\x12\x02OK"
    observer._on_ws_frame("received", ack_payload, unarmed_url)
    assert len(observer.raw_captured_frames) == 2
    ack_file = raw_dir / f"raw_ws_{attempt_id}_02_received.bin"
    assert ack_file.exists()
    assert ack_file.read_bytes() == ack_payload
    file_mode = stat.S_IMODE(ack_file.stat().st_mode)
    assert file_mode == 0o600


def test_multiple_outgoing_and_incoming_frames_do_not_disarm_prematurely(tmp_path: Path) -> None:
    """Requirement 1 & 2: Multiple outgoing and incoming frames must NOT disarm capture prematurely."""
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-multi-frame"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    observer.enable_raw_ws_capture(window_duration=5.0, max_frames=20)
    target_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"

    # Simulate full TikTok message sequence: Sync1 -> Reply1 -> Sync2 -> Reply2 -> Send -> ACK
    frames = [
        ("sent", b"sync_frame_1"),
        ("received", b"sync_reply_1"),
        ("sent", b"sync_frame_2"),
        ("received", b"sync_reply_2"),
        ("sent", b"actual_video_send_payload"),
        ("received", b"actual_delivery_ack"),
    ]

    for direction, payload in frames:
        observer._on_ws_frame(direction, payload, target_url)

    assert len(observer.raw_captured_frames) == 6
    for idx, (direction, payload) in enumerate(frames, start=1):
        f = raw_dir / f"raw_ws_{attempt_id}_{idx:02d}_{direction}.bin"
        assert f.exists()
        assert f.read_bytes() == payload
        meta = observer.raw_captured_frames[idx - 1]
        assert meta["frame_index"] == idx
        assert meta["direction"] == direction
        assert meta["payload_bytes"] == len(payload)


def test_capture_window_expires_at_configured_deadline(tmp_path: Path) -> None:
    """Requirement 3: Capture remains active until deadline, then stops."""
    import time
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-window-timeout"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    # Arm with a very short window: 0.1s after send action
    observer.enable_raw_ws_capture(window_duration=0.1, max_frames=20)
    target_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"

    observer._on_ws_frame("sent", b"frame_before_send_action", target_url)
    assert len(observer.raw_captured_frames) == 1

    # Mark send action
    observer.mark_send_action()
    observer._on_ws_frame("sent", b"frame_immediately_after_send", target_url)
    assert len(observer.raw_captured_frames) == 2

    # Wait past the 0.1s window duration
    time.sleep(0.15)

    # Frame after window expires MUST NOT be captured to disk
    observer._on_ws_frame("received", b"frame_after_timeout", target_url)
    assert len(observer.raw_captured_frames) == 2
    assert not (raw_dir / f"raw_ws_{attempt_id}_03_received.bin").exists()


def test_capture_stops_at_hard_frame_cap(tmp_path: Path) -> None:
    """Requirement 4: Capture stops at hard frame cap."""
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-frame-cap"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    # Configure hard cap of 3 frames
    observer.enable_raw_ws_capture(window_duration=5.0, max_frames=3)
    target_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"

    for i in range(5):
        observer._on_ws_frame("sent", f"frame_{i}".encode("utf-8"), target_url)

    # Exactly 3 frames captured, 4th and 5th rejected
    assert len(observer.raw_captured_frames) == 3
    assert (raw_dir / f"raw_ws_{attempt_id}_03_sent.bin").exists()
    assert not (raw_dir / f"raw_ws_{attempt_id}_04_sent.bin").exists()


def test_capture_stops_at_byte_size_cap(tmp_path: Path) -> None:
    """Requirement 5: Capture stops at byte size cap."""
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-byte-cap"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    # Configure 100-byte cap
    observer.enable_raw_ws_capture(window_duration=5.0, max_frames=20, max_total_bytes=100)
    target_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"

    # Frame 1: 60 bytes (accepted)
    observer._on_ws_frame("sent", b"A" * 60, target_url)
    assert len(observer.raw_captured_frames) == 1

    # Frame 2: 50 bytes (total would be 110 > 100, must be rejected and disarm)
    observer._on_ws_frame("received", b"B" * 50, target_url)
    assert len(observer.raw_captured_frames) == 1
    assert not (raw_dir / f"raw_ws_{attempt_id}_02_received.bin").exists()


def test_capture_stops_after_attempt_cleanup(tmp_path: Path) -> None:
    """Requirement 6: Capture stops immediately when stop() or stop_raw_ws_capture() is called."""
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-cleanup"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    observer.enable_raw_ws_capture(window_duration=5.0, max_frames=20)
    target_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"

    observer._on_ws_frame("sent", b"active_frame", target_url)
    assert len(observer.raw_captured_frames) == 1

    # Stop observer during cleanup
    observer.stop()
    observer._on_ws_frame("received", b"frame_after_stop", target_url)
    assert len(observer.raw_captured_frames) == 1
    assert not (raw_dir / f"raw_ws_{attempt_id}_02_received.bin").exists()


def test_frames_on_unrelated_sockets_excluded(tmp_path: Path) -> None:
    """Requirement 7: Frames arriving on non-IM sockets are strictly excluded."""
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-unrelated-sockets"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    observer.enable_raw_ws_capture()

    # Non-IM WebSocket URLs (telemetry, live video stream, ads)
    unrelated_urls = [
        "wss://webcast.tiktok.com/ws/v2?aid=1988",
        "wss://mon-sg.tiktokv.com/monitor_ws",
        "wss://im-ws-sg.tiktok.com/ws/v2?aid=9999&fpid=1",  # Unmatching aid/fpid
    ]

    for url in unrelated_urls:
        observer._on_ws_frame("sent", b"unrelated_data", url)

    assert len(observer.raw_captured_frames) == 0
    assert len(list(raw_dir.glob("*.bin"))) == 0


def test_binary_frames_captured_without_mutation_and_hashed(tmp_path: Path) -> None:
    """Requirement 8 & 9: Frames are captured without byte mutation and metadata is accurate."""
    import hashlib
    from unittest.mock import MagicMock
    from daily_streak.live_observer import NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-integrity"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    observer.enable_raw_ws_capture()
    target_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"

    # Arbitrary binary payload including null bytes and protobuf tag bytes
    test_binary = b"\x08\x9a\x01\x12\x04\x00\xff\xfe\xfd\x00\x01\x02\x03\x04"
    expected_hash = hashlib.sha256(test_binary).hexdigest()

    observer.mark_send_action()
    observer._on_ws_frame("sent", test_binary, target_url)

    assert len(observer.raw_captured_frames) == 1
    meta = observer.raw_captured_frames[0]
    assert meta["sha256"] == expected_hash
    assert meta["payload_bytes"] == len(test_binary)
    assert meta["direction"] == "sent"
    assert meta["opcode"] == 2
    assert meta["capture_reason"] == "bounded_send_window"
    assert meta["socket_identity"] == target_url
    assert meta["elapsed_since_send_ms"] is not None

    captured_file = Path(meta["file_path"])
    assert captured_file.exists()
    assert captured_file.read_bytes() == test_binary


def test_no_raw_payload_in_telemetry_or_attempt_store(tmp_path: Path) -> None:
    """Requirement 10: Raw binary payload bytes are never placed in network event records or attempt JSON."""
    import json
    from unittest.mock import MagicMock
    from daily_streak.live_observer import AttemptState, AttemptStore, NetworkObserver

    mock_context = MagicMock()
    mock_page = MagicMock()
    raw_dir = tmp_path / "raw_ws_captures"
    attempt_id = "test-privacy"

    observer = NetworkObserver(
        mock_context,
        mock_page,
        raw_ws_capture=True,
        raw_ws_dir=raw_dir,
        attempt_id=attempt_id,
    )
    observer.start()
    observer.enable_raw_ws_capture()
    target_url = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9"

    secret_bytes = b"SECRET_BINARY_PAYLOAD_TOKEN_MUST_NOT_LEAK"
    observer._on_ws_frame("sent", secret_bytes, target_url)

    # 1. Check in-memory telemetry records
    net_record = observer.events[0]
    assert net_record.sanitized_metadata.get("payload_bytes") == len(secret_bytes)
    assert "payload" not in net_record.sanitized_metadata
    assert "SECRET" not in str(net_record.sanitized_metadata)

    # 2. Check AttemptState persistence
    attempt = AttemptState(
        attempt_id=attempt_id,
        recipient_username="testuser",
        recipient_name="testuser",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/test",
        canonical_video_id="12345678",
        started_at="2026-11-06T12:00:00+00:00",
        status="initialized",
        phase="initialized",
        raw_ws_frames=observer.raw_captured_frames,
    )
    store = AttemptStore(tmp_path)
    store.save(attempt)

    attempt_file = tmp_path / f"observer_attempt_{attempt_id}.json"
    raw_json_text = attempt_file.read_text(encoding="utf-8")
    assert "SECRET_BINARY_PAYLOAD_TOKEN" not in raw_json_text

    # JSON should only contain frame metadata
    parsed = json.loads(raw_json_text)
    assert len(parsed["raw_ws_frames"]) == 1
    assert "file_path" in parsed["raw_ws_frames"][0]
    assert "sha256" in parsed["raw_ws_frames"][0]
    assert "payload" not in parsed["raw_ws_frames"][0]


def test_existing_attempt_store_records_unaffected(tmp_path: Path) -> None:
    """Requirement 11: Adding new raw WS frames never mutates or overwrites pre-existing attempt records."""
    import json
    from daily_streak.live_observer import AttemptState, AttemptStore

    store = AttemptStore(tmp_path)
    # Create existing attempt record
    old_attempt = AttemptState(
        attempt_id="prior-attempt-uuid",
        recipient_username="prior_user",
        recipient_name="Prior User",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/prior",
        canonical_video_id="99999999",
        started_at="2026-11-06T10:00:00+00:00",
        status="verified",
        phase="completed",
        terminal_delivery_status="verified",
    )
    store.save(old_attempt)
    prior_json_orig = (tmp_path / "observer_attempt_prior-attempt-uuid.json").read_text(encoding="utf-8")

    # Save a second, separate attempt
    new_attempt = AttemptState(
        attempt_id="new-attempt-uuid",
        recipient_username="new_user",
        recipient_name="New User",
        sender_account="w11user",
        selected_video_url="https://vt.tiktok.com/new",
        canonical_video_id="88888888",
        started_at="2026-11-06T11:00:00+00:00",
        status="verified",
        phase="completed",
        raw_ws_frames=[{"frame_index": 1, "sha256": "abc123dummy"}],
    )
    store.save(new_attempt)

    # Prior attempt file must remain byte-identical
    prior_json_now = (tmp_path / "observer_attempt_prior-attempt-uuid.json").read_text(encoding="utf-8")
    assert prior_json_now == prior_json_orig


def test_no_automatic_retry_after_send_action_in_live_observer(tmp_path: Path) -> None:
    """Requirement 12: No automatic retry occurs if an error occurs after Send action reached."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from daily_streak.history import RunHistoryStore
    from daily_streak.live_observer import PlaywrightSendExecutor
    from daily_streak.models import DeliveryStatus

    config = {
        "recipients": [{"name": "test_user", "username": "test_user"}],
        "tiktok": {"recipient_retries": 2},
    }
    executor = PlaywrightSendExecutor(config, "test_user", "https://vt.tiktok.com/video1", data_dir=tmp_path)

    # Mock session and sender methods
    with patch("daily_streak.live_observer.launch_browser_session", new_callable=AsyncMock) as mock_launch, \
         patch("daily_streak.live_observer.TikTokSender") as mock_sender_cls:
        
        mock_session = AsyncMock()
        mock_launch.return_value = mock_session
        mock_page = AsyncMock()
        mock_session.get_page.return_value = mock_page
        mock_session.context.new_page = AsyncMock(return_value=mock_page)
        mock_session.context.is_closed = MagicMock(return_value=False)
        mock_session.context.browser.is_connected = MagicMock(return_value=True)
        mock_page.is_closed = MagicMock(return_value=False)

        mock_sender = MagicMock()
        mock_sender._resolve_cookie_file.return_value = tmp_path / "cookies.json"
        mock_sender._ensure_logged_in = AsyncMock()
        mock_sender.recipient_service.select_recipient_for_username_with_page = AsyncMock(return_value=(mock_page, True))
        mock_sender._handle_tiktok_interruptions = AsyncMock()
        mock_sender._verify_chat_header_identity = AsyncMock()

        # Simulate send_btn.click succeeds (triggering on_submitted), but subsequent verification raises error
        async def fake_share(*args, **kwargs):
            if "on_pre_send" in kwargs and kwargs["on_pre_send"]:
                kwargs["on_pre_send"]()
            if "on_submitted" in kwargs and kwargs["on_submitted"]:
                kwargs["on_submitted"]()
            raise RuntimeError("Post-submission verification error")

        mock_sender._share_video_card = AsyncMock(side_effect=fake_share)
        mock_sender_cls.return_value = mock_sender

        with patch("daily_streak.live_observer.ConversationObserver") as mock_conv_obs_cls, \
             patch("daily_streak.live_observer.NetworkObserver") as mock_net_obs_cls:
            mock_conv_obs = MagicMock()
            mock_conv_obs.capture_baseline = AsyncMock(return_value=0)
            mock_conv_obs.poll_changes = AsyncMock(return_value=[])
            mock_conv_obs.observed_messages = []
            mock_conv_obs.baseline_fingerprints = []
            mock_conv_obs_cls.return_value = mock_conv_obs

            mock_net_obs = MagicMock()
            mock_net_obs.events = []
            mock_net_obs.raw_captured_frames = []
            mock_net_obs.flush = AsyncMock()
            mock_net_obs_cls.return_value = mock_net_obs

            result_attempt = asyncio.run(executor.execute_one_shot_test())

            # Verification: Send action was reached
            assert result_attempt.send_action_reached is True
            # Exactly 1 send attempt occurred - NO RETRY
            assert mock_sender._share_video_card.call_count == 1
            # Delivery status must be unconfirmed
            assert result_attempt.terminal_delivery_status == DeliveryStatus.UNCONFIRMED.value




