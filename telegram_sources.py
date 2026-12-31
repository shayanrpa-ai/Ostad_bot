"""Lightweight adapter v3.7 for public Telegram channels via https://t.me/s/<username>.

Includes zero-cost pre-filtering for promos, very short posts, pure emoji/hashtag/link posts,
and obvious meme/troll markers before spending any Gemini API quota.
"""

from __future__ import annotations

import html
import logging
import re
from typing import Any

import requests

logger = logging.getLogger(__name__)

DEFAULT_TG_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PROMO_KEYWORDS = (
    "تبلیغات",
    "رزرو تبلیغ",
    "تخفیف ویژه",
    "ادمین تبلیغات",
    "ثبت نام رایگان",
    "ثبت‌نام رایگان",
    "سیگنال vip",
    "خرید و فروش",
    "کد تخفیف",
    "مشاوره رایگان",
    "عضویت در کانال",
    "برای سفارش",
    "کانال رسمی تبلیغات",
    "پکیج آموزشی",
    "عضو شید",
    "عضو شوید",
    "فوروارد کنید",
    "برای دوستاتون بفرستید",
    "لینک عضویت",
    "کسب درآمد",
    "قرعه‌کشی",
    "قرعه کشی",
)

# v5: allow daily drama & fun posts to reach the AI gatekeeper; only block explicit spam/cross-promo above
MEME_TROLL_MARKERS: tuple[str, ...] = ()

MIN_CLEAN_TEXT_LEN = 35

_MSG_BLOCK_SPLIT_RE = re.compile(
    r'<div[^>]+class="[^"]*tgme_widget_message_wrap[^"]*"[^>]*>',
    flags=re.IGNORECASE,
)
_DATA_POST_RE = re.compile(r'data-post="([^"]+)"', flags=re.IGNORECASE)
_TEXT_DIV_RE = re.compile(
    r'<div[^>]+class="[^"]*tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
    flags=re.IGNORECASE | re.DOTALL,
)
# v10: order-independent photo/thumbnail extraction for photo_wrap, video_thumb, grouped_wrap
_MEDIA_TAG_RE = re.compile(
    r'<(?P<tag>a|i|div|span)[^>]+>',
    flags=re.IGNORECASE | re.DOTALL,
)
_BG_URL_RE = re.compile(
    r"background-image\s*:\s*url\(['\"]?([^'\")]+)['\"]?\)",
    flags=re.IGNORECASE,
)
_MEDIA_CLASS_HINT_RE = re.compile(
    r'tgme_widget_message_(?:photo_wrap|video_thumb|grouped_wrap)',
    flags=re.IGNORECASE,
)
_VIDEO_MARKUP_RE = re.compile(
    r'tgme_widget_message_video_player|tgme_widget_message_video_thumb|'
    r'tgme_widget_message_video_wrap|tgme_widget_message_video|'
    r'video_duration|<video\b|media_not_supported|message_media_not_supported|'
    r'tgme_widget_message_roundvideo',
    flags=re.IGNORECASE,
)
_VIDEO_SRC_RE = re.compile(
    r'<video[^>]+(?:data-video|data-src|src)=[\'\"]([^\'\"]+)[\'\"][^>]*>',
    flags=re.IGNORECASE,
)
_SOURCE_TAG_RE = re.compile(
    r'<source[^>]+(?:data-video|data-src|src)=[\'\"]([^\'\"]+)[\'\"][^>]*>',
    flags=re.IGNORECASE,
)
_DATA_VIDEO_ATTR_RE = re.compile(
    r'data-video=[\'\"](https?://[^\'\"]+)[\'\"]',
    flags=re.IGNORECASE,
)
_STICKER_BLOCK_RE = re.compile(
    r'tgme_widget_message_sticker|sticker_wrap|tgme_widget_message_roundvideo_player',
    flags=re.IGNORECASE,
)
_SKIP_VIDEO_SUBSTRINGS = (".tgs", "sticker", "/emoji/", "animated_emoji")
MIN_MEDIA_TEXT_LEN = 10


def _extract_photo_urls(block: str) -> list[str]:
    """Extract ALL unique photo/thumbnail URLs in order (for albums / media groups)."""
    if not block:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for match in _MEDIA_TAG_RE.finditer(block):
        tag_html = match.group(0)
        if not _MEDIA_CLASS_HINT_RE.search(tag_html):
            continue
        bg_match = _BG_URL_RE.search(tag_html)
        if not bg_match:
            continue
        candidate = html.unescape(bg_match.group(1).strip())
        if candidate.startswith(("https://", "http://")) and candidate not in seen:
            seen.add(candidate)
            urls.append(candidate)
    return urls


def _extract_photo_url(block: str) -> str:
    """Extract the first photo or video-thumbnail URL for backwards compatibility."""
    urls = _extract_photo_urls(block)
    return urls[0] if urls else ""


def _extract_video_url(block: str) -> str:
    """Extract a direct <video src/data-src> or <source src/data-src> URL, ignoring stickers."""
    if not block or _STICKER_BLOCK_RE.search(block):
        return ""
    for pattern in (_VIDEO_SRC_RE, _SOURCE_TAG_RE, _DATA_VIDEO_ATTR_RE):
        for match in pattern.finditer(block):
            candidate = html.unescape(match.group(1).strip())
            if not candidate.startswith(("https://", "http://")):
                continue
            low = candidate.lower()
            if any(tok in low for tok in _SKIP_VIDEO_SUBSTRINGS):
                continue
            return candidate
    return ""
_TIME_RE = re.compile(r'<time[^>]+datetime="([^"]+)"', flags=re.IGNORECASE)
_BR_RE = re.compile(r"<br\s*/?>", flags=re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_AT_MENTION_RE = re.compile(r"@[A-Za-z0-9_]{4,}")
_TME_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/[A-Za-z0-9_+/\-?=&]+",
    flags=re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#\S+")
_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
# v10.2: strip third-party downloader promo signatures (e.g. "⭐ دانلودر فراسیوو")
_PROMO_SIGNATURE_RE = re.compile(
    r"(?:\s*[|•·\-–—:]+\s*)?"
    r"(?:[\u2B50\u2605\u2606\U0001F31F\u2728\U0001F4AB\U0001F320]\ufe0f?\s*)*"
    r"(?:"
    r"دانلودر[\s\u200c\-_]*فرا[\s\u200c\-_]*سیو{1,2}"
    r"|فرا[\s\u200c\-_]*سیو{1,2}[\s\u200c\-_]*دانلودر"
    r"|فرا[\s\u200c\-_]*سیو{1,2}"
    r"|fara[\s\-_]*sivo(?:[\s\-_]*downloader)?"
    r")"
    r"(?:\s*[\u2B50\u2605\u2606\U0001F31F\u2728\U0001F4AB\U0001F320]\ufe0f?)*",
    flags=re.IGNORECASE,
)


def clean_telegram_text(raw_html_text: str) -> str:
    if not raw_html_text:
        return ""
    text = _BR_RE.sub("\n", raw_html_text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = _TME_LINK_RE.sub("", text)
    text = _AT_MENTION_RE.sub("", text)
    text = _PROMO_SIGNATURE_RE.sub("", text)

    cleaned_lines: list[str] = []
    for line in text.splitlines():
        ln = _MULTI_SPACE_RE.sub(" ", line).strip()
        if not ln or ln in {"🆔", "📡", "🔗", "📎", "—", "--", "___", "•••"}:
            continue
        cleaned_lines.append(ln)

    while cleaned_lines and len(cleaned_lines[-1]) <= 18 and (
        cleaned_lines[-1].startswith(("🆔", "📡", "➡️", "👉", "کانال"))
    ):
        cleaned_lines.pop()

    result = "\n".join(cleaned_lines)
    return _MULTI_NEWLINE_RE.sub("\n\n", result).strip()


def prefilter_reason(
    text: str,
    extra_blocklist: tuple[str, ...] = (),
    has_media: bool = False,
) -> str:
    """Return a non-empty skip reason if text is obvious junk/promo/meme/troll, else ''."""
    if not text:
        return "empty"

    stripped = text.strip()
    min_len = MIN_MEDIA_TEXT_LEN if has_media else MIN_CLEAN_TEXT_LEN
    if len(stripped) < min_len:
        return f"too_short({len(stripped)})"

    # Reject pure emoji/hashtag/link posts with minimal actual words
    without_links_tags = _HASHTAG_RE.sub("", _URL_RE.sub("", stripped)).strip()
    min_word_chars = 6 if has_media else 15
    if len(_WORD_CHAR_RE.findall(without_links_tags)) < min_word_chars:
        return "no_substantive_text"

    lowered = stripped.lower().replace("\u200c", " ")

    for marker in MEME_TROLL_MARKERS:
        is_word_marker = bool(_WORD_CHAR_RE.search(marker))
        if is_word_marker:
            if re.search(
                rf"(?<![A-Za-z0-9\u0600-\u06FF\u200c]){re.escape(marker)}(?![A-Za-z0-9\u0600-\u06FF\u200c])",
                lowered,
            ):
                return f"meme_troll({marker})"
        else:
            if marker in stripped:
                return f"meme_troll({marker})"

    for kw in PROMO_KEYWORDS + extra_blocklist:
        if kw.lower().replace("\u200c", " ") in lowered:
            return f"promo({kw})"

    return ""


def is_promo_or_noise(text: str, extra_blocklist: tuple[str, ...] = ()) -> bool:
    return bool(prefilter_reason(text, extra_blocklist=extra_blocklist))


def parse_telegram_channel_html_with_stats(
    page_html: str,
    channel_username: str,
    source_name: str = "",
    category: str = "iran_agency",
    filter_mode: str = "iran_only",
    max_items: int = 15,
    extra_blocklist: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], int, int]:
    """Parse posts from t.me/s/<username> HTML and return (items, raw_widget_count, prefiltered_count)."""
    if not page_html:
        return [], 0, 0
    clean_username = channel_username.lstrip("@").strip()
    display_name = (source_name or f"Telegram @{clean_username}").strip()

    chunks = _MSG_BLOCK_SPLIT_RE.split(page_html)[1:]
    raw_widget_count = len(chunks)
    prefiltered_count = 0
    items: list[dict[str, Any]] = []

    for block in reversed(chunks):
        post_match = _DATA_POST_RE.search(block)
        if not post_match:
            continue
        data_post = post_match.group(1).strip()
        if "/" not in data_post:
            continue
        post_id = data_post.rsplit("/", 1)[-1].strip()
        permalink = f"https://t.me/{clean_username}/{post_id}"

        text_match = _TEXT_DIV_RE.search(block)
        if not text_match:
            prefiltered_count += 1
            continue
        image_urls = _extract_photo_urls(block)
        image_url = image_urls[0] if image_urls else ""
        video_url = _extract_video_url(block)
        has_video_markup = bool(_VIDEO_MARKUP_RE.search(block))
        if has_video_markup and not video_url:
            prefiltered_count += 1
            logger.info(
                "Skipping Telegram video post %s: video markup present but direct video_url missing.",
                data_post,
            )
            continue
        has_media = bool(image_url or video_url)

        cleaned_text = clean_telegram_text(text_match.group(1))
        reason = prefilter_reason(
            cleaned_text,
            extra_blocklist=extra_blocklist,
            has_media=has_media,
        )
        if reason:
            prefiltered_count += 1
            logger.info(
                "Pre-filtered Telegram post %s (%s): %s",
                data_post,
                reason,
                cleaned_text.replace("\n", " ")[:60],
            )
            continue

        time_match = _TIME_RE.search(block)
        published = time_match.group(1).strip() if time_match else ""

        title = cleaned_text.splitlines()[0].strip()[:140]
        items.append(
            {
                "source_name": display_name,
                "title": title,
                "summary": cleaned_text,
                "url": permalink,
                "guid": f"tg:{data_post}",
                "published": published,
                "language": "fa",
                "category": category,
                "filter_mode": filter_mode,
                "image_url": image_url,
                "image_urls": image_urls,
                "video_url": video_url,
            }
        )
        if len(items) >= max_items:
            break

    return items, raw_widget_count, prefiltered_count


def parse_telegram_channel_html(
    page_html: str,
    channel_username: str,
    source_name: str = "",
    category: str = "iran_agency",
    filter_mode: str = "iran_only",
    max_items: int = 15,
    extra_blocklist: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    items, _, _ = parse_telegram_channel_html_with_stats(
        page_html=page_html,
        channel_username=channel_username,
        source_name=source_name,
        category=category,
        filter_mode=filter_mode,
        max_items=max_items,
        extra_blocklist=extra_blocklist,
    )
    return items


def fetch_public_telegram_channel(
    channel_cfg: dict[str, Any],
    timeout_sec: int = 10,
    user_agent: str = DEFAULT_TG_USER_AGENT,
    max_items: int = 15,
) -> list[dict[str, Any]]:
    if not channel_cfg.get("enabled", False):
        return []
    username = str(channel_cfg.get("username") or "").lstrip("@").strip()
    if not username:
        return []

    name = str(channel_cfg.get("name") or f"Telegram @{username}").strip()
    category = str(channel_cfg.get("category") or "iran_agency").strip()
    filter_mode = str(channel_cfg.get("filter_mode") or "iran_only").strip()
    url = f"https://t.me/s/{username}"

    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": DEFAULT_TG_USER_AGENT if "IranNewsTelegramBot" in user_agent else user_agent,
                "Accept-Language": "fa,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=min(timeout_sec, 10),
        )
        status_code = resp.status_code
        html_bytes = len(resp.content or b"")
        resp.raise_for_status()

        items, raw_count, prefiltered_count = parse_telegram_channel_html_with_stats(
            page_html=resp.text,
            channel_username=username,
            source_name=name,
            category=category,
            filter_mode=filter_mode,
            max_items=max_items,
        )
        if items:
            logger.info(
                "Telegram '@%s' | status=%d | bytes=%d | raw_widgets=%d | prefiltered=%d | usable=%d",
                username,
                status_code,
                html_bytes,
                raw_count,
                prefiltered_count,
                len(items),
            )
        else:
            logger.warning(
                "Telegram '@%s' returned 0 usable items | status=%d | bytes=%d | raw_widgets=%d | prefiltered=%d",
                username,
                status_code,
                html_bytes,
                raw_count,
                prefiltered_count,
            )
        return items
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Telegram '@%s' fetch failed (%s) — t.me/s/ may be restricted from this IP.",
            username,
            exc,
        )
        return []
