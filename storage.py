"""SQLite persistence and deduplication (items + recent image URLs) v3.13."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "oc",
    "ved",
    "usg",
    "hl",
    "gl",
    "ceid",
    "sa",
    "ei",
    "si",
    "smid",
    "taid",
    "guccounter",
    "guce_referrer",
    "guce_referrer_sig",
    "spm",
    "ns_mchannel",
    "ns_source",
    "ref",
    "ref_src",
    "at_medium",
    "at_campaign",
}


def canonicalize_url(url: str) -> str:
    if not url:
        return ""
    raw = url.strip()
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw

    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]

    path = re.sub(r"/{2,}", "/", parts.path).rstrip("/")
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    filtered_query.sort()
    query = urlencode(filtered_query)

    return urlunsplit((scheme, netloc, path, query, ""))


def normalize_title(title: str) -> str:
    if not title:
        return ""
    text = title.lower().strip()
    text = re.sub(r"\s+[-|–—]\s+[^-|–—]{2,60}$", "", text)
    text = text.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9").replace("\u200c", " ")
    text = re.sub(r"[^\w\s\u0600-\u06ff]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def title_similarity(title_a: str, title_b: str) -> float:
    if not title_a or not title_b:
        return 0.0
    if title_a == title_b:
        return 1.0

    seq_ratio = SequenceMatcher(None, title_a, title_b).ratio()
    tokens_a = {t for t in title_a.split() if len(t) > 2}
    tokens_b = {t for t in title_b.split() if len(t) > 2}
    if tokens_a and tokens_b:
        jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    else:
        jaccard = 0.0

    return max(seq_ratio, (seq_ratio * 0.5) + (jaccard * 0.5))


class NewsStorage:
    """SQLite storage tracking seen items and recently posted image URLs."""

    def __init__(self, db_path: str | Path, similarity_threshold: float = 0.78) -> None:
        self.db_path = Path(db_path)
        self.similarity_threshold = similarity_threshold
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_url TEXT,
                guid TEXT,
                title_norm TEXT,
                title_raw TEXT,
                source_name TEXT,
                category TEXT DEFAULT 'iran',
                status TEXT DEFAULT 'posted',
                fingerprint TEXT UNIQUE,
                created_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_image_url TEXT UNIQUE,
                source_name TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(seen_items)").fetchall()
        }
        if "category" not in cols:
            self.conn.execute("ALTER TABLE seen_items ADD COLUMN category TEXT DEFAULT 'iran'")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_url ON seen_items(canonical_url)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_guid ON seen_items(guid)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_created ON seen_items(created_at)")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recent_published_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                published_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_images_id ON seen_images(id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_recent_pub_at ON recent_published_posts(published_at)")
        self.conn.commit()

    def _make_fingerprint(self, canonical_url: str, guid: str, title_norm: str) -> str:
        basis = canonical_url or guid or title_norm
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()

    def is_duplicate(
        self,
        url: str,
        guid: str,
        title: str,
        recent_limit: int = 500,
    ) -> tuple[bool, str]:
        canon_url = canonicalize_url(url)
        clean_guid = (guid or "").strip()
        norm_title = normalize_title(title)

        if canon_url:
            row = self.conn.execute(
                "SELECT 1 FROM seen_items WHERE canonical_url = ? LIMIT 1",
                (canon_url,),
            ).fetchone()
            if row:
                return True, "canonical_url"

        if clean_guid:
            row = self.conn.execute(
                "SELECT 1 FROM seen_items WHERE guid = ? LIMIT 1",
                (clean_guid,),
            ).fetchone()
            if row:
                return True, "guid"

        if norm_title and len(norm_title) >= 12:
            rows = self.conn.execute(
                "SELECT title_norm FROM seen_items ORDER BY id DESC LIMIT ?",
                (recent_limit,),
            ).fetchall()
            for row in rows:
                existing_title = row["title_norm"] or ""
                if title_similarity(norm_title, existing_title) >= self.similarity_threshold:
                    return True, "title_similarity"

        return False, ""

    def mark_seen(
        self,
        url: str,
        guid: str,
        title: str,
        source_name: str,
        category: str = "iran",
        status: str = "posted",
    ) -> None:
        canon_url = canonicalize_url(url)
        clean_guid = (guid or "").strip()
        norm_title = normalize_title(title)
        fingerprint = self._make_fingerprint(canon_url, clean_guid, norm_title)
        now = datetime.now(timezone.utc).isoformat()

        self.conn.execute(
            """
            INSERT OR IGNORE INTO seen_items
                (canonical_url, guid, title_norm, title_raw, source_name, category, status, fingerprint, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (canon_url, clean_guid, norm_title, title.strip(), source_name, category, status, fingerprint, now),
        )
        self.conn.commit()

    def is_image_seen(self, image_url: str, recent_window: int = 100) -> bool:
        """Return True if this image URL was used within the last N posted images."""
        canon_img = canonicalize_url(image_url)
        if not canon_img:
            return False
        row = self.conn.execute(
            """
            SELECT 1 FROM (
                SELECT canonical_image_url
                FROM seen_images
                ORDER BY id DESC
                LIMIT ?
            ) WHERE canonical_image_url = ? LIMIT 1
            """,
            (max(1, recent_window), canon_img),
        ).fetchone()
        return row is not None

    def mark_image_seen(self, image_url: str, source_name: str = "") -> None:
        canon_img = canonicalize_url(image_url)
        if not canon_img:
            return
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO seen_images (canonical_image_url, source_name, created_at)
            VALUES (?, ?, ?)
            """,
            (canon_img, source_name, now),
        )
        self.conn.commit()

    def record_published_text(self, text: str, media_tag: str = "TEXT", max_keep: int = 25) -> None:
        """Store a compact snippet + media tag of a published Persian post for dedup & variety."""
        cleaned = re.sub(r"<[^>]+>", " ", str(text or ""))
        cleaned = re.sub(r"\s+", " ", cleaned).strip()[:235]
        if not cleaned:
            return
        tag = (media_tag or "TEXT").strip().upper()
        if tag not in {"TEXT", "PHOTO", "VIDEO"}:
            tag = "TEXT"
        if not cleaned.startswith(f"[{tag}]"):
            cleaned = f"[{tag}] {cleaned}"
        cleaned = cleaned[:250]
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT INTO recent_published_posts (text, published_at) VALUES (?, ?)",
            (cleaned, now),
        )
        # Keep only the latest max_keep rows so the table stays tiny
        self.conn.execute(
            """
            DELETE FROM recent_published_posts
            WHERE id NOT IN (
                SELECT id FROM recent_published_posts ORDER BY id DESC LIMIT ?
            )
            """,
            (max(1, max_keep),),
        )
        self.conn.commit()

    def get_recent_published_texts(self, hours: int = 12, limit: int = 20) -> list[str]:
        """Return recently published Persian post snippets within the last `hours` (newest first)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, hours))).isoformat()
        rows = self.conn.execute(
            """
            SELECT text FROM recent_published_posts
            WHERE published_at >= ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (cutoff, max(1, limit)),
        ).fetchall()
        return [str(r["text"]) for r in rows if r["text"]]

    def count_items(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM seen_items").fetchone()
        return int(row["cnt"]) if row else 0
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "NewsStorage":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

