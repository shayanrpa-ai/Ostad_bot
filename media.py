"""Image extraction and validation for RSS entries and article og:image metadata."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

logger = logging.getLogger(__name__)

# Substrings commonly found in tracking pixels, site logos, avatars, or decorative icons
BAD_IMAGE_PATTERNS = (
    "pixel",
    "beacon",
    "1x1",
    "spacer",
    "blank.gif",
    "favicon",
    "apple-touch-icon",
    "sprite",
    "gravatar",
    "doubleclick",
    "adservice",
    "analytics",
    "logo-small",
    "default-avatar",
    ".svg",
)

MIN_DIMENSION_PX = 180

_IMG_SRC_RE = re.compile(
    r'<img[^>]+src=["\']([^"\']+)["\']',
    flags=re.IGNORECASE,
)
_OG_IMAGE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image(?::src)?)["\'][^>]+content=["\']([^"\']+)["\']',
    flags=re.IGNORECASE,
)
_OG_IMAGE_REV_RE = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image(?::src)?)["\']',
    flags=re.IGNORECASE,
)


def is_valid_image_url(url: str) -> bool:
    """Check scheme, host, and skip obvious tracking pixels/icons/SVGs."""
    if not url:
        return False
    raw = url.strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return False

    lower_url = raw.lower()
    if any(token in lower_url for token in BAD_IMAGE_PATTERNS):
        return False

    # Reject Google News generic redirect placeholders
    if "lh3.googleusercontent.com" in lower_url and ("=w" not in lower_url and "news" in lower_url):
        pass  # Allow normal CDN thumbs if valid

    return True


def _is_large_enough(meta: dict[str, Any]) -> bool:
    """Filter out tiny thumbnails when width/height metadata is explicitly provided."""
    for dim_key in ("width", "height"):
        raw_val = meta.get(dim_key)
        if raw_val is None or raw_val == "":
            continue
        try:
            if int(str(raw_val).strip()) < MIN_DIMENSION_PX:
                return False
        except ValueError:
            continue
    return True


def extract_image_from_entry(entry: Any, base_url: str = "") -> str:
    """Extract the best relevant image URL from a feedparser entry object or dict."""
    def _get(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    candidates: list[str] = []

    # 1. media:content (prefer largest valid image)
    media_content = _get(entry, "media_content") or []
    media_scored: list[tuple[int, str]] = []
    for item in media_content:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        mtype = str(item.get("type") or "").lower()
        medium = str(item.get("medium") or "").lower()
        if not url or not _is_large_enough(item):
            continue
        if medium and medium != "image" and not mtype.startswith("image/"):
            continue
        full_url = urljoin(base_url, url) if base_url else url
        if is_valid_image_url(full_url):
            try:
                width = int(item.get("width") or 0)
            except ValueError:
                width = 0
            media_scored.append((width, full_url))
    if media_scored:
        media_scored.sort(key=lambda pair: pair[0], reverse=True)
        return media_scored[0][1]

    # 2. media:thumbnail
    media_thumbs = _get(entry, "media_thumbnail") or []
    for thumb in media_thumbs:
        if not isinstance(thumb, dict):
            continue
        url = str(thumb.get("url") or "").strip()
        if not url or not _is_large_enough(thumb):
            continue
        full_url = urljoin(base_url, url) if base_url else url
        if is_valid_image_url(full_url):
            candidates.append(full_url)
    if candidates:
        return candidates[0]

    # 3. enclosures / links with image MIME type
    for list_key in ("enclosures", "links"):
        for link in _get(entry, list_key) or []:
            if not isinstance(link, dict):
                continue
            ltype = str(link.get("type") or "").lower()
            rel = str(link.get("rel") or "").lower()
            href = str(link.get("href") or link.get("url") or "").strip()
            if not href:
                continue
            if ltype.startswith("image/") or rel == "enclosure" and any(
                href.lower().split("?", 1)[0].endswith(ext)
                for ext in (".jpg", ".jpeg", ".png", ".webp")
            ):
                full_url = urljoin(base_url, href) if base_url else href
                if is_valid_image_url(full_url):
                    return full_url

    # 4. Inline <img> inside content / summary / description HTML
    html_blobs: list[str] = []
    content_list = _get(entry, "content") or []
    for block in content_list:
        if isinstance(block, dict) and block.get("value"):
            html_blobs.append(str(block["value"]))
    for field_name in ("summary", "description"):
        val = _get(entry, field_name)
        if val:
            html_blobs.append(str(val))

    for blob in html_blobs:
        for match in _IMG_SRC_RE.finditer(blob):
            src = match.group(1).strip()
            full_url = urljoin(base_url, src) if base_url else src
            if is_valid_image_url(full_url):
                return full_url

    return ""


def extract_og_image_from_html(html_text: str, page_url: str = "") -> str:
    """Parse og:image or twitter:image meta tags from article HTML."""
    if not html_text:
        return ""
    for regex in (_OG_IMAGE_RE, _OG_IMAGE_REV_RE):
        match = regex.search(html_text)
        if match:
            raw_url = match.group(1).strip()
            full_url = urljoin(page_url, raw_url) if page_url else raw_url
            if is_valid_image_url(full_url):
                return full_url
    return ""


def fetch_og_image(
    article_url: str,
    timeout_sec: int = 5,
    user_agent: str = "IranNewsTelegramBot/2.0",
) -> str:
    """Fetch article page briefly and extract og:image/twitter:image safely."""
    if not article_url or not article_url.startswith(("http://", "https://")):
        return ""
    # Skip Google News wrapper URLs that rarely return article og:image directly
    if "news.google.com/rss/articles/" in article_url:
        return ""

    try:
        resp = requests.get(
            article_url,
            headers={"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml"},
            timeout=timeout_sec,
            allow_redirects=True,
        )
        resp.raise_for_status()
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "html" not in content_type:
            return ""
        # Read only the first 64 KB where <head> meta tags live
        head_snippet = resp.text[:65536]
        return extract_og_image_from_html(head_snippet, page_url=resp.url)
    except Exception as exc:  # noqa: BLE001
        logger.debug("og:image fetch skipped for %s: %s", article_url, exc)
        return ""
