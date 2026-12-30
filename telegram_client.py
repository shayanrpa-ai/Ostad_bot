"""Telegram Bot API client v3.20 (Unfold News Public v4).

Format rules:
  - Plain text for short posts (<= 300 chars AND < 5 parts AND < 4 newlines).
  - Bold lead + stacked <blockquote>...</blockquote> per section for longer/multi-part posts.
  - NO 'منبع:' prefix word.
  - Bold English source name right-aligned with RLM (\u200f) ONLY when independently verified
    (omitted completely when empty or 'بدون تأیید مستقل').
  - Channel signature (@Unfold_News) left-aligned with LRM (\u200e).
  - Zero flags, zero emojis, zero hashtags, zero links, disable_web_page_preview=True.
"""

from __future__ import annotations

import html
import logging
import re
import time

import requests

from translator import TranslatedNews

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LEN = 4096
TELEGRAM_MAX_CAPTION_LEN = 1024
TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"
MAX_PHOTO_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB Telegram Bot API photo limit
MAX_VIDEO_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB Telegram Bot API video limit
MEDIA_DOWNLOAD_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

RLM = "\u200f"
LRM = "\u200e"

_GOOGLE_NEWS_SUFFIX_RE = re.compile(
    r"\s*\((?:Iran\s+)?via\s+Google\s+News\)\s*$",
    flags=re.IGNORECASE,
)
# v10: strip country flags only so natural 1-3 emojis on fun/humor posts survive
_FLAG_OR_EMOJI_RE = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")
_UNVERIFIED_MARKERS = {
    "",
    "بدون تأیید مستقل",
    "بدون تایید مستقل",
    "نامشخص",
    "unknown",
    "unverified",
}


def safe_escape(text: str) -> str:
    return html.escape(text or "", quote=True)


def strip_flags_and_emojis(text: str) -> str:
    if not text:
        return ""
    cleaned = _FLAG_OR_EMOJI_RE.sub("", str(text))
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"#\S+", "", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
    cleaned = re.sub(r"^[—–\-]\s+", "", cleaned).strip()
    return cleaned


def clean_source_name(source_name: str) -> str:
    cleaned = _GOOGLE_NEWS_SUFFIX_RE.sub("", (source_name or "").strip()).strip()
    if cleaned.lower() in _UNVERIFIED_MARKERS or cleaned in _UNVERIFIED_MARKERS:
        return ""
    return cleaned


def _trim_raw_at_word(text: str, max_raw_len: int) -> str:
    if len(text) <= max_raw_len:
        return text
    if max_raw_len <= 1:
        return "…"
    cut = text[: max_raw_len - 1].rsplit(" ", 1)[0].rstrip()
    return (cut if cut else text[: max_raw_len - 1].rstrip()) + "…"


def _fit_escaped(raw_text: str, max_escaped_len: int) -> str:
    """Trim unescaped text on word boundaries so escaped HTML never splits entities."""
    if max_escaped_len <= 0 or not raw_text:
        return ""
    escaped = safe_escape(raw_text)
    if len(escaped) <= max_escaped_len:
        return escaped
    limit = min(len(raw_text), max_escaped_len)
    while limit > 1:
        candidate_raw = _trim_raw_at_word(raw_text, limit)
        candidate_esc = safe_escape(candidate_raw)
        if len(candidate_esc) <= max_escaped_len:
            return candidate_esc
        limit -= 1
    return "…"


def _build_footer(source_name: str, channel_signature: str) -> str:
    """v6: Never render any source name under posts; show only left-aligned @Unfold_News."""
    del source_name
    sig_clean = (channel_signature or "").strip()
    if not sig_clean:
        return ""
    return f"\n\n{LRM}{safe_escape(sig_clean)}"


def _collect_parts(item: TranslatedNews) -> tuple[str, list[str]]:
    lead_raw = strip_flags_and_emojis(item.lead or "")
    highlight_raw = strip_flags_and_emojis(item.highlight or "")
    sections_raw = [
        strip_flags_and_emojis(s)
        for s in (item.sections or [])
        if strip_flags_and_emojis(s)
    ]

    if not lead_raw and not highlight_raw and not sections_raw:
        body_raw = strip_flags_and_emojis(item.body or "")
        if body_raw:
            lines = [ln.strip() for ln in body_raw.splitlines() if ln.strip()]
            if lines:
                lead_raw = lines[0]
                sections_raw = lines[1:]

    extra_parts: list[str] = []
    if highlight_raw:
        extra_parts.append(highlight_raw)
    for sec in sections_raw:
        if sec != highlight_raw and sec != lead_raw:
            extra_parts.append(sec)

    if not lead_raw and extra_parts:
        lead_raw = extra_parts.pop(0)

    return lead_raw, extra_parts


def _is_short_plain_post(lead_raw: str, extra_parts: list[str]) -> bool:
    all_parts = [p for p in [lead_raw, *extra_parts] if p]
    combined = "\n".join(all_parts)
    total_chars = sum(len(p) for p in all_parts)
    newline_count = combined.count("\n")
    return total_chars <= 300 and len(all_parts) < 5 and newline_count < 4


def _render_body_html(
    lead_raw: str,
    extra_parts: list[str],
    preview_prefix: str,
    max_body_len: int,
) -> str:
    if not lead_raw and not extra_parts:
        return preview_prefix.rstrip("\n")

    use_plain = _is_short_plain_post(lead_raw, extra_parts)

    if use_plain:
        raw_plain = " ".join(p for p in [lead_raw, *extra_parts] if p).strip()
        avail = max(10, max_body_len - len(preview_prefix))
        return f"{preview_prefix}{_fit_escaped(raw_plain, avail)}"

    # Long / multi-part post: bold lead + tightly stacked <blockquote> per section
    lead_esc = safe_escape(lead_raw)
    lead_block = f"{preview_prefix}<b>{lead_esc}</b>" if lead_esc else preview_prefix.rstrip("\n")
    if len(lead_block) > max_body_len:
        avail_lead = max(10, max_body_len - len(preview_prefix) - len("<b></b>"))
        return f"{preview_prefix}<b>{_fit_escaped(lead_raw, avail_lead)}</b>"

    rendered_blocks = [lead_block] if lead_block else []
    quote_blocks: list[str] = []
    used_len = len(lead_block)
    for part in extra_parts:
        sep = "\n\n" if (rendered_blocks and not quote_blocks) else ("\n" if quote_blocks else "")
        part_esc = safe_escape(part)
        block = f"<blockquote>{part_esc}</blockquote>"
        if used_len + len(sep) + len(block) <= max_body_len:
            quote_blocks.append(block)
            used_len += len(sep) + len(block)
        else:
            avail_part = max_body_len - used_len - len(sep) - len("<blockquote></blockquote>")
            if avail_part >= 30:
                trimmed = _fit_escaped(part, avail_part)
                quote_blocks.append(f"<blockquote>{trimmed}</blockquote>")
            break

    if rendered_blocks and quote_blocks:
        return "\n\n".join(rendered_blocks) + "\n\n" + "\n".join(quote_blocks)
    if quote_blocks:
        return "\n".join(quote_blocks)
    return "\n\n".join(rendered_blocks)


def format_telegram_html(
    item: TranslatedNews,
    preview_mode: bool = False,
    channel_signature: str = "@Unfold_News",
    max_length: int = TELEGRAM_MAX_MESSAGE_LEN,
) -> str:
    """Render Unfold News v3.20 Telegram HTML."""
    lead_raw, extra_parts = _collect_parts(item)
    preview_prefix = "<b>[پیش‌نمایش]</b>\n" if preview_mode else ""
    footer = _build_footer(item.source_name, channel_signature)
    max_body_len = max(40, max_length - len(footer))

    body_html = _render_body_html(lead_raw, extra_parts, preview_prefix, max_body_len)
    return f"{body_html}{footer}"


class TelegramClient:
    """Posts news items via sendPhoto (when an image is present) or sendMessage."""

    def __init__(
        self,
        bot_token: str,
        target_chat_id: str,
        dry_run: bool = True,
        auto_publish: bool = True,
        enable_images: bool = True,
        channel_signature: str = "@Unfold_News",
        timeout_sec: int = 20,
        max_retries: int = 3,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.target_chat_id = target_chat_id.strip()
        self.dry_run = dry_run
        self.auto_publish = auto_publish
        self.enable_images = enable_images
        self.channel_signature = (channel_signature or "").strip()
        self.timeout_sec = timeout_sec
        self.max_retries = max(1, max_retries)

    def send_news(self, item: TranslatedNews) -> bool:
        video_url = getattr(item, "video_url", "") or ""
        use_video = self.enable_images and bool(video_url)
        use_photo = self.enable_images and bool(item.image_url)

        if use_video or use_photo:
            caption = format_telegram_html(
                item,
                preview_mode=not self.auto_publish,
                channel_signature=self.channel_signature,
                max_length=TELEGRAM_MAX_CAPTION_LEN,
            )
            if use_video:
                if self.send_video(video_url, caption):
                    return True
                logger.warning(
                    "sendVideo failed for '%s'; falling back to %s.",
                    (item.lead or item.highlight or item.body)[:60],
                    "sendPhoto" if use_photo else "skip",
                )
            if use_photo:
                if self.send_photo(item.image_url, caption):
                    return True
                logger.warning(
                    "sendPhoto failed for '%s'; skipping text-only post.",
                    (item.lead or item.highlight or item.body)[:60],
                )
            return False

        message_html = format_telegram_html(
            item,
            preview_mode=not self.auto_publish,
            channel_signature=self.channel_signature,
            max_length=TELEGRAM_MAX_MESSAGE_LEN,
        )
        return self.send_html(message_html)

    def _post_with_retry(self, method: str, payload: dict) -> bool:
        url = TELEGRAM_API_BASE.format(token=self.bot_token, method=method)
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = requests.post(url, json=payload, timeout=self.timeout_sec)
                if resp.status_code == 429:
                    retry_after = 5
                    try:
                        retry_after = int(
                            resp.json().get("parameters", {}).get("retry_after", 5)
                        )
                    except (ValueError, TypeError):
                        pass
                    logger.warning("Telegram 429 rate limit. Sleeping %ss...", retry_after)
                    time.sleep(retry_after)
                    continue
                if resp.status_code in {500, 502, 503, 504}:
                    raise RuntimeError(f"Telegram HTTP {resp.status_code}: {resp.text[:200]}")
                if resp.status_code == 400 and method in {"sendPhoto", "sendVideo"}:
                    logger.warning("Telegram rejected %s (HTTP 400): %s", method, resp.text[:200])
                    return False
                resp.raise_for_status()
                data = resp.json()
                if not data.get("ok"):
                    raise RuntimeError(f"Telegram API error: {data}")
                return True
            except Exception as exc:  # noqa: BLE001
                if attempt < self.max_retries:
                    backoff = min(2 ** attempt, 10)
                    logger.warning(
                        "Telegram %s attempt %d/%d failed (%s). Retrying in %ss...",
                        method,
                        attempt,
                        self.max_retries,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
                else:
                    logger.error("Telegram %s failed: %s", method, exc)
        return False

    def _download_media_bytes(self, media_url: str, max_bytes: int) -> tuple[bytes | None, str]:
        """Download media bytes safely with streaming size cap for multipart upload fallback."""
        try:
            with requests.get(
                media_url,
                headers={"User-Agent": MEDIA_DOWNLOAD_UA},
                stream=True,
                timeout=max(15, self.timeout_sec),
            ) as resp:
                resp.raise_for_status()
                content_type = (resp.headers.get("Content-Type") or "application/octet-stream").split(";", 1)[0].strip()
                content_len = resp.headers.get("Content-Length")
                if content_len:
                    try:
                        if int(content_len) > max_bytes:
                            logger.warning("Media exceeds %d bytes cap (%s); skipping upload.", max_bytes, content_len)
                            return None, content_type
                    except ValueError:
                        pass
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        logger.warning("Media stream exceeded %d bytes cap; aborting upload.", max_bytes)
                        return None, content_type
                    chunks.append(chunk)
                data = b"".join(chunks)
                return (data if data else None), content_type
        except Exception as exc:  # noqa: BLE001
            logger.warning("Media download failed for %s: %s", media_url[:80], exc)
            return None, "application/octet-stream"

    def _upload_multipart(
        self,
        method: str,
        field_name: str,
        filename: str,
        media_bytes: bytes,
        content_type: str,
        caption_html: str,
        extra_data: dict | None = None,
    ) -> bool:
        url = TELEGRAM_API_BASE.format(token=self.bot_token, method=method)
        data = {
            "chat_id": self.target_chat_id,
            "caption": caption_html,
            "parse_mode": "HTML",
        }
        if extra_data:
            data.update(extra_data)
        try:
            resp = requests.post(
                url,
                data=data,
                files={field_name: (filename, media_bytes, content_type)},
                timeout=max(30, self.timeout_sec),
            )
            resp.raise_for_status()
            body = resp.json()
            if not body.get("ok"):
                logger.warning("Telegram multipart %s error: %s", method, body)
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Telegram multipart %s upload failed: %s", method, exc)
            return False

    def send_photo(self, photo_url: str, caption_html: str) -> bool:
        if len(caption_html) > TELEGRAM_MAX_CAPTION_LEN:
            raise ValueError(
                f"Caption length {len(caption_html)} exceeds Telegram limit {TELEGRAM_MAX_CAPTION_LEN}."
            )
        if self.dry_run:
            logger.info(
                "[DRY_RUN][sendPhoto] chat=%s photo=%s\n%s\n%s",
                self.target_chat_id or "<unset>",
                photo_url,
                caption_html,
                "-" * 50,
            )
            return True
        if not self.bot_token or not self.target_chat_id:
            logger.error("TELEGRAM_BOT_TOKEN or target chat ID missing.")
            return False

        if self._post_with_retry(
            "sendPhoto",
            {
                "chat_id": self.target_chat_id,
                "photo": photo_url,
                "caption": caption_html,
                "parse_mode": "HTML",
            },
        ):
            return True

        logger.info("Retrying sendPhoto via binary multipart upload...")
        data, ctype = self._download_media_bytes(photo_url, MAX_PHOTO_UPLOAD_BYTES)
        if not data:
            return False
        return self._upload_multipart("sendPhoto", "photo", "photo.jpg", data, ctype, caption_html)

    def send_video(self, video_url: str, caption_html: str) -> bool:
        if len(caption_html) > TELEGRAM_MAX_CAPTION_LEN:
            raise ValueError(
                f"Caption length {len(caption_html)} exceeds Telegram limit {TELEGRAM_MAX_CAPTION_LEN}."
            )
        if self.dry_run:
            logger.info(
                "[DRY_RUN][sendVideo] chat=%s video=%s\n%s\n%s",
                self.target_chat_id or "<unset>",
                video_url,
                caption_html,
                "-" * 50,
            )
            return True
        if not self.bot_token or not self.target_chat_id:
            logger.error("TELEGRAM_BOT_TOKEN or target chat ID missing.")
            return False

        if self._post_with_retry(
            "sendVideo",
            {
                "chat_id": self.target_chat_id,
                "video": video_url,
                "caption": caption_html,
                "parse_mode": "HTML",
                "supports_streaming": True,
            },
        ):
            return True

        logger.info("Retrying sendVideo via binary multipart upload...")
        data, ctype = self._download_media_bytes(video_url, MAX_VIDEO_UPLOAD_BYTES)
        if not data:
            return False
        return self._upload_multipart(
            "sendVideo",
            "video",
            "video.mp4",
            data,
            ctype,
            caption_html,
            extra_data={"supports_streaming": "true"},
        )

    def send_html(self, message_html: str) -> bool:
        if len(message_html) > TELEGRAM_MAX_MESSAGE_LEN:
            raise ValueError(
                f"Message length {len(message_html)} exceeds Telegram limit {TELEGRAM_MAX_MESSAGE_LEN}."
            )
        if self.dry_run:
            logger.info(
                "[DRY_RUN][sendMessage] chat=%s\n%s\n%s",
                self.target_chat_id or "<unset>",
                message_html,
                "-" * 50,
            )
            return True
        if not self.bot_token or not self.target_chat_id:
            logger.error("TELEGRAM_BOT_TOKEN or target chat ID missing.")
            return False

        return self._post_with_retry(
            "sendMessage",
            {
                "chat_id": self.target_chat_id,
                "text": message_html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
