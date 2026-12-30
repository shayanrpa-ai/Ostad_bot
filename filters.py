"""Multi-category bilingual smart filtering for Iran, Energy, Global Economy, Think Tanks, and Tech."""

from __future__ import annotations

import re
from typing import Iterable


def _compile_keyword_pattern(keyword: str) -> re.Pattern[str]:
    kw = keyword.strip()
    escaped = re.escape(kw)
    if kw.isascii():
        return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE)


def _normalize_persian_variants(text: str) -> str:
    return (
        text.replace("\u064a", "\u06cc")  # ي -> ی
        .replace("\u0643", "\u06a9")      # ك -> ک
        .replace("\u200c", " ")           # ZWNJ -> space
    )


GENERIC_IRAN_CONTEXT_KEYWORDS = {
    "nuclear",
    "sanctions",
    "iaea",
    "crude",
    "brent",
    "opec",
    "oil export",
    "oil exports",
    "oil tanker",
    "هسته‌ای",
    "هسته ای",
    "تحریم",
    "تحریم‌ها",
    "آژانس بین‌المللی انرژی اتمی",
    "اوپک",
}

DEFAULT_ECONOMY_KEYWORDS = (
    "GDP",
    "inflation",
    "tariff",
    "tariffs",
    "Federal Reserve",
    "Fed",
    "interest rate",
    "interest rates",
    "IMF",
    "World Bank",
    "OECD",
    "BIS",
    "BRICS",
    "de-dollarization",
    "yuan",
    "ruble",
    "rial",
    "sanctions",
    "recession",
    "trade war",
    "global economy",
    "global growth",
    "China economy",
    "US economy",
    "Russia economy",
    "Iran economy",
    "central bank",
    "تورم",
    "رشد اقتصادی",
    "تعرفه",
    "فدرال رزرو",
    "بانک جهانی",
    "صندوق بین‌المللی پول",
    "اقتصاد چین",
    "اقتصاد آمریکا",
    "اقتصاد روسیه",
    "اقتصاد ایران",
    "بریکس",
)

VALID_FILTER_MODES = {"iran_only", "tech_only", "iran_or_tech", "economy_or_iran", "all"}


class MultiCategoryFilter:
    """Filters items based on source category, filter_mode, bilingual keywords, and noise blocklist."""

    def __init__(
        self,
        include_keywords_iran: Iterable[str],
        include_keywords_tech: Iterable[str] | None = None,
        exclude_keywords: Iterable[str] | None = None,
        include_keywords_economy: Iterable[str] | None = None,
    ) -> None:
        self._iran_strong: list[tuple[str, re.Pattern[str]]] = []
        self._iran_generic: list[tuple[str, re.Pattern[str]]] = []
        for kw in include_keywords_iran:
            clean = (kw or "").strip()
            if not clean:
                continue
            norm = _normalize_persian_variants(clean)
            pat = _compile_keyword_pattern(norm)
            if clean.lower() in GENERIC_IRAN_CONTEXT_KEYWORDS or norm.lower() in GENERIC_IRAN_CONTEXT_KEYWORDS:
                self._iran_generic.append((clean, pat))
            else:
                self._iran_strong.append((clean, pat))

        self._tech_patterns: list[tuple[str, re.Pattern[str]]] = []
        for kw in include_keywords_tech or []:
            clean = (kw or "").strip()
            if not clean:
                continue
            norm = _normalize_persian_variants(clean)
            self._tech_patterns.append((clean, _compile_keyword_pattern(norm)))

        econ_source = (
            list(include_keywords_economy)
            if include_keywords_economy is not None
            else list(DEFAULT_ECONOMY_KEYWORDS)
        )
        self._economy_patterns: list[tuple[str, re.Pattern[str]]] = []
        for kw in econ_source:
            clean = (kw or "").strip()
            if not clean:
                continue
            norm = _normalize_persian_variants(clean)
            self._economy_patterns.append((clean, _compile_keyword_pattern(norm)))

        self._exclude_patterns: list[tuple[str, re.Pattern[str]]] = []
        for kw in exclude_keywords or []:
            clean = (kw or "").strip()
            if not clean:
                continue
            norm = _normalize_persian_variants(clean)
            self._exclude_patterns.append((clean, _compile_keyword_pattern(norm)))

    def match(
        self,
        title: str,
        summary: str = "",
        category: str = "iran",
        filter_mode: str = "iran_only",
    ) -> tuple[bool, list[str], str]:
        text = _normalize_persian_variants(f"{title} {summary}".strip())
        if not text:
            return False, [], category

        # Always drop blocklisted noise (ads, sports, celebrity gossip, etc.)
        for _, pattern in self._exclude_patterns:
            if pattern.search(text):
                return False, [], category

        mode = (filter_mode or "iran_only").strip().lower()
        if mode not in VALID_FILTER_MODES:
            mode = "iran_only"

        if mode == "all":
            return True, ["all"], category

        iran_strong_hits = [kw for kw, pat in self._iran_strong if pat.search(text)]
        iran_generic_hits = [kw for kw, pat in self._iran_generic if pat.search(text)]
        iran_matched = bool(iran_strong_hits)

        tech_hits = [kw for kw, pat in self._tech_patterns if pat.search(text)]
        tech_matched = bool(tech_hits)

        econ_hits = [kw for kw, pat in self._economy_patterns if pat.search(text)]
        econ_matched = bool(econ_hits)

        if mode == "iran_only":
            if iran_matched:
                return True, iran_strong_hits + iran_generic_hits, category
            return False, [], category

        if mode == "tech_only":
            if tech_matched:
                return True, tech_hits, "tech"
            return False, [], category

        if mode == "iran_or_tech":
            if iran_matched:
                return True, iran_strong_hits + iran_generic_hits, category
            if tech_matched:
                return True, tech_hits, "tech"
            return False, [], category

        if mode == "economy_or_iran":
            if iran_matched:
                return True, iran_strong_hits + iran_generic_hits, category
            if econ_matched:
                return True, econ_hits, "economy"
            return False, [], category

        return False, [], category

    def is_relevant(
        self,
        title: str,
        summary: str = "",
        category: str = "iran",
        filter_mode: str = "iran_only",
    ) -> bool:
        matched, _, _ = self.match(
            title=title,
            summary=summary,
            category=category,
            filter_mode=filter_mode,
        )
        return matched


IranNewsFilter = MultiCategoryFilter
