from __future__ import annotations

import logging
import threading
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import httpx
from readability import Document

from hansbrief.config import (
    FULLTEXT_CONCURRENCY,
    FULLTEXT_TIMEOUT_SECONDS,
    FULLTEXT_USER_AGENT,
    RSS_MAX_RESPONSE_BYTES,
)
from hansbrief.db import Database, json_dumps, json_loads
from hansbrief.rss import FeedFetchError, decode_html_bytes, fetch_url_bytes
from hansbrief.text_utils import (
    compute_content_hash,
    detect_language,
    html_to_text,
    sanitize_html,
)

logger = logging.getLogger(__name__)
_FETCH_SLOTS = threading.BoundedSemaphore(FULLTEXT_CONCURRENCY)


class FulltextError(RuntimeError):
    pass


def extract_fulltext_from_html(html_text: str, url: str) -> tuple[str, str]:
    if not html_text or not html_text.strip():
        raise FulltextError("未能从该网页提取正文内容")

    try:
        doc = Document(html_text, url=url)
        extracted_html = doc.summary(html_partial=True)
    except Exception as exc:
        raise FulltextError("未能从该网页提取正文内容") from exc

    if not extracted_html or not extracted_html.strip():
        raise FulltextError("未能从该网页提取正文内容")

    safe_html = sanitize_html(extracted_html, base_url=url)
    plain_text = html_to_text(safe_html)
    if not plain_text:
        raise FulltextError("未能从该网页提取正文内容")
    return safe_html, plain_text


def fetch_fulltext(
    url: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, str]:
    try:
        _, raw_bytes, resp_headers, final_url = fetch_url_bytes(
            url,
            timeout_seconds=FULLTEXT_TIMEOUT_SECONDS,
            max_bytes=RSS_MAX_RESPONSE_BYTES,
            user_agent=FULLTEXT_USER_AGENT,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            transport=transport,
        )
    except FeedFetchError as exc:
        raise FulltextError(str(exc)) from exc

    html_text = decode_html_bytes(raw_bytes, resp_headers.get("content-type", ""))
    return extract_fulltext_from_html(html_text, final_url)


def refresh_entry_fulltext(
    db: Database,
    entry_id: int,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if not row:
        raise ValueError("找不到该文章")

    url = (row["url"] or "").strip()
    if not url:
        return {"ok": False, "status": "failed", "updated": False, "error": "该文章没有原文链接"}

    try:
        with _FETCH_SLOTS:
            safe_html, scraped_plain = fetch_fulltext(url, transport=transport)
    except Exception as exc:
        logger.debug("Fulltext fetch failed for entry %s (%s): %s", entry_id, url, exc)
        meta = json_loads(row["raw_meta_json"], {})
        error = str(exc) if isinstance(exc, FulltextError) else "未能获取全文，请稍后重试"
        meta["fulltext_error"] = error
        with db.transaction() as conn:
            conn.execute(
                """
                UPDATE entries
                SET fulltext_status = 'failed',
                    raw_meta_json = ?
                WHERE id = ?
                """,
                (json_dumps(meta), entry_id),
            )
        return {"ok": False, "status": "failed", "updated": False, "error": error}

    meta = json_loads(row["raw_meta_json"], {})
    meta.pop("fulltext_error", None)

    new_hash = compute_content_hash(row["raw_title"], scraped_plain)
    language = detect_language(row["raw_title"], scraped_plain)
    with db.transaction() as conn:
        cur = conn.execute(
            """
            UPDATE entries
            SET raw_content_html = ?,
                plain_text = ?,
                content_hash = ?,
                language = ?,
                fulltext_status = 'fetched',
                zh_title = CASE WHEN ? != 'zh' AND zh_title = raw_title THEN '' ELSE zh_title END,
                zh_full_translation = '',
                raw_meta_json = ?
            WHERE id = ?
            """,
            (
                safe_html,
                scraped_plain,
                new_hash,
                language,
                language,
                json_dumps(meta),
                entry_id,
            ),
        )
        if cur.rowcount == 0:
            raise ValueError("找不到该文章")
        db.index_entry(conn, entry_id)

    return {
        "ok": True,
        "status": "fetched",
        "updated": True,
        "chars": len(scraped_plain),
        "safe_content_html": safe_html,
        "plain_text": scraped_plain,
    }


def refresh_fulltexts(
    db: Database, entry_ids: list[int], *, transport: httpx.BaseTransport | None = None,
    pool: ThreadPoolExecutor | None = None, stop_event: threading.Event | None = None,
) -> None:
    def refresh(eid: int) -> None:
        if not stop_event or not stop_event.is_set():
            refresh_entry_fulltext(db, eid, transport=transport)

    with nullcontext(pool) if pool else ThreadPoolExecutor(max_workers=FULLTEXT_CONCURRENCY) as executor:
        futures = [executor.submit(refresh, eid) for eid in entry_ids]
        for future in as_completed(futures):
            try:
                future.result()
            except ValueError as exc:
                logger.debug("Skipped fulltext refresh: %s", exc)
