from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from daily_streak.videos import (
    _CANONICAL_CACHE,
    _CONTENT_ITEM_CACHE,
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


class VideoPoolAndResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        _CANONICAL_CACHE.clear()
        _CONTENT_ITEM_CACHE.clear()

    def test_extract_canonical_video_id(self) -> None:
        self.assertEqual(
            extract_canonical_video_id("https://www.tiktok.com/@user/video/7692053355551526162"),
            "7692053355551526162",
        )
        self.assertEqual(
            extract_canonical_video_id(
                "https://www.tiktok.com/@user/video/7692053355551526162?is_from_webapp=1&sender_device=pc"
            ),
            "7692053355551526162",
        )
        self.assertEqual(
            extract_canonical_video_id("https://vt.tiktok.com/ZSCaGfTRS/"),
            "ZSCaGfTRS",
        )
        self.assertEqual(
            extract_canonical_video_id("https://m.tiktok.com/v/7692053355551526162.html"),
            "7692053355551526162",
        )

    def test_extract_canonical_video_id_rejects_photo(self) -> None:
        """Ensure photo post URLs are strictly rejected from video ID extraction."""
        self.assertEqual(
            extract_canonical_video_id("https://www.tiktok.com/@user/photo/7689322532134030612"),
            "",
        )
        self.assertEqual(
            extract_canonical_video_id("https://www.tiktok.com/@user/photo/7689322532134030612?_r=1"),
            "",
        )

    def test_extract_content_item_from_url(self) -> None:
        """Validate item ID extraction and type classification across video and photo URLs."""
        # Video
        vid, vtype = extract_content_item_from_url(
            "https://www.tiktok.com/@user/video/7692053355551526162?extra=1"
        )
        self.assertEqual(vid, "7692053355551526162")
        self.assertEqual(vtype, ContentType.VIDEO)

        # Photo carousel
        pid, ptype = extract_content_item_from_url(
            "https://www.tiktok.com/@unicorns.edu/photo/7689322532134030612?_r=1&_t=ZS-9A3I0DVYJV6"
        )
        self.assertEqual(pid, "7689322532134030612")
        self.assertEqual(ptype, ContentType.PHOTO_UNSUPPORTED)

        # Unknown / non-post
        uid, utype = extract_content_item_from_url("https://www.tiktok.com/@unicorns.edu")
        self.assertIsNone(uid)
        self.assertEqual(utype, ContentType.UNKNOWN_CONTENT_TYPE)

    def test_resolve_canonical_video_direct_video_url(self) -> None:
        url = "https://www.tiktok.com/@khoa/video/7692053355551526162?extra=1"
        res_url, vid = resolve_canonical_video(url)
        self.assertEqual(res_url, url)
        self.assertEqual(vid, "7692053355551526162")
        self.assertIn(url, _CANONICAL_CACHE)

    @patch("urllib.request.urlopen")
    def test_resolve_canonical_video_with_redirect(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = "https://www.tiktok.com/@khoa/video/7692053355551526162"
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        short_url = "https://vt.tiktok.com/ZSCaGfTRS/"
        res_url, vid = resolve_canonical_video(short_url)
        self.assertEqual(res_url, "https://www.tiktok.com/@khoa/video/7692053355551526162")
        self.assertEqual(vid, "7692053355551526162")
        self.assertIn(short_url, _CANONICAL_CACHE)

        # Subsequent call should use cache
        mock_urlopen.reset_mock()
        res_url2, vid2 = resolve_canonical_video(short_url)
        self.assertEqual(res_url2, res_url)
        self.assertEqual(vid2, vid)
        mock_urlopen.assert_not_called()

    @patch("urllib.request.urlopen")
    def test_resolve_content_item_photo_carousel_redirect(self, mock_urlopen: MagicMock) -> None:
        """Test that short URL redirecting to /photo/ is classified as PHOTO_UNSUPPORTED."""
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = (
            "https://www.tiktok.com/@unicorns.edu/photo/7689322532134030612?_r=1&_t=ZS-9A3I0DVYJV6"
        )
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        short_url = "https://vt.tiktok.com/ZSbY1soeC/"
        item = resolve_content_item(short_url)
        self.assertEqual(item.content_type, ContentType.PHOTO_UNSUPPORTED)
        self.assertEqual(item.item_id, "7689322532134030612")
        self.assertFalse(item.is_supported_for_send)
        self.assertIn("PHOTO_UNSUPPORTED", item.content_type.name)
        self.assertIn("Photo Mode", item.rejection_reason or "")

        # Calling resolve_canonical_video must raise UnsupportedContentTypeError
        with self.assertRaises(UnsupportedContentTypeError) as cm:
            resolve_canonical_video(short_url)
        self.assertIn("Photo Mode", str(cm.exception))

    def test_resolve_content_item_direct_photo(self) -> None:
        """Direct photo post URL is immediately classified without network call."""
        direct_url = "https://www.tiktok.com/@unicorns.edu/photo/7689322532134030612"
        item = resolve_content_item(direct_url)
        self.assertEqual(item.content_type, ContentType.PHOTO_UNSUPPORTED)
        self.assertEqual(item.item_id, "7689322532134030612")
        self.assertFalse(item.is_supported_for_send)

        with self.assertRaises(UnsupportedContentTypeError):
            resolve_canonical_video(direct_url)

    @patch("urllib.request.urlopen")
    def test_resolve_content_item_unknown_content_type(self, mock_urlopen: MagicMock) -> None:
        """URL redirecting to profile or unknown content is classified as UNKNOWN_CONTENT_TYPE."""
        mock_resp = MagicMock()
        mock_resp.geturl.return_value = "https://www.tiktok.com/@unicorns.edu"
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        short_url = "https://vt.tiktok.com/ZSunknown/"
        item = resolve_content_item(short_url)
        self.assertEqual(item.content_type, ContentType.UNKNOWN_CONTENT_TYPE)
        self.assertIsNone(item.item_id)
        self.assertFalse(item.is_supported_for_send)

        with self.assertRaises(UnknownContentTypeError):
            resolve_canonical_video(short_url)

    @patch("urllib.request.urlopen", side_effect=Exception("network down"))
    def test_resolve_canonical_video_network_failure_fallback(self, mock_urlopen: MagicMock) -> None:
        """Network failure on short URL does not fabricate a video ID; classifies as unknown."""
        short_url = "https://vt.tiktok.com/ZSCaGfTRS/"
        item = resolve_content_item(short_url)
        self.assertEqual(item.content_type, ContentType.UNKNOWN_CONTENT_TYPE)
        self.assertFalse(item.is_supported_for_send)
        with self.assertRaises(UnknownContentTypeError):
            resolve_canonical_video(short_url)

    def test_video_pool_random_choice(self) -> None:
        config = {
            "videos": [
                "https://www.tiktok.com/@user/video/111",
                "https://www.tiktok.com/@user/video/222",
            ]
        }
        pool = VideoPool(config)
        self.assertEqual(len(pool.videos), 2)
        choice = pool.random_video()
        self.assertIn(choice, pool.videos)

    def test_video_pool_empty_raises(self) -> None:
        pool = VideoPool({"videos": []})
        with self.assertRaises(ValueError):
            pool.random_video()
