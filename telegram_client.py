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

RLM = "\u200f"
LRM = "\u200e"

_GOOGLE_NEWS_SUFFIX_RE = re.compile(
    r"\s*\((?:Iran\s+)?via\s+Google\s+News\)\s*$",
    flags=re.IGNORECASE,
)
_FLAG_OR_EMOJI_RE = re.compile(
    r"[\U0001F1E6-\U0001F1FF]{2}"
    r"|(?:[\u2600-\u27BF]|[\U0001F300-\U0001FAFF]|[\u2300-\u23FF]|[\u2B50\u2B55\u2934\u2935])\uFE0F?"
    r"|\u200d"
)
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
    cleaned_source = clean_source_name(source_name)
    sig_clean = (channel_signature or "").strip()

    lines: list[str] = []
    if cleaned_source:
        lines.append(f"{RLM}<b>{safe_escape(cleaned_source)}</b>")
    if sig_clean:
        lines.append(f"{LRM}{safe_escape(sig_clean)}")

    return ("\n\n" + "\n".join(lines)) if lines else ""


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

    # Long / multi-part post: bold lead + stacked <blockquote> per section
    lead_esc = safe_escape(lead_raw)
    lead_block = f"{preview_prefix}<b>{lead_esc}</b>" if lead_esc else preview_prefix.rstrip("\n")
    if len(lead_block) > max_body_len:
        avail_lead = max(10, max_body_len - len(preview_prefix) - len("<b></b>"))
        return f"{preview_prefix}<b>{_fit_escaped(lead_raw, avail_lead)}</b>"

    rendered_blocks = [lead_block] if lead_block else []
    used_len = len(lead_block)
    for part in extra_parts:
        sep = "\n\n" if rendered_blocks else ""
        part_esc = safe_escape(part)
        block = f"<blockquote>{part_esc}</blockquote>"
        if used_len + len(sep) + len(block) <= max_body_len:
            rendered_blocks.append(block)
            used_len += len(sep) + len(block)
        else:
            avail_part = max_body_len - used_len - len(sep) - len("<blockquote></blockquote>")
            if avail_part >= 30:
                trimmed = _fit_escaped(part, avail_part)
                rendered_blocks.append(f"<blockquote>{trimmed}</blockquote>")
            break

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
                    "sendPhoto" if use_photo else "sendMessage",
                )
            if use_photo:
                if self.send_photo(item.image_url, caption):
                    return True
                logger.warning(
                    "sendPhoto failed for '%s'; falling back to sendMessage.",
                    (item.lead or item.highlight or item.body)[:60],
                )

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

        return self._post_with_retry(
            "sendPhoto",
            {
                "chat_id": self.target_chat_id,
                "photo": photo_url,
                "caption": caption_html,
                "parse_mode": "HTML",
            },
        )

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

        return self._post_with_retry(
            "sendVideo",
            {
                "chat_id": self.target_chat_id,
                "video": video_url,
                "caption": caption_html,
                "parse_mode": "HTML",
                "supports_streaming": True,
            },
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
