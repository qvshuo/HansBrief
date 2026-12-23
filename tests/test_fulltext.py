from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx

from hansbrief.config import AppConfig
from hansbrief.db import Database
from hansbrief.fulltext import extract_fulltext_from_html, refresh_entry_fulltext


def test_refresh_entry_fulltext_fetches_and_clears_translation(
    tmp_db: Database, app_config: AppConfig
) -> None:
    with tmp_db.transaction() as conn:
        conn.execute(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://f.test/rss', 'F', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')"
        )
        cur_short = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_full_translation, published_at, fetched_at
            ) VALUES (
                1, 's1', 'F', 'https://f.test/short', 'https://f.test/short',
                'Short Post', '<p>Teaser only...</p>', 'Teaser only...', 'hs1',
                'other', 'none', '<p>旧译文</p>', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """
        )
        short_id = int(cur_short.lastrowid)

    article_html = (
        "<html><body><article><h1>Short Post</h1>"
        + "".join(
            f"<p>Paragraph {i}: Real benchmark measured 42% lower tail latency under load.</p>"
            for i in range(12)
        )
        + "</article></body></html>"
    )
    requested: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requested.append(str(req.url))
        return httpx.Response(200, text=article_html, headers={"content-type": "text/html"})

    transport = httpx.MockTransport(handler)
    res = refresh_entry_fulltext(tmp_db, short_id, transport=transport)
    assert res["status"] == "fetched"
    assert res["updated"] is True
    assert requested == ["https://f.test/short"]
    with tmp_db.read() as conn:
        row = conn.execute(
            "SELECT fulltext_status, zh_full_translation FROM entries WHERE id = ?",
            (short_id,),
        ).fetchone()
    assert row["fulltext_status"] == "fetched"
    assert row["zh_full_translation"] == ""


def test_refresh_entry_fulltext_always_replaces_without_heuristic(tmp_db: Database) -> None:
    long_existing = " ".join(["Existing long RSS article paragraph."] * 40)
    with tmp_db.transaction() as conn:
        conn.execute(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://f.test/rss', 'F', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')"
        )
        cur = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, published_at, fetched_at
            ) VALUES (
                1, 'r1', 'F', 'https://f.test/replace', 'https://f.test/replace',
                'Replace Post', ?, ?, 'hr1',
                'other', 'none', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """,
            (f"<p>{long_existing}</p>", long_existing),
        )
        eid = int(cur.lastrowid)

    short_page = "<html><body><article><h1>Replace Post</h1><p>Direct concise scraped body.</p></article></body></html>"
    transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, text=short_page, headers={"content-type": "text/html"})
    )
    res = refresh_entry_fulltext(tmp_db, eid, transport=transport)
    assert res["status"] == "fetched"
    assert res["updated"] is True
    assert "Direct concise scraped body." in res["plain_text"]


def test_extract_fulltext_preserves_images_and_lazy_attrs() -> None:
    html = (
        "<html><body><article><h1>Image Test</h1>"
        "<p>This article explains modern kernel observability, memory profiling, and distributed tracing in detail for production systems.</p>"
        '<figure><img src="https://cdn.example.com/img?id=99&amp;w=800" alt="cdn pic" /></figure>'
        "<p>Another detailed paragraph describing how real-world pipelines handle lazy loaded graphics and relative asset paths cleanly.</p>"
        '<p><img src="/assets/chart.png" alt="rel pic" /></p>'
        '<p><img src="data:image/gif;base64,R0lGODlh" data-src="https://img.example.com/lazy-photo" alt="lazy pic" /></p>'
        "<p>Final substantial paragraph summarizing benchmark improvements and stability observations across multiple clusters.</p>"
        "</article></body></html>"
    )
    safe_html, plain = extract_fulltext_from_html(html, "https://f.test/posts/1")
    assert "modern kernel observability" in plain
    assert 'src="https://cdn.example.com/img?id=99&amp;w=800"' in safe_html
    assert 'src="https://f.test/assets/chart.png"' in safe_html
    assert 'src="https://img.example.com/lazy-photo"' in safe_html
    assert 'referrerpolicy="no-referrer"' in safe_html
