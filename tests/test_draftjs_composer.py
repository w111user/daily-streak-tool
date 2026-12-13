"""Tests for Draft.js DM composer input, pre-send validation, and abort guards.

These offline tests verify that:
1. Multiline text with newlines does not cause message fragmentation or premature sends.
2. Vietnamese diacritics, Unicode punctuation, empty lines, and long text are safely handled.
3. Pre-send draft validation catches mutated, corrupted, or truncated draft text before submission.
4. Premature message leaks during text entry trigger fail-closed abort guards.
5. Exactly one explicit send action occurs for one intended message.
6. Baseline fingerprint slicing fix correctly matches long text messages (>40 chars).
7. LiveReconciler correctly accepts unfragmented multiline messages and rejects fragmented ones.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import pytest
from playwright.async_api import async_playwright

from daily_streak.live_observer import (
    ConversationObserver,
    LiveReconciler,
    AttemptPhase,
    AttemptState,
    DeliveryStatus,
    ObservedMessageRecord,
    PreSendDraftMismatchError,
    PreSendPrematureSubmissionError,
    send_text_message,
)


def _ensure_compatible_playwright_driver() -> None:
    """Ensure Playwright uses a compatible Node.js driver if system package is mismatched."""
    try:
        import playwright._impl._driver as pwdriver
        node_path, cli_path = pwdriver.compute_driver_executable()
        if cli_path == "/usr/share/nodejs/playwright/cli.js":
            candidate_dirs = [
                Path(__file__).resolve().parent.parent / ".venv",
                Path(os.environ.get("VIRTUAL_ENV", "")),
            ]
            for cdir in candidate_dirs:
                if not cdir or not cdir.exists():
                    continue
                driver_dir = next(cdir.glob("lib/python*/site-packages/playwright/driver"), None)
                if driver_dir and (driver_dir / "package" / "cli.js").exists():
                    node_bin = driver_dir / "node"
                    if not node_bin.exists():
                        node_bin = Path(node_path)
                    target_cli = driver_dir / "package" / "cli.js"
                    pwdriver.compute_driver_executable = lambda: (str(node_bin), str(target_cli))
                    break
    except Exception:
        pass


_ensure_compatible_playwright_driver()


@asynccontextmanager
async def _launch_test_browser(playwright_instance: Any):
    """Launch headless browser for offline tests with deterministic cleanup."""
    browser = await playwright_instance.chromium.launch(
        executable_path="/usr/bin/google-chrome",
        headless=True,
        args=["--no-first-run", "--no-default-browser-check"],
    )
    try:
        yield browser
    finally:
        await browser.close()


def _make_mock_draftjs_html(
    *,
    initial_chat_items: list[str] | None = None,
    leak_on_input: bool = False,
    corrupt_on_input: bool = False,
    disable_execcommand: bool = False,
) -> str:
    """Generate HTML for an isolated offline test environment simulating TikTok's Draft.js DM."""
    items = initial_chat_items or ["Historical message 1", "Historical message 2"]
    rendered_items = "\n".join(
        f'<div class="chat-item" data-e2e="dm-new-chat-item">{item}</div>'
        for item in items
    )
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body>
<div id="chat-thread">
  {rendered_items}
</div>
<div class="DraftEditor-root">
  <div class="public-DraftEditor-content" contenteditable="true" role="textbox" style="border:1px solid #ccc; min-height:80px;">
    <div data-contents="true">
      <div data-block="true"><span data-text="true"><br></span></div>
    </div>
  </div>
</div>
<script>
  const ed = document.querySelector('.public-DraftEditor-content');
  const thread = document.getElementById('chat-thread');
  const leakOnInput = {str(leak_on_input).lower()};
  const corruptOnInput = {str(corrupt_on_input).lower()};
  const disableExec = {str(disable_execcommand).lower()};
  window.submitEvents = [];

  if (disableExec) {{
    document.execCommand = function() {{ return false; }};
  }}

  ed.addEventListener('input', (e) => {{
    if (leakOnInput) {{
      const div = document.createElement('div');
      div.className = 'chat-item';
      div.setAttribute('data-e2e', 'dm-new-chat-item');
      div.textContent = 'Premature Leaked Bubble';
      thread.appendChild(div);
    }}
    if (corruptOnInput) {{
      ed.innerText = 'corrupted or truncated text';
    }}
  }});

  ed.addEventListener('keydown', (e) => {{
    if (e.key === 'Enter') {{
      e.preventDefault();
      const text = (ed.innerText || ed.textContent || '').trim();
      window.submitEvents.push(text);
      const div = document.createElement('div');
      div.className = 'chat-item';
      div.setAttribute('data-e2e', 'dm-new-chat-item');
      div.textContent = text;
      thread.appendChild(div);
      ed.innerText = '';
    }}
  }});
</script>
</body>
</html>
"""


def test_draftjs_multiline_vietnamese():
    """Verify that multiline text with Vietnamese diacritics is sent as exactly one message."""
    async def _run():
        html = _make_mock_draftjs_html()
        async with async_playwright() as p:
            async with _launch_test_browser(p) as browser:
                page = await browser.new_page()
                await page.set_content(html)

                payload = (
                    "[OBSERVER-MATRIX-02]\n"
                    "Xin chào! Đây là bài kiểm tra gửi tin tiếng Việt.\n"
                    "Kiểm tra dấu câu, xuống dòng và ký tự Unicode: ă â ê ô ơ ư đ."
                )

                on_submitted_called = False

                def on_sub():
                    nonlocal on_submitted_called
                    on_submitted_called = True

                await send_text_message(page, payload, on_submitted=on_sub)

                assert on_submitted_called is True

                # Check conversation thread in DOM
                chat_items = await page.locator("[data-e2e='dm-new-chat-item']").all_inner_texts()
                # Baseline was 2 items -> should now be exactly 3 items (1 new message)
                assert len(chat_items) == 3

                # Check that submitted message contains the complete payload
                submitted_text = chat_items[-1].replace("\xa0", " ")
                for line in payload.splitlines():
                    assert line.strip() in submitted_text

                # Verify exactly one submit event occurred
                submits = await page.evaluate("window.submitEvents")
                assert len(submits) == 1

    asyncio.run(_run())


def test_draftjs_long_text_multiple_lines():
    """Verify that long text (300+ chars) with line breaks and punctuation sends as one draft."""
    async def _run():
        html = _make_mock_draftjs_html()
        async with async_playwright() as p:
            async with _launch_test_browser(p) as browser:
                page = await browser.new_page()
                await page.set_content(html)

                payload = (
                    "[OBSERVER-MATRIX-03]\n"
                    "Đoạn văn dài kiểm tra độ ổn định của bộ soạn thảo tin nhắn.\n"
                    "Hệ thống phải đảm bảo không gửi phân mảnh khi nội dung có nhiều câu, "
                    "dấu phẩy, dấu chấm hỏi (?) và dấu chấm than (!).\n"
                    "Ký tự đặc biệt: « “trích dẫn” » — gạch ngang và dấu ba chấm… ✨🎉"
                )

                await send_text_message(page, payload)

                chat_items = await page.locator("[data-e2e='dm-new-chat-item']").all_inner_texts()
                assert len(chat_items) == 3

                submits = await page.evaluate("window.submitEvents")
                assert len(submits) == 1
                assert "Đoạn văn dài" in submits[0]
                assert "✨🎉" in submits[0]

    asyncio.run(_run())


def test_draftjs_empty_lines_preservation():
    """Verify that text with empty lines (paragraphs) does not trigger fragmentation."""
    async def _run():
        html = _make_mock_draftjs_html()
        async with async_playwright() as p:
            async with _launch_test_browser(p) as browser:
                page = await browser.new_page()
                await page.set_content(html)

                payload = "Đoạn mở đầu.\n\nĐoạn thứ hai sau một dòng trống.\n\n\nĐoạn kết thúc."

                await send_text_message(page, payload)

                chat_items = await page.locator("[data-e2e='dm-new-chat-item']").all_inner_texts()
                assert len(chat_items) == 3

                submits = await page.evaluate("window.submitEvents")
                assert len(submits) == 1
                assert "Đoạn mở đầu." in submits[0]
                assert "Đoạn thứ hai" in submits[0]
                assert "Đoạn kết thúc." in submits[0]

    asyncio.run(_run())


def test_draftjs_fallback_to_fill_when_execcommand_fails():
    """Verify that if execCommand fails/returns false, fallback to fill() succeeds and validates."""
    async def _run():
        html = _make_mock_draftjs_html(disable_execcommand=True)
        async with async_playwright() as p:
            async with _launch_test_browser(p) as browser:
                page = await browser.new_page()
                await page.set_content(html)

                payload = "Tin nhắn thử nghiệm chế độ fallback qua fill()."
                await send_text_message(page, payload)

                chat_items = await page.locator("[data-e2e='dm-new-chat-item']").all_inner_texts()
                assert len(chat_items) == 3
                assert payload in chat_items[-1]

    asyncio.run(_run())


def test_draftjs_premature_leak_aborts_before_send():
    """Verify that if the editor leaks an outgoing chat bubble during text insertion, send aborts."""
    async def _run():
        html = _make_mock_draftjs_html(leak_on_input=True)
        async with async_playwright() as p:
            async with _launch_test_browser(p) as browser:
                page = await browser.new_page()
                await page.set_content(html)

                payload = "Tin nhắn thử nghiệm phát hiện rò rỉ trước khi gửi."

                on_submitted_called = False

                def on_sub():
                    nonlocal on_submitted_called
                    on_submitted_called = True

                with pytest.raises(PreSendPrematureSubmissionError) as exc_info:
                    await send_text_message(page, payload, on_submitted=on_sub)

                assert "Premature outgoing message detected in conversation DOM" in str(exc_info.value)
                # Submission boundary must NOT have been reached
                assert on_submitted_called is False

                # The enter key submission must NOT have fired
                submits = await page.evaluate("window.submitEvents")
                assert len(submits) == 0

    asyncio.run(_run())


def test_draftjs_corrupted_draft_mismatch_aborts():
    """Verify that if draft content in composer does not match expected payload, send aborts."""
    async def _run():
        html = _make_mock_draftjs_html(corrupt_on_input=True)
        async with async_playwright() as p:
            async with _launch_test_browser(p) as browser:
                page = await browser.new_page()
                await page.set_content(html)

                payload = "Tin nhắn mong đợi kiểm tra tính toàn vẹn của bản nháp."

                on_submitted_called = False

                def on_sub():
                    nonlocal on_submitted_called
                    on_submitted_called = True

                with pytest.raises(PreSendDraftMismatchError) as exc_info:
                    await send_text_message(page, payload, on_submitted=on_sub)

                assert "Draft content mismatch in composer" in str(exc_info.value)
                assert on_submitted_called is False

                submits = await page.evaluate("window.submitEvents")
                assert len(submits) == 0

    asyncio.run(_run())


def test_draftjs_missing_line_in_draft_aborts():
    """Verify that if a line is missing from composer draft, validation aborts before send."""
    async def _run():
        # Setup page where input event cuts off lines
        html = """<!DOCTYPE html>
<html>
<body>
<div id="chat-thread"><div data-e2e="dm-new-chat-item">Baseline</div></div>
<div class="public-DraftEditor-content" contenteditable="true"></div>
<script>
  const ed = document.querySelector('.public-DraftEditor-content');
  ed.addEventListener('input', () => {
    // Drop the second line
    ed.innerText = 'Line 1';
  });
</script>
</body>
</html>"""
        async with async_playwright() as p:
            async with _launch_test_browser(p) as browser:
                page = await browser.new_page()
                await page.set_content(html)

                payload = "Line 1\nLine 2"
                with pytest.raises(PreSendDraftMismatchError):
                    await send_text_message(page, payload)

    asyncio.run(_run())


def test_baseline_fingerprint_operator_precedence_fix():
    """Verify that long snippets (>40 chars) are sliced symmetrically in baseline and poll."""
    async def _run():
        class FakePage:
            async def evaluate(self, script):
                return [
                    {
                        "index": 0,
                        "item_id": "item123",
                        "text_snippet": "[OBSERVER-MATRIX-01] Plain text delivery test exceeding forty characters.",
                        "is_myself": True,
                        "has_shared_video": False,
                        "links": [],
                        "has_send_error": False,
                    }
                ]

        obs = ConversationObserver(FakePage(), "testuser", "vid123")
        baseline_count = await obs.capture_baseline()
        assert baseline_count == 1
        # Check that baseline fingerprint is sliced to 40 characters
        assert len(obs.baseline_fingerprints) == 1
        fp = obs.baseline_fingerprints[0]
        expected_snippet = "[OBSERVER-MATRIX-01] Plain text delivery test exceeding forty characters."[:40]
        assert fp == f"item123|{expected_snippet}"
        assert len(fp.split("|")[1]) == 40

        # Polling the exact same items should produce 0 new observed messages
        obs.start()
        new_messages = await obs.poll_changes()
        assert len(new_messages) == 0

    asyncio.run(_run())


def test_reconciler_unfragmented_multiline_verified():
    """Verify LiveReconciler returns VERIFIED when exactly one complete multiline message is observed."""
    payload = (
        "[OBSERVER-MATRIX-02]\n"
        "Xin chào! Đây là bài kiểm tra gửi tin tiếng Việt.\n"
        "Kiểm tra dấu câu, xuống dòng và ký tự Unicode: ă â ê ô ơ ư đ."
    )
    attempt = AttemptState(
        attempt_id="att-test-multi-01",
        recipient_username="testuser",
        recipient_name="testuser",
        sender_account="w11user",
        selected_video_url="",
        canonical_video_id="",
        started_at="2026-11-06T10:00:00+00:00",
        status=AttemptPhase.IN_PROGRESS,
        phase=AttemptPhase.IN_PROGRESS,
        case_id="OBSERVER-MATRIX-02",
        case_type="multiline_text",
        expected_payload=payload,
        send_action_reached=True,
    )

    # Simulate exactly one newly added outgoing message with matching text
    msg = ObservedMessageRecord(
        observed_at="2026-11-06T10:00:02+00:00",
        elapsed_ms=2000.0,
        index=3,
        sender_classification="outgoing",
        message_text=payload,
    )
    attempt.observed_messages = [msg]

    reconciler = LiveReconciler()
    status, details = reconciler.reconcile(
        attempt,
        case_type="multiline_text",
        expected_text=payload,
    )

    assert status == DeliveryStatus.VERIFIED
    assert details["matching_outgoing_messages"] == 1
    assert details["evidence_classes"]["dom_evidence"] == "DIRECTLY_OBSERVED"


def test_reconciler_fragmented_bubbles_returns_unconfirmed():
    """Verify LiveReconciler returns UNCONFIRMED if fragmented bubbles occur (as seen in live test)."""
    payload = (
        "[OBSERVER-MATRIX-02]\n"
        "Xin chào! Đây là bài kiểm tra gửi tin tiếng Việt.\n"
        "Kiểm tra dấu câu, xuống dòng và ký tự Unicode: ă â ê ô ơ ư đ."
    )
    attempt = AttemptState(
        attempt_id="att-test-multi-02",
        recipient_username="testuser",
        recipient_name="testuser",
        sender_account="w11user",
        selected_video_url="",
        canonical_video_id="",
        started_at="2026-11-06T10:00:00+00:00",
        status=AttemptPhase.IN_PROGRESS,
        phase=AttemptPhase.IN_PROGRESS,
        case_id="OBSERVER-MATRIX-02",
        case_type="multiline_text",
        expected_payload=payload,
        send_action_reached=True,
    )

    # 3 fragmented bubbles as observed in the live experiment
    attempt.observed_messages = [
        ObservedMessageRecord(
            observed_at="2026-11-06T10:00:01+00:00",
            elapsed_ms=1000.0,
            index=5,
            sender_classification="outgoing",
            message_text="[OBSERVER-MATRIX-02]",
        ),
        ObservedMessageRecord(
            observed_at="2026-11-06T10:00:02+00:00",
            elapsed_ms=2000.0,
            index=6,
            sender_classification="outgoing",
            message_text="[OBSERVER-MATRIX-02]Xin chào! Đây là bài kiểm tra gửi tin tiếng Việt.",
        ),
        ObservedMessageRecord(
            observed_at="2026-11-06T10:00:03+00:00",
            elapsed_ms=3000.0,
            index=7,
            sender_classification="outgoing",
            message_text="[OBSERVER-MATRIX-02]Xin chào! Đây là bài kiểm tra gửi tin tiếng Việt.Kiểm tra dấu câu, xuống dòng và ký tự Unicode: ă â ê ô ơ ư đ.",
        ),
    ]

    reconciler = LiveReconciler()
    status, details = reconciler.reconcile(
        attempt,
        case_type="multiline_text",
        expected_text=payload,
    )

    # Because none of the 3 fragmented bubbles had the exact spaced text, matching count is 0
    # And status must be UNCONFIRMED
    assert status == DeliveryStatus.UNCONFIRMED
    assert details["matching_outgoing_messages"] == 0
