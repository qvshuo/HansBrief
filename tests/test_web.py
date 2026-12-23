from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

import hansbrief.web as web_mod
from hansbrief.config import load_config
from hansbrief.db import Database, json_dumps
from hansbrief.web import create_app


def test_web_routes_edition_feeds_settings_and_exclude(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    db.initialize()

    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO feeds (feed_id, feed_url, title, site_url, enabled, created_at, last_seen_at)
            VALUES (1, 'https://sec.example/rss.xml', 'Security Feed', 'https://sec.example', 1, '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')
            """
        )
        cur = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_title, published_at, fetched_at
            ) VALUES (
                1, 'e1', 'Security Feed', 'https://sec.example/cve', 'https://sec.example/cve',
                'Kernel Patch Advisory', '<p>Safe <strong>bold</strong></p><script>alert(1)</script>',
                'Linux kernel fixed CVE-2026-9999 buffer overflow 漏洞修复.', 'h1',
                'other', 'skipped', '内核高危漏洞修复', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
            )
            """
        )
        eid = int(cur.lastrowid)
        cur2 = conn.execute(
            """
            INSERT INTO entries (
                feed_id, entry_uid, feed_title, url, canonical_url,
                raw_title, raw_content_html, plain_text, content_hash,
                language, fulltext_status, zh_title, published_at, fetched_at
            ) VALUES (
                1, 'e2', 'Security Feed', 'https://sec.example/cve-followup', 'https://sec.example/cve-followup',
                'Kernel Patch Followup', '<p>Second source body content.</p>',
                'Second source body content.', 'h2',
                'other', 'none', '内核补丁跟进', '2026-12-22T03:00:00Z', '2026-12-22T03:00:00Z'
            )
            """
        )
        eid2 = int(cur2.lastrowid)
        snap = {
            "edition_no": 1,
            "title": "内核安全修复",
            "lead": "Linux 内核发布关键安全补丁。",
            "item_count": 1,
            "estimated_minutes": 1,
            "groups": [
                {
                    "theme": "Linux 安全",
                    "items": [
                        {
                            "primary_entry_id": eid,
                            "depth": "deep",
                            "title": "内核高危漏洞修复",
                            "summary": "修复 CVE-2026-9999 缓冲区溢出。\n\n受影响版本需立即升级至安全补丁分支。",
                            "delta_note": "",
                            "prior_edition_id": None,
                            "prior_edition_no": None,
                            "signal_score": 90,
                            "confidence_score": 95,
                            "facts": [{"claim": "修复 CVE-2026-9999", "source": "官方公告"}],
                            "divergence": "",
                            "feed_titles": ["Security Feed"],
                            "distinct_feed_count": 1,
                            "article_count": 2,
                            "sources": [
                                {
                                    "entry_id": eid,
                                    "feed_id": 1,
                                    "feed_title": "Security Feed",
                                    "title": "内核高危漏洞修复",
                                    "url": "https://sec.example/cve",
                                    "published_at": "2026-12-22T00:00:00Z",
                                },
                                {
                                    "entry_id": eid2,
                                    "feed_id": 1,
                                    "feed_title": "Security Feed",
                                    "title": "内核补丁跟进",
                                    "url": "https://sec.example/cve-followup",
                                    "published_at": "2026-12-22T03:00:00Z",
                                },
                            ],
                        },
                        {
                            "primary_entry_id": eid,
                            "depth": "standard",
                            "title": "多源追踪：组件发布与后续评测",
                            "summary": "Feed Alpha 与 Feed Beta 先后跟进报道。",
                            "delta_note": "",
                            "prior_edition_id": None,
                            "prior_edition_no": None,
                            "signal_score": 72,
                            "confidence_score": 88,
                            "facts": [],
                            "divergence": "",
                            "feed_titles": ["Feed Alpha", "Feed Beta"],
                            "distinct_feed_count": 2,
                            "article_count": 4,
                            "sources": [
                                {"entry_id": eid, "feed_id": 2, "feed_title": "Feed Alpha", "title": "A1", "url": "https://a.test/1", "published_at": "2026-12-22T04:00:00Z"},
                                {"entry_id": eid, "feed_id": 3, "feed_title": "Feed Beta", "title": "B1", "url": "https://b.test/1", "published_at": "2026-12-22T03:00:00Z"},
                                {"entry_id": eid, "feed_id": 2, "feed_title": "Feed Alpha", "title": "A2", "url": "https://a.test/2", "published_at": "2026-12-22T02:00:00Z"},
                                {"entry_id": eid, "feed_id": 3, "feed_title": "Feed Beta", "title": "B2", "url": "https://b.test/2", "published_at": "2026-12-22T01:00:00Z"},
                            ],
                        }
                    ],
                }
            ],
        }
        ecur = conn.execute(
            """
            INSERT INTO editions (edition_no, title, lead, snapshot_json, item_count, estimated_minutes, created_at)
            VALUES (1, '内核安全修复', 'Linux 内核发布关键安全补丁。', ?, 1, 1, '2026-12-22T01:00:00Z')
            """,
            (json_dumps(snap),),
        )
        ed1_id = int(ecur.lastrowid)
        conn.execute("UPDATE entries SET briefed_edition_id = ?, status = 'briefed' WHERE id = ?", (ed1_id, eid))
        db.upsert_search_doc(conn, "entry", eid, "内核高危漏洞修复 Kernel Patch Advisory", "CVE-2026-9999 漏洞修复", "Security Feed")
        db.upsert_search_doc(conn, "edition", ed1_id, "第 1 期 内核安全修复", "CVE-2026-9999 漏洞修复 Linux 内核发布关键安全补丁", "2026-12-22")
    db.close()

    app = create_app(db_path=db_path, config_path=tmp_config_path, start_scheduler=False)
    with TestClient(app) as client:
        assert client.get("/healthz").json()["status"] == "ok"
        st = client.get("/api/status").json()
        assert st["ok"] is True
        assert st["step_total"] == 3
        for k in ("step", "step_index", "step_total", "started_at"):
            assert k in st
        app.state.scheduler._fail(last_error="测试错误")
        assert client.get("/api/status").json()["last_error"] == "测试错误"
        assert client.post("/api/status/dismiss").status_code == 200
        assert client.get("/api/status").json()["last_error"] == ""

        for asset in [
            "/static/vendor/basecoat.min.css",
            "/static/vendor/typeset.min.css",
            "/static/vendor/basecoat.min.js",
            "/static/vendor/select.min.js",
            "/static/vendor/tabs.min.js",
            "/static/vendor/toast.min.js",
            "/static/app.css",
            "/static/app.js",
        ]:
            assert client.get(asset).status_code == 200, asset

        # 4-tab minimal navigation + versioned static assets; obsolete routes return 404
        home = client.get("/")
        assert home.status_code == 200
        assert '<meta name="color-scheme" content="light dark" />' in home.text
        assert 'aria-current="page"' in home.text
        assert "/static/app.css?v=" in home.text and "/static/app.js?v=" in home.text
        nav = home.text.split('<nav aria-label="主导航"', 1)[1].split("</nav>", 1)[0]
        assert ">日报<" in nav and ">文章<" in nav and ">订阅<" in nav and ">设置<" in nav
        assert ">任务<" not in nav and ">历史<" not in nav
        assert "内核高危漏洞修复" in home.text
        assert 'id="hb-progress-strip"' in home.text
        assert 'data-action="generate-edition"' in home.text
        assert home.text.count('<p class="hb-prose">') >= 2
        assert "hb-edition-date" in home.text
        assert "2026年12月22日 周二" in home.text
        assert "2026年12月22日 · 周二" not in home.text
        assert "第 1 期 · 2026年12月22日" in home.text
        assert "第 1 期 · 2026年12月22日 09:00" not in home.text
        assert "第 1 期 · 12-22" not in home.text
        assert "<title>日报 · HansBrief</title>" in home.text
        assert "· 1 条" not in home.text
        assert "篇新内容" not in home.text
        assert "hb-issue-nav" in home.text
        assert 'data-placeholder="暂无日报"' in home.text
        assert home.text.index("hb-lead") < home.text.index("hb-edition-toolbar")
        assert "Feed Alpha · Feed Beta" in home.text
        assert "Feed Alpha 等" not in home.text
        assert 'href="/entries?feed_id=1"' in home.text
        assert '<details class="hb-timeline-more">' in home.text
        assert "展开其余 1 篇" in home.text
        for forbidden in ("hb-evidence", "hb-fact-kind", "官方发布", "多源报道", "· 源", "生成新期", "屏蔽此类"):
            assert forbidden not in home.text, forbidden
        assert "更新日报" in home.text
        assert "简报" not in home.text
        assert "阅读原文" not in home.text
        for lbl in (">刷新<", ">精选<", ">撰写<"):
            assert lbl in home.text, lbl
        assert ">全文<" not in home.text
        assert 'data-action="exclude-entry"' not in home.text
        assert "不感兴趣" not in home.text
        assert "用模型总结" not in home.text
        assert client.get("/tasks").status_code == 404
        assert client.get("/history").status_code == 404
        ed_r = client.get(f"/editions/{ed1_id}")
        assert ed_r.status_code == 200
        assert "<title>内核安全修复 · HansBrief</title>" in ed_r.text
        assert "第 1 期日报" not in ed_r.text.split("</title>", 1)[0]

        # Search renders stacked 日报 and 文章 sections without tabs
        sr = client.get("/search", params={"q": "漏洞"})
        assert sr.status_code == 200 and "<mark>漏洞</mark>" in sr.text
        assert 'role="tablist"' not in sr.text
        assert "日报（1）" in sr.text and "文章（1）" in sr.text
        assert "约 1 分钟" in sr.text
        assert 'class="hb-excerpt"' in sr.text
        assert sr.text.index("日报（1）") < sr.text.index("文章（1）")
        assert 'href="/entries?feed_id=1"' in sr.text
        assert "阅读原文" not in sr.text
        assert "原网页 ↗" in sr.text
        assert client.get("/api/search", params={"q": "漏洞"}).status_code == 404

        # Entries list ordered chronologically with clickable source links (filter UI lives on /feeds)
        ent_r = client.get("/entries")
        assert ent_r.status_code == 200
        assert "共 2 篇" in ent_r.text
        assert "自上次生成日报后新增 1 篇" in ent_r.text
        assert 'class="hb-excerpt"' in ent_r.text
        assert "修复 CVE-2026-9999 缓冲区溢出" in ent_r.text
        assert "Linux kernel fixed CVE-2026-9999" not in ent_r.text
        assert "篇文章" not in ent_r.text
        assert 'id="hb-entries-feed-select"' not in ent_r.text
        assert 'href="/entries?feed_id=1"' in ent_r.text
        assert "阅读原文" not in ent_r.text
        assert "原网页 ↗" in ent_r.text
        assert "2026年12月22日 08:00" in ent_r.text
        assert ent_r.text.index("内核补丁跟进") < ent_r.text.index("内核高危漏洞修复")
        assert client.get("/entries", params={"feed_id": 1}).status_code == 200
        assert client.get("/entries", params={"feed_id": 9999}).status_code == 404

        # Entry detail shows left-aligned unified toolbar with 摘要 / 译文 / 原文 (N) tabs
        er = client.get(f"/entries/{eid}")
        assert er.status_code == 200
        assert "hb-entry-toolbar" in er.text
        assert "hb-toolbar-sep" not in er.text
        assert "不感兴趣" not in er.text
        assert "entry-tab-summary" in er.text
        assert 'href="/entries?feed_id=1"' in er.text
        assert "2026年12月22日 08:00" in er.text
        tabs_nav = er.text.split('id="entry-view-tabs"', 1)[1].split("</nav>", 1)[0]
        assert ">摘要<" in tabs_nav
        assert ">译文<" in tabs_nav
        assert ">原文 (2)<" in tabs_nav
        assert tabs_nav.index(">摘要<") < tabs_nav.index(">译文<") < tabs_nav.index(">原文 (2)<")
        assert 'id="entry-tab-summary" aria-controls="entry-panel-summary" aria-selected="true"' in tabs_nav
        assert ">正文" not in tabs_nav
        assert ">日报<" not in tabs_nav
        orig_panel = er.text.split('id="entry-panel-original"', 1)[1].split('id="entry-panel-translation"', 1)[0]
        assert "Second source body content." in orig_panel
        assert "原网页 ↗" in orig_panel
        assert "hb-evidence" not in er.text
        assert "hb-fact-kind" not in er.text
        assert "官方发布" not in er.text
        assert 'data-action="nav-back"' in er.text
        assert f'href="/editions/{ed1_id}"' in er.text
        assert "javascript:history.back()" not in er.text
        assert "<script>alert(1)</script>" not in er.text
        assert "用模型总结" not in er.text
        assert "<strong>bold</strong>" in orig_panel
        assert er.text.count('data-action="translate-full"') == 2
        header_part = er.text.split('id="entry-view-tabs"', 1)[0]
        assert 'data-action="translate-full"' not in header_part

        # Feeds page has manual fulltext toggle (default off), no weight column, unified sync label, and edit action
        fr = client.get("/feeds")
        assert fr.status_code == 200
        assert "共 1 个" in fr.text
        assert "个订阅" not in fr.text
        assert 'data-action="feed-fulltext"' in fr.text
        assert 'data-enabled="true"' in fr.text
        assert 'data-label="获取全文"' in fr.text
        assert 'data-label="启用"' in fr.text
        assert "权重" not in fr.text
        assert 'data-action="feed-weight"' not in fr.text
        assert ">刷新全部<" in fr.text
        assert "hb-spin-icon" in fr.text
        assert ">同步全部<" not in fr.text
        assert ">刷新<" in fr.text
        assert "<th>文章</th>" in fr.text
        assert "<th>获取全文</th>" in fr.text
        assert "文章 / 入选" not in fr.text
        assert "同步异常" not in fr.text
        assert 'placeholder="https://example.com"' in fr.text
        assert 'data-action="edit-feed"' in fr.text
        assert "feed-edit-category" not in fr.text
        assert 'href="/entries?feed_id=1"' in fr.text
        assert "2 篇" in fr.text

        cr = client.post("/api/feeds", json={"url": "https://blog.example/rss.xml", "auto_discover": False})
        assert cr.status_code == 200
        assert cr.json()["feed"]["fetch_fulltext"] == 0
        fid = cr.json()["feed"]["feed_id"]
        pr = client.patch(
            f"/api/feeds/{fid}",
            json={
                "title": "My Blog",
                "feed_url": "https://blog.example/atom.xml",
                "site_url": "https://blog.example",
                "fetch_fulltext": True,
                "enabled": False,
            },
        )
        assert pr.status_code == 200
        updated = pr.json()["feed"]
        assert updated["title"] == "My Blog"
        assert updated["feed_url"] == "https://blog.example/atom.xml"
        assert updated["site_url"] == "https://blog.example/"
        assert updated["fetch_fulltext"] == 1
        assert updated["enabled"] == 0
        fr2 = client.get("/feeds")
        assert fr2.status_code == 200
        assert "Tech · " not in fr2.text
        dup_r = client.patch(f"/api/feeds/{fid}", json={"feed_url": "https://sec.example/rss.xml"})
        assert dup_r.status_code == 400
        assert client.delete(f"/api/feeds/{fid}").status_code == 200
        assert "xmlns:hansbrief=" in client.get("/api/feeds/opml").text

        # Non-briefed foreign entry defaults to 译文 tab before 原文
        with app.state.db.transaction() as conn:
            ecur_en = conn.execute(
                """
                INSERT INTO entries (
                    feed_id, entry_uid, feed_title, url, canonical_url,
                    raw_title, raw_content_html, plain_text, content_hash,
                    language, fulltext_status, zh_title, published_at, fetched_at
                ) VALUES (
                    1, 'en-unbriefed', 'Security Feed', 'https://sec.example/en-u', 'https://sec.example/en-u',
                    'English Unbriefed Post', '<p>Original English content.</p>', 'Original English content.', 'henu',
                    'other', 'none', '', '2026-12-22T02:30:00Z', '2026-12-22T02:30:00Z'
                )
                """
            )
            en_unbriefed_id = int(ecur_en.lastrowid)
        en_page = client.get(f"/entries/{en_unbriefed_id}")
        assert en_page.status_code == 200
        assert "hb-toolbar-sep" in en_page.text
        tr_status = client.get(f"/api/entries/{en_unbriefed_id}/translation")
        assert tr_status.status_code == 200
        assert tr_status.json()["translating"] is False
        assert tr_status.json()["ready"] is False
        assert client.get("/api/entries/999999/translation").status_code == 404
        en_tabs = en_page.text.split('id="entry-view-tabs"', 1)[1].split("</nav>", 1)[0]
        assert en_tabs.index(">译文<") < en_tabs.index(">原文<")
        assert 'id="entry-tab-translation" aria-controls="entry-panel-translation" aria-selected="true"' in en_tabs
        assert 'id="entry-panel-translation" aria-labelledby="entry-tab-translation" >' in en_page.text
        assert 'id="entry-panel-original" aria-labelledby="entry-tab-original" hidden>' in en_page.text

        with app.state.db.transaction() as conn:
            conn.execute(
                """
                UPDATE entries
                SET zh_title = ?, zh_full_translation = ?
                WHERE id = ?
                """,
                (
                    "英文未入报译文标题",
                    '<figure><img src="https://sec.example/pic.png" /></figure><p>这是英文文章的中文译文首段内容。</p>',
                    en_unbriefed_id,
                ),
            )
        ent_tr_r = client.get("/entries")
        assert ent_tr_r.status_code == 200
        assert "英文未入报译文标题" in ent_tr_r.text
        assert "这是英文文章的中文译文首段内容。" in ent_tr_r.text
        assert "Original English content." not in ent_tr_r.text

        # Chinese entries hide translation tab & button
        with app.state.db.transaction() as conn:
            zcur = conn.execute(
                """
                INSERT INTO entries (
                    feed_id, entry_uid, feed_title, url, canonical_url,
                    raw_title, raw_content_html, plain_text, content_hash,
                    language, fulltext_status, zh_title, published_at, fetched_at
                ) VALUES (
                    1, 'zh-1', 'Security Feed', 'https://sec.example/zh', 'https://sec.example/zh',
                    '中文原始文章', '<p>这是一篇中文原文。</p>', '这是一篇中文原文。', 'hzh',
                    'zh', 'none', '中文原始文章', '2026-12-22T02:00:00Z', '2026-12-22T02:00:00Z'
                )
                """
            )
            zh_eid = int(zcur.lastrowid)
        zh_page = client.get(f"/entries/{zh_eid}")
        assert zh_page.status_code == 200
        assert 'role="tablist"' not in zh_page.text
        assert "原网页 ↗" in zh_page.text
        assert 'href="/entries?feed_id=1"' in zh_page.text
        assert "entry-tab-translation" not in zh_page.text
        assert 'data-action="translate-full"' not in zh_page.text

        # Settings page is flat (no tabs, no nested sub-labels)
        set_r = client.get("/settings")
        assert set_r.status_code == 200
        assert "settings-tabs" not in set_r.text
        assert "口味与准则" not in set_r.text
        assert "不想看的内容" not in set_r.text
        assert "editorial-charter" not in set_r.text
        assert "编辑手册" not in set_r.text
        assert "editorial-excludes" in set_r.text
        assert "用自然语言" not in set_r.text
        assert ">提示词<" not in set_r.text
        assert "用模型总结" not in client.get("/static/app.js").text
        assert '<h2>翻译模型<span class="hb-title-sub">可选</span></h2>' in set_r.text
        assert set_r.text.count('placeholder="gpt-6-luna"') == 2
        assert "hy-mt" not in set_r.text
        assert 'placeholder="gpt-4.1-mini"' not in set_r.text
        assert 'placeholder="每行一条"' in set_r.text
        assert ">日报生成时间<" in set_r.text
        assert "日报更新时间" not in set_r.text
        assert ">时区设置<" in set_r.text
        assert "每日更新时间" not in set_r.text
        assert 'class="card"' not in set_r.text
        assert ">保存<" in set_r.text
        assert ">保存更改<" not in set_r.text
        assert "hb-sticky-actions" in set_r.text
        assert "hb-sticky-actions-inner" in set_r.text
        assert 'class="hb-settings-section"' in set_r.text
        assert 'id="hb-timezone-list"' in set_r.text
        assert 'id="hb-save-btn" class="btn" disabled' in set_r.text
        assert "hb-unsaved-hint" in set_r.text
        css_text = client.get("/static/app.css").text
        assert "--hb-accent" in css_text
        assert "--hb-measure" in css_text
        assert "--hb-text-3xl" in css_text
        assert ".hb-timeline-more[open] > .hb-timeline-toggle" in css_text
        assert css_text.index("hb-bar-slide") < css_text.index("prefers-reduced-motion")
        for forbidden_css in ("color-mix", "1.03125rem", "font-weight: 650", ".hb-panel {", ".hb-form-actions", ".hb-nowrap", ".hb-tab-label", ".hb-row-actions { opacity", "grid-template-columns: 16rem"):
            assert forbidden_css not in css_text, forbidden_css
        assert "••••••••••••" in set_r.text
        assert "test-llm-secret-key" not in set_r.text

        save_r = client.post(
            "/api/settings",
            json={
                "general": {"base_url": "https://api.openai.com/v1", "model": "gpt-4.1-mini", "api_key": "new-key"},
                "translate": {"base_url": "", "model": "", "api_key": ""},
                "excludes": ["促销广告"],
                "schedule_time": "09:30",
                "timezone": "Asia/Shanghai",
            },
        )
        assert save_r.status_code == 200
        cfg = load_config(tmp_config_path)
        assert cfg.editorial.excludes == ["促销广告"]
        assert cfg.edition.schedule_time == "09:30"

        # Global timezone setting propagates immediately across pages; empty defaults to Asia/Shanghai
        ny_r = client.post(
            "/api/settings",
            json={
                "general": {"base_url": "https://api.openai.com/v1", "model": "gpt-4.1-mini", "api_key": ""},
                "translate": {"base_url": "", "model": "", "api_key": ""},
                "excludes": ["促销广告"],
                "schedule_time": "09:30",
                "timezone": "America/New_York",
            },
        )
        assert ny_r.status_code == 200
        assert "2026年12月21日 19:00" in client.get("/entries").text
        assert "2026年12月21日 周一" in client.get("/").text
        reset_tz = client.post(
            "/api/settings",
            json={
                "general": {"base_url": "https://api.openai.com/v1", "model": "gpt-4.1-mini", "api_key": ""},
                "translate": {"base_url": "", "model": "", "api_key": ""},
                "excludes": ["促销广告"],
                "schedule_time": "09:30",
                "timezone": "",
            },
        )
        assert reset_tz.status_code == 200
        assert load_config(tmp_config_path).edition.timezone == "Asia/Shanghai"
        assert "2026年12月22日 08:00" in client.get("/entries").text

        bad_tz = client.post(
            "/api/settings",
            json={
                "general": {"base_url": "https://api.openai.com/v1", "model": "gpt-6-luna", "api_key": ""},
                "translate": {"base_url": "", "model": "", "api_key": ""},
                "excludes": [],
                "schedule_time": "09:30",
                "timezone": "Invalid/Zone",
            },
        )
        assert bad_tz.status_code == 422
        bad_err = bad_tz.json()["error"]
        assert "时区格式无效" in bad_err
        assert "ValidationError" not in bad_err and "Value error" not in bad_err

        # Excluded entry endpoints are removed
        assert client.post(f"/api/entries/{eid}/exclude").status_code == 404
        assert client.post("/api/excludes/remove", json={"rule": "x"}).status_code == 404
        assert client.post("/api/curation/excludes/remove", json={"rule": "x"}).status_code == 404

        # Deleting a feed purges its entry FTS5 rows
        assert client.delete("/api/feeds/1").status_code == 200
        assert app.state.db.search("CVE-2026-9999", doc_type="entry") == []
        empty_fr = client.get("/feeds")
        assert empty_fr.status_code == 200
        assert "共 0 个" in empty_fr.text


def test_empty_home_select_preserves_placeholder(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    empty_cfg_path = tmp_path / "empty_config.json"
    app = create_app(db_path=tmp_path / "empty.db", config_path=empty_cfg_path, start_scheduler=False)
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert 'data-placeholder="暂无日报"' in r.text
        assert '<span class="text-muted-foreground">暂无日报</span>' in r.text
        assert 'id="hb-edition-select-trigger" aria-haspopup="listbox" aria-expanded="false" aria-controls="hb-edition-select-listbox" disabled' in r.text

        sr = client.get("/settings")
        assert sr.status_code == 200
        assert 'id="llm-general-base-url" type="url" class="input" value="" placeholder="https://api.openai.com/v1"' in sr.text
        assert 'id="llm-general-model" type="text" class="input" value="" placeholder="gpt-6-luna"' in sr.text
        assert 'placeholder="每行一条"' in sr.text

        save_empty_llm = client.post(
            "/api/settings",
            json={
                "general": {"base_url": "", "model": "", "api_key": ""},
                "translate": {"base_url": "", "model": "", "api_key": ""},
                "excludes": ["促销广告"],
                "schedule_time": "09:00",
                "timezone": "Asia/Shanghai",
            },
        )
        assert save_empty_llm.status_code == 200
        saved_cfg = load_config(empty_cfg_path)
        assert saved_cfg.editorial.excludes == ["促销广告"]
        assert saved_cfg.edition.schedule_time == "09:00"
        assert saved_cfg.is_llm_ready() is False
