#!/usr/bin/env python3
"""Main entrypoint for Unfold News Public v9 (2-Agent Free AI: Groq + Gemini)."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import feedparser
import requests

from config import Config, load_config
from filters import MultiCategoryFilter
from media import extract_image_from_entry, fetch_og_image
from source_finder import find_source
from storage import NewsStorage
from telegram_client import TelegramClient
from telegram_sources import fetch_public_telegram_channel
from translator import (
    GEMINI_API_URL,
    GROQ_API_URL,
    GeminiTranslator,
    SKIPPED_NON_NEWS,
    strip_html,
    strip_think_tags,
)
from x_adapter import XAdapter

logger = logging.getLogger("unfold_news_bot")

CATEGORY_ORDER = (
    "us_eu",
    "iran",
    "middle_east",
    "energy",
    "economy",
    "thinktank",
    "iran_agency",
    "tech",
    "x_tweet",
)

RANKER_POOL_SIZE = 30
RANKER_SNIPPET_LEN = 120
FRESHNESS_WINDOW_HOURS = 3.0


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def fetch_rss_feed(
    feed_cfg: dict[str, Any],
    timeout_sec: int,
    user_agent: str,
    max_items: int = 20,
) -> list[dict[str, Any]]:
    if not feed_cfg.get("enabled", True):
        return []
    name = (feed_cfg.get("name") or "Unknown Source").strip()
    url = (feed_cfg.get("url") or "").strip()
    if not url:
        return []

    try:
        resp = requests.get(
            url,
            headers={"User-Agent": user_agent},
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
        return parse_feed_entries(
            entries=parsed.entries[:max_items],
            source_name=name,
            language=feed_cfg.get("language", "en"),
            category=feed_cfg.get("category", "iran"),
            filter_mode=feed_cfg.get("filter_mode", "iran_only"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to fetch feed '%s': %s", name, exc)
        return []


def parse_feed_entries(
    entries: list[Any],
    source_name: str,
    language: str = "en",
    category: str = "iran",
    filter_mode: str = "iran_only",
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in entries:
        title = (getattr(entry, "title", "") or "").strip()
        link = (getattr(entry, "link", "") or "").strip()
        summary = (
            getattr(entry, "summary", "")
            or getattr(entry, "description", "")
            or ""
        ).strip()
        guid = (getattr(entry, "id", "") or link).strip()
        published = (
            getattr(entry, "published", "")
            or getattr(entry, "updated", "")
            or ""
        ).strip()
        if not title or not link:
            continue
        image_url = extract_image_from_entry(entry, base_url=link)
        items.append(
            {
                "source_name": source_name,
                "title": title,
                "summary": summary,
                "url": link,
                "guid": guid,
                "published": published,
                "language": language,
                "category": category,
                "filter_mode": filter_mode,
                "image_url": image_url,
            }
        )
    return items


def _parse_published_ts(raw_published: str) -> float | None:
    raw = (raw_published or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return None


def filter_fresh_arrivals(
    candidates: list[dict[str, Any]],
    max_age_hours: float = FRESHNESS_WINDOW_HOURS,
    min_keep: int = 3,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Keep newly arrived unseen items within max_age_hours, sorted newest-first."""
    if not candidates:
        return [], 0
    ref_ts = now_ts if now_ts is not None else time.time()
    cutoff_ts = ref_ts - (max_age_hours * 3600.0)

    fresh: list[tuple[float, dict[str, Any]]] = []
    undated: list[dict[str, Any]] = []
    stale: list[tuple[float, dict[str, Any]]] = []

    for item in candidates:
        ts = _parse_published_ts(str(item.get("published") or ""))
        if ts is None:
            undated.append(item)
        elif ts >= cutoff_ts:
            fresh.append((ts, item))
        else:
            stale.append((ts, item))

    fresh.sort(key=lambda pair: pair[0], reverse=True)
    stale.sort(key=lambda pair: pair[0], reverse=True)

    result = [item for _, item in fresh] + undated
    dropped_stale = len(stale)

    if len(result) < min_keep and stale:
        needed = min_keep - len(result)
        result.extend(item for _, item in stale[:needed])
        dropped_stale = max(0, len(stale) - needed)

    return result, dropped_stale


def select_balanced_candidates(
    candidates: list[dict[str, Any]],
    max_posts: int,
    max_per_source: int = 2,
) -> list[dict[str, Any]]:
    """Select up to max_posts via round-robin across categories and distinct sources."""
    if max_posts <= 0 or not candidates:
        return []

    cat_sources: dict[str, dict[str, deque[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(deque)
    )
    for item in candidates:
        cat = item.get("resolved_category") or item.get("category") or "iran"
        src = item.get("source_name") or "Unknown"
        cat_sources[cat][src].append(item)

    ordered_cats = [c for c in CATEGORY_ORDER if c in cat_sources]
    for c in sorted(cat_sources.keys()):
        if c not in ordered_cats:
            ordered_cats.append(c)

    cat_source_ring: dict[str, deque[str]] = {
        c: deque(sorted(cat_sources[c].keys())) for c in ordered_cats
    }

    selected: list[dict[str, Any]] = []
    source_counts: dict[str, int] = defaultdict(int)
    active_cats = deque(ordered_cats)

    while active_cats and len(selected) < max_posts:
        cat = active_cats.popleft()
        src_ring = cat_source_ring[cat]
        picked_from_cat = False

        for _ in range(len(src_ring)):
            src = src_ring.popleft()
            queue = cat_sources[cat][src]
            if not queue or source_counts[src] >= max_per_source:
                continue

            item = queue.popleft()
            selected.append(item)
            source_counts[src] += 1
            picked_from_cat = True

            if queue and source_counts[src] < max_per_source:
                src_ring.append(src)
            break

        if picked_from_cat and src_ring:
            active_cats.append(cat)

    return selected


def _extract_ranker_json(raw_text: str) -> dict[str, Any] | None:
    text = strip_think_tags(raw_text).strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


def _build_editorial_ranker_prompt(
    pool: list[dict[str, Any]],
    top_k: int,
    recent_published: list[str] | None = None,
) -> str:
    lines: list[str] = []
    for idx, item in enumerate(pool, start=1):
        title = strip_html(str(item.get("title") or ""))[:160]
        src = strip_html(str(item.get("source_name") or "Unknown"))[:50]
        cat = str(item.get("resolved_category") or item.get("category") or "iran").strip()
        media_tag = "VIDEO" if item.get("video_url") else ("PHOTO" if item.get("image_url") else "TEXT")
        snippet = strip_html(str(item.get("summary") or ""))[:RANKER_SNIPPET_LEN]
        if snippet and snippet.lower() != title.lower():
            lines.append(f"{idx}. [{media_tag}] [{src} | {cat}] {title} — {snippet}")
        else:
            lines.append(f"{idx}. [{media_tag}] [{src} | {cat}] {title}")

    last_three = (recent_published or [])[:3]
    need_fun_slot = len(last_three) >= 3 and not any("[FUN]" in s for s in last_three)
    fun_slot_banner = (
        "*** MANDATORY 3:1 FUN/DRAMA SLOT (HIGHEST PRIORITY) ***\n"
        "The last 3 published posts were ALL serious news! For this run, you MUST select a "
        "fun, humorous, interesting, viral, or daily-drama post (حاشیه روز، جالب، وایرال یا طنز) "
        "as #1 in \"selected\" if ANY suitable one exists in the candidate pool!\n\n"
        if need_fun_slot else ""
    )
    items_block = "\n".join(lines)
    return (
        fun_slot_banner
        + "You are a sharp, strictly neutral editor-in-chief of a Persian-language breaking news channel "
        "serving Iranian readers.\n"
        f"From the numbered fresh, newly arrived candidate stories below, select and rank the TOP {top_k} "
        "most important, newsworthy, distinct stories specifically for an Iranian audience.\n\n"
        "CONTENT VARIETY, MEDIA PRIORITY & ANTI-MONOTONY (CRITICAL):\n"
        "1. Do NOT pick only hard military/political/Iran-Israel news back to back! Balance the channel feed.\n"
        "2. Actively PRIORITIZE daily drama (حواشی روز), fun/viral/humorous posts (پست‌های فان/طنز), "
        "and candidates tagged [PHOTO] or [VIDEO] — ESPECIALLY whenever the most recently published post(s) "
        "below were [TEXT]-only hard politics or military news.\n"
        "3. Also include genuinely important Iran/world breaking news, economy/FX, tech/AI/science, and OSINT updates.\n"
        "4. Skip ONLY spam, ads, giveaways, referral links, cross-promo, or meaningless 1-word posts.\n\n"
        "STRICT STORY-LEVEL & 12-HOUR DEDUPLICATION:\n"
        "- NEVER repeat ANY story already published in the last 12 hours (even with minor extra details like "
        "'driver fled' after the same bus strike 15 min ago — treat it as the SAME ongoing story and SKIP it!).\n"
        "- If 2+ candidates cover the exact same event/speech/quote, select ONLY the single best item.\n"
        "- Be strictly neutral and factual with zero ideological bias.\n\n"
        "Return ONLY valid JSON in this exact format:\n"
        '{"selected": [3, 12, 1], "types": {"3": "fun", "12": "news", "1": "news"}, "reasons": {"3": "short reason"}}\n'
        f'- "selected" must contain {top_k} ordered 1-based integers (or as many distinct real news items as exist), no duplicates.\n'
        '- "types" maps each selected 1-based index string to "fun" (for drama/viral/humorous/interesting posts) or "news" (for hard/serious news).\n\n'
        + (
            "ALREADY PUBLISHED IN LAST 12 HOURS (SKIP any candidate covering the SAME event, speech, quote, statement, or news story even in a different language or wording!):\n"
            + "\n".join(f"- {t}" for t in recent_published[:20])
            + "\n\n"
            if recent_published else ""
        )
        + f"CANDIDATES:\n{items_block}\n"
    )


def _finalize_ranked_selection(
    pool: list[dict[str, Any]],
    raw_indices: list[Any],
    top_k: int,
    raw_types: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    seen_indices: set[int] = set()
    types_map = raw_types if isinstance(raw_types, dict) else {}

    for entry in raw_indices:
        try:
            idx = int(entry)
        except (TypeError, ValueError):
            continue
        if 1 <= idx <= len(pool) and idx not in seen_indices:
            seen_indices.add(idx)
            item = pool[idx - 1]
            kind_val = str(types_map.get(str(idx), "")).strip().lower()
            item["_post_kind"] = "FUN" if kind_val == "fun" else "NEWS"
            ranked.append(item)
            if len(ranked) >= top_k:
                break

    # Automatic backfill so selection never drops to 1 when pool has more fresh items
    if ranked and len(ranked) < top_k:
        for i in range(1, len(pool) + 1):
            if i not in seen_indices:
                seen_indices.add(i)
                item = pool[i - 1]
                item.setdefault("_post_kind", "NEWS")
                ranked.append(item)
                if len(ranked) >= top_k:
                    break

    return ranked


def _dedupe_models(primary: str, fallbacks: list[str]) -> list[str]:
    chain: list[str] = []
    for m in [primary, *fallbacks]:
        clean = (m or "").strip()
        if clean and clean not in chain:
            chain.append(clean)
    return chain


def ai_rank_candidates(
    pool: list[dict[str, Any]],
    top_k: int,
    config: Config,
    recent_published: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Agent 1 (Groq primary -> Gemini failover -> recency fallback) for Stage-1 ranking."""
    if top_k <= 0 or not pool:
        return []
    if len(pool) <= 1:
        return pool[:top_k]

    prompt = _build_editorial_ranker_prompt(pool, top_k, recent_published=recent_published)

    # Primary: Groq OpenAI-compatible API
    if config.groq_api_key:
        groq_chain = _dedupe_models(config.groq_model, config.groq_fallback_models)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.groq_api_key.strip()}",
        }
        for model_name in groq_chain:
            payload = {
                "model": model_name,
                "messages": [
                    {
                        "role": "system",
                        "content": "Respond with a single valid JSON object only. No markdown or commentary.",
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
            }
            try:
                resp = requests.post(
                    GROQ_API_URL,
                    headers=headers,
                    json=payload,
                    timeout=config.groq_timeout_sec,
                )
                if resp.status_code in {404, 429, 500, 502, 503, 504}:
                    logger.warning(
                        "Groq ranker model '%s' returned HTTP %d; trying next.",
                        model_name,
                        resp.status_code,
                    )
                    continue
                resp.raise_for_status()
                body = resp.json()
                choices = body.get("choices") or []
                if not choices:
                    logger.warning("Groq ranker model '%s' returned no choices.", model_name)
                    continue
                raw_text = str(choices[0].get("message", {}).get("content") or "")
                parsed = _extract_ranker_json(raw_text)
                if not parsed or not isinstance(parsed.get("selected"), list):
                    logger.warning("Groq ranker '%s' invalid JSON: %s", model_name, raw_text[:180])
                    continue
                ranked = _finalize_ranked_selection(pool, parsed["selected"], top_k, raw_types=parsed.get("types"))
                if ranked:
                    logger.info(
                        "Stage-1 Ranker (Groq:%s) selected %d/%d fresh items",
                        model_name,
                        len(ranked),
                        len(pool),
                    )
                    return ranked
            except Exception as exc:  # noqa: BLE001
                logger.warning("Groq ranker '%s' failed (%s); trying next.", model_name, exc)

    # Failover: Gemini API
    if config.gemini_api_key:
        gemini_chain = _dedupe_models(config.gemini_model, config.gemini_fallback_models)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": config.gemini_api_key.strip(),
        }
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        for model_name in gemini_chain:
            endpoint = GEMINI_API_URL.format(model=model_name)
            try:
                resp = requests.post(
                    endpoint,
                    headers=headers,
                    json=payload,
                    timeout=config.gemini_timeout_sec,
                )
                if resp.status_code in {404, 429, 500, 502, 503, 504}:
                    logger.warning(
                        "Gemini ranker model '%s' returned HTTP %d; trying next.",
                        model_name,
                        resp.status_code,
                    )
                    continue
                resp.raise_for_status()
                body = resp.json()
                candidates = body.get("candidates") or []
                if not candidates:
                    continue
                parts = candidates[0].get("content", {}).get("parts") or []
                raw_text = "".join(str(p.get("text", "")) for p in parts).strip()
                parsed = _extract_ranker_json(raw_text)
                if not parsed or not isinstance(parsed.get("selected"), list):
                    logger.warning("Gemini ranker '%s' invalid JSON: %s", model_name, raw_text[:180])
                    continue
                ranked = _finalize_ranked_selection(pool, parsed["selected"], top_k, raw_types=parsed.get("types"))
                if ranked:
                    logger.info(
                        "Stage-1 Ranker failover (Gemini:%s) selected %d/%d fresh items",
                        model_name,
                        len(ranked),
                        len(pool),
                    )
                    return ranked
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gemini ranker '%s' failed (%s); trying next.", model_name, exc)

    logger.warning("All Stage-1 AI rankers unavailable; falling back to recency order.")
    return pool[:top_k]


_FA_STOPWORDS = {
    "از", "در", "به", "که", "را", "این", "آن", "و", "یا", "با", "برای", "بر", "تا",
    "است", "شد", "شده", "بود", "بوده", "خواهد", "می", "کرد", "کرده", "گفت", "داد",
    "یک", "هم", "اما", "نیز", "پس", "روی", "زیر", "درباره", "پیش", "اکنون", "دارد",
}


def _persian_content_tokens(text: str) -> list[str]:
    norm = re.sub(r"<[^>]+>", " ", str(text or "")).lower()
    norm = norm.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9").replace("\u200c", " ")
    norm = re.sub(r"[^\w\s\u0600-\u06ff]", " ", norm)
    return [t for t in norm.split() if len(t) > 2 and t not in _FA_STOPWORDS]


def is_semantic_duplicate_persian(
    candidate_text: str,
    recent_texts: list[str],
    token_overlap_threshold: float = 0.42,
    bigram_overlap_threshold: float = 0.25,
) -> bool:
    """Heuristic Persian token/bigram overlap fallback for cross-channel reworded duplicates."""
    if not candidate_text or not recent_texts:
        return False
    cand_toks = _persian_content_tokens(candidate_text)
    if len(cand_toks) < 5:
        return False
    cand_set = set(cand_toks)
    cand_bigrams = {f"{cand_toks[i]} {cand_toks[i+1]}" for i in range(len(cand_toks) - 1)}

    for prev in recent_texts:
        prev_toks = _persian_content_tokens(prev)
        if len(prev_toks) < 5:
            continue
        prev_set = set(prev_toks)
        shared_toks = len(cand_set & prev_set)
        min_len = min(len(cand_set), len(prev_set))
        tok_overlap = shared_toks / max(1, min_len)

        prev_bigrams = {f"{prev_toks[i]} {prev_toks[i+1]}" for i in range(len(prev_toks) - 1)}
        bg_overlap = (
            len(cand_bigrams & prev_bigrams) / max(1, min(len(cand_bigrams), len(prev_bigrams)))
            if cand_bigrams and prev_bigrams
            else 0.0
        )
        if tok_overlap >= token_overlap_threshold or bg_overlap >= bigram_overlap_threshold:
            return True
    return False


def is_ai_semantic_duplicate(
    candidate_text: str,
    recent_texts: list[str],
    config: Config,
) -> bool:
    """Fast Stage-2 AI semantic duplicate check (Groq primary -> Gemini fallback -> False)."""
    if not candidate_text or not recent_texts:
        return False
    recent_block = "\n".join(f"- {t[:250]}" for t in recent_texts[:20])
    prompt = (
        "Compare the CANDIDATE post against the ALREADY PUBLISHED posts from the last 12 hours.\n"
        "Does the CANDIDATE cover the SAME underlying event, speech, quote, statement, or news story "
        "as ANY already published post (even with completely different wording or language)?\n"
        'Respond ONLY with valid JSON: {"is_duplicate": true} or {"is_duplicate": false}\n\n'
        f"ALREADY PUBLISHED:\n{recent_block}\n\n"
        f"CANDIDATE:\n{candidate_text[:600]}\n"
    )

    if config.groq_api_key:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.groq_api_key.strip()}",
        }
        for model_name in _dedupe_models(config.groq_model, config.groq_fallback_models):
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": "Return only a single JSON object."},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
            }
            try:
                resp = requests.post(GROQ_API_URL, headers=headers, json=payload, timeout=config.groq_timeout_sec)
                if resp.status_code in {404, 429, 500, 502, 503, 504}:
                    continue
                resp.raise_for_status()
                raw = str((resp.json().get("choices") or [{}])[0].get("message", {}).get("content") or "")
                parsed = _extract_ranker_json(raw)
                if parsed is not None and "is_duplicate" in parsed:
                    return bool(parsed["is_duplicate"])
            except Exception:  # noqa: BLE001
                continue

    if config.gemini_api_key:
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": config.gemini_api_key.strip(),
        }
        for model_name in _dedupe_models(config.gemini_model, config.gemini_fallback_models):
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
            }
            try:
                resp = requests.post(endpoint, headers=headers, json=payload, timeout=config.gemini_timeout_sec)
                if resp.status_code in {404, 429, 500, 502, 503, 504}:
                    continue
                resp.raise_for_status()
                cands = resp.json().get("candidates") or []
                if not cands:
                    continue
                raw = "".join(str(p.get("text", "")) for p in (cands[0].get("content", {}).get("parts") or []))
                parsed = _extract_ranker_json(raw)
                if parsed is not None and "is_duplicate" in parsed:
                    return bool(parsed["is_duplicate"])
            except Exception:  # noqa: BLE001
                continue

    return False

def run_cycle(
    config: Config,
    storage: NewsStorage,
    news_filter: MultiCategoryFilter,
    translator: GeminiTranslator,
    telegram: TelegramClient,
    raw_items: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    stats = {
        "fetched": 0,
        "filtered_out": 0,
        "duplicates": 0,
        "selected": 0,
        "posted": 0,
        "skipped_non_news": 0,
        "skipped_translation": 0,
        "failed": 0,
        "capped": 0,
        "duplicate_images_dropped": 0,
    }

    if raw_items is None:
        all_items: list[dict[str, Any]] = []
        last_was_google_news = False
        for feed_cfg in config.rss_feeds:
            cat = feed_cfg.get("category", "iran")
            if not config.is_category_enabled(cat):
                continue
            feed_url = str(feed_cfg.get("url") or "")
            is_google_news = "news.google.com/rss/" in feed_url.lower()
            if is_google_news and last_was_google_news:
                time.sleep(0.25)
            feed_items = fetch_rss_feed(
                feed_cfg=feed_cfg,
                timeout_sec=config.http_timeout_sec,
                user_agent=config.user_agent,
                max_items=config.max_items_per_feed,
            )
            last_was_google_news = is_google_news
            logger.info("Fetched %d items from %s [%s]", len(feed_items), feed_cfg.get("name"), cat)
            all_items.extend(feed_items)

        if config.enable_telegram_channels:
            for ch_cfg in config.telegram_channels:
                cat = ch_cfg.get("category", "iran_agency")
                if not config.is_category_enabled(cat):
                    continue
                ch_items = fetch_public_telegram_channel(
                    channel_cfg=ch_cfg,
                    timeout_sec=min(10, config.http_timeout_sec),
                    user_agent=config.user_agent,
                    max_items=15,
                )
                logger.info(
                    "Fetched %d items from Telegram @%s [%s]",
                    len(ch_items),
                    ch_cfg.get("username"),
                    cat,
                )
                all_items.extend(ch_items)

        if config.x_enabled:
            x_adapter = XAdapter(
                bearer_token=config.x_bearer_token,
                timeout_sec=config.http_timeout_sec,
                user_agent=config.user_agent,
            )
            x_items = x_adapter.fetch_all(
                api_accounts=config.x_api_accounts,
                rss_bridges=config.x_rss_bridges,
                max_items_per_source=10,
            )
            logger.info("Fetched %d items from optional X sources", len(x_items))
            all_items.extend(x_items)
    else:
        all_items = list(raw_items)

    stats["fetched"] = len(all_items)

    # Phase 1: Filter & deduplicate ALL candidates
    candidates: list[dict[str, Any]] = []
    for item in all_items:
        is_match, matched_kws, resolved_cat = news_filter.match(
            title=item["title"],
            summary=item.get("summary", ""),
            category=item.get("category", "iran"),
            filter_mode=item.get("filter_mode", "iran_only"),
        )
        if not is_match:
            stats["filtered_out"] += 1
            continue

        is_dup, reason = storage.is_duplicate(
            url=item["url"],
            guid=item.get("guid", ""),
            title=item["title"],
        )
        if is_dup:
            logger.debug("Skipping duplicate (%s): %s", reason, item["title"])
            stats["duplicates"] += 1
            continue

        enriched = dict(item)
        enriched["resolved_category"] = resolved_cat
        enriched["matched_keywords"] = matched_kws
        candidates.append(enriched)

    # Phase 2: Fresh 3h arrival pool (latest ~30, newest-first) -> Agent 1 (Groq -> Gemini)
    fresh_candidates, stale_dropped = filter_fresh_arrivals(
        candidates=candidates,
        max_age_hours=FRESHNESS_WINDOW_HOURS,
        min_keep=config.max_posts_per_run,
    )
    if stale_dropped:
        logger.info(
            "Freshness filter (%.1fh window): kept %d fresh arrivals, dropped %d older items",
            FRESHNESS_WINDOW_HOURS,
            len(fresh_candidates),
            stale_dropped,
        )
    pool = fresh_candidates[:RANKER_POOL_SIZE]
    rank_target = min(config.max_posts_per_run * 2, len(pool))
    recent_published = storage.get_recent_published_texts(hours=12, limit=20)
    ranked_queue = ai_rank_candidates(
        pool=pool,
        top_k=rank_target,
        config=config,
        recent_published=recent_published,
    )
    stats["selected"] = len(ranked_queue)
    stats["capped"] = max(0, len(candidates) - len(ranked_queue))

    # Phase 3: Agent 2 (Gemini -> Groq) gatekeeper + neutral Persian rewrite -> Telegram post
    posted_by_source: dict[str, int] = defaultdict(int)
    for item in ranked_queue:
        if stats["posted"] >= config.max_posts_per_run:
            break

        source_name = item.get("source_name", "")
        if posted_by_source[source_name] >= config.max_posts_per_source:
            continue

        title = item["title"]
        summary = item.get("summary", "")
        url = item["url"]
        guid = item.get("guid", "")
        language = item.get("language", "en")
        resolved_cat = item.get("resolved_category", "iran")
        image_url = item.get("image_url", "") or ""
        video_url = item.get("video_url", "") or ""

        if config.enable_images and config.fetch_og_image and not image_url:
            image_url = fetch_og_image(
                article_url=url,
                timeout_sec=config.og_image_timeout_sec,
                user_agent=config.user_agent,
            )

        if image_url and storage.is_image_seen(image_url, recent_window=config.recent_images_window):
            logger.info("Dropping duplicate/repeated image URL for '%s'", title[:60])
            image_url = ""
            stats["duplicate_images_dropped"] += 1

        logger.info(
            "Processing [%s -> %s] (%s): %s",
            source_name,
            resolved_cat,
            "video" if video_url else ("img" if image_url else "text"),
            title,
        )
        translated = translator.translate(
            title=title,
            summary=summary,
            source_name=source_name,
            source_url=url,
            language=language,
            category=resolved_cat,
            image_url=image_url,
            video_url=video_url,
        )

        if translated is SKIPPED_NON_NEWS:
            storage.mark_seen(
                url=url,
                guid=guid,
                title=title,
                source_name=source_name,
                category=resolved_cat,
                status="non_news",
            )
            stats["skipped_non_news"] += 1
            continue

        if translated is None:
            stats["skipped_translation"] += 1
            continue

        # v6: Zero source names displayed under any post (skip source_finder lookup)
        translated.source_name = ""
        translated.source_url = ""

        # v9: Cross-channel semantic duplicate check (heuristic bigram/token + fast AI check)
        candidate_text_fa = (translated.body or f"{translated.lead} {translated.highlight}").strip()
        is_sem_dup = False
        if recent_published:
            if is_semantic_duplicate_persian(candidate_text_fa, recent_published):
                logger.info("Semantic duplicate skipped (Persian overlap): %s", title[:60])
                is_sem_dup = True
            elif is_ai_semantic_duplicate(candidate_text_fa, recent_published, config):
                logger.info("Semantic duplicate skipped (AI check): %s", title[:60])
                is_sem_dup = True
        if is_sem_dup:
            storage.mark_seen(
                url=url,
                guid=guid,
                title=title,
                source_name=source_name,
                category=resolved_cat,
                status="semantic_duplicate",
            )
            stats["duplicates"] += 1
            continue

        sent = telegram.send_news(translated)
        if sent:
            pub_media_tag = "VIDEO" if video_url else ("PHOTO" if image_url else "TEXT")
            post_kind = str(item.get("_post_kind") or "NEWS").upper()
            if post_kind not in {"FUN", "NEWS"}:
                post_kind = "NEWS"
            storage.record_published_text(f"[{post_kind}] {candidate_text_fa}", media_tag=pub_media_tag)
            recent_published.insert(0, f"[{pub_media_tag}] [{post_kind}] {candidate_text_fa[:225]}")
            storage.mark_seen(
                url=url,
                guid=guid,
                title=title,
                source_name=source_name,
                category=resolved_cat,
                status="dry_run" if config.dry_run else ("posted" if config.auto_publish else "preview"),
            )
            if image_url:
                storage.mark_image_seen(image_url, source_name=source_name)
            posted_by_source[source_name] += 1
            stats["posted"] += 1
            if (
                stats["posted"] < config.max_posts_per_run
                and config.delay_between_posts_sec > 0
                and not config.dry_run
            ):
                time.sleep(config.delay_between_posts_sec)
        else:
            stats["failed"] += 1

    logger.info(
        "Cycle complete: fetched=%d filtered_out=%d duplicates=%d selected=%d posted=%d skipped_non_news=%d skipped_translation=%d failed=%d capped=%d dup_imgs_dropped=%d",
        stats["fetched"],
        stats["filtered_out"],
        stats["duplicates"],
        stats["selected"],
        stats["posted"],
        stats["skipped_non_news"],
        stats["skipped_translation"],
        stats["failed"],
        stats["capped"],
        stats["duplicate_images_dropped"],
    )
    return stats


def build_pipeline(config: Config) -> tuple[MultiCategoryFilter, GeminiTranslator, TelegramClient]:
    news_filter = MultiCategoryFilter(
        include_keywords_iran=config.include_keywords_iran,
        include_keywords_tech=config.include_keywords_tech,
        exclude_keywords=config.exclude_keywords,
    )
    translator = GeminiTranslator(
        api_key=config.gemini_api_key,
        model=config.gemini_model,
        fallback_models=config.gemini_fallback_models,
        timeout_sec=config.gemini_timeout_sec,
        max_retries=config.gemini_max_retries,
        groq_api_key=config.groq_api_key,
        groq_model=config.groq_model,
        groq_fallback_models=config.groq_fallback_models,
        groq_timeout_sec=config.groq_timeout_sec,
    )
    telegram = TelegramClient(
        bot_token=config.telegram_bot_token,
        target_chat_id=config.target_chat_id,
        dry_run=config.dry_run,
        auto_publish=config.auto_publish,
        enable_images=config.enable_images,
        channel_signature=config.channel_signature,
        timeout_sec=config.http_timeout_sec,
    )
    return news_filter, translator, telegram


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Unfold News Public v9 — 2-Agent (Groq + Gemini) Persian Telegram News Bot"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single fetch/rank/rewrite/post cycle and exit.",
    )
    parser.add_argument("--env", default=None, help="Optional path to custom .env file.")
    parser.add_argument("--sources", default=None, help="Optional path to custom sources.yaml.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config(env_path=args.env, sources_path=args.sources)
    setup_logging(config.log_level)

    logger.info(
        "Starting Unfold News v9 | groq=%s (set=%s) | gemini=%s (set=%s) | sig=%s | dry_run=%s | max_posts=%d (per_source=%d)",
        config.groq_model,
        bool(config.groq_api_key),
        config.gemini_model,
        bool(config.gemini_api_key),
        config.channel_signature,
        config.dry_run,
        config.max_posts_per_run,
        config.max_posts_per_source,
    )

    news_filter, translator, telegram = build_pipeline(config)
    with NewsStorage(
        db_path=config.db_path,
        similarity_threshold=config.title_similarity_threshold,
    ) as storage:
        logger.info(
            "SQLite state loaded | DB path=%s | existing_seen_count=%d",
            storage.db_path.resolve(),
            storage.count_items(),
        )
        if args.once:
            stats = run_cycle(config, storage, news_filter, translator, telegram)
            logger.info(
                "SQLite state saved | DB path=%s | total_seen_count=%d",
                storage.db_path.resolve(),
                storage.count_items(),
            )
            return 0 if stats["failed"] == 0 else 1

        while True:
            try:
                run_cycle(config, storage, news_filter, translator, telegram)
            except KeyboardInterrupt:
                logger.info("Interrupted by user. Exiting cleanly.")
                return 0
            except Exception as exc:  # noqa: BLE001
                logger.exception("Unhandled error during cycle: %s", exc)

            try:
                time.sleep(max(10, config.poll_interval_sec))
            except KeyboardInterrupt:
                logger.info("Interrupted during sleep. Exiting cleanly.")
                return 0


if __name__ == "__main__":
    sys.exit(main())
