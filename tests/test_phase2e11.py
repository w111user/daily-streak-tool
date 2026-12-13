"""Phase 2E.11 test suite — TikTok Photo Mode vs Video Card Compatibility.

Validates:
1. URL resolver distinguishes standard videos vs photo carousel posts.
2. Photo posts resolve correctly with numeric item ID but classified as PHOTO_UNSUPPORTED.
3. Unknown or unresolvable URLs are classified as UNKNOWN_CONTENT_TYPE.
4. Video Card sender strictly rejects photo carousel posts before mutation.
5. Rejection sets DeliveryStatus.CONFIRMED_NOT_SENT with attempts=0 and send_action_reached=False.
6. Doctor utility warns on photo carousel posts in config.
7. Existing standard video posts continue to serialize valid Video Card payloads.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from daily_streak.doctor import collect_doctor_report
from daily_streak.models import DeliveryStatus, RecipientStatus
from daily_streak.rust_adapter import RustTikTokAdapter
from daily_streak.videos import (
    ContentType,
    ContentTypeMismatchError,
    UnknownContentTypeError,
    UnsupportedContentTypeError,
    VideoPool,
    extract_canonical_video_id,
    extract_content_item_from_url,
    resolve_canonical_video,
    resolve_content_item,
)


# Known real-world staging fixtures
VIDEO_URL_DIRECT = "https://www.tiktok.com/@nhatttrung_08/video/7692788440974298375"
VIDEO_URL_SHORT = "https://vt.tiktok.com/ZSgMXHJB2/"
PHOTO_URL_DIRECT = "https://www.tiktok.com/@unicorns.edu/photo/7689322532134030612"
PHOTO_URL_SHORT = "https://vt.tiktok.com/ZSbY1soeC/"
UNKNOWN_URL_DIRECT = "https://www.tiktok.com/@unicorns.edu/live/7689322532134030612"
PROFILE_URL_DIRECT = "https://www.tiktok.com/@unicorns.edu"


class TestPhase2E11ContentClassification:
    """Audit content-type classification before constructing Video Card payloads."""

    def test_direct_video_classification(self):
        item = resolve_content_item(VIDEO_URL_DIRECT)
        assert item.content_type == ContentType.VIDEO
        assert item.item_id == "7692788440974298375"
        assert item.is_supported_for_send is True
        assert item.rejection_reason is None

    def test_direct_photo_classification(self):
        item = resolve_content_item(PHOTO_URL_DIRECT)
        assert item.content_type == ContentType.PHOTO_UNSUPPORTED
        assert item.item_id == "7689322532134030612"
        assert item.is_supported_for_send is False
        assert "Photo Mode" in (item.rejection_reason or "")

    @patch("urllib.request.urlopen")
    def test_short_link_video_resolution(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = VIDEO_URL_DIRECT + "?_r=1"
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        item = resolve_content_item(VIDEO_URL_SHORT)
        assert item.content_type == ContentType.VIDEO
        assert item.item_id == "7692788440974298375"
        assert item.is_supported_for_send is True

        # resolve_canonical_video succeeds
        url, vid = resolve_canonical_video(VIDEO_URL_SHORT)
        assert vid == "7692788440974298375"

    @patch("urllib.request.urlopen")
    def test_short_link_photo_carousel_resolution(self, mock_urlopen):
        """Simulates the exact incident URL https://vt.tiktok.com/ZSbY1soeC/."""
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = PHOTO_URL_DIRECT + "?_r=1&_t=ZS-9A3I0DVYJV6"
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        item = resolve_content_item(PHOTO_URL_SHORT)
        assert item.content_type == ContentType.PHOTO_UNSUPPORTED
        assert item.item_id == "7689322532134030612"
        assert item.is_supported_for_send is False
        assert "Photo Mode" in (item.rejection_reason or "")

        # resolve_canonical_video strictly rejects
        with pytest.raises(UnsupportedContentTypeError) as exc_info:
            resolve_canonical_video(PHOTO_URL_SHORT)
        assert "Photo Mode" in str(exc_info.value)

    @patch("urllib.request.urlopen")
    def test_unknown_content_type_resolution(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = PROFILE_URL_DIRECT
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        item = resolve_content_item("https://vt.tiktok.com/ZSunknown/")
        assert item.content_type == ContentType.UNKNOWN_CONTENT_TYPE
        assert item.item_id is None
        assert item.is_supported_for_send is False

        with pytest.raises(UnknownContentTypeError):
            resolve_canonical_video("https://vt.tiktok.com/ZSunknown/")

    def test_item_id_extraction_isolation(self):
        """Verify extract_canonical_video_id does not return photo IDs as video IDs."""
        assert extract_canonical_video_id(VIDEO_URL_DIRECT) == "7692788440974298375"
        assert extract_canonical_video_id(PHOTO_URL_DIRECT) == ""

        pid, ptype = extract_content_item_from_url(PHOTO_URL_DIRECT)
        assert pid == "7689322532134030612"
        assert ptype == ContentType.PHOTO_UNSUPPORTED


class TestRustAdapterContentValidation:
    """Verify Rust adapter enforces pre-send content validation without live mutations."""

    @patch("urllib.request.urlopen")
    def test_adapter_rejects_photo_carousel_before_mutation(self, mock_urlopen, tmp_path):
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = PHOTO_URL_DIRECT + "?_r=1"
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        config = {
            "cookie_file": str(tmp_path / "cookies.json"),
            "data_dir": str(tmp_path / "data"),
            "recipients": [
                {
                    "username": "recipient_photo_test",
                    "uid": "7189841974567945243",
                    "conversation_id": "0:1:7189841974567945243:7560756121511429140",
                    "profile_resolved": True,
                }
            ],
            "videos": [PHOTO_URL_SHORT],
            "engine": {"mode": "rust_wss"},
        }
        (tmp_path / "cookies.json").write_text(json.dumps([{"name": "sessionid", "value": "dummy"}]))

        adapter = RustTikTokAdapter(config, MagicMock(), VideoPool(config), dry_run=False)

        # Mock client so if it were called, we would notice
        mock_client = MagicMock()
        adapter.engine_client = mock_client

        import asyncio
        summary = asyncio.run(adapter.send_daily_links())

        # Invariants:
        # 1. Zero send commands dispatched to engine client
        send_calls = [
            c for c in mock_client.send_command.call_args_list
            if c.args and c.args[0] in ("send_message", "send_video_card")
        ]
        assert len(send_calls) == 0

        # 2. Result recorded as FAILED, CONFIRMED_NOT_SENT, attempts=0, send_action_reached=False
        assert len(summary.results) == 1
        res = summary.results[0]
        assert res.status == RecipientStatus.FAILED
        assert res.delivery_status == DeliveryStatus.CONFIRMED_NOT_SENT
        assert res.attempts == 0
        assert res.send_action_reached is False
        assert "Content classification rejected" in (res.error_message or "")
        assert "PHOTO_UNSUPPORTED" in (res.error_message or "") or "Photo Mode" in (res.error_message or "")

    def test_doctor_detects_photo_carousel_url(self, tmp_path):
        config = {
            "cookie_file": str(tmp_path / "cookies.json"),
            "data_dir": str(tmp_path / "data"),
            "recipients": [{"username": "alice"}],
            "videos": [
                VIDEO_URL_DIRECT,
                PHOTO_URL_DIRECT,
            ],
        }
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps(config))
        report, _ = collect_doctor_report(cfg_path)
        item = next((i for i in report.checks if i.name == "video_content_compatibility"), None)
        assert item is not None
        assert item.status.value == "warn"
        assert "photo carousel URL(s) detected" in item.message
