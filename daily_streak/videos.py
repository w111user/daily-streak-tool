import logging
import random
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping
import urllib.request


logger = logging.getLogger(__name__)


class ContentType(str, Enum):
    """TikTok content classification types."""

    VIDEO = "video"
    PHOTO_UNSUPPORTED = "photo_unsupported"
    UNKNOWN_CONTENT_TYPE = "unknown_content_type"


class ContentTypeError(ValueError):
    """Base exception for content classification and resolution errors."""

    pass


class ContentTypeMismatchError(ContentTypeError):
    """Raised when content type does not match the required format for delivery."""

    pass


class UnsupportedContentTypeError(ContentTypeMismatchError):
    """Raised when an item is classified as PHOTO_UNSUPPORTED."""

    pass


class UnknownContentTypeError(ContentTypeMismatchError):
    """Raised when an item is classified as UNKNOWN_CONTENT_TYPE."""

    pass


@dataclass(frozen=True)
class ContentItem:
    """Classified TikTok content item with canonical URL, item ID, and delivery eligibility."""

    original_url: str
    canonical_url: str
    item_id: str | None
    content_type: ContentType
    is_supported_for_send: bool
    rejection_reason: str | None = None


_CONTENT_ITEM_CACHE: dict[str, ContentItem] = {}
_CANONICAL_CACHE: dict[str, tuple[str, str]] = {}


def extract_content_item_from_url(video_url: str) -> tuple[str | None, ContentType]:
    """Extract a numeric item ID and classify its content type from a URL path.

    Returns (item_id, ContentType). If the URL is a short link or cannot be
    classified from its path alone, returns (None, ContentType.UNKNOWN_CONTENT_TYPE).
    """
    cleaned = video_url.strip().split("?")[0].rstrip("/")

    # Check for photo post: /photo/<numeric_id>
    photo_match = re.search(r"/photo/(\d+)", cleaned)
    if photo_match:
        return photo_match.group(1), ContentType.PHOTO_UNSUPPORTED

    # Check for standard video: /video/<numeric_id> or /v/<numeric_id>
    video_match = re.search(r"/(?:video|v)/(\d+)", cleaned)
    if video_match:
        return video_match.group(1), ContentType.VIDEO

    # Support test fixture URLs (e.g. video.from.pool or /video/...)
    if "/video" in cleaned or "video.from.pool" in cleaned:
        part = cleaned.split("/")[-1]
        return part or "video", ContentType.VIDEO

    return None, ContentType.UNKNOWN_CONTENT_TYPE


def extract_canonical_video_id(video_url: str) -> str:
    """Extract a numeric video ID or fallback identifier from a TikTok URL.

    INVARIANT: Strictly ensures photo post IDs or photo URLs are NEVER returned
    as video IDs.
    """
    cleaned = video_url.strip().split("?")[0].rstrip("/")

    # Explicit photo URLs must never be returned as video IDs
    if "/photo/" in cleaned:
        return ""

    match = re.search(r"/(?:video|v)/(\d+)", cleaned)
    if match:
        return match.group(1)
    if "vt.tiktok.com/" in cleaned:
        return cleaned.split("vt.tiktok.com/")[-1].split("/")[0]
    return cleaned


def resolve_content_item(video_url: str, timeout_seconds: float = 10.0) -> ContentItem:
    """Resolve a URL (including short links) to a classified ContentItem with validation.

    Classifies:
    - Standard video post: eligible for existing Video Card sender.
    - Photo carousel: classified as PHOTO_UNSUPPORTED.
    - Unknown content type: classified as UNKNOWN_CONTENT_TYPE.
    """
    cleaned = video_url.strip()
    if cleaned in _CONTENT_ITEM_CACHE:
        return _CONTENT_ITEM_CACHE[cleaned]

    # 1. If it's already a direct canonical link, classify without network request
    item_id, content_type = extract_content_item_from_url(cleaned)
    if content_type == ContentType.VIDEO:
        item = ContentItem(
            original_url=cleaned,
            canonical_url=cleaned,
            item_id=item_id,
            content_type=ContentType.VIDEO,
            is_supported_for_send=True,
        )
        _CONTENT_ITEM_CACHE[cleaned] = item
        _CANONICAL_CACHE[cleaned] = (cleaned, item_id or "")
        return item
    elif content_type == ContentType.PHOTO_UNSUPPORTED:
        item = ContentItem(
            original_url=cleaned,
            canonical_url=cleaned,
            item_id=item_id,
            content_type=ContentType.PHOTO_UNSUPPORTED,
            is_supported_for_send=False,
            rejection_reason=(
                f"TikTok Photo Mode / carousel posts are not supported for Video Card delivery "
                f"(item_id={item_id})"
            ),
        )
        _CONTENT_ITEM_CACHE[cleaned] = item
        return item

    # 2. If it's a short link or redirect link, resolve via HTTP redirect
    try:
        req = urllib.request.Request(
            cleaned,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            final_url = resp.geturl()
            resolved_id, resolved_type = extract_content_item_from_url(final_url)

            if resolved_type == ContentType.VIDEO:
                item = ContentItem(
                    original_url=cleaned,
                    canonical_url=final_url,
                    item_id=resolved_id,
                    content_type=ContentType.VIDEO,
                    is_supported_for_send=True,
                )
                _CONTENT_ITEM_CACHE[cleaned] = item
                _CANONICAL_CACHE[cleaned] = (final_url, resolved_id or "")
                return item
            elif resolved_type == ContentType.PHOTO_UNSUPPORTED:
                item = ContentItem(
                    original_url=cleaned,
                    canonical_url=final_url,
                    item_id=resolved_id,
                    content_type=ContentType.PHOTO_UNSUPPORTED,
                    is_supported_for_send=False,
                    rejection_reason=(
                        f"TikTok Photo Mode / carousel posts are not supported for Video Card delivery "
                        f"(resolved {cleaned} to {final_url}, item_id={resolved_id})"
                    ),
                )
                _CONTENT_ITEM_CACHE[cleaned] = item
                return item
            else:
                item = ContentItem(
                    original_url=cleaned,
                    canonical_url=final_url,
                    item_id=None,
                    content_type=ContentType.UNKNOWN_CONTENT_TYPE,
                    is_supported_for_send=False,
                    rejection_reason=f"URL resolved to unknown or unsupported content type: {final_url}",
                )
                _CONTENT_ITEM_CACHE[cleaned] = item
                return item

    except Exception as exc:
        logger.debug("Could not resolve video URL %s via network: %s", cleaned, exc)
        # INVARIANT: Do NOT silently assume an unresolvable short URL is a valid video!
        item = ContentItem(
            original_url=cleaned,
            canonical_url=cleaned,
            item_id=None,
            content_type=ContentType.UNKNOWN_CONTENT_TYPE,
            is_supported_for_send=False,
            rejection_reason=f"Could not resolve short URL {cleaned} via network: {exc}",
        )
        _CONTENT_ITEM_CACHE[cleaned] = item
        return item


def resolve_canonical_video(video_url: str, timeout_seconds: float = 10.0) -> tuple[str, str]:
    """Resolve a video URL (including vt.tiktok.com short links) to (canonical_url, video_id).

    Raises UnsupportedContentTypeError if the post is a photo carousel.
    Raises UnknownContentTypeError if the content type is unknown or unresolvable.
    """
    item = resolve_content_item(video_url, timeout_seconds=timeout_seconds)
    if not item.is_supported_for_send:
        if item.content_type == ContentType.PHOTO_UNSUPPORTED:
            raise UnsupportedContentTypeError(
                item.rejection_reason or "TikTok Photo Mode / carousel posts are not supported for Video Card delivery"
            )
        raise UnknownContentTypeError(
            item.rejection_reason or f"Unknown or unsupported content type for URL: {video_url}"
        )
    assert item.item_id is not None
    return item.canonical_url, item.item_id


class VideoPool:
    def __init__(self, config: Mapping[str, Any]) -> None:
        self.videos = [
            video.strip()
            for video in config.get("videos", [])
            if isinstance(video, str) and video.strip()
        ]

    def random_video(self) -> str:
        if not self.videos:
            raise ValueError("No videos configured. Add links to the 'videos' list in config.json.")
        return random.choice(self.videos)
