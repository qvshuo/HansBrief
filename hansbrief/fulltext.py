from __future__ import annotations

import logging
from typing import Any

import httpx
from readability import Document

from hansbrief.config import (
    FULLTEXT_TIMEOUT_SECONDS,
    FULLTEXT_USER_AGENT,
    RSS_ALLOW_PRIVATE_NETWORK,
    RSS_MAX_RESPONSE_BYTES,
)
from hansbrief.db import Database, json_dumps, json_loads, utc_now_iso
from hansbrief.rss import FeedFetchError, decode_html_bytes, fetch_url_bytes
from hansbrief.text_utils import (
    compute_content_hash,
    detect_language,
    html_to_text,
    sanitize_html,
)

logger = logging.getLogger(__name__)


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
    allow_private_network: bool = RSS_ALLOW_PRIVATE_NETWORK,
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
            allow_private_network=allow_private_network,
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
    allow_private_network: bool = RSS_ALLOW_PRIVATE_NETWORK,
) -> dict[str, Any]:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if not row:
        raise ValueError("找不到该文章")

    url = (row["url"] or "").strip()
    if not url:
        return {"ok": False, "status": "failed", "updated": False, "error": "该文章没有原网页链接"}

    try:
        safe_html, scraped_plain = fetch_fulltext(
            url, transport=transport, allow_private_network=allow_private_network
        )
    except Exception as exc:
        logger.debug("Fulltext fetch failed for entry %s (%s): %s", entry_id, url, exc)
        meta = json_loads(row["raw_meta_json"], {})
        meta["fulltext_error"] = str(exc)[:500]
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
        return {"ok": False, "status": "failed", "updated": False, "error": str(exc)}

    meta = json_loads(row["raw_meta_json"], {})
    meta.pop("fulltext_error", None)

    new_hash = compute_content_hash(row["raw_title"], scraped_plain)
    language = detect_language(row["raw_title"], scraped_plain)
    new_zh_title = row["zh_title"] or ""
    if language != "zh" and new_zh_title == row["raw_title"]:
        new_zh_title = ""

    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE entries
            SET raw_content_html = ?,
                plain_text = ?,
                content_hash = ?,
                language = ?,
                fulltext_status = 'fetched',
                zh_title = ?,
                zh_full_translation = '',
                raw_meta_json = ?
            WHERE id = ?
            """,
            (
                safe_html,
                scraped_plain,
                new_hash,
                language,
                new_zh_title,
                json_dumps(meta),
                entry_id,
            ),
        )
        db.index_entry(
            conn,
            entry_id,
            raw_title=row["raw_title"],
            zh_title=new_zh_title,
            plain_text=scraped_plain,
            feed_title=row["feed_title"],
            author=row["author"],
        )

    return {
        "ok": True,
        "status": "fetched",
        "updated": True,
        "chars": len(scraped_plain),
        "safe_content_html": safe_html,
        "plain_text": scraped_plain,
    }
