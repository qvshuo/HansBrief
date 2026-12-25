from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone

import httpx

from hansbrief.actions import translate_entry_full
from hansbrief.config import AppConfig, load_config, save_config, update_config
from hansbrief.db import Database
from hansbrief.llm import LLMClient
from hansbrief.prompts import PromptLoader
from hansbrief.sync import add_feed, sync_feeds
from hansbrief.text_utils import detect_language


def test_initial_cold_start_dedup_and_idempotency(tmp_db: Database) -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Eng Feed</title><link>https://eng.example/</link>
      <item><guid>1</guid><title>Post One</title><link>https://eng.example/1</link><pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate><description>这是一篇中文测试文章，包含足够多的汉字内容用于检测中文识别。</description></item>
      <item><guid>2</guid><title>Post Two</title><link>https://eng.example/2</link><pubDate>Mon, 21 Dec 2026 09:00:00 GMT</pubDate><description>Body 2</description></item>
      <item><guid>3</guid><title>Post Three</title><link>https://eng.example/3</link><pubDate>Mon, 21 Dec 2026 08:00:00 GMT</pubDate><description>Body 3</description></item>
      <item><guid>4</guid><title>Post One Dup</title><link>https://eng.example/1?utm_source=x</link><pubDate>Mon, 21 Dec 2026 07:00:00 GMT</pubDate><description>Body 1 dup</description></item>
      <item><guid>5</guid><title>Post Stale</title><link>https://eng.example/stale</link><pubDate>Sun, 20 Dec 2026 20:00:00 GMT</pubDate><description>Too old</description></item>
    </channel></rss>"""

    add_feed(tmp_db, feed_url="https://eng.example/rss.xml")
    now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, content=rss_xml.encode("utf-8"), headers={"content-type": "application/rss+xml"})
    )
    res1 = sync_feeds(
        tmp_db,
        now=now,
        transport=transport,
    )
    assert res1.inserted == 3
    assert res1.seeded_skipped == 2
    with tmp_db.read() as conn:
        pool_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM entries WHERE status = 'inbox'"
        ).fetchone()["c"]
        entry_cnt = conn.execute("SELECT COUNT(*) AS c FROM entries").fetchone()["c"]
        seen_uids = {
            r["entry_uid"] for r in conn.execute("SELECT entry_uid FROM seen_uids").fetchall()
        }
        zh_row = conn.execute(
            "SELECT language, zh_full_translation FROM entries WHERE entry_uid = '1'"
        ).fetchone()
    assert pool_cnt == 3
    assert entry_cnt == 3
    assert seen_uids == {"4", "5"}
    assert zh_row["language"] == "zh" and zh_row["zh_full_translation"] == ""

    res2 = sync_feeds(
        tmp_db,
        force=True,
        now=now,
        transport=transport,
    )
    assert res2.inserted == 0
    assert res2.seeded_skipped == 0
    with tmp_db.read() as conn:
        full_sync_at = conn.execute("SELECT last_sync_at FROM sync_state WHERE id = 1").fetchone()[0]
    assert full_sync_at == now.isoformat(timespec="seconds")
    sync_feeds(
        tmp_db,
        feed_id=1,
        force=True,
        now=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
        transport=transport,
    )
    with tmp_db.read() as conn:
        assert conn.execute("SELECT last_sync_at FROM sync_state WHERE id = 1").fetchone()[0] == full_sync_at


def test_per_feed_error_backoff_and_isolation(tmp_db: Database) -> None:
    add_feed(tmp_db, feed_url="https://bad.example/rss.xml")
    add_feed(tmp_db, feed_url="https://good.example/rss.xml")
    good_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Good</title><link>https://good.example/</link>
      <item><guid>g1</guid><title>Good News</title><link>https://good.example/1</link><pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate><description>Fresh content</description></item>
    </channel></rss>"""

    def handler(req: httpx.Request) -> httpx.Response:
        if "bad.example" in str(req.url):
            return httpx.Response(500, text="boom")
        return httpx.Response(200, content=good_xml.encode("utf-8"), headers={"content-type": "application/rss+xml"})

    res = sync_feeds(
        tmp_db,
        now=datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc),
        transport=httpx.MockTransport(handler),
    )
    assert res.feeds_failed == 1
    assert res.feeds_succeeded == 1
    assert res.inserted == 1


def test_detect_language_traditional_and_translate_zh_hant(tmp_db: Database, app_config: AppConfig) -> None:
    assert detect_language("Linux 内核发布", "这是一篇关于软件开发与人工智能系统的简体中文报道，内容详实。") == "zh"
    assert detect_language("軟體開發趨勢", "這是一個關於軟體開發與人工智慧的測試報導，涵蓋伺服器與網路效能優化。") == "zh-Hant"
    assert detect_language("日本語のニュース", "これは日本語のテスト記事です。新しいソフトウェアとハードウェアについて詳しく解説します。") == "other"

    with tmp_db.transaction() as conn:
        conn.execute(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://tw.example/rss', 'TW Feed', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')"
        )
        cur = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_title, published_at, fetched_at
            ) VALUES (
                1, 'hant-1', 'TW Feed', 'https://tw.example/1', 'https://tw.example/1',
                '軟體開發與網路優化', '<p>這是一個關於軟體開發與人工智慧的測試報導，涵蓋伺服器與網路效能優化。</p>',
                '這是一個關於軟體開發與人工智慧的測試報導，涵蓋伺服器與網路效能優化。', 'hhant',
                'zh-Hant', 'none', '', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """
        )
        eid = int(cur.lastrowid)

    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        calls.append(user_msg)
        content = "软件开发与网络优化" if "<p>" not in user_msg else "<p>这是一个关于软件开发与人工智能的测试报道，涵盖服务器与网络性能优化。</p>"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        )

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(handler))
    res = translate_entry_full(tmp_db, app_config, llm, PromptLoader(), eid)
    llm.close()

    assert res["source"] == "llm"
    assert res["zh_title"] == "软件开发与网络优化"
    assert "服务器与网络性能优化" in res["safe_translation_html"]
    assert len(calls) == 2


def test_feed_fulltext_flag_controls_sync_scraping(tmp_db: Database) -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>FT Feed</title><link>https://ft.example/</link>
      <item><guid>ft-1</guid><title>Short Story</title><link>https://ft.example/1</link><pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate><description>Short teaser.</description></item>
    </channel></rss>"""
    article_html = (
        "<html><body><article><h1>Short Story</h1>"
        + "".join(
            f"<p>Paragraph {i}: Detailed fulltext content verified across multiple clusters.</p>"
            for i in range(10)
        )
        + "</article></body></html>"
    )
    rss_transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, content=rss_xml.encode("utf-8"), headers={"content-type": "application/rss+xml"})
    )
    scraped: list[str] = []

    def ft_handler(req: httpx.Request) -> httpx.Response:
        scraped.append(str(req.url))
        return httpx.Response(200, text=article_html, headers={"content-type": "text/html"})

    ft_transport = httpx.MockTransport(ft_handler)
    now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)

    add_feed(tmp_db, feed_url="https://ft.example/off.xml", fetch_fulltext=False)
    sync_feeds(tmp_db, now=now, transport=rss_transport, fulltext_transport=ft_transport)
    assert scraped == []

    add_feed(tmp_db, feed_url="https://ft.example/on.xml", fetch_fulltext=True)
    rss_on_xml = (
        rss_xml.replace("ft-1", "ft-2")
        .replace("https://ft.example/1", "https://ft.example/2")
        .replace("Short Story", "Fulltext Enabled Story")
        .replace("Short teaser.", "Another teaser paragraph.")
    )
    rss_on_transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, content=rss_on_xml.encode("utf-8"), headers={"content-type": "application/rss+xml"})
    )
    sync_feeds(tmp_db, now=now, transport=rss_on_transport, fulltext_transport=ft_transport)
    assert scraped == ["https://ft.example/2"]
    with tmp_db.read() as conn:
        statuses = {
            r["entry_uid"]: r["fulltext_status"]
            for r in conn.execute("SELECT entry_uid, fulltext_status FROM entries").fetchall()
        }
    assert statuses == {"ft-1": "none", "ft-2": "fetched"}


def test_single_flight_translate_and_atomic_update_config(
    tmp_db: Database, app_config: AppConfig, tmp_path
) -> None:
    with tmp_db.transaction() as conn:
        conn.execute(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://sf.example/rss', 'SF', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')"
        )
        cur = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_title, published_at, fetched_at
            ) VALUES (
                1, 'sf-1', 'SF', 'https://sf.example/1', 'https://sf.example/1',
                'Parallel Translation Test', '<p>Original English article paragraph for deduplication.</p>',
                'Original English article paragraph for deduplication.', 'hsf1',
                'other', 'none', '', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """
        )
        eid = int(cur.lastrowid)

    call_count = 0
    count_lock = threading.Lock()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        with count_lock:
            call_count += 1
        time.sleep(0.08)
        body = json.loads(req.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        content = "并发翻译测试" if "<p>" not in user_msg else "<p>用于去重的英文测试段落。</p>"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        )

    prompts = PromptLoader()
    results: list[dict] = []
    errors: list[Exception] = []

    def worker() -> None:
        llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(handler))
        try:
            results.append(translate_entry_full(tmp_db, app_config, llm, prompts, eid))
        except Exception as exc:
            errors.append(exc)
        finally:
            llm.close()

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []
    assert len(results) == 2
    assert call_count == 2
    assert results[0]["zh_title"] == results[1]["zh_title"] == "并发翻译测试"

    cfg_path = tmp_path / "cfg.json"
    save_config(app_config, cfg_path)
    before = load_config(cfg_path)
    assert before.editorial.excludes == []
    after = update_config(lambda c: c.editorial.excludes.append("推广内容"), cfg_path)
    assert before.editorial.excludes == []
    assert after.editorial.excludes == ["推广内容"]
    assert load_config(cfg_path).editorial.excludes == ["推广内容"]


def test_translate_concurrency_policy_parallel_chunks_and_prompt_cache(
    tmp_db: Database, app_config: AppConfig, tmp_path
) -> None:
    assert app_config.llm.translate_concurrency() == (1, 1)
    dedicated = app_config.model_copy(deep=True)
    dedicated.llm.translate.base_url = "https://tr.example/v1"
    dedicated.llm.translate.model = "tr-model"
    dedicated.llm.translate.api_key = "tr-key"
    assert dedicated.llm.translate_concurrency() == (4, 2)

    long_html = "".join(
        f"<p>Block {i}: " + ("Detailed engineering sentence. " * 60) + "</p>"
        for i in range(4)
    )
    with tmp_db.transaction() as conn:
        conn.execute(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://p.example/rss', 'P', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')"
        )
        cur = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_title, published_at, fetched_at
            ) VALUES (
                1, 'par-1', 'P', 'https://p.example/1', 'https://p.example/1',
                'Parallel Blocks', ?, 'plain text', 'hpar1',
                'other', 'none', '', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """,
            (long_html,),
        )
        eid = int(cur.lastrowid)

    active = 0
    max_active = 0
    lock = threading.Lock()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        with lock:
            active += 1
            if active > max_active:
                max_active = active
        try:
            time.sleep(0.05)
            user_msg = json.loads(req.content.decode("utf-8"))["messages"][1]["content"]
            if "Block " in user_msg:
                idx = user_msg.split("Block ", 1)[1].split(":", 1)[0]
                out = f"<p>块 {idx}</p>"
            else:
                out = "并行块翻译"
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": out}, "finish_reason": "stop"}]},
            )
        finally:
            with lock:
                active -= 1

    llm = LLMClient(tmp_db, dedicated, transport=httpx.MockTransport(handler))
    try:
        res = translate_entry_full(tmp_db, dedicated, llm, PromptLoader(), eid)
    finally:
        llm.close()
    assert res["zh_title"] == "并行块翻译"
    assert res["safe_translation_html"].index("块 0") < res["safe_translation_html"].index("块 1") < res["safe_translation_html"].index("块 2") < res["safe_translation_html"].index("块 3")
    assert max_active >= 2

    pdir = tmp_path / "prompts"
    pdir.mkdir()
    pfile = pdir / "translate_title.md"
    pfile.write_text("<!-- version: v1 -->\nHello", encoding="utf-8")
    loader = PromptLoader(pdir)
    first = loader.get("translate_title")
    second = loader.get("translate_title")
    assert first is second and first.version == "v1"


def test_sync_preserves_relative_rss_images(tmp_db: Database) -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Img Feed</title><link>https://img.example/</link>
      <item>
        <guid>img-1</guid>
        <title>Relative Image</title>
        <link>https://img.example/posts/1</link>
        <pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate>
        <description><![CDATA[<p>Body</p><img src="/assets/photo.png" alt="photo" />]]></description>
      </item>
    </channel></rss>"""
    add_feed(tmp_db, feed_url="https://img.example/rss.xml")
    transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, content=rss_xml.encode("utf-8"), headers={"content-type": "application/rss+xml"})
    )
    sync_feeds(tmp_db, now=datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc), transport=transport)
    with tmp_db.read() as conn:
        html_val = conn.execute("SELECT raw_content_html FROM entries WHERE entry_uid = 'img-1'").fetchone()[0]
    assert 'src="https://img.example/assets/photo.png"' in html_val


def test_db_read_pool_bounded_and_translation_truncation_bisects(
    tmp_db: Database, app_config: AppConfig
) -> None:
    def reader() -> None:
        with tmp_db.read() as conn:
            conn.execute("SELECT 1").fetchone()

    threads = [threading.Thread(target=reader) for _ in range(25)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert tmp_db._read_pool.qsize() <= 16

    with tmp_db.transaction() as conn:
        conn.execute(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://tr.example/rss', 'TR', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')"
        )
        cur_zh = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_title, published_at, fetched_at
            ) VALUES (
                1, 'reclass-zh', 'TR', 'https://tr.example/zh', 'https://tr.example/zh',
                '简体中文标题', '<p>这是一段纯简体中文正文内容，足够长以被识别为简体中文。</p>',
                '这是一段纯简体中文正文内容，足够长以被识别为简体中文。', 'hreclass',
                'other', 'none', '', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """
        )
        zh_id = int(cur_zh.lastrowid)
        cur_bi = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_title, published_at, fetched_at
            ) VALUES (
                1, 'bisect-1', 'TR', 'https://tr.example/bi', 'https://tr.example/bi',
                'Bisect', '<p>First paragraph.</p><p>Second paragraph.</p>',
                'First paragraph.\n\nSecond paragraph.', 'hbi1',
                'other', 'none', '二分测试', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """
        )
        bi_id = int(cur_bi.lastrowid)

    llm_zh = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(lambda _r: httpx.Response(500)))
    res_zh = translate_entry_full(tmp_db, app_config, llm_zh, PromptLoader(), zh_id)
    llm_zh.close()
    assert res_zh["source"] == "original_zh"
    with tmp_db.read() as conn:
        assert conn.execute("SELECT language FROM entries WHERE id = ?", (zh_id,)).fetchone()[0] == "zh"

    calls: list[str] = []

    def bisect_handler(req: httpx.Request) -> httpx.Response:
        user_msg = json.loads(req.content.decode("utf-8"))["messages"][1]["content"]
        calls.append(user_msg)
        if "First paragraph." in user_msg and "Second paragraph." in user_msg:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "<p>第一段截断"}, "finish_reason": "length"}]},
            )
        translated = "<p>第一段</p>" if "First" in user_msg else "<p>第二段</p>"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": translated}, "finish_reason": "stop"}]},
        )

    llm_bi = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(bisect_handler))
    res_bi = translate_entry_full(tmp_db, app_config, llm_bi, PromptLoader(), bi_id)
    llm_bi.close()
    assert len(calls) == 3
    assert "<p>第一段</p>" in res_bi["safe_translation_html"]
    assert "<p>第二段</p>" in res_bi["safe_translation_html"]


def test_update_feed_rename_reindexes_fts(tmp_db: Database) -> None:
    from hansbrief.sync import update_feed

    feed = add_feed(tmp_db, feed_url="https://rename.example/rss.xml", title="Old Name")
    with tmp_db.transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, published_at, fetched_at
            ) VALUES (?, 'rn-1', 'Old Name', 'https://rename.example/1', 'https://rename.example/1',
                      'Release Note', '<p>Body text</p>', 'Body text', 'hrn1',
                      'other', 'none', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')
            """,
            (feed["feed_id"],),
        )
        eid = int(cur.lastrowid)
        tmp_db.index_entry(conn, eid)

    assert len(tmp_db.search("Old Name", doc_type="entry")) == 1
    update_feed(tmp_db, feed["feed_id"], title="New Brand")
    assert tmp_db.search("Old Name", doc_type="entry") == []
    assert [int(r["doc_id"]) for r in tmp_db.search("New Brand", doc_type="entry")] == [eid]


def test_scheduler_job_status_and_translator_no_starvation(
    tmp_db: Database, tmp_config_path, app_config: AppConfig
) -> None:
    import asyncio
    from unittest.mock import patch
    from hansbrief.scheduler import EditorialScheduler

    sched = EditorialScheduler(tmp_db, tmp_config_path)
    assert sched._try_start("sync")
    assert sched.get_status(app_config)["job"] == "sync"
    sched._finish(last_result="synced")
    assert sched.get_status(app_config)["last_result"] == "synced"
    assert sched.get_status(app_config)["job"] == ""

    with tmp_db.transaction() as conn:
        conn.execute(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://sch.example/rss', 'SCH', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')"
        )
        for i in range(21):
            conn.execute(
                """
                INSERT INTO entries (
                    feed_id, entry_uid, feed_title, url, canonical_url,
                    raw_title, raw_content_html, plain_text, content_hash,
                    language, fulltext_status, published_at, fetched_at
                ) VALUES (1, ?, 'SCH', ?, ?, ?, '<p>Body</p>', 'Body', ?,
                          'other', 'none', ?, '2026-12-22T00:00:00Z')
                """,
                (
                    f"u-{i}",
                    f"https://sch.example/{i}",
                    f"https://sch.example/{i}",
                    f"Post {i}",
                    f"h-sch-{i}",
                    f"2026-12-22T00:{i:02d}:00+00:00",
                ),
            )

    with patch("hansbrief.scheduler.generate_edition", side_effect=RuntimeError("boom")):
        res = sched._run_edition(False)
    assert res == {"status": "error"}
    st = sched.get_status(app_config)
    assert st["last_result"] == "edition_error"
    assert st["last_error"] == "更新失败，请稍后重试"

    seen_ids: list[int] = []

    def fake_translate(_db, _cfg, _llm, _prompts, entry_id: int) -> dict:
        seen_ids.append(entry_id)
        if len(seen_ids) <= 20:
            raise RuntimeError("transient")
        sched._stop_event.set()
        return {"source": "llm", "safe_translation_html": "<p>ok</p>"}

    async def run_translator() -> None:
        sched._stop_event = asyncio.Event()
        sched._translate_wakeup = asyncio.Event()
        with patch("hansbrief.scheduler.translate_entry_full", side_effect=fake_translate):
            await sched._translate_loop()

    asyncio.run(run_translator())
    assert len(seen_ids) == 21
    assert len(set(seen_ids)) == 21


def test_failed_ingest_is_isolated_and_retry_keeps_recent_articles(tmp_db, monkeypatch):
    from hansbrief import sync

    now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    bad = add_feed(tmp_db, feed_url="https://bad.example/rss")
    add_feed(tmp_db, feed_url="https://good.example/rss")

    def feed(request):
        name = request.url.host
        items = [
            {"id": f"fresh-{i}", "title": f"{name} fresh {i}", "date_published": f"2026-12-21T{10 + i:02}:00:00Z"}
            for i in range(7)
        ] + [
            {"id": f"stale-{i}", "title": f"{name} stale {i}", "date_published": f"2026-12-20T{10 + i:02}:00:00Z"}
            for i in range(5)
        ]
        return httpx.Response(200, json={"title": name, "items": items})

    ingest = sync._ingest_feed_entries

    def fail_one(db, row, *args, **kwargs):
        if row["feed_id"] == bad["feed_id"]:
            raise ValueError("invalid content")
        return ingest(db, row, *args, **kwargs)

    transport = httpx.MockTransport(feed)
    with monkeypatch.context() as m:
        m.setattr(sync, "_ingest_feed_entries", fail_one)
        result = sync_feeds(tmp_db, now=now, transport=transport)
    assert (result.feeds_failed, result.feeds_succeeded, result.inserted, result.seeded_skipped) == (1, 1, 7, 5)
    retry = sync_feeds(tmp_db, now=now, transport=transport, force=True)
    assert (retry.inserted, retry.seeded_skipped) == (7, 5)


def test_sync_lookback_24h_without_count_limit(tmp_db):
    add_feed(tmp_db, feed_url="https://example.org/rss")
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    items = [
        {"id": str(i), "url": f"https://example.org/{i}", "date_published": f"2026-12-21T{i + 1:02}:00:00Z"}
        for i in range(8)
    ] + [
        {"id": "stale-1", "url": "https://example.org/s1", "date_published": "2026-12-20T22:00:00Z"},
        {"id": "stale-2", "url": "https://example.org/s2", "date_published": "2026-12-20T23:00:00Z"},
    ]
    items.append(dict(items[7], id="duplicate"))
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"title": "Feed", "items": items}))
    first = sync_feeds(tmp_db, transport=transport, now=now)
    assert (first.inserted, first.seeded_skipped) == (8, 3)
    with tmp_db.read() as conn:
        assert {row[0] for row in conn.execute("SELECT entry_uid FROM entries")} == {str(i) for i in range(8)}
    items.extend(
        {"id": str(i), "title": f"New {i}", "date_published": f"2026-12-21T{i + 2:02}:00:00Z"}
        for i in range(8, 15)
    )
    refresh = sync_feeds(tmp_db, transport=transport, now=now, force=True)
    assert (refresh.inserted, refresh.seeded_skipped) == (7, 0)


def test_search_migration_preserves_overlapping_document_ids(tmp_db):
    with tmp_db.transaction() as conn:
        conn.execute("PRAGMA user_version = 1")
        conn.execute("INSERT INTO search_index VALUES ('edition', '1', 'history', '', '')")
        conn.execute("INSERT INTO search_index VALUES ('entry', '1', 'before', '', '')")
    tmp_db.initialize()
    with tmp_db.transaction() as conn:
        tmp_db.upsert_search_doc(conn, "entry", 1, "after", "")
        rows = conn.execute("SELECT rowid, title_tokens FROM search_index ORDER BY rowid").fetchall()
    assert [tuple(row) for row in rows] == [(-1, "history"), (1, "after")]


def test_routine_sync_preserves_model_backoff(tmp_db, tmp_config_path):
    from hansbrief.scheduler import EditorialScheduler

    scheduler = EditorialScheduler(tmp_db, tmp_config_path)
    scheduler._edition_retry_after = 5000
    scheduler._edition_fail_count = 3
    scheduler._translate_retry_after[1] = 900
    scheduler._run_sync(False)
    assert scheduler._edition_retry_after == 5000
    assert scheduler._edition_fail_count == 3
    assert scheduler._translate_retry_after == {1: 900}
    scheduler.notify_translate(models_changed=True)
    assert scheduler._edition_retry_after == scheduler._edition_fail_count == 0
    assert not scheduler._translate_retry_after


def test_general_requests_are_serial_across_clients(tmp_db, app_config):
    from concurrent.futures import ThreadPoolExecutor

    start = threading.Barrier(2)
    active = threading.Lock()

    def respond(request):
        assert active.acquire(blocking=False)
        try:
            time.sleep(0.05)
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        finally:
            active.release()

    def run(task):
        client = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
        try:
            start.wait(timeout=5)
            if task == "general":
                client.test_profile(task)
            else:
                client.complete_text(task_name=task, system_prompt="s", user_prompt="u", prompt_version="1")
        finally:
            client.close()

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(run, ["general", "translate_content"]))


def test_feed_edit_during_refresh(tmp_db):
    from hansbrief.sync import update_feed

    fid = add_feed(tmp_db, feed_url="https://old.test/rss")["feed_id"]

    def respond(request):
        update_feed(tmp_db, fid, title="新名称", feed_url="https://new.test/rss")
        return httpx.Response(200, headers={"etag": "old"}, json={
            "title": "旧订阅", "items": [{"id": "1", "title": "旧文章"}],
        })

    assert sync_feeds(tmp_db, transport=httpx.MockTransport(respond)).inserted == 0
    with tmp_db.read() as conn:
        row = conn.execute("SELECT title, etag, last_checked_at FROM feeds").fetchone()
        assert tuple(row) == ("新名称", "", None)

    def rename(request):
        update_feed(tmp_db, fid, title="再次改名")
        return httpx.Response(200, json={"title": "原名称", "items": [{"id": "1", "title": "新文章"}]})

    assert sync_feeds(tmp_db, transport=httpx.MockTransport(rename)).inserted == 1
    with tmp_db.read() as conn:
        assert conn.execute("SELECT feed_title FROM entries").fetchone()[0] == "再次改名"


def test_fulltext_limit_across_feeds(tmp_db):
    from hansbrief.config import FULLTEXT_CONCURRENCY

    for i in range(3):
        add_feed(tmp_db, feed_url=f"https://example.org/{i}", fetch_fulltext=True)

    def feed(request):
        items = [dict(id=str(n), title=str(n), url=f"{request.url}/{n}") for n in range(4)]
        return httpx.Response(200, json={"title": "Feed", "items": items})

    active = peak = calls = 0
    lock = threading.Lock()

    def article(request):
        nonlocal active, peak, calls
        with lock:
            active += 1
            peak = max(peak, active)
            calls += 1
        time.sleep(0.03)
        with lock:
            active -= 1
        return httpx.Response(200, text="<p>Article body</p>")

    sync_feeds(tmp_db, transport=httpx.MockTransport(feed), fulltext_transport=httpx.MockTransport(article))
    assert calls == 12
    assert 1 < peak <= FULLTEXT_CONCURRENCY
