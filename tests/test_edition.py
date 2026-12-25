from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from hansbrief.actions import translate_entry_full
from hansbrief.config import AppConfig, load_config
from hansbrief.db import Database, utc_now_iso
from hansbrief.edition import _selection_batches, count_unbriefed_entries, generate_edition
from hansbrief.llm import LLMClient, LLMContextLengthError, LLMError
from hansbrief.prompts import PromptLoader
from hansbrief.text_utils import sanitize_html


SELECT_PROMPT = PromptLoader().get("editorial_select").content
RECONCILE_PROMPT = PromptLoader().get("editorial_reconcile").content
TITLE_PROMPT = PromptLoader().get("translate_title").content


def _seed_entry(
    db: Database,
    *,
    feed_id: int = 1,
    uid: str,
    title: str,
    body: str,
    url: str,
    published_at: str | None = None,
    feed_title: str = "Sys Feed",
) -> int:
    now_iso = utc_now_iso()
    pub_iso = published_at or now_iso
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (?, ?, ?, ?, ?)",
            (feed_id, f"https://f{feed_id}.test/rss", feed_title, now_iso, now_iso),
        )
        cur = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, published_at, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'other', 'none', ?, ?)
            """,
            (
                feed_id,
                uid,
                feed_title,
                url,
                url,
                title,
                f"<p>{body}</p>",
                body,
                f"hash-{uid}",
                pub_iso,
                now_iso,
            ),
        )
        eid = int(cur.lastrowid)
        db.upsert_search_doc(conn, "entry", eid, title, body, feed_title)
        return eid


def test_two_pass_edition_lazy_fulltext_and_reader_memory(
    tmp_db: Database, app_config: AppConfig
) -> None:
    eid_pg = _seed_entry(
        tmp_db,
        uid="pg-1",
        title="PostgreSQL 18.2 Released",
        body="Teaser only...",
        url="https://pg.test/18-2",
        published_at="2026-12-22T00:30:00+00:00",
    )
    with tmp_db.transaction() as conn:
        conn.execute("UPDATE feeds SET fetch_fulltext = 1 WHERE feed_id = 1")
    eid_ad = _seed_entry(
        tmp_db,
        uid="ad-1",
        title="Black Friday Cloud Sale",
        body="Buy hosting 50% off now!",
        url="https://ad.test/sale",
        published_at="2026-12-22T00:30:00+00:00",
    )

    scraped_urls: list[str] = []

    def ft_handler(req: httpx.Request) -> httpx.Response:
        scraped_urls.append(str(req.url))
        html = (
            "<html><body><article><h1>PostgreSQL 18.2</h1>"
            + "".join(
                f"<p>Section {i}: Fixes CVE-2026-1142 logical replication memory leak and speeds parallel index builds by 14%.</p>"
                for i in range(10)
            )
            + "</article></body></html>"
        )
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    def llm_ed1(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        assert "max_tokens" not in body
        sys_p = body["messages"][0]["content"]
        if sys_p == SELECT_PROMPT:
            out = {
                "excluded": [{"entry_id": eid_ad, "reason": "ad"}],
                "stories": [
                    {
                        "theme": "数据库",
                        "depth": "deep",
                        "entry_ids": [eid_pg],
                        "prior_edition_id": 8888,
                        "working_angle": "核实 CVE 与性能数据",
                    }
                ]
            }
        else:
            out = {
                "title": "PostgreSQL 修复复制泄漏",
                "lead": "PostgreSQL 18.2 正式修复关键内存泄漏。",
                "groups": [
                    {
                        "theme": "数据库",
                        "items": [
                            {
                                "title": "PostgreSQL 18.2 修复 CVE-2026-1142",
                                "summary": "修复逻辑复制内存泄漏 CVE-2026-1142，并行索引构建提速 14%。",
                                "delta_note": "",
                                "signal_score": 88,
                                "confidence_score": 92,
                                "facts": [
                                    {
                                        "claim": "修复 CVE-2026-1142",
                                        "source": "官方公告",
                                    }
                                ],
                                "divergence": "单一来源不应标为分歧",
                                "entry_ids": [eid_pg],
                            }
                        ],
                    }
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

    prompts = PromptLoader()
    stages = []
    res1 = generate_edition(
        tmp_db,
        app_config,
        LLMClient(tmp_db, app_config, transport=httpx.MockTransport(llm_ed1)),
        prompts,
        fulltext_transport=httpx.MockTransport(ft_handler),
        on_progress=lambda step, stage: stages.append(stage),
        now=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
    )
    assert res1["status"] == "ready"
    assert stages == ["整理稿件中", "补充全文中", "撰写日报中"]
    ed1_id = res1["edition"]["id"]
    assert res1["edition"]["edition_no"] == 1
    assert res1["edition"]["groups"][0]["items"][0]["divergence"] == ""
    assert scraped_urls == ["https://pg.test/18-2"]
    assert count_unbriefed_entries(tmp_db) == 0

    with tmp_db.read() as conn:
        ad_row = conn.execute("SELECT status, briefed_edition_id FROM entries WHERE id = ?", (eid_ad,)).fetchone()
        pg_row = conn.execute("SELECT status, briefed_edition_id, fulltext_status, zh_title FROM entries WHERE id = ?", (eid_pg,)).fetchone()
    assert ad_row["status"] == "archived" and ad_row["briefed_edition_id"] is None
    assert pg_row["status"] == "briefed" and pg_row["briefed_edition_id"] == ed1_id and pg_row["fulltext_status"] == "fetched"
    assert pg_row["zh_title"] == ""
    assert tmp_db.search("修复", "edition")[0]["doc_id"] == str(ed1_id)
    assert tmp_db.search("replication", "entry")[0]["doc_id"] == str(eid_pg)

    # Empty pool produces no empty edition
    res_empty = generate_edition(
        tmp_db,
        app_config,
        LLMClient(tmp_db, app_config, transport=httpx.MockTransport(llm_ed1)),
        prompts,
    )
    assert res_empty["status"] == "empty" and res_empty["edition"] is None

    # Edition 2 sees Reader Memory from Edition 1 and records delta_note
    eid_follow = _seed_entry(
        tmp_db,
        uid="pg-follow",
        title="PG 18.2 ARM64 OOM Report",
        body="On ARM64 16-core with 500GB WAL backlog, OOM still occurs unless capped at 8GB.",
        url="https://ops.test/pg-oom",
        published_at="2026-12-22T02:00:00+00:00",
    )

    def llm_ed2(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_p = body["messages"][0]["content"]
        usr_p = body["messages"][1]["content"]
        if sys_p == SELECT_PROMPT:
            assert f"[edition_id={ed1_id}]" in usr_p
            out = {
                "stories": [
                    {
                        "theme": "数据库",
                        "depth": "deep",
                        "entry_ids": [eid_follow],
                        "prior_edition_id": ed1_id,
                        "working_angle": "反例复现",
                    }
                ]
            }
        else:
            out = {
                "title": "PG 18.2 出现高 WAL 边界反例",
                "lead": "运维实测显示高 WAL 场景下仍需限流。",
                "groups": [
                    {
                        "theme": "数据库",
                        "items": [
                            {
                                "title": "ARM64 高 WAL 场景仍触发 OOM",
                                "summary": "开发者实测限制 max_slot_wal_keep_size=8GB 后缓解。",
                                "delta_note": "相对上期官方修复，出现高 WAL 边界反例。",
                                "signal_score": 76,
                                "confidence_score": 85,
                                "facts": [],
                                "divergence": "与官方修复声明存在边界分歧",
                                "entry_ids": [eid_follow],
                            }
                        ],
                    }
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

    res2 = generate_edition(
        tmp_db,
        app_config,
        LLMClient(tmp_db, app_config, transport=httpx.MockTransport(llm_ed2)),
        prompts,
        now=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc),
    )
    assert res2["status"] == "ready"
    item2 = res2["edition"]["groups"][0]["items"][0]
    assert item2["prior_edition_id"] == ed1_id
    assert item2["prior_edition_no"] == 1
    assert "高 WAL" in item2["delta_note"]
    assert item2["divergence"] == "与官方修复声明存在边界分歧"


def test_translate_adaptive_and_config(
    tmp_db: Database, tmp_config_path: Path, app_config: AppConfig
) -> None:
    empty_cfg = AppConfig()
    assert empty_cfg.editorial.excludes == []
    assert empty_cfg.llm.general.base_url == ""
    assert empty_cfg.llm.general.model == ""
    assert empty_cfg.is_llm_ready() is False
    bad = app_config.model_dump(mode="json")
    bad["llm"]["general"]["model"] = "  "
    with pytest.raises(ValidationError):
        AppConfig.model_validate(bad)

    assert "javascript:" not in sanitize_html('<a href="javascript:alert(1)">x</a>')
    sanitized_embed = sanitize_html('<p>Before</p><embed src="https://x.test/a.swf"><p>After <b>bold</p>')
    assert "<p>Before</p>" in sanitized_embed and "After <b>bold</b>" in sanitized_embed and "<embed" not in sanitized_embed

    hero_img = '<figure><a href="https://img.test/hero-full.jpg"><img src="https://img.test/hero.jpg" alt="Hero" /></a><figcaption>Caption one.</figcaption></figure>'
    code_block = '<pre><code>SELECT 1;\n-- unchanged</code></pre>'
    long_html = (
        hero_img
        + "\n"
        + "\n".join(f"<p>Paragraph {i}: Measured 42.{i}% latency improvement.</p>" for i in range(120))
        + "\n"
        + code_block
    )
    eid = _seed_entry(
        tmp_db,
        uid="tr-1",
        title="Long Engineering Post",
        body="Long body placeholder",
        url="https://eng.test/long",
    )
    with tmp_db.transaction() as conn:
        conn.execute(
            "UPDATE entries SET raw_content_html = ?, plain_text = ? WHERE id = ?",
            (long_html, "Paragraph latency improvement " * 50, eid),
        )

    overflows = 0
    chunks = 0
    title_calls = 0

    def tr_handler(req: httpx.Request) -> httpx.Response:
        nonlocal overflows, chunks, title_calls
        body = json.loads(req.content.decode("utf-8"))
        sys_p = body["messages"][0]["content"]
        usr_p = body["messages"][1]["content"]
        if sys_p == TITLE_PROMPT:
            title_calls += 1
            return httpx.Response(200, json={"choices": [{"message": {"content": "“开放”意味着什么？"}}]})
        if len(usr_p) > 2200 and usr_p.count("<p>") > 1:
            overflows += 1
            return httpx.Response(400, json={"error": {"message": "maximum context length exceeded"}})
        chunks += 1
        assert "hb-img.local" in usr_p or "<p>" in usr_p
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": usr_p.replace("Caption one.", "图注一。").replace("Paragraph ", "段落 ")}}]},
        )

    app_config.llm.translate.base_url = "https://tr.test/v1"
    app_config.llm.translate.model = "trans-v1"
    app_config.llm.translate.api_key = "tr-key"
    llm_tr = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(tr_handler))
    tr_res = translate_entry_full(tmp_db, app_config, llm_tr, PromptLoader(), eid)
    assert title_calls == 1 and tr_res["zh_title"] == "“开放”意味着什么？"
    assert overflows >= 1 and chunks >= 3
    assert "https://img.test/hero.jpg" in tr_res["safe_translation_html"]
    assert "hb-img.local" not in tr_res["safe_translation_html"]
    assert "图注一。" in tr_res["safe_translation_html"]
    assert "<pre><code>SELECT 1;\n-- unchanged</code></pre>" in tr_res["safe_translation_html"]

    prev_chunks = chunks
    tr_cached = translate_entry_full(tmp_db, app_config, llm_tr, PromptLoader(), eid)
    assert tr_cached["cached"] is True and chunks == prev_chunks

    class Out(BaseModel):
        ok: bool

    llm_ctx = LLMClient(
        tmp_db,
        app_config,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(400, json={"error": {"message": "maximum context length exceeded"}})
        ),
    )
    with pytest.raises(LLMContextLengthError):
        llm_ctx.complete_json(
            task_name="editorial_select",
            system_prompt="s",
            user_prompt="u",
            prompt_version="v1",
            schema_cls=Out,
        )

    assert load_config(tmp_config_path).llm.general.api_key == "test-llm-secret-key"
    dest = tmp_db.backup_to(tmp_config_path.parent / "bak.db")
    conn = sqlite3.connect(str(dest))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert tmp_db.maintenance(cache_ttl_days=60)["pruned_cache"] == 0


def test_scoring_ordering_and_multisource_counts(
    tmp_db: Database, app_config: AppConfig
) -> None:
    # Same-feed multi-article merge
    s1 = _seed_entry(
        tmp_db,
        feed_id=1,
        uid="sf-1",
        title="Kernel 7.5 Part 1",
        body="Subsystem A updates.",
        url="https://f1.test/k1",
        published_at="2026-12-22T01:00:00+00:00",
        feed_title="Sys Feed",
    )
    s2 = _seed_entry(
        tmp_db,
        feed_id=1,
        uid="sf-2",
        title="Kernel 7.5 Part 2",
        body="Subsystem B updates.",
        url="https://f1.test/k2",
        published_at="2026-12-22T02:00:00+00:00",
        feed_title="Sys Feed",
    )
    # Cross-feed multi-article merge
    c1 = _seed_entry(
        tmp_db,
        feed_id=2,
        uid="cf-1",
        title="Release Note A",
        body="Feed A reports release.",
        url="https://f2.test/r1",
        published_at="2026-12-22T01:30:00+00:00",
        feed_title="Feed A",
    )
    c2 = _seed_entry(
        tmp_db,
        feed_id=3,
        uid="cf-2",
        title="Release Note B",
        body="Feed B reports release.",
        url="https://f3.test/r2",
        published_at="2026-12-22T03:00:00+00:00",
        feed_title="Feed A",
    )
    r1 = _seed_entry(
        tmp_db,
        feed_id=4,
        uid="rumor-1",
        title="Unverified Rumor",
        body="Anonymous leak claims launch tomorrow.",
        url="https://f4.test/rumor",
        published_at="2026-12-22T04:00:00+00:00",
        feed_title="Rumor Feed",
    )

    def handler(req: httpx.Request) -> httpx.Response:
        sys_p = json.loads(req.content.decode("utf-8"))["messages"][0]["content"]
        if sys_p == SELECT_PROMPT:
            out = {
                "stories": [
                    {"theme": "综合", "depth": "pulse", "entry_ids": [s1, s2], "working_angle": "same feed"},
                    {"theme": "综合", "depth": "pulse", "entry_ids": [c1, c2], "working_angle": "cross feed"},
                    {"theme": "综合", "depth": "pulse", "entry_ids": [r1], "working_angle": "rumor"},
                ]
            }
        else:
            out = {
                "title": "量化评分测试",
                "lead": "测试多源去重、排序与低置信降级。",
                "groups": [
                    {
                        "theme": "综合",
                        "items": [
                            {
                                "title": "未证实爆料",
                                "summary": "据传明日发布，尚未获官方证实。",
                                "signal_score": 80,
                                "confidence_score": 35,
                                "facts": [],
                                "divergence": "",
                                "entry_ids": [r1],
                            },
                            {
                                "title": "同源两篇汇总",
                                "summary": "同源两篇子系统动态合并。",
                                "signal_score": 60,
                                "confidence_score": 85,
                                "facts": [],
                                "divergence": "",
                                "entry_ids": [s1, s2],
                            },
                            {
                                "title": "跨源两篇汇总",
                                "summary": "两个独立来源共同印证。",
                                "signal_score": 78,
                                "confidence_score": 90,
                                "facts": [],
                                "divergence": "",
                                "entry_ids": [c1, c2],
                            },
                        ],
                    }
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

    res = generate_edition(
        tmp_db,
        app_config,
        LLMClient(tmp_db, app_config, transport=httpx.MockTransport(handler)),
        PromptLoader(),
        now=datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc),
    )
    assert res["status"] == "ready"
    items = res["edition"]["groups"][0]["items"]
    assert len(items) == 3

    assert [it["title"] for it in items] == ["未证实爆料", "跨源两篇汇总", "同源两篇汇总"]
    assert all(it["depth"] == "pulse" for it in items)

    cross_item = items[1]
    assert cross_item["feed_titles"] == ["Feed A", "Feed A"]
    assert cross_item["distinct_feed_count"] == 2
    assert cross_item["article_count"] == 2

    same_item = items[2]
    assert same_item["feed_titles"] == ["Sys Feed"]
    assert same_item["distinct_feed_count"] == 1
    assert same_item["article_count"] == 2


def test_selection_keeps_related_feed_entries_in_one_batch():
    rows = [{"id": i, "feed_id": feed} for i, feed in enumerate([1, 2, 3, 1, 2, 3, 1, 3, 1])]
    batches = list(_selection_batches(rows, 5))
    assert sorted(row["id"] for batch in batches for row in batch) == list(range(len(rows)))
    assert sorted(map(len, batches)) == [4, 5]
    for feed in (1, 2, 3):
        assert sum(any(row["feed_id"] == feed for row in batch) for batch in batches) == 1


def test_stratified_pool_fairness_and_char_count(
    tmp_db: Database, app_config: AppConfig
) -> None:
    # Seed 12 newer distinct entries in high-volume feed 1
    topics = [
        ("Kernel Scheduler", "CFS tuning patch adjusts latency slices across NUMA nodes."),
        ("Wayland Compositor", "New protocol adds HDR metadata passthrough for external displays."),
        ("SQLite Storage", "WAL checkpoint batching cuts fsync stalls under burst writes."),
        ("OpenSSL TLS", "Handshake caching lowers cold latency for mobile clients."),
        ("Rust Compiler", "Borrow checker diagnostics highlight async lifetime spans."),
        ("Docker Runtime", "OverlayFS layer pruning reclaims stale buildkit caches."),
        ("Nginx Proxy", "HTTP/3 congestion control improves packet loss recovery."),
        ("Redis Streams", "Consumer group claiming avoids stuck pending entries."),
        ("Git Plumbing", "MidX bitmap generation speeds monorepo fetch operations."),
        ("Systemd Journal", "Zstd frame indexing reduces cold log query memory."),
        ("Clang Optimizer", "Loop vectorization gains throughput on ARM SVE targets."),
        ("Btrfs Scrub", "RAID metadata verification handles power-loss recovery."),
    ]
    for i, (t_title, t_body) in enumerate(topics):
        _seed_entry(
            tmp_db,
            feed_id=1,
            uid=f"hv-{i}",
            title=t_title,
            body=t_body,
            url=f"https://hv.test/{i}",
            published_at=f"2026-12-22T{10 + i:02d}:00:00+00:00",
            feed_title="High Volume Feed",
        )
    # Seed 2 slightly older entries in low-frequency blog feed 2
    low_e1 = _seed_entry(
        tmp_db,
        feed_id=2,
        uid="lf-1",
        title="Deep Blog Essay 1",
        body="In-depth analysis " * 40,
        url="https://lf.test/1",
        published_at="2026-12-22T02:00:00+00:00",
        feed_title="Quiet Blog",
    )
    low_e2 = _seed_entry(
        tmp_db,
        feed_id=2,
        uid="lf-2",
        title="Deep Blog Essay 2",
        body="Engineering retrospective " * 30,
        url="https://lf.test/2",
        published_at="2026-12-22T01:00:00+00:00",
        feed_title="Quiet Blog",
    )

    seen_candidates: list[dict] = []
    select_user_prompt = ""

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal seen_candidates, select_user_prompt
        body = json.loads(req.content.decode("utf-8"))
        sys_p = body["messages"][0]["content"]
        usr_p = body["messages"][1]["content"]
        if sys_p == SELECT_PROMPT:
            select_user_prompt = usr_p
            pool_block = usr_p.rsplit("）：\n", 1)[1]
            batch = [
                {"entry_id": int(line.split(" | ", 1)[0][2:]), "raw": line}
                for line in pool_block.splitlines()
                if line.startswith("[#")
            ]
            seen_candidates.extend(batch)
            out = {"stories": [], "excluded": [{"entry_id": r["entry_id"], "reason": "ad"} for r in batch]}
        else:
            out = {"title": "空", "lead": "", "groups": []}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

    res = generate_edition(
        tmp_db,
        app_config,
        LLMClient(tmp_db, app_config, transport=httpx.MockTransport(handler)),
        PromptLoader(),
        now=datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc),
        select_batch_size=10,
    )
    assert res["status"] == "no_signal"
    assert len(seen_candidates) == 14
    cand_ids = {c["entry_id"] for c in seen_candidates}
    assert low_e1 in cand_ids and low_e2 in cand_ids
    assert seen_candidates[1]["entry_id"] == low_e1
    assert all("字" in c["raw"] for c in seen_candidates)
    assert "编辑手册" not in select_user_prompt


def test_llm_streaming_sse_and_fallback(
    tmp_db: Database, app_config: AppConfig
) -> None:
    class PingOut(BaseModel):
        answer: str

    # 1. True SSE stream with reasoning_content + content chunks + [DONE]
    sse_bytes = (
        'data: {"choices":[{"delta":{"reasoning_content":"analyzing..."}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"{\\"answer\\": "}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"\\"ok\\"}"}}]}\n\n'
        'data: [DONE]\n\n'
    ).encode("utf-8")

    progress_events: list[tuple[int, int]] = []

    def sse_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        assert body["stream"] is True
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            content=sse_bytes,
        )

    llm_sse = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(sse_handler))
    res_sse, cached = llm_sse.complete_json(
        task_name="editorial_write",
        system_prompt="s",
        user_prompt="u1",
        prompt_version="v1",
        schema_cls=PingOut,
        on_progress=lambda c, t: progress_events.append((c, t)),
    )
    assert res_sse.answer == "ok" and cached is False
    assert len(progress_events) >= 1

    # 2. Automatic fallback when server rejects stream=true with 400
    seen_streams: list[bool] = []

    def fallback_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_streams.append(bool(body.get("stream")))
        if body.get("stream") is True:
            return httpx.Response(400, json={"error": {"message": "stream parameter is not supported"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"answer":"fallback"}'}}]})

    llm_fb = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(fallback_handler))
    res_fb, _ = llm_fb.complete_json(
        task_name="editorial_write",
        system_prompt="s",
        user_prompt="u2",
        prompt_version="v1",
        schema_cls=PingOut,
    )
    assert res_fb.answer == "fallback"
    assert seen_streams == [True, False]

    attempts_401 = 0

    def unauthorized_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts_401
        attempts_401 += 1
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    llm_401 = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(unauthorized_handler))
    with pytest.raises(LLMError, match="API 密钥无效"):
        llm_401.complete_text(
            task_name="translate_title",
            system_prompt="s",
            user_prompt="u401",
            prompt_version="v1",
        )
    assert attempts_401 == 1

    attempts_503 = 0

    def retry_503_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts_503
        attempts_503 += 1
        if attempts_503 == 1:
            return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(200, json={"choices": [{"message": {"content": "恢复"}}]})

    llm_503 = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(retry_503_handler))
    res_503, _ = llm_503.complete_text(
        task_name="translate_title",
        system_prompt="s",
        user_prompt="u503",
        prompt_version="v1",
    )
    assert res_503 == "恢复" and attempts_503 == 2


def test_similar_articles_keep_both_sources_and_interleave_feeds(
    tmp_db: Database, app_config: AppConfig
) -> None:
    from hansbrief.edition import _load_inbox, _strip_internal_ids

    assert _strip_internal_ids("修复漏洞 [entry_id=12] (entry 34) [#56]") == "修复漏洞"
    assert _strip_internal_ids("合并报道 entry_ids=[12, 15]") == "合并报道"
    assert _strip_internal_ids("issue #123 remains open") == "issue #123 remains open"

    reprint_a = _seed_entry(
        tmp_db,
        feed_id=1,
        uid="dup-a",
        title="Linux 7.5 Release Candidate Published",
        body="Linus Torvalds published Linux 7.5-rc1 today with major scheduler fixes and DRM updates for AMD and Intel GPUs.",
        url="https://f1.test/dup-a",
        published_at="2026-12-22T10:00:00+00:00",
        feed_title="Feed One",
    )
    reprint_b = _seed_entry(
        tmp_db,
        feed_id=2,
        uid="dup-b",
        title="Linux 7.5 Release Candidate Published",
        body="Linus Torvalds published Linux 7.5-rc1 today with major scheduler fixes and DRM updates for AMD and Intel GPUs. Extra benchmark details included here.",
        url="https://f2.test/dup-b",
        published_at="2026-12-22T09:00:00+00:00",
        feed_title="Feed Two",
    )
    distinct_c = _seed_entry(
        tmp_db,
        feed_id=1,
        uid="dist-c",
        title="PostgreSQL 19 Preview Notes",
        body="PgCon keynote outlined parallel vacuum improvements and async IO tuning for NVMe storage arrays.",
        url="https://f1.test/dist-c",
        published_at="2026-12-22T11:00:00+00:00",
        feed_title="Feed One",
    )

    assert [row["id"] for row in _load_inbox(tmp_db, now=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc))] == [distinct_c, reprint_b, reprint_a]

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_p = body["messages"][0]["content"]
        usr_p = body["messages"][1]["content"]
        if sys_p == SELECT_PROMPT:
            assert "过滤规则：" in usr_p and "屏蔽规则：" not in usr_p
            out = {
                "stories": [
                    {"theme": "Minor", "depth": "pulse", "entry_ids": [distinct_c], "working_angle": "brief"},
                    {"theme": "Major", "depth": "deep", "entry_ids": [reprint_a, reprint_b], "working_angle": "core"},
                ]
            }
        else:
            assert "屏蔽规则" not in usr_p and "过滤规则" not in usr_p
            out = {
                "title": "Linux 7.5-rc1 发布 (entry 99)",
                "lead": "主要更新说明 [entry_id=88]",
                "groups": [
                    {
                        "theme": "Minor",
                        "items": [
                            {
                                "title": "PostgreSQL 19 预览 [#12]",
                                "summary": "概要（entry 12）",
                                "signal_score": 55,
                                "confidence_score": 90,
                                "facts": [],
                                "divergence": "",
                                "entry_ids": [distinct_c],
                            }
                        ],
                    },
                    {
                        "theme": "Major",
                        "items": [
                            {
                                "title": "Linux 7.5-rc1 发布",
                                "summary": "调度器与 DRM 驱动更新。",
                                "signal_score": 92,
                                "confidence_score": 95,
                                "facts": [],
                                "divergence": "",
                                "entry_ids": [reprint_a, reprint_b],
                            },
                        ],
                    },
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

    res = generate_edition(
        tmp_db,
        app_config,
        LLMClient(tmp_db, app_config, transport=httpx.MockTransport(handler)),
        PromptLoader(),
        now=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc),
    )
    assert res["status"] == "ready"
    ed = res["edition"]
    assert "entry" not in ed["title"] and "entry_id" not in ed["lead"]
    assert [g["theme"] for g in ed["groups"]] == ["Major", "Minor"]
    assert len(ed["groups"][0]["items"]) == 1
    minor_item = ed["groups"][1]["items"][0]
    assert minor_item["depth"] == "pulse"
    assert "[#" not in minor_item["title"] and "entry" not in minor_item["summary"]
    with tmp_db.read() as conn:
        sup_row = conn.execute("SELECT status FROM entries WHERE id = ?", (reprint_a,)).fetchone()
    assert sup_row["status"] == "briefed"
    assert ed["groups"][0]["items"][0]["article_count"] == 2

    from hansbrief.edition import _estimate_reading_minutes

    assert _estimate_reading_minutes("导读。" * 30, [{"title": "短标题", "summary": "简短内容"}]) == 1
    mixed_items = [
        {
            "title": "Linux 7.5 与 OpenAI API 更新",
            "summary": ("测" * 1200) + " CVE-2026-9999 " + ("评" * 1180),
            "facts": [{"claim": "性能提升显著"}],
        }
    ]
    assert _estimate_reading_minutes("导读", mixed_items) == 6



def test_invalid_editorial_response_keeps_inbox_and_allows_retry(tmp_db, app_config):
    first = _seed_entry(tmp_db, uid="a", title="First", body="A", url="https://a.test")
    other = _seed_entry(tmp_db, uid="b", title="Second", body="B", url="https://b.test")

    def draft(eid, summary="修复已发布。"):
        return {"groups": [{"theme": "主题", "items": [{"title": "Issue #123 [edition_id=9]", "summary": summary, "entry_ids": [eid]}]}]}

    responses = iter([
        {}, {},
        {"stories": [{"theme": "主题", "entry_ids": [999]}]},
        {"stories": [{"theme": "主题", "entry_ids": [999]}]},
        {"stories": [{"theme": "主题", "entry_ids": [first]}], "excluded": [{"entry_id": other, "reason": "ad"}]},
        {"groups": []}, draft(other), draft(other), draft(first, "[entry_id=1]"), draft(first),
    ])

    def respond(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(next(responses))}}]})

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        for _ in range(5):
            with pytest.raises(LLMError):
                generate_edition(tmp_db, app_config, llm, PromptLoader())
            assert count_unbriefed_entries(tmp_db) == 2
        result = generate_edition(tmp_db, app_config, llm, PromptLoader())
        assert result["edition"]["groups"][0]["items"][0]["title"] == "Issue #123"
    finally:
        llm.close()


def test_competing_edition_commits_only_once(tmp_db, app_config):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    eid = _seed_entry(tmp_db, uid="a", title="First", body="A", url="https://a.test")
    barrier = Barrier(2)

    class Editor:
        def complete_json(self, task_name, schema_cls, **kwargs):
            if task_name == "editorial_select":
                barrier.wait(timeout=5)
                return schema_cls(stories=[{"theme": "主题", "entry_ids": [eid]}]), False
            item = {"title": "新闻", "summary": "新闻摘要。", "entry_ids": [eid]}
            return schema_cls(groups=[{"theme": "主题", "items": [item]}]), False

    def generate():
        try:
            return generate_edition(tmp_db, app_config, Editor(), PromptLoader())["status"]
        except LLMError as exc:
            assert "候选文章已变更" in str(exc)
            return "conflict"

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(generate) for _ in range(2)]
        assert sorted(f.result() for f in futures) == ["conflict", "ready"]
    with tmp_db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 1


def test_stale_translation_preserves_refreshed_text_and_index(tmp_db, app_config, monkeypatch):
    from hansbrief.fulltext import refresh_entry_fulltext

    eid = _seed_entry(tmp_db, uid="a", title="First", body="Teaser", url="https://a.test")
    monkeypatch.setattr("hansbrief.fulltext.fetch_fulltext", lambda *a, **kw: ("<p>Newbody</p>", "Newbody"))

    class Translator:
        def complete_text(self, task_name, **kwargs):
            if task_name == "translate_content":
                refresh_entry_fulltext(tmp_db, eid)
            return "旧译文", False

    with pytest.raises(LLMError, match="文章已更新"):
        translate_entry_full(tmp_db, app_config, Translator(), PromptLoader(), eid)
    with tmp_db.read() as conn:
        assert conn.execute("SELECT zh_full_translation FROM entries").fetchone()[0] == ""
    assert len(tmp_db.search("Newbody")) == 1
    assert not tmp_db.search("Teaser")


def test_interrupted_stream_is_not_cached(tmp_db, app_config):
    chunk = 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'

    def respond(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=chunk)

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(LLMError, match="提前结束"):
            llm.complete_text(task_name="translate_content", system_prompt="s", user_prompt="u", prompt_version="1")
        with tmp_db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM llm_cache").fetchone()[0] == 0
    finally:
        llm.close()


def test_missing_write_sources_retry_once_without_guessing_or_caching(tmp_db, app_config):
    ids = [_seed_entry(tmp_db, uid=str(i), title=str(i), body="更新", url=f"https://example.org/{i}") for i in range(17)]
    sources = [ids[:2], *([eid] for eid in ids[2:])]
    writes = []

    def respond(request):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if system == SELECT_PROMPT:
            data = {"stories": [{"theme": "进展", "entry_ids": group} for group in sources]}
        else:
            writes.append(user)
            items = [{"title": str(group[0]), "summary": "已发布。"} for group in reversed(sources)]
            if len(writes) == 4:
                for item, group in zip(items, reversed(sources)):
                    item["entry_ids"] = group
            data = {"groups": [{"theme": "进展", "items": items}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(LLMError, match="重试后"):
            generate_edition(tmp_db, app_config, llm, PromptLoader())
        assert len(writes) == 2
        assert count_unbriefed_entries(tmp_db) == 17
        with tmp_db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM llm_cache WHERE task_name='editorial_write'").fetchone()[0] == 0
        result = generate_edition(tmp_db, app_config, llm, PromptLoader())
    finally:
        llm.close()
    assert len(writes) == 4
    assert all(f"entry_ids={group}" in writes[0] for group in sources)
    assert "遗漏了必填字段 entry_ids" in writes[1]
    items = result["edition"]["groups"][0]["items"]
    assert {item["title"]: sorted(s["entry_id"] for s in item["sources"]) for item in items} == {
        str(group[0]): group for group in sources
    }


def test_batched_coverage_and_atomic_retry(tmp_db, app_config):
    ids = {
        _seed_entry(tmp_db, uid=str(i), title=f"更新 {i}", body="共同开头" * 100 + str(i), url=f"https://a.test/{i}")
        for i in range(97)
    }
    selects, writes = [], []

    def respond(request):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if system == SELECT_PROMPT:
            batch = list(map(int, re.findall(r"^\[#(\d+) \|", user, re.M)))
            selects.append(len(batch))
            data = {"stories": [
                {"theme": "更新", "depth": "deep", "priority": 100 - i, "entry_ids": [i]}
                for i in batch[::2]
            ]}
        elif system == RECONCILE_PROMPT:
            story_ids = list(map(int, re.findall(r"^\[S(\d+) \|", user, re.M)))
            data = {"groups": [{"theme": "更新", "stories": [{"story_ids": [sid]} for sid in story_ids]}]}
        else:
            batch = list(map(int, re.findall(r"^--- 文章 \[entry_id=(\d+)", user, re.M)))
            writes.append(len(batch))
            if len(writes) == 8:
                return httpx.Response(401)
            items = [{"title": f"更新 {i}", "summary": "已发布。", "entry_ids": [i]} for i in batch]
            if len(writes) == 2:
                items[-1]["entry_ids"] = [batch[0]]
            if len(writes) == 3:
                assert f"遗漏的 entry_ids 为 [[{batch[-1]}]]" in user
                assert f"多出或重复的为 [[{batch[0]}]]" in user
            data = {"groups": [{"theme": "更新", "items": items}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(LLMError):
            generate_edition(tmp_db, app_config, llm, PromptLoader())
        assert count_unbriefed_entries(tmp_db) == 97
        result = generate_edition(tmp_db, app_config, llm, PromptLoader())
    finally:
        llm.close()
    assert selects == [80, 17]
    assert writes == [16] * 7 + [1, 1]
    assert result["edition"]["edition_no"] == 1
    [group] = result["edition"]["groups"]
    items = group["items"]
    assert {item["primary_entry_id"] for item in items} == ids
    assert {item["primary_entry_id"] for item in items if item["depth"] == "deep"} == {1, 3, 5, 7}
    assert sum(item["depth"] == "pulse" for item in items) == 93
    assert count_unbriefed_entries(tmp_db) == 0


def test_truncated_batch_splits_without_dropping_articles(tmp_db, app_config):
    for i in range(2):
        _seed_entry(tmp_db, uid=str(i), title=str(i), body="更新", url=f"https://example.org/{i}")

    def respond(request):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if system == SELECT_PROMPT:
            data = {"stories": []}
        else:
            ids = re.findall(r"^--- 文章 \[entry_id=(\d+)", user, re.M)
            if len(ids) > 1:
                return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "{"}}]})
            assert "depth=pulse" in user
            item = {"title": ids[0], "summary": "已更新。", "entry_ids": [int(ids[0])]}
            data = {"groups": [{"theme": "更新", "items": [item]}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        result = generate_edition(tmp_db, app_config, llm, PromptLoader())
        assert result["edition"]["item_count"] == 2
    finally:
        llm.close()


def test_single_long_paragraph_splits_repeatedly(tmp_db, app_config):
    eid = _seed_entry(tmp_db, uid="long", title="长文", body="x" * 18000, url="https://example.org")

    def respond(request):
        body = json.loads(request.content)["messages"][1]["content"]
        if len(body) > 5000:
            return httpx.Response(400, json={"error": "maximum context length exceeded"})
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        result = translate_entry_full(tmp_db, app_config, llm, PromptLoader(), eid)
        assert result["safe_translation_html"].count("x") == 18000
    finally:
        llm.close()


def test_cross_batch_reconcile_merges_stories_and_folds_themes(tmp_db, app_config):
    e_bbc_eim = _seed_entry(
        tmp_db, feed_id=1, uid="bbc-eim", title="OpenAI halts EIM1 wedding experiment",
        body="Agents built a virtual world.", url="https://bbc.test/eim1", feed_title="BBC 中文",
    )
    e_ai_other = _seed_entry(
        tmp_db, feed_id=1, uid="ai-2", title="Qwen releases open model",
        body="Weights published.", url="https://bbc.test/qwen", feed_title="BBC 中文",
    )
    e_wildfire = _seed_entry(
        tmp_db, feed_id=1, uid="fire", title="California wildfire review",
        body="Forest management analysis.", url="https://bbc.test/fire", feed_title="BBC 中文",
    )
    e_36kr_eim = _seed_entry(
        tmp_db, feed_id=2, uid="36kr-eim", title="OpenAI 公布 EIM-1 集体婚礼报告",
        body="17 个智能体开发虚拟游戏并举办婚礼。", url="https://36kr.test/eim1", feed_title="36氪",
    )
    e_mideast = _seed_entry(
        tmp_db, feed_id=2, uid="me", title="霍尔木兹海峡航运遇袭",
        body="油轮遇袭数量创新高。", url="https://36kr.test/me", feed_title="36氪",
    )
    e_politics = _seed_entry(
        tmp_db, feed_id=2, uid="pol", title="美国国会通过芯片出口法案",
        body="参众两院一致通过。", url="https://36kr.test/chip", feed_title="36氪",
    )

    reconcile_calls = []

    def respond(request):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if system == SELECT_PROMPT:
            batch_ids = set(map(int, re.findall(r"^\[#(\d+) \|", user, re.M)))
            if e_bbc_eim in batch_ids:
                data = {"stories": [
                    {"theme": "AI 代理失控", "depth": "pulse", "priority": 74, "entry_ids": [e_bbc_eim], "working_angle": "BBC 报 OpenAI 叫停 EIM1 婚礼实验"},
                    {"theme": "AI 模型与产品", "depth": "pulse", "priority": 65, "entry_ids": [e_ai_other], "working_angle": "开源新模型发布"},
                    {"theme": "野火与消防", "depth": "pulse", "priority": 35, "entry_ids": [e_wildfire], "working_angle": "加州山火回顾"},
                ]}
            else:
                data = {"stories": [
                    {"theme": "AI 智能体", "depth": "deep", "priority": 78, "entry_ids": [e_36kr_eim], "working_angle": "36氪报 OpenAI EIM-1 集体婚礼报告"},
                    {"theme": "中东局势", "depth": "pulse", "priority": 70, "entry_ids": [e_mideast], "working_angle": "霍尔木兹海峡遇袭"},
                    {"theme": "国际与时政", "depth": "deep", "priority": 85, "entry_ids": [e_politics], "working_angle": "美国国会通过芯片法案"},
                ]}
        elif system == RECONCILE_PROMPT:
            reconcile_calls.append(user)
            sid_by_eid = {}
            for block in re.split(r"\n\n+", user):
                m = re.match(r"^\[S(\d+) \|", block)
                if not m:
                    continue
                sid = int(m.group(1))
                for title, eid in (
                    ("OpenAI halts EIM1 wedding experiment", e_bbc_eim),
                    ("Qwen releases open model", e_ai_other),
                    ("California wildfire review", e_wildfire),
                    ("OpenAI 公布 EIM-1 集体婚礼报告", e_36kr_eim),
                    ("霍尔木兹海峡航运遇袭", e_mideast),
                    ("美国国会通过芯片出口法案", e_politics),
                ):
                    if f"标题：{title}" in block:
                        sid_by_eid[eid] = sid
            if len(reconcile_calls) == 1:
                data = {"groups": [
                    {"theme": "AI 与前沿科技", "stories": [
                        {"story_ids": [sid_by_eid[e_bbc_eim], sid_by_eid[e_36kr_eim]], "depth": "deep", "priority": 80, "working_angle": "OpenAI EIM-1 实验与集体婚礼跨源合并"},
                        {"story_ids": [sid_by_eid[e_ai_other]]},
                    ]},
                    {"theme": "国际与时政", "stories": [
                        {"story_ids": [sid_by_eid[e_politics]]},
                        {"story_ids": [sid_by_eid[e_mideast]]},
                    ]},
                    {"theme": "野火与消防", "stories": [
                        {"story_ids": [sid_by_eid[e_wildfire]]},
                    ]},
                ]}
            else:
                assert "野火与消防" in user
                data = {"groups": [
                    {"theme": "AI 与前沿科技", "stories": [
                        {"story_ids": [sid_by_eid[e_bbc_eim], sid_by_eid[e_36kr_eim]], "depth": "deep", "priority": 80, "working_angle": "OpenAI EIM-1 实验与集体婚礼跨源合并"},
                        {"story_ids": [sid_by_eid[e_ai_other]]},
                    ]},
                    {"theme": "国际与时政", "stories": [
                        {"story_ids": [sid_by_eid[e_politics]]},
                        {"story_ids": [sid_by_eid[e_mideast]]},
                        {"story_ids": [sid_by_eid[e_wildfire]]},
                    ]},
                ]}
        else:
            blocks = re.findall(r"=== 选题 \d+ \[entry_ids=(\[[^\]]+\])", user)
            items = [
                {"title": f"报道 {idx}", "summary": "摘要。", "entry_ids": json.loads(raw_ids)}
                for idx, raw_ids in enumerate(blocks, 1)
            ]
            data = {"groups": [{"theme": "AI 代理失控", "items": items}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data, ensure_ascii=False)}}]})

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        stages = []
        result = generate_edition(
            tmp_db, app_config, llm, PromptLoader(),
            select_batch_size=3, on_progress=lambda _step, stage: stages.append(stage),
        )
    finally:
        llm.close()

    assert "归并选题中" in stages
    assert len(reconcile_calls) == 2
    groups = result["edition"]["groups"]
    theme_names = {g["theme"] for g in groups}
    assert theme_names == {"AI 与前沿科技", "国际与时政"}
    assert "AI 代理失控" not in theme_names
    assert all(len(g["items"]) >= 2 for g in groups)
    merged_item = next(
        it for g in groups for it in g["items"]
        if {s["entry_id"] for s in it["sources"]} == {e_bbc_eim, e_36kr_eim}
    )
    assert merged_item["article_count"] == 2
    assert merged_item["distinct_feed_count"] == 2
    assert merged_item["depth"] == "deep"


def test_edition_only_includes_last_24_hours(tmp_db, app_config):
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    fresh_id = _seed_entry(
        tmp_db, uid="fresh", title="Fresh Update", body="Within 24h.",
        url="https://a.test/fresh", published_at="2026-12-22T10:00:00+00:00",
    )
    stale_id = _seed_entry(
        tmp_db, uid="stale", title="Stale Update", body="Older than 24h.",
        url="https://a.test/stale", published_at="2026-12-21T11:00:00+00:00",
    )
    assert count_unbriefed_entries(tmp_db, now=now) == 1
    seen_select_ids = []

    def respond(request):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if system == SELECT_PROMPT:
            ids = list(map(int, re.findall(r"^\[#(\d+) \|", user, re.M)))
            seen_select_ids.extend(ids)
            data = {"stories": [{"theme": "软件与开源", "depth": "pulse", "entry_ids": ids}]}
        else:
            data = {"groups": [{"theme": "软件与开源", "items": [{"title": "新动态", "summary": "24 小时内更新。", "entry_ids": [fresh_id]}]}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data, ensure_ascii=False)}}]})

    llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
    try:
        res1 = generate_edition(tmp_db, app_config, llm, PromptLoader(), now=now)
        assert seen_select_ids == [fresh_id]
        assert res1["status"] == "ready"
        assert res1["pool_count"] == 1
        assert res1["edition"]["item_count"] == 1
        assert count_unbriefed_entries(tmp_db, now=now) == 0

        calls_before = len(seen_select_ids)
        res2 = generate_edition(tmp_db, app_config, llm, PromptLoader(), now=now)
        assert res2["status"] == "empty"
        assert res2["edition"] is None
        assert len(seen_select_ids) == calls_before
    finally:
        llm.close()
    with tmp_db.read() as conn:
        statuses = dict(conn.execute("SELECT id, status FROM entries").fetchall())
    assert statuses == {fresh_id: "briefed", stale_id: "inbox"}


def test_reconcile_degrades_gracefully_on_singleton_retry_and_truncation(tmp_db, app_config):
    eids = [
        _seed_entry(tmp_db, feed_id=(i % 2) + 1, uid=f"g-{i}", title=f"Story {i}",
                    body=f"Body {i}", url=f"https://g.test/{i}", feed_title=f"F{(i % 2) + 1}")
        for i in range(6)
    ]

    for mode in ("singleton_twice", "truncated"):
        reconcile_attempts = 0

        def respond(request, mode=mode):
            nonlocal reconcile_attempts
            system, user = [m["content"] for m in json.loads(request.content)["messages"]]
            if system == SELECT_PROMPT:
                batch_ids = sorted(map(int, re.findall(r"^\[#(\d+) \|", user, re.M)))
                data = {"stories": [
                    {"theme": f"T{i % 3}", "depth": "pulse", "priority": 50, "entry_ids": [eid], "working_angle": f"Angle {eid}"}
                    for i, eid in enumerate(batch_ids)
                ]}
            elif system == RECONCILE_PROMPT:
                reconcile_attempts += 1
                if mode == "truncated":
                    return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "{"}}]})
                sids = list(map(int, re.findall(r"^\[S(\d+) \|", user, re.M)))
                data = {"groups": [
                    {"theme": "AI 与前沿科技", "stories": [{"story_ids": [sids[0]]}]},
                    {"theme": "国际与时政", "stories": [{"story_ids": [sid]} for sid in sids[1:]]},
                ]}
            else:
                blocks = re.findall(r"=== 选题 \d+ \[entry_ids=(\[[^\]]+\])", user)
                items = [{"title": f"项 {i}", "summary": "摘要。", "entry_ids": json.loads(raw)} for i, raw in enumerate(blocks, 1)]
                data = {"groups": [{"theme": "国际与时政", "items": items}]}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data, ensure_ascii=False)}}]})

        with tmp_db.transaction() as conn:
            conn.execute("UPDATE entries SET status = 'inbox', briefed_edition_id = NULL")
        llm = LLMClient(tmp_db, app_config, transport=httpx.MockTransport(respond))
        try:
            res = generate_edition(tmp_db, app_config, llm, PromptLoader(), select_batch_size=3)
        finally:
            llm.close()
        assert res["status"] == "ready"
        assert res["edition"]["item_count"] == 6
        assert reconcile_attempts == (2 if mode == "singleton_twice" else 1)
        assert {eid for eid in eids} == {
            s["entry_id"] for g in res["edition"]["groups"] for it in g["items"] for s in it["sources"]
        }
