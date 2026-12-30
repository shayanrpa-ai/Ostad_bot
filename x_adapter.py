"""Optional X/Twitter adapter interface (official API v2 or RSS bridge).

Note: X/Twitter strictly blocks free automated scraping. This adapter supports:
  1. Official X API v2 using a valid Bearer Token (paid/limited tier).
  2. User-supplied RSS bridge URLs (e.g., RSS.app or self-hosted RSSHub / Nitter).
"""

from __future__ import annotations

import logging
from typing import Any

import feedparser
import requests

from media import extract_image_from_entry

logger = logging.getLogger(__name__)

X_API_BASE = "https://api.x.com/2"


class XAdapter:
    """Fetches recent posts from configured X accounts via API v2 or RSS bridges."""

    def __init__(
        self,
        bearer_token: str = "",
        timeout_sec: int = 20,
        user_agent: str = "IranNewsTelegramBot/2.0",
    ) -> None:
        self.bearer_token = bearer_token.strip()
        self.timeout_sec = timeout_sec
        self.user_agent = user_agent

    def fetch_all(
        self,
        api_accounts: list[dict[str, Any]],
        rss_bridges: list[dict[str, Any]],
        max_items_per_source: int = 10,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        items.extend(self.fetch_via_rss_bridges(rss_bridges, max_items_per_source))
        items.extend(self.fetch_via_api_v2(api_accounts, max_items_per_source))
        return items

    def fetch_via_rss_bridges(
        self,
        bridges: list[dict[str, Any]],
        max_items: int = 10,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for bridge in bridges:
            if not bridge.get("enabled", False):
                continue
            url = (bridge.get("url") or "").strip()
            name = (bridge.get("name") or "X RSS Bridge").strip()
            if not url:
                continue
            try:
                resp = requests.get(
                    url,
                    headers={"User-Agent": self.user_agent},
                    timeout=self.timeout_sec,
                )
                resp.raise_for_status()
                parsed = feedparser.parse(resp.content)
                for entry in parsed.entries[:max_items]:
                    title = (getattr(entry, "title", "") or "").strip()
                    link = (getattr(entry, "link", "") or "").strip()
                    summary = (getattr(entry, "summary", "") or "").strip()
                    guid = (getattr(entry, "id", "") or link).strip()
                    published = (getattr(entry, "published", "") or "").strip()
                    if not (title or summary) or not link:
                        continue
                    results.append(
                        {
                            "source_name": name,
                            "title": title or summary[:140],
                            "summary": summary,
                            "url": link,
                            "guid": guid,
                            "published": published,
                            "language": bridge.get("language", "en"),
                            "category": bridge.get("category", "x_tweet"),
                            "filter_mode": bridge.get("filter_mode", "iran_only"),
                            "image_url": extract_image_from_entry(entry, base_url=link),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to fetch X RSS bridge '%s': %s", name, exc)
        return results

    def fetch_via_api_v2(
        self,
        accounts: list[dict[str, Any]],
        max_items: int = 10,
    ) -> list[dict[str, Any]]:
        enabled_accounts = [a for a in accounts if a.get("enabled", False)]
        if not enabled_accounts:
            return []
        if not self.bearer_token:
            logger.warning(
                "X API v2 accounts are enabled, but X_BEARER_TOKEN is not set. Skipping."
            )
            return []

        headers = {
            "Authorization": f"Bearer {self.bearer_token}",
            "User-Agent": self.user_agent,
        }
        results: list[dict[str, Any]] = []
        limit = max(5, min(int(max_items), 100))

        for account in enabled_accounts:
            username = (account.get("username") or "").lstrip("@").strip()
            name = (account.get("name") or f"X - @{username}").strip()
            if not username:
                continue
            try:
                user_resp = requests.get(
                    f"{X_API_BASE}/users/by/username/{username}",
                    headers=headers,
                    timeout=self.timeout_sec,
                )
                user_resp.raise_for_status()
                user_id = user_resp.json().get("data", {}).get("id")
                if not user_id:
                    logger.warning("X user ID not found for @%s", username)
                    continue

                tweets_resp = requests.get(
                    f"{X_API_BASE}/users/{user_id}/tweets",
                    headers=headers,
                    params={
                        "max_results": limit,
                        "exclude": "retweets,replies",
                        "tweet.fields": "created_at,text",
                    },
                    timeout=self.timeout_sec,
                )
                tweets_resp.raise_for_status()
                for tweet in tweets_resp.json().get("data", []):
                    tweet_id = tweet.get("id", "")
                    text = (tweet.get("text") or "").strip()
                    if not tweet_id or not text:
                        continue
                    url = f"https://x.com/{username}/status/{tweet_id}"
                    results.append(
                        {
                            "source_name": name,
                            "title": text.splitlines()[0][:140],
                            "summary": text,
                            "url": url,
                            "guid": f"x:{tweet_id}",
                            "published": tweet.get("created_at", ""),
                            "language": account.get("language", "en"),
                            "category": account.get("category", "x_tweet"),
                            "filter_mode": account.get("filter_mode", "iran_only"),
                            "image_url": "",
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to fetch X API v2 account @%s: %s", username, exc)

        return results
