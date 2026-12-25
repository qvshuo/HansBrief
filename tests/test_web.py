from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from hansbrief.config import load_config
from hansbrief.db import Database, json_dumps
from hansbrief.web import create_app


def _seed_web_db(db_path: Path) -> tuple[int, int, int]:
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
                'other', 'none', '内核高危漏洞修复', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z'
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
        conn.executemany(
            "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (?, ?, ?, '2026-12-22', '2026-12-22')",
            [(2, "https://a.test/rss", "Feed Alpha"), (3, "https://b.test/rss", "Feed Beta")],
        )
        sources = []
        for feed_id, name, title, hour in [(2, "Alpha", "A1", 4), (3, "Beta", "B1", 3), (2, "Alpha", "A2", 2), (3, "Beta", "B2", 1)]:
            url = f"https://{name[0].lower()}.test/{title[-1]}"
            published = f"2026-12-22T{hour:02d}:00:00Z"
            cur = conn.execute(
                """INSERT INTO entries (feed_id, entry_uid, feed_title, url, raw_title, published_at, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (feed_id, title, f"Feed {name}", url, title, published, published),
            )
            sources.append(dict(entry_id=cur.lastrowid, feed_id=feed_id, feed_title=f"Feed {name}",
                                title=title, url=url, published_at=published))
        snap = {
            "edition_no": 1,
            "title": "内核安全修复",
            "lead": "Linux 内核发布关键安全补丁。",
            "item_count": 2,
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
                            "primary_entry_id": sources[0]["entry_id"],
                            "depth": "pulse",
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
                            "sources": sources,
                        },
                    ],
                }
            ],
        }
        ecur = conn.execute(
            """
            INSERT INTO editions (edition_no, title, lead, snapshot_json, item_count, estimated_minutes, created_at)
            VALUES (1, '内核安全修复', 'Linux 内核发布关键安全补丁。', ?, 2, 1, '2026-12-22T01:00:00Z')
            """,
            (json_dumps(snap),),
        )
        ed1_id = int(ecur.lastrowid)
        conn.execute("UPDATE entries SET briefed_edition_id = ?, status = 'briefed'", (ed1_id,))
        db.upsert_search_doc(conn, "entry", eid, "内核高危漏洞修复 Kernel Patch Advisory", "CVE-2026-9999 漏洞修复", "Security Feed")
        db.upsert_search_doc(conn, "edition", ed1_id, "第 1 期 内核安全修复", "CVE-2026-9999 漏洞修复 Linux 内核发布关键安全补丁", "2026-12-22")
    db.close()
    return eid, eid2, ed1_id


def test_edition_home_search_and_status(tmp_path: Path, tmp_config_path: Path) -> None:
    db_path = tmp_path / "web.db"
    _, _, ed1_id = _seed_web_db(db_path)
    app = create_app(db_path=db_path, config_path=tmp_config_path, start_scheduler=False)
    with TestClient(app) as client:
        assert client.get("/healthz").json()["status"] == "ok"
        st = client.get("/api/status").json()
        assert st["ok"] is True and st["job"] == "" and "step" in st and "stage" in st

        app.state.scheduler._try_start("sync")
        conflict = client.post("/api/editions/generate", json={})
        assert conflict.status_code == 409 and conflict.json()["job"] == "sync"
        home_during_sync = client.get("/")
        assert home_during_sync.status_code == 200
        assert 'data-busy="false"' in home_during_sync.text
        app.state.scheduler._fail(last_error="同步失败", last_result="sync_error")
        home_after_sync_err = client.get("/")
        assert 'data-last-error=""' in home_after_sync_err.text

        app.state.scheduler._try_start("edition")
        home_during_ed = client.get("/")
        assert 'id="hb-edition-head"' in home_during_ed.text
        assert 'data-busy="true"' in home_during_ed.text
        assert 'class="hb-edition-progress"' in home_during_ed.text
        assert 'class="hb-progress-label"' in home_during_ed.text
        assert "整理稿件中" in home_during_ed.text
        assert "hb-progress-strip" not in home_during_ed.text

        app.state.scheduler._fail(last_error="更新失败", last_result="edition_error")
        home_after_ed_err = client.get("/")
        assert 'data-last-error="更新失败"' in home_after_ed_err.text
        assert client.post("/api/status/dismiss").status_code == 200
        assert client.get("/api/status").json()["last_error"] == ""

        home = client.get("/")
        assert home.status_code == 200
        nav = home.text.split('<nav aria-label="主导航"', 1)[1].split("</nav>", 1)[0]
        assert ">日报<" in nav and ">文章<" in nav and ">订阅<" in nav and ">设置<" in nav
        assert "2026年12月22日 周二" in home.text
        assert '<span class="hb-issue-no">第 1 期 · </span>2026年12月22日' in home.text
        assert "Feed Alpha · Feed Beta" in home.text
        assert '<details class="hb-timeline-more">' in home.text
        assert "展开其余 1 篇" in home.text
        assert home.text.count('<p class="hb-prose">') >= 2

        ed_r = client.get(f"/editions/{ed1_id}")
        assert ed_r.status_code == 200
        assert "<title>内核安全修复 · HansBrief</title>" in ed_r.text

        sr = client.get("/search", params={"q": "漏洞"})
        assert sr.status_code == 200 and "<mark>漏洞</mark>" in sr.text
        assert "日报（1）" in sr.text and "文章（1）" in sr.text


def test_entries_and_entry_detail_tabs(tmp_path: Path, tmp_config_path: Path) -> None:
    db_path = tmp_path / "web.db"
    eid, _, _ = _seed_web_db(db_path)
    app = create_app(db_path=db_path, config_path=tmp_config_path, start_scheduler=False)
    with TestClient(app) as client:
        ent_r = client.get("/entries")
        assert ent_r.status_code == 200
        assert "共 6 篇" in ent_r.text
        assert "待编" not in ent_r.text
        assert ent_r.text.index("内核补丁跟进") < ent_r.text.index("内核高危漏洞修复")
        assert client.get("/entries", params={"feed_id": 9999}).status_code == 404

        er = client.get(f"/entries/{eid}")
        assert er.status_code == 200
        tabs_nav = er.text.split('id="entry-view-tabs"', 1)[1].split("</nav>", 1)[0]
        assert tabs_nav.index(">摘要<") < tabs_nav.index(">译文<") < tabs_nav.index(">原文（2）<")
        summary_panel = er.text.split('id="entry-panel-summary"', 1)[1].split('id="entry-panel-original"', 1)[0]
        assert 'href="https://sec.example/cve-followup" target="_blank" rel="noopener noreferrer"' in summary_panel
        orig_panel = er.text.split('id="entry-panel-original"', 1)[1].split('id="entry-panel-translation"', 1)[0]
        assert "<script>alert(1)</script>" not in orig_panel
        assert "<strong>bold</strong>" in orig_panel
        assert "id=\"source-entry-" not in orig_panel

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
            en_id = int(ecur_en.lastrowid)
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
            zh_id = int(zcur.lastrowid)

        en_page = client.get(f"/entries/{en_id}")
        assert 'id="entry-tab-translation" aria-controls="entry-panel-translation" aria-selected="true"' in en_page.text
        assert client.get(f"/api/entries/{en_id}/translation").json()["translating"] is False
        assert client.get("/api/entries/999999/translation").status_code == 404

        zh_page = client.get(f"/entries/{zh_id}")
        assert 'role="tablist"' not in zh_page.text
        assert 'role="tabpanel"' not in zh_page.text
        assert 'data-action="translate-full"' not in zh_page.text

        with app.state.db.transaction() as conn:
            conn.execute("UPDATE entries SET raw_content_html = '', plain_text = '' WHERE id = ?", (en_id,))
        empty_page = client.get(f"/entries/{en_id}")
        assert "订阅源未提供正文" in empty_page.text
        assert 'data-action="fetch-fulltext"' in empty_page.text
        assert 'data-action="translate-full"' not in empty_page.text


def test_feeds_crud_opml_and_table_layout(tmp_path: Path, tmp_config_path: Path) -> None:
    db_path = tmp_path / "web.db"
    _seed_web_db(db_path)
    app = create_app(db_path=db_path, config_path=tmp_config_path, start_scheduler=False)
    with TestClient(app) as client:
        fr = client.get("/feeds")
        assert fr.status_code == 200
        assert "共 3 个" in fr.text
        assert "data-label=" not in fr.text

        cr = client.post("/api/feeds", json={"url": "https://blog.example/rss.xml", "auto_discover": False})
        assert cr.status_code == 200 and cr.json()["feed"]["fetch_fulltext"] == 0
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
        assert pr.status_code == 200 and pr.json()["feed"]["fetch_fulltext"] == 1
        assert client.patch(f"/api/feeds/{fid}", json={"feed_url": "https://sec.example/rss.xml"}).status_code == 400
        assert client.delete(f"/api/feeds/{fid}").status_code == 200
        opml_xml = client.get("/api/feeds/opml").text
        assert "xmlns:hansbrief=" in opml_xml
        imp_r = client.post(
            "/api/feeds/opml/import",
            json={"xml": '<opml version="2.0"><body><outline text="Imp" xmlUrl="https://imp.example/rss.xml"/></body></opml>'},
        )
        assert imp_r.status_code == 200 and imp_r.json()["added"] == 1

        assert client.delete("/api/feeds/1").status_code == 200
        assert app.state.db.search("CVE-2026-9999", doc_type="entry") == []


def test_settings_validation_timezone_and_empty_state(tmp_path: Path, tmp_config_path: Path) -> None:
    db_path = tmp_path / "web.db"
    _seed_web_db(db_path)
    app = create_app(db_path=db_path, config_path=tmp_config_path, start_scheduler=False)
    with TestClient(app) as client:
        set_r = client.get("/settings")
        assert set_r.status_code == 200
        assert "••••••••••••" in set_r.text
        assert "test-llm-secret-key" not in set_r.text

        css_text = client.get("/static/app.css").text
        dark_block = css_text.split(".dark {", 1)[1].split("}", 1)[0]
        assert "--foreground:" in dark_block and "--primary:" in dark_block

        save_r = client.post(
            "/api/settings",
            json={
                "general": {"base_url": "https://api.openai.com/v1", "model": "gpt-4.1-mini", "api_key": "new-key"},
                "translate": {"base_url": "", "model": "", "api_key": ""},
                "excludes": ["促销广告"],
                "schedule_time": "09:30",
                "timezone": "America/New_York",
            },
        )
        assert save_r.status_code == 200
        assert "2026年12月21日 19:00" in client.get("/entries").text
        assert "2026年12月21日 周一" in client.get("/").text

        changed = {"base_url": "https://other.invalid/v1", "model": "other"}
        assert client.post("/api/test/llm", json=changed).status_code == 400
        refused = client.post("/api/settings", json={
            "general": changed, "translate": {}, "excludes": [],
            "schedule_time": "09:30", "timezone": "Asia/Shanghai",
        })
        assert refused.status_code == 400 and "重新填写" in refused.json()["error"]
        assert load_config(tmp_config_path).llm.general.base_url == "https://api.openai.com/v1"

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
        assert "时区格式无效" in bad_tz.json()["error"]

        bad_req = client.post("/api/settings", json={"invalid": True})
        assert bad_req.status_code == 422
        assert bad_req.json()["error"] == "请求参数格式不正确"

        bad_test = client.post("/api/test/llm", json={"profile": "general", "base_url": "", "model": "", "api_key": ""})
        assert bad_test.status_code == 400
        assert "请完整填写通用模型" in bad_test.json()["error"]

    empty_cfg_path = tmp_path / "empty_config.json"
    empty_app = create_app(db_path=tmp_path / "empty.db", config_path=empty_cfg_path, start_scheduler=False)
    with TestClient(empty_app) as client:
        r = client.get("/")
        assert r.status_code == 200 and 'data-placeholder="暂无日报"' in r.text
        assert client.post(
            "/api/settings",
            json={
                "general": {"base_url": "", "model": "", "api_key": ""},
                "translate": {"base_url": "", "model": "", "api_key": ""},
                "excludes": ["促销广告"],
                "schedule_time": "09:00",
                "timezone": "Asia/Shanghai",
            },
        ).status_code == 200
        assert load_config(empty_cfg_path).is_llm_ready() is False


def test_older_than_120_edition_stays_in_selector(tmp_path: Path, tmp_config_path: Path) -> None:
    db_path = tmp_path / "many.db"
    db = Database(db_path)
    db.initialize()
    with db.transaction() as conn:
        for i in range(1, 126):
            conn.execute(
                """
                INSERT INTO editions (edition_no, title, lead, snapshot_json, item_count, estimated_minutes, created_at)
                VALUES (?, ?, '', '{"groups":[]}', 0, 1, '2026-12-22T01:00:00Z')
                """,
                (i, f"第 {i} 期"),
            )
    db.close()

    app = create_app(db_path=db_path, config_path=tmp_config_path, start_scheduler=False)
    with TestClient(app) as client:
        assert 'href="/editions/5"' in client.get("/editions/6").text
        r = client.get("/editions/1")
        assert r.status_code == 200
        assert '<span class="hb-issue-no">第 1 期 · </span>2026年12月22日' in r.text
        assert 'href="/editions/2"' in r.text


def test_edition_links_survive_deleted_sources(tmp_path):
    path = tmp_path / "web.db"
    primary, other, _ = _seed_web_db(path)
    app = create_app(db_path=path, config_path=tmp_path / "config.json", start_scheduler=False)
    with TestClient(app) as client:
        with app.state.db.transaction() as conn:
            conn.execute("DELETE FROM entries WHERE id = ?", (primary,))
        home = client.get("/").text
        assert f'href="/entries/{primary}"' not in home
        assert f'href="/entries/{other}"' in home
        assert client.delete("/api/feeds/1").status_code == 200
        home = client.get("/").text
        assert f'href="/entries/{other}"' not in home and 'href="/entries?feed_id=1"' not in home
        assert client.delete("/api/feeds/2").status_code == 200
        detail = client.get("/entries/4")
        assert detail.status_code == 200
        assert "Feed Alpha" in detail.text and 'href="/entries?feed_id=2"' not in detail.text
        assert 'href="/entries?feed_id=3"' in detail.text
        assert 'href="https://sec.example/cve"' in home


def test_typography_assets_and_invariants(tmp_path: Path, tmp_config_path: Path) -> None:
    db_path = tmp_path / "typo.db"
    _seed_web_db(db_path)
    app = create_app(db_path=db_path, config_path=tmp_config_path, start_scheduler=False)
    with TestClient(app) as client:
        font_r = client.get("/static/vendor/inter-latin-standard-normal.woff2")
        assert font_r.status_code == 200
        assert font_r.content.startswith(b"wOF2")

        home = client.get("/")
        assert home.status_code == 200
        assert "hb-edition-page" in home.text
        assert (
            '<link rel="preload" href="/static/vendor/inter-latin-standard-normal.woff2" '
            'as="font" type="font/woff2" crossorigin />'
        ) in home.text

        css_text = client.get("/static/app.css").text
        for expected in (
            '"Inter Variable"',
            "text-autospace: normal",
            "text-wrap: balance",
            "text-wrap: pretty",
            "--hb-measure: 48rem",
            "overflow-wrap: anywhere",
            ".hb-edition-page",
            ".hb-page-single",
        ):
            assert expected in css_text
        assert "hb-page-single" in client.get("/entries").text
        assert "hb-page-single" in client.get("/settings").text
        assert "!important" not in css_text
        assert "http://" not in css_text
        assert "https://" not in css_text

    templates_dir = Path(__file__).resolve().parent.parent / "templates"
    for tpl in templates_dir.glob("*.html"):
        assert "style=" not in tpl.read_text(encoding="utf-8"), tpl.name
