"""Automatic original source finder v3.8 using multi-step free Google News RSS search.

Zero paid APIs required. Used strictly for Telegram channel posts:
  1. Full Gemini-supplied English search_query (hl=en-US&gl=US&ceid=US:en).
  2. Broader/shorter English query (first 3–4 core tokens).
  3. Persian Google News RSS query (hl=fa&gl=IR&ceid=IR:fa) from rewritten body / original title.

If still no confident match is found, returns None — caller STILL publishes the post
with "منبع: بدون تأیید مستقل".
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

import requests

logger = logging.getLogger(__name__)

GOOGLE_NEWS_RSS_EN = (
    "https://news.google.com/rss/search?q={query}+when:4d&hl=en-US&gl=US&ceid=US:en"
)
GOOGLE_NEWS_RSS_FA = (
    "https://news.google.com/rss/search?q={query}+when:4d&hl=fa&gl=IR&ceid=IR:fa"
)

PREFERRED_OUTLETS = (
    "reuters",
    "associated press",
    "ap news",
    "bbc",
    "al jazeera",
    "new york times",
    "nyt",
    "washington post",
    "bloomberg",
    "financial times",
    "wall street journal",
    "wsj",
    "axios",
    "al-monitor",
    "al monitor",
    "middle east eye",
    "times of israel",
    "dw",
    "deutsche welle",
    "france 24",
    "the guardian",
    "guardian",
    "politico",
    "cnn",
    "cbs news",
    "nbc news",
    "ایسنا",
    "ایرنا",
    "بی‌بی‌سی",
    "رادیو فردا",
    "دنیای اقتصاد",
    "تسنیم",
    "مهر",
)

STOPWORDS_EN = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "are",
    "was",
    "were",
    "has",
    "have",
    "had",
    "will",
    "would",
    "about",
    "after",
    "over",
    "into",
    "near",
    "more",
    "than",
    "their",
    "there",
    "says",
    "said",
    "report",
    "reports",
    "reported",
    "breaking",
    "news",
    "latest",
    "update",
    "today",
    "amid",
}

STOPWORDS_FA = {
    "این",
    "است",
    "بود",
    "شدند",
    "کرد",
    "کردند",
    "گفت",
    "گزارش",
    "اعلام",
    "ادعا",
    "درباره",
    "امروز",
    "دیروز",
    "تازه",
    "برای",
    "آنها",
    "مقام",
    "هایی",
    "شود",
    "می",
    "در",
    "به",
    "از",
    "که",
    "با",
    "را",
    "یا",
    "هم",
    "یک",
}

_EN_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")
_FA_TOKEN_RE = re.compile(r"[\u0600-\u06FF]{3,}")
_TRAILING_SOURCE_RE = re.compile(r"\s+[-|–—]\s+([^-|–—]{2,50})$")


def _extract_tokens(text: str, lang: str = "en") -> list[str]:
    """Extract ordered, deduplicated meaningful tokens."""
    if not text:
        return []
    if lang == "fa":
        norm = text.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9").replace("\u200c", " ")
        raw = _FA_TOKEN_RE.findall(norm)
        stops = STOPWORDS_FA
    else:
        raw = _EN_TOKEN_RE.findall(text.lower())
        stops = STOPWORDS_EN

    seen: list[str] = []
    for tok in raw:
        if tok not in stops and tok not in seen:
            seen.append(tok)
    return seen


def _strip_outlet_suffix(title: str, source_name: str = "") -> str:
    clean = (title or "").strip()
    if source_name:
        suffix = f" - {source_name}"
        if clean.lower().endswith(suffix.lower()):
            return clean[: -len(suffix)].strip()
    return _TRAILING_SOURCE_RE.sub("", clean).strip()


def _is_preferred_outlet(source_name: str) -> bool:
    low = (source_name or "").lower()
    return any(p in low for p in PREFERRED_OUTLETS)


def parse_google_news_rss(xml_bytes: bytes) -> list[dict[str, str]]:
    if not xml_bytes:
        return []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        logger.debug("Google News RSS XML parse error: %s", exc)
        return []

    results: list[dict[str, str]] = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        source_el = item.find("source")
        source_name = (source_el.text or "").strip() if source_el is not None else ""
        if not source_name:
            m = _TRAILING_SOURCE_RE.search(title)
            if m:
                source_name = m.group(1).strip()
        if title and link and source_name:
            results.append({"title": title, "link": link, "source": source_name})
    return results


def score_and_select_source(
    query: str,
    candidates: list[dict[str, str]],
    lang: str = "en",
    min_overlap: int = 2,
) -> tuple[str, str] | None:
    query_tokens = set(_extract_tokens(query, lang=lang))
    if len(query_tokens) < min_overlap or not candidates:
        return None

    best_score = -1.0
    best_match: tuple[str, str] | None = None

    for cand in candidates:
        source_name = (cand.get("source") or "").strip()
        link = (cand.get("link") or "").strip()
        raw_title = (cand.get("title") or "").strip()
        if not source_name or not link:
            continue

        clean_title = _strip_outlet_suffix(raw_title, source_name)
        title_tokens = set(_extract_tokens(clean_title, lang=lang))
        overlap = len(query_tokens & title_tokens)
        if overlap < min_overlap:
            continue

        ratio = overlap / max(1, len(query_tokens))
        outlet_bonus = 0.6 if _is_preferred_outlet(source_name) else 0.0
        score = overlap + ratio + outlet_bonus

        if score > best_score:
            best_score = score
            best_match = (source_name, link)

    return best_match


def _run_search(
    url_template: str,
    query: str,
    lang: str,
    timeout_sec: int,
    user_agent: str,
) -> tuple[str, str] | None:
    url = url_template.format(query=quote_plus(query))
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": user_agent},
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        candidates = parse_google_news_rss(resp.content)
        return score_and_select_source(query=query, candidates=candidates, lang=lang, min_overlap=2)
    except Exception as exc:  # noqa: BLE001
        logger.debug("source_finder attempt (%s) failed for '%s': %s", lang, query, exc)
        return None


def find_source(
    search_query: str,
    fallback_text: str = "",
    timeout_sec: int = 8,
    user_agent: str = "IranNewsTelegramBot/3.8 (+https://github.com/example/telegram_news_bot)",
) -> tuple[str, str] | None:
    """Multi-step Google News RSS lookup:
    1) Full English search_query
    2) Shorter broader English query (first 3 core terms)
    3) Persian Google News RSS query using key tokens from rewritten body / title
    """
    attempts: list[tuple[str, str, str]] = []

    en_tokens = _extract_tokens(search_query or "", lang="en")
    if len(en_tokens) >= 2:
        full_en = (search_query or "").strip()
        attempts.append((GOOGLE_NEWS_RSS_EN, full_en, "en"))
        if len(en_tokens) > 3:
            short_en = " ".join(en_tokens[:3])
            if short_en.lower() != full_en.lower():
                attempts.append((GOOGLE_NEWS_RSS_EN, short_en, "en"))
    elif fallback_text:
        fb_en_tokens = _extract_tokens(fallback_text, lang="en")[:4]
        if len(fb_en_tokens) >= 2:
            attempts.append((GOOGLE_NEWS_RSS_EN, " ".join(fb_en_tokens), "en"))

    fa_tokens = _extract_tokens(fallback_text or "", lang="fa")[:5]
    if len(fa_tokens) >= 2:
        attempts.append((GOOGLE_NEWS_RSS_FA, " ".join(fa_tokens), "fa"))

    for template, query, lang in attempts:
        hit = _run_search(template, query, lang=lang, timeout_sec=timeout_sec, user_agent=user_agent)
        if hit:
            logger.debug("source_finder matched (%s) via query '%s' -> %s", lang, query, hit[0])
            return hit

    return None
