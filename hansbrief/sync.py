from __future__ import annotations

import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from hansbrief.config import (
    FULLTEXT_CONCURRENCY,
    RSS_FETCH_CONCURRENCY,
    RSS_INITIAL_ENTRY_LIMIT,
    RSS_INITIAL_LOOKBACK_HOURS,
    RSS_MAX_ARTICLE_AGE_DAYS,
    RSS_POLL_INTERVAL_MINUTES,
)
from hansbrief.db import Database, json_dumps, utc_now_iso
from hansbrief.fulltext import refresh_fulltexts
from hansbrief.rss import FeedFetchError, ParsedEntry, ParsedFeed, fetch_feed
from hansbrief.text_utils import (
    canonicalize_url,
    compute_content_hash,
    detect_language,
    html_to_text,
    normalize_http_url,
    parse_iso_utc,
    sanitize_html,
)

logger = logging.getLogger(__name__)

_FEED_LOCKS_GUARD = threading.Lock()
_FEED_LOCKS: dict[tuple[Path, int], threading.Lock] = {}


def _get_feed_lock(db: Database, feed_id: int) -> threading.Lock:
    key = (db.path.resolve(), feed_id)
    with _FEED_LOCKS_GUARD:
        lock = _FEED_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FEED_LOCKS[key] = lock
        return lock


@dataclass
class SyncResult:
    feeds_checked: int = 0
    feeds_succeeded: int = 0
    feeds_failed: int = 0
    feeds_not_modified: int = 0
    fetched: int = 0
    inserted: int = 0
    seeded_skipped: int = 0


def add_feed(
    db: Database,
    *,
    feed_url: str,
    title: str = "",
    site_url: str = "",
    description: str = "",
    fetch_fulltext: bool = False,
    enabled: bool = True,
) -> dict[str, Any]:
    norm_url = normalize_http_url(feed_url)
    norm_site = ""
    if site_url and site_url.strip():
        try:
            norm_site = normalize_http_url(site_url)
        except ValueError:
            norm_site = ""

    now_iso = utc_now_iso()
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT feed_id FROM feeds WHERE feed_url = ?", (norm_url,)
        ).fetchone()
        if existing:
            raise ValueError("该订阅已存在")

        cur = conn.execute(
            """
            INSERT INTO feeds (
                feed_url, title, site_url, description,
                fetch_fulltext, enabled, created_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                norm_url,
                title.strip(),
                norm_site,
                description.strip(),
                1 if fetch_fulltext else 0,
                1 if enabled else 0,
                now_iso,
                now_iso,
            ),
        )
        feed_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM feeds WHERE feed_id = ?", (feed_id,)).fetchone()
    return dict(row)


def update_feed(
    db: Database,
    feed_id: int,
    *,
    title: str | None = None,
    feed_url: str | None = None,
    site_url: str | None = None,
    fetch_fulltext: bool | None = None,
    enabled: bool | None = None,
) -> dict[str, Any] | None:
    with db.transaction() as conn:
        existing = conn.execute("SELECT * FROM feeds WHERE feed_id = ?", (feed_id,)).fetchone()
        if not existing:
            return None

        updates: dict[str, Any] = {}
        new_title_for_entries: str | None = None

        if title is not None:
            clean_title = title.strip()
            updates["title"] = clean_title
            if clean_title and clean_title != existing["title"]:
                new_title_for_entries = clean_title

        if feed_url is not None:
            norm_url = normalize_http_url(feed_url)
            if norm_url != existing["feed_url"]:
                dup = conn.execute(
                    "SELECT feed_id FROM feeds WHERE feed_url = ? AND feed_id != ?",
                    (norm_url, feed_id),
                ).fetchone()
                if dup:
                    raise ValueError("该订阅链接已存在")
                updates["feed_url"] = norm_url
                updates["last_checked_at"] = None
                updates["etag"] = ""
                updates["last_modified"] = ""
                updates["consecutive_errors"] = 0
                updates["last_error"] = ""
                updates["next_check_at"] = None

        if site_url is not None:
            clean_site = site_url.strip()
            updates["site_url"] = normalize_http_url(clean_site) if clean_site else ""

        if fetch_fulltext is not None:
            updates["fetch_fulltext"] = 1 if fetch_fulltext else 0

        if enabled is not None:
            updates["enabled"] = 1 if enabled else 0

        if not updates:
            return dict(existing)

        updates["last_seen_at"] = utc_now_iso()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(
            f"UPDATE feeds SET {set_clause} WHERE feed_id = ?",
            [*updates.values(), feed_id],
        )
        if new_title_for_entries is not None:
            conn.execute(
                "UPDATE entries SET feed_title = ? WHERE feed_id = ?",
                (new_title_for_entries, feed_id),
            )
            entry_rows = conn.execute(
                "SELECT id, raw_title, zh_title, plain_text, author FROM entries WHERE feed_id = ?",
                (feed_id,),
            ).fetchall()
            for r in entry_rows:
                db.index_entry(
                    conn,
                    int(r["id"]),
                    raw_title=r["raw_title"],
                    zh_title=r["zh_title"],
                    plain_text=r["plain_text"],
                    feed_title=new_title_for_entries,
                    author=r["author"],
                )
        row = conn.execute("SELECT * FROM feeds WHERE feed_id = ?", (feed_id,)).fetchone()
    return dict(row)


def _ingest_feed_entries(
    db: Database,
    feed_row: Any,
    parsed: ParsedFeed,
    now_dt: datetime,
    *,
    initial_lookback_hours: int = RSS_INITIAL_LOOKBACK_HOURS,
    max_article_age_days: int = RSS_MAX_ARTICLE_AGE_DAYS,
) -> tuple[int, int, list[int]]:
    now_iso = now_dt.isoformat(timespec="seconds")
    feed_id = int(feed_row["feed_id"])
    is_initial_check = feed_row["last_checked_at"] is None
    next_check_iso = (now_dt + timedelta(minutes=RSS_POLL_INTERVAL_MINUTES)).isoformat(
        timespec="seconds"
    )

    effective_site_url = (feed_row["site_url"] or parsed.site_url or "").strip()

    initial_cutoff_dt = now_dt - timedelta(hours=initial_lookback_hours)
    stale_cutoff_dt = now_dt - timedelta(days=max_article_age_days)

    sorted_entries: list[ParsedEntry] = sorted(
        parsed.entries, key=lambda e: e.published_at, reverse=True
    )

    seeded_skipped = 0
    new_eligible_ids: list[int] = []

    uids = [e.entry_uid for e in sorted_entries]
    existing_uids: set[str] = set()
    if uids:
        ph = ",".join("?" for _ in uids)
        with db.read() as conn:
            existing_uids = {
                r[0] for r in conn.execute(
                    f"""
                    SELECT entry_uid FROM entries WHERE feed_id = ? AND entry_uid IN ({ph})
                    UNION
                    SELECT entry_uid FROM seen_uids WHERE feed_id = ? AND entry_uid IN ({ph})
                    """,
                    [feed_id, *uids, feed_id, *uids],
                ).fetchall()
            }

    prepared: list[tuple[ParsedEntry, str, str, str, str, str]] = []
    for item in sorted_entries:
        if item.entry_uid in existing_uids:
            continue
        existing_uids.add(item.entry_uid)
        raw_title = (item.title or "").strip()
        url = (item.url or "").strip()
        safe_html = sanitize_html(item.content_html or "", base_url=url or effective_site_url)
        plain_text = html_to_text(safe_html)
        canonical = canonicalize_url(url) if url else ""
        content_hash = compute_content_hash(raw_title, plain_text)
        prepared.append((item, raw_title, safe_html, plain_text, canonical, content_hash))

    with db.transaction() as conn:
        current = conn.execute(
            "SELECT * FROM feeds WHERE feed_id = ? AND feed_url = ?",
            (feed_id, feed_row["feed_url"]),
        ).fetchone()
        if current is None:
            return 0, 0, []
        effective_title = current["title"] or parsed.title
        urls = [p[4] for p in prepared if p[4]]
        hashes = [p[5] for p in prepared if p[3]]

        seen_urls: set[str] = set()
        if urls:
            ph = ",".join("?" for _ in urls)
            seen_urls = {
                r[0] for r in conn.execute(
                    f"SELECT canonical_url FROM entries WHERE canonical_url IN ({ph})",
                    urls,
                ).fetchall()
            }
        seen_hashes: set[str] = set()
        if hashes:
            ph = ",".join("?" for _ in hashes)
            seen_hashes = {
                r[0] for r in conn.execute(
                    f"SELECT content_hash FROM entries WHERE content_hash IN ({ph})",
                    hashes,
                ).fetchall()
            }

        for item, raw_title, raw_content_html, plain_text, canonical, content_hash in prepared:
            url = (item.url or "").strip()
            pub_dt = parse_iso_utc(item.published_at) or now_dt
            published_iso = pub_dt.isoformat(timespec="seconds")

            skip = (
                (is_initial_check and len(new_eligible_ids) >= RSS_INITIAL_ENTRY_LIMIT)
                or (canonical and canonical in seen_urls)
                or (plain_text and content_hash in seen_hashes)
            )
            if not item.date_missing:
                cutoff = initial_cutoff_dt if is_initial_check and new_eligible_ids else stale_cutoff_dt
                skip = skip or pub_dt < cutoff

            if skip:
                conn.execute(
                    "INSERT OR IGNORE INTO seen_uids (feed_id, entry_uid, seen_at) VALUES (?, ?, ?)",
                    (feed_id, item.entry_uid, now_iso),
                )
                seeded_skipped += 1
                continue

            if canonical:
                seen_urls.add(canonical)
            if plain_text:
                seen_hashes.add(content_hash)

            language = detect_language(raw_title, plain_text)
            raw_meta = {
                "tags": item.tags,
                "date_missing": item.date_missing,
            }
            zh_title = raw_title if language == "zh" else ""

            cursor = conn.execute(
                """
                INSERT INTO entries (
                    feed_id, entry_uid, feed_title, author,
                    url, canonical_url, raw_title, raw_content_html, plain_text,
                    content_hash, language, fulltext_status, zh_title,
                    zh_full_translation, briefed_edition_id, status,
                    published_at, fetched_at, raw_meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', ?, '', NULL, 'inbox', ?, ?, ?)
                """,
                (
                    feed_id,
                    item.entry_uid,
                    effective_title,
                    item.author,
                    url,
                    canonical,
                    raw_title,
                    raw_content_html,
                    plain_text,
                    content_hash,
                    language,
                    zh_title,
                    published_iso,
                    now_iso,
                    json_dumps(raw_meta),
                ),
            )
            entry_id = int(cursor.lastrowid)
            new_eligible_ids.append(entry_id)
            db.index_entry(
                conn,
                entry_id,
                raw_title=raw_title,
                zh_title=zh_title,
                plain_text=plain_text,
                feed_title=effective_title,
                author=item.author,
            )

        conn.execute(
            """
            UPDATE feeds
            SET title = ?,
                site_url = ?,
                description = ?,
                etag = ?,
                last_modified = ?,
                last_checked_at = ?,
                next_check_at = ?,
                consecutive_errors = 0,
                last_error = '',
                last_seen_at = ?
            WHERE feed_id = ?
            """,
            (
                effective_title,
                current["site_url"] or parsed.site_url,
                current["description"] or parsed.description,
                parsed.etag,
                parsed.last_modified,
                now_iso,
                next_check_iso,
                now_iso,
                feed_id,
            ),
        )

    return len(new_eligible_ids), seeded_skipped, new_eligible_ids if current["fetch_fulltext"] else []


def _record_feed_error(
    db: Database, feed_row: Any, error: Exception, now_dt: datetime
) -> None:
    feed_id = int(feed_row["feed_id"])
    errors = int(feed_row["consecutive_errors"] or 0) + 1
    backoff_minutes = min(1440, RSS_POLL_INTERVAL_MINUTES * (2 ** max(0, errors - 1)))
    next_check_iso = (now_dt + timedelta(minutes=backoff_minutes)).isoformat(timespec="seconds")
    err_msg = str(error)[:500] if isinstance(error, FeedFetchError) else "订阅内容处理失败，请检查订阅源"
    logger.warning(
        "Feed %s (%s) fetch failed (#%s, next retry in %sm): %s",
        feed_id,
        feed_row["feed_url"],
        errors,
        backoff_minutes,
        err_msg,
    )
    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE feeds
            SET next_check_at = ?,
                consecutive_errors = ?,
                last_error = ?
            WHERE feed_id = ? AND feed_url = ?
            """,
            (next_check_iso, errors, err_msg, feed_id, feed_row["feed_url"]),
        )


def sync_feeds(
    db: Database,
    *,
    force: bool = False,
    feed_id: int | None = None,
    now: datetime | None = None,
    transport: httpx.BaseTransport | None = None,
    fulltext_transport: httpx.BaseTransport | None = None,
    initial_lookback_hours: int = RSS_INITIAL_LOOKBACK_HOURS,
    max_article_age_days: int = RSS_MAX_ARTICLE_AGE_DAYS,
    stop_event: threading.Event | None = None,
) -> SyncResult:
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")

    with db.read() as conn:
        if feed_id is not None:
            rows = conn.execute(
                "SELECT feed_id FROM feeds WHERE feed_id = ?", (feed_id,)
            ).fetchall()
        elif force:
            rows = conn.execute(
                "SELECT feed_id FROM feeds WHERE enabled = 1 ORDER BY feed_id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT feed_id FROM feeds
                WHERE enabled = 1 AND (next_check_at IS NULL OR next_check_at <= ?)
                ORDER BY COALESCE(next_check_at, '') ASC, feed_id ASC
                """,
                (now_iso,),
            ).fetchall()

    result = SyncResult(feeds_checked=len(rows))
    if not rows:
        return result

    def _sync_one(fid: int) -> tuple[bool, int, int, int] | None:
        with _get_feed_lock(db, fid):
            if stop_event and stop_event.is_set():
                return None
            with db.read() as conn:
                fresh = conn.execute("SELECT * FROM feeds WHERE feed_id = ?", (fid,)).fetchone()
            if fresh is None or (feed_id is None and not fresh["enabled"]):
                return None
            try:
                parsed = fetch_feed(
                    fresh["feed_url"],
                    etag="" if force else (fresh["etag"] or ""),
                    last_modified="" if force else (fresh["last_modified"] or ""),
                    transport=transport,
                    now=now_dt,
                )
                ins, seeded, fulltext_ids = _ingest_feed_entries(
                    db,
                    fresh,
                    parsed,
                    now_dt,
                    initial_lookback_hours=initial_lookback_hours,
                    max_article_age_days=max_article_age_days,
                )
                if fulltext_ids:
                    refresh_fulltexts(
                        db, fulltext_ids, pool=fulltext_pool, transport=fulltext_transport, stop_event=stop_event
                    )
            except sqlite3.Error:
                raise
            except Exception as exc:
                _record_feed_error(db, fresh, exc, now_dt)
                return None
            return parsed.not_modified, len(parsed.entries), ins, seeded

    workers = min(RSS_FETCH_CONCURRENCY, len(rows))
    with (
        ThreadPoolExecutor(max_workers=FULLTEXT_CONCURRENCY) as fulltext_pool,
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        futures = [pool.submit(_sync_one, row["feed_id"]) for row in rows]
        for future in as_completed(futures):
            outcome = future.result()
            if outcome is None:
                result.feeds_failed += 1
                continue
            not_modified, fetched, inserted, skipped = outcome
            result.feeds_succeeded += 1
            result.feeds_not_modified += int(not_modified)
            result.fetched += fetched
            result.inserted += inserted
            result.seeded_skipped += skipped

    with db.transaction() as conn:
        conn.execute(
            "UPDATE sync_state SET last_sync_at = ? WHERE id = 1",
            (now_iso,),
        )

    return result
