from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError

from hansbrief.actions import (
    get_translating_entry_ids,
    is_entry_translating,
    translate_entry_full,
)
from hansbrief.config import (
    AppConfig,
    default_config_path,
    default_db_path,
    get_zoneinfo,
    load_config,
    update_config,
)
from hansbrief.db import Database, json_loads
from hansbrief.fulltext import FulltextError, refresh_entry_fulltext
from hansbrief.llm import LLMClient, LLMError
from hansbrief.opml import export_opml, import_opml
from hansbrief.prompts import PromptLoader
from hansbrief.rss import FeedFetchError, close_shared_client, discover_feeds
from hansbrief.scheduler import EditorialScheduler
from hansbrief.sync import add_feed, sync_feed, sync_feeds, update_feed
from hansbrief.text_utils import (
    build_highlight_snippet,
    format_local_date,
    format_local_dt,
    html_to_text,
    sanitize_html,
)

logger = logging.getLogger(__name__)

_FULLTEXT_STATUS_ZH = {
    "none": "",
    "fetched": "全文",
    "failed": "获取失败",
}


class GenerateEditionRequest(BaseModel):
    sync_first: bool = True


class ProfileInput(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    clear_api_key: bool = False


class SettingsUpdateRequest(BaseModel):
    general: ProfileInput
    translate: ProfileInput
    excludes: list[str]
    schedule_time: str
    timezone: str


class TestLLMRequest(ProfileInput):
    profile: Literal["general", "translate"] = "general"


class FeedCreateRequest(BaseModel):
    url: str
    title: str = ""
    fetch_fulltext: bool = False
    auto_discover: bool = True
    enabled: bool = True


class FeedDiscoverRequest(BaseModel):
    url: str


class FeedUpdateRequest(BaseModel):
    title: str | None = None
    feed_url: str | None = None
    site_url: str | None = None
    fetch_fulltext: bool | None = None
    enabled: bool | None = None


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _is_masked_key(value: str) -> bool:
    return bool(value) and set(value) <= {"•", "*"}


def _format_validation_error(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "输入格式不正确"
    msg = str(errors[0].get("msg") or "").strip()
    if msg.startswith("Value error, "):
        msg = msg[len("Value error, ") :].strip()
    return msg or "输入格式不正确"


def _get_config(app: FastAPI) -> AppConfig:
    return load_config(app.state.config_path)


def _resolve_profile(existing: Any, incoming: ProfileInput | TestLLMRequest) -> dict[str, Any]:
    data = existing.model_dump(mode="json")
    data["base_url"] = incoming.base_url.strip()
    data["model"] = incoming.model.strip()
    submitted = incoming.api_key.strip()
    if _is_masked_key(submitted):
        submitted = ""
    if incoming.clear_api_key:
        data["api_key"] = ""
    elif submitted:
        data["api_key"] = submitted
    else:
        data["api_key"] = existing.api_key
    return data


def _find_story_in_snapshot(snapshot: dict[str, Any], entry_id: int) -> dict[str, Any] | None:
    for grp in snapshot.get("groups", []):
        for it in grp.get("items", []):
            if any(
                int(s["entry_id"]) == entry_id
                for s in it.get("sources", [])
                if "entry_id" in s
            ):
                return it
    return None


def _format_local_dt(val: str | None, tz_name: str) -> str:
    return format_local_dt(val, get_zoneinfo(tz_name))


def _paragraphs(val: str | None) -> list[str]:
    text = (val or "").strip()
    if not text:
        return []
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def _format_search_hit(hit: dict[str, Any], query: str) -> dict[str, Any]:
    snippet_html = build_highlight_snippet(hit.get("snippet_source") or "", query, max_len=220)
    if hit["doc_type"] == "entry":
        return {
            "doc_type": "entry",
            "feed_id": hit.get("feed_id"),
            "title": hit["title"],
            "source": hit.get("feed_title", ""),
            "date": hit.get("date", ""),
            "snippet_html": snippet_html,
            "url": f"/entries/{hit['doc_id']}",
            "external_url": hit.get("external_url", ""),
        }
    title = (
        f"第 {hit['edition_no']} 期 · {hit['title']}"
        if hit.get("title")
        else f"第 {hit['edition_no']} 期日报"
    )
    return {
        "doc_type": "edition",
        "title": title,
        "source": f"约 {hit['estimated_minutes']} 分钟",
        "date": hit.get("date", ""),
        "snippet_html": snippet_html,
        "url": f"/editions/{hit['doc_id']}",
        "external_url": "",
    }


def _render_edition_page(request: Request, edition_id: int | None) -> HTMLResponse:
    app = request.app
    db: Database = app.state.db
    scheduler: EditorialScheduler = app.state.scheduler
    templates: Jinja2Templates = app.state.templates
    config = _get_config(app)

    with db.read() as conn:
        if edition_id is not None:
            row = conn.execute("SELECT * FROM editions WHERE id = ?", (edition_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="找不到该期日报")
        else:
            row = conn.execute(
                "SELECT * FROM editions ORDER BY edition_no DESC LIMIT 1"
            ).fetchone()
        all_rows = conn.execute(
            """
            SELECT id, edition_no, item_count, created_at
            FROM editions
            ORDER BY edition_no DESC
            LIMIT 120
            """
        ).fetchall()
        has_feeds_row = conn.execute("SELECT 1 FROM feeds WHERE enabled = 1 LIMIT 1").fetchone()

    edition_data: dict[str, Any] | None = None
    if row:
        edition_data = json_loads(row["snapshot_json"], {})
        edition_data["id"] = int(row["id"])
        edition_data["edition_no"] = int(row["edition_no"])
        edition_data["title"] = row["title"]
        edition_data["lead"] = row["lead"]
        edition_data["item_count"] = int(row["item_count"])
        edition_data["estimated_minutes"] = int(row["estimated_minutes"])
        edition_data["created_at"] = row["created_at"]

    tz = get_zoneinfo(config.edition.timezone)
    edition_options = [
        (
            str(r["id"]),
            int(r["edition_no"]),
            format_local_date(r["created_at"], tz, with_weekday=False),
        )
        for r in all_rows
    ]
    option_ids = [int(r["id"]) for r in all_rows]
    current_id = edition_data["id"] if edition_data else None
    current_edition_date = (
        format_local_date(edition_data["created_at"], tz, with_weekday=False)
        if edition_data
        else ""
    )
    if current_id is not None and current_id in option_ids:
        idx = option_ids.index(current_id)
        prev_edition_id = option_ids[idx + 1] if idx < len(option_ids) - 1 else None
        next_edition_id = option_ids[idx - 1] if idx > 0 else None
    elif edition_data is not None:
        current_no = int(edition_data["edition_no"])
        edition_options.append(
            (
                str(current_id),
                current_no,
                current_edition_date,
            )
        )
        with db.read() as conn:
            prev_row = conn.execute(
                "SELECT id FROM editions WHERE edition_no < ? ORDER BY edition_no DESC LIMIT 1",
                (current_no,),
            ).fetchone()
            next_row = conn.execute(
                "SELECT id FROM editions WHERE edition_no > ? ORDER BY edition_no ASC LIMIT 1",
                (current_no,),
            ).fetchone()
        prev_edition_id = int(prev_row["id"]) if prev_row else None
        next_edition_id = int(next_row["id"]) if next_row else None
    else:
        prev_edition_id = None
        next_edition_id = None

    status = scheduler.get_status(config)
    page_title = (
        (edition_data.get("title") or "日报")
        if (edition_id is not None and edition_data)
        else "日报"
    )
    return templates.TemplateResponse(
        request,
        "edition.html",
        {
            "active_nav": "edition",
            "page_title": page_title,
            "edition": edition_data,
            "edition_options": edition_options,
            "current_edition_date": current_edition_date,
            "prev_edition_id": prev_edition_id,
            "next_edition_id": next_edition_id,
            "status": status,
            "has_feeds": has_feeds_row is not None,
            "llm_ready": config.is_llm_ready(),
        },
    )


def _register_pages(app: FastAPI) -> None:
    @app.get("/", response_class=HTMLResponse)
    def page_home(request: Request) -> HTMLResponse:
        return _render_edition_page(request, edition_id=None)

    @app.get("/editions/{edition_id}", response_class=HTMLResponse)
    def page_edition(request: Request, edition_id: int) -> HTMLResponse:
        return _render_edition_page(request, edition_id=edition_id)

    @app.get("/search", response_class=HTMLResponse)
    def page_search(
        request: Request,
        q: str = Query(default=""),
    ) -> HTMLResponse:
        db: Database = request.app.state.db
        templates: Jinja2Templates = request.app.state.templates
        query_clean = q.strip()
        edition_results = (
            [_format_search_hit(h, q) for h in db.search(q, doc_type="edition", limit=20)]
            if query_clean
            else []
        )
        entry_results = (
            [_format_search_hit(h, q) for h in db.search(q, doc_type="entry", limit=30)]
            if query_clean
            else []
        )
        return templates.TemplateResponse(
            request,
            "search.html",
            {
                "active_nav": "search",
                "page_title": f"搜索：{q}" if query_clean else "搜索",
                "query": q,
                "edition_results": edition_results,
                "entry_results": entry_results,
                "total_results": len(edition_results) + len(entry_results),
            },
        )

    @app.get("/entries", response_class=HTMLResponse)
    def page_entries(
        request: Request,
        page: int = Query(default=1, ge=1),
        feed_id: int | None = Query(default=None),
    ) -> HTMLResponse:
        db: Database = request.app.state.db
        templates: Jinja2Templates = request.app.state.templates
        per_page = 50
        active_feed: dict[str, Any] | None = None
        where_clause = ""
        params: list[Any] = []
        with db.read() as conn:
            if feed_id is not None:
                frow = conn.execute(
                    "SELECT feed_id, title, feed_url FROM feeds WHERE feed_id = ?",
                    (feed_id,),
                ).fetchone()
                if not frow:
                    raise HTTPException(status_code=404, detail="找不到该订阅")
                active_feed = dict(frow)
                where_clause = "WHERE e.feed_id = ?"
                params.append(feed_id)
            count_row = conn.execute(
                f"""
                SELECT COUNT(*), COALESCE(SUM(CASE WHEN e.status = 'inbox' THEN 1 ELSE 0 END), 0)
                FROM entries e {where_clause}
                """,
                params,
            ).fetchone()
            total = int(count_row[0])
            inbox_count = int(count_row[1])
            has_editions = conn.execute("SELECT 1 FROM editions LIMIT 1").fetchone() is not None
            total_pages = max(1, (total + per_page - 1) // per_page)
            page = min(page, total_pages)
            offset = (page - 1) * per_page
            rows = conn.execute(
                f"""
                SELECT e.id, e.feed_id, e.feed_title, e.url, e.raw_title, e.zh_title,
                       e.language, substr(e.zh_full_translation, 1, 2400) AS zh_full_translation,
                       substr(e.plain_text, 1, 240) AS plain_text, e.published_at,
                       e.briefed_edition_id, ed.edition_no
                FROM entries e
                LEFT JOIN editions ed ON ed.id = e.briefed_edition_id
                {where_clause}
                ORDER BY e.published_at DESC, e.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, per_page, offset],
            ).fetchall()
            fallback_ed_ids = sorted(
                {
                    int(r["briefed_edition_id"])
                    for r in rows
                    if not r["zh_full_translation"]
                    and r["language"] != "zh"
                    and r["briefed_edition_id"] is not None
                }
            )
            editions_by_id: dict[int, dict[str, Any]] = {}
            if fallback_ed_ids:
                ph = ",".join("?" for _ in fallback_ed_ids)
                for er in conn.execute(
                    f"SELECT id, snapshot_json FROM editions WHERE id IN ({ph})",
                    fallback_ed_ids,
                ).fetchall():
                    editions_by_id[int(er["id"])] = json_loads(er["snapshot_json"], {})

        entries = []
        for r in rows:
            item = dict(r)
            excerpt_src = ""
            if item.get("zh_full_translation"):
                excerpt_src = html_to_text(item["zh_full_translation"])
            if not excerpt_src and item.get("language") != "zh":
                ed_id = item.get("briefed_edition_id")
                if ed_id is not None and int(ed_id) in editions_by_id:
                    story = _find_story_in_snapshot(editions_by_id[int(ed_id)], int(item["id"]))
                    if story:
                        excerpt_src = story.get("summary") or ""
            if not excerpt_src:
                excerpt_src = item.get("plain_text") or ""
            excerpt = " ".join(excerpt_src.split())
            item["excerpt"] = (excerpt[:160] + "…") if len(excerpt) > 160 else excerpt
            entries.append(item)

        feed_name = (active_feed["title"] or active_feed["feed_url"]) if active_feed else ""
        page_title = f"{feed_name} · 文章" if active_feed else "文章"
        return templates.TemplateResponse(
            request,
            "entries.html",
            {
                "active_nav": "entries",
                "page_title": page_title,
                "entries": entries,
                "total": total,
                "inbox_count": inbox_count,
                "has_editions": has_editions,
                "page": page,
                "total_pages": total_pages,
                "active_feed": active_feed,
            },
        )

    @app.get("/entries/{entry_id}", response_class=HTMLResponse)
    def page_entry_detail(request: Request, entry_id: int) -> HTMLResponse:
        db: Database = request.app.state.db
        templates: Jinja2Templates = request.app.state.templates
        with db.read() as conn:
            row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="找不到该文章")
            edition_row = None
            if row["briefed_edition_id"] is not None:
                edition_row = conn.execute(
                    "SELECT id, edition_no, snapshot_json FROM editions WHERE id = ?",
                    (int(row["briefed_edition_id"]),),
                ).fetchone()

            entry_data = dict(row)
            entry_data["safe_content_html"] = sanitize_html(
                entry_data.get("raw_content_html") or "",
                base_url=entry_data.get("url") or "",
            )
            entry_data["safe_translation_html"] = sanitize_html(
                entry_data.get("zh_full_translation") or "",
                base_url=entry_data.get("url") or "",
            )

            story: dict[str, Any] | None = None
            edition_meta: dict[str, Any] | None = None
            if edition_row:
                edition_meta = {"id": int(edition_row["id"]), "edition_no": int(edition_row["edition_no"])}
                snap = json_loads(edition_row["snapshot_json"], {})
                story = _find_story_in_snapshot(snap, entry_id)

            source_entries: list[dict[str, Any]] = [entry_data]
            if story:
                ordered_ids: list[int] = []
                for s in story.get("sources", []):
                    raw_sid = s.get("entry_id")
                    if raw_sid is None:
                        continue
                    sid = int(raw_sid)
                    if sid not in ordered_ids:
                        ordered_ids.append(sid)
                if entry_id not in ordered_ids:
                    ordered_ids.insert(0, entry_id)
                other_ids = [sid for sid in ordered_ids if sid != entry_id]
                if other_ids:
                    ph = ",".join("?" for _ in other_ids)
                    src_rows = conn.execute(
                        f"SELECT * FROM entries WHERE id IN ({ph})",
                        other_ids,
                    ).fetchall()
                    by_id: dict[int, dict[str, Any]] = {entry_id: entry_data}
                    for sr in src_rows:
                        sd = dict(sr)
                        sd["safe_content_html"] = sanitize_html(
                            sd.get("raw_content_html") or "",
                            base_url=sd.get("url") or "",
                        )
                        sd["safe_translation_html"] = sanitize_html(
                            sd.get("zh_full_translation") or "",
                            base_url=sd.get("url") or "",
                        )
                        by_id[int(sd["id"])] = sd
                    loaded = [by_id[sid] for sid in ordered_ids if sid in by_id]
                    if loaded:
                        source_entries = loaded

        has_translatable = any(se.get("language") != "zh" for se in source_entries)
        translating_ids = get_translating_entry_ids(db)
        return templates.TemplateResponse(
            request,
            "entry_detail.html",
            {
                "active_nav": "edition" if story else "entries",
                "page_title": (story["title"] if story else None) or entry_data["zh_title"] or entry_data["raw_title"],
                "entry": entry_data,
                "story": story,
                "edition_meta": edition_meta,
                "source_entries": source_entries,
                "has_translatable": has_translatable,
                "translating_ids": translating_ids,
            },
        )

    @app.get("/feeds", response_class=HTMLResponse)
    def page_feeds(request: Request) -> HTMLResponse:
        db: Database = request.app.state.db
        templates: Jinja2Templates = request.app.state.templates
        with db.read() as conn:
            rows = conn.execute(
                """
                SELECT f.*, COUNT(e.id) AS entry_count
                FROM feeds f
                LEFT JOIN entries e ON e.feed_id = f.feed_id
                GROUP BY f.feed_id
                ORDER BY f.enabled DESC, (f.consecutive_errors > 0) DESC, f.title ASC, f.feed_id ASC
                """
            ).fetchall()
            sync_state = conn.execute("SELECT last_sync_at FROM sync_state WHERE id = 1").fetchone()
        feeds = [dict(r) for r in rows]
        syncing = request.app.state.scheduler.get_status(_get_config(request.app))["state"] == "syncing"
        return templates.TemplateResponse(
            request,
            "feeds.html",
            {
                "active_nav": "feeds",
                "page_title": "订阅",
                "feeds": feeds,
                "syncing": syncing,
                "total_feeds": len(feeds),
                "disabled_count": sum(1 for f in feeds if not f["enabled"]),
                "error_count": sum(1 for f in feeds if f["consecutive_errors"] > 0),
                "sync_state": dict(sync_state) if sync_state else {},
            },
        )

    @app.get("/settings", response_class=HTMLResponse)
    def page_settings(request: Request) -> HTMLResponse:
        config = _get_config(request.app)
        templates: Jinja2Templates = request.app.state.templates
        return templates.TemplateResponse(
            request,
            "settings.html",
            {
                "active_nav": "settings",
                "page_title": "设置",
                "config": config,
                "general_profile": config.llm.general,
                "translate_profile": config.llm.translate,
                "secret_status": config.secret_status(),
            },
        )


def _register_api(app: FastAPI) -> None:
    @app.get("/healthz")
    def healthz(request: Request) -> dict[str, Any]:
        db: Database = request.app.state.db
        scheduler: EditorialScheduler = request.app.state.scheduler
        with db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        st = scheduler.get_status(_get_config(request.app))
        return {
            "status": "ok",
            "db": "ok",
            "scheduler_running": scheduler.running,
            "state": st["state"],
        }

    @app.get("/api/status")
    def api_status(request: Request) -> JSONResponse:
        scheduler: EditorialScheduler = request.app.state.scheduler
        return JSONResponse({"ok": True, **scheduler.get_status(_get_config(request.app))})

    @app.post("/api/status/dismiss")
    def api_dismiss_status(request: Request) -> JSONResponse:
        request.app.state.scheduler.clear_error()
        return JSONResponse({"ok": True})

    @app.post("/api/editions/generate")
    async def api_generate_edition(
        request: Request, body: GenerateEditionRequest | None = None
    ) -> JSONResponse:
        req = body or GenerateEditionRequest()
        scheduler: EditorialScheduler = request.app.state.scheduler
        config = _get_config(request.app)
        if not config.is_llm_ready():
            return JSONResponse({"ok": False, "error": "请先前往「设置」配置通用模型"}, status_code=400)

        if not scheduler.trigger_edition(sync_first=req.sync_first):
            return JSONResponse({"ok": False, "error": "正在更新，请稍候"}, status_code=409)
        return JSONResponse({"ok": True, "started": True})

    @app.post("/api/settings")
    def api_save_settings(request: Request, body: SettingsUpdateRequest) -> JSONResponse:
        try:
            def _apply(cfg: AppConfig) -> None:
                raw_general = _resolve_profile(cfg.llm.general, body.general)
                raw_translate = _resolve_profile(cfg.llm.translate, body.translate)
                cfg.llm.general = cfg.llm.general.model_validate(raw_general)
                cfg.llm.translate = cfg.llm.translate.model_validate(raw_translate)
                cfg.editorial.excludes = [s.strip() for s in body.excludes if s.strip()]
                cfg.edition.schedule_time = body.schedule_time.strip()
                cfg.edition.timezone = body.timezone.strip() or "Asia/Shanghai"

            validated = update_config(_apply, request.app.state.config_path)
            if request.app.state.start_scheduler:
                request.app.state.scheduler.notify_translate()
            return JSONResponse({"ok": True, "secret_status": validated.secret_status()})
        except ValidationError as exc:
            return JSONResponse({"ok": False, "error": _format_validation_error(exc)}, status_code=422)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.exception("Failed to save settings")
            return JSONResponse({"ok": False, "error": "保存失败，请稍后重试"}, status_code=500)

    @app.post("/api/feeds/discover")
    def api_discover_feeds(body: FeedDiscoverRequest) -> JSONResponse:
        try:
            candidates = discover_feeds(body.url)
            return JSONResponse(
                {
                    "ok": True,
                    "candidates": [
                        {"url": c.url, "title": c.title, "feed_type": c.feed_type}
                        for c in candidates
                    ],
                }
            )
        except (FeedFetchError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/feeds")
    async def api_create_feed(request: Request, body: FeedCreateRequest) -> JSONResponse:
        db: Database = request.app.state.db
        scheduler: EditorialScheduler = request.app.state.scheduler
        target_url = body.url.strip()
        target_title = body.title.strip()
        if not target_url:
            return JSONResponse({"ok": False, "error": "请输入订阅链接"}, status_code=400)

        if body.auto_discover:
            try:
                candidates = await asyncio.to_thread(discover_feeds, target_url)
            except FeedFetchError:
                candidates = []
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            if len(candidates) > 1:
                return JSONResponse(
                    {
                        "ok": False,
                        "needs_selection": True,
                        "error": "找到多个订阅源，请选择要添加的一项",
                        "candidates": [
                            {"url": c.url, "title": c.title, "feed_type": c.feed_type}
                            for c in candidates
                        ],
                    },
                    status_code=409,
                )
            if len(candidates) == 1:
                target_url = candidates[0].url
                if not target_title and candidates[0].title:
                    target_title = candidates[0].title

        try:
            feed = add_feed(
                db,
                feed_url=target_url,
                title=target_title,
                fetch_fulltext=body.fetch_fulltext,
                enabled=body.enabled,
            )
            if request.app.state.start_scheduler:
                scheduler.trigger_sync(force=False)
            return JSONResponse({"ok": True, "feed": feed})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.patch("/api/feeds/{feed_id}")
    def api_update_feed(request: Request, feed_id: int, body: FeedUpdateRequest) -> JSONResponse:
        if all(
            v is None
            for v in (
                body.title,
                body.feed_url,
                body.site_url,
                body.fetch_fulltext,
                body.enabled,
            )
        ):
            return JSONResponse({"ok": False, "error": "没有需要更新的内容"}, status_code=400)
        try:
            updated = update_feed(
                request.app.state.db,
                feed_id,
                title=body.title,
                feed_url=body.feed_url,
                site_url=body.site_url,
                fetch_fulltext=body.fetch_fulltext,
                enabled=body.enabled,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if updated is None:
            return JSONResponse({"ok": False, "error": "找不到该订阅"}, status_code=404)
        return JSONResponse({"ok": True, "feed": updated})

    @app.delete("/api/feeds/{feed_id}")
    def api_delete_feed(request: Request, feed_id: int) -> JSONResponse:
        db: Database = request.app.state.db
        if not db.delete_feed(feed_id):
            return JSONResponse({"ok": False, "error": "找不到该订阅"}, status_code=404)
        return JSONResponse({"ok": True, "feed_id": feed_id})

    @app.post("/api/feeds/{feed_id}/sync")
    def api_sync_single_feed(request: Request, feed_id: int) -> JSONResponse:
        db: Database = request.app.state.db
        with db.read() as conn:
            exists = conn.execute("SELECT 1 FROM feeds WHERE feed_id = ?", (feed_id,)).fetchone()
        if not exists:
            return JSONResponse({"ok": False, "error": "找不到该订阅"}, status_code=404)
        res = sync_feed(db, feed_id, force=True)
        if request.app.state.start_scheduler:
            request.app.state.scheduler.notify_translate()
        with db.read() as conn:
            row = conn.execute("SELECT * FROM feeds WHERE feed_id = ?", (feed_id,)).fetchone()
        return JSONResponse({"ok": True, **res.__dict__, "feed": dict(row) if row else None})

    @app.get("/api/feeds/opml")
    def api_export_opml(request: Request) -> Response:
        xml_text = export_opml(request.app.state.db)
        return Response(
            content=xml_text.encode("utf-8"),
            media_type="application/xml; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="hansbrief-feeds.opml"'},
        )

    @app.post("/api/feeds/opml/import")
    async def api_import_opml(request: Request) -> JSONResponse:
        db: Database = request.app.state.db
        scheduler: EditorialScheduler = request.app.state.scheduler
        xml_bytes = b""
        try:
            body = await request.json()
            raw_xml = body.get("xml", "") if isinstance(body, dict) else ""
            xml_bytes = raw_xml.encode("utf-8") if isinstance(raw_xml, str) else b""
        except Exception:
            xml_bytes = await request.body()

        if not xml_bytes.strip():
            return JSONResponse({"ok": False, "error": "请提供 OPML 内容"}, status_code=400)

        try:
            result = await asyncio.to_thread(import_opml, db, xml_bytes)
            if result["added"] > 0 and request.app.state.start_scheduler:
                scheduler.trigger_sync(force=False)
            return JSONResponse({"ok": True, **result})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/test/llm")
    def api_test_llm(request: Request, body: TestLLMRequest) -> JSONResponse:
        config = _get_config(request.app)
        base_profile = config.llm.general if body.profile == "general" else config.llm.translate
        try:
            merged = base_profile.model_validate(_resolve_profile(base_profile, body))
        except ValidationError as exc:
            return JSONResponse({"ok": False, "error": _format_validation_error(exc)}, status_code=422)
        label = "翻译模型" if body.profile == "translate" else "通用模型"
        if not (merged.base_url and merged.model and merged.api_key):
            return JSONResponse(
                {"ok": False, "error": f"请完整填写{label}的接口地址、模型名称与 API 密钥"},
                status_code=400,
            )

        client = LLMClient(request.app.state.db, config)
        try:
            return JSONResponse(client.test_profile(body.profile, override_profile=merged))
        except LLMError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.exception("LLM connection test failed")
            return JSONResponse({"ok": False, "error": "连接测试失败，请稍后重试"}, status_code=400)
        finally:
            client.close()

    @app.post("/api/sync")
    async def api_sync_now(request: Request, force: bool = Query(default=False)) -> JSONResponse:
        scheduler: EditorialScheduler = request.app.state.scheduler
        if request.app.state.start_scheduler:
            if not scheduler.trigger_sync(force=force):
                return JSONResponse({"ok": False, "error": "正在更新，请稍候"}, status_code=409)
            return JSONResponse({"ok": True, "started": True})
        try:
            return JSONResponse({"ok": True, **sync_feeds(request.app.state.db, force=force).__dict__})
        except (FeedFetchError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        except Exception:
            logger.exception("Feed sync failed")
            return JSONResponse({"ok": False, "error": "刷新失败，请稍后重试"}, status_code=500)

    @app.post("/api/entries/{entry_id}/fetch-fulltext")
    def api_fetch_entry_fulltext(request: Request, entry_id: int) -> JSONResponse:
        try:
            res = refresh_entry_fulltext(request.app.state.db, entry_id)
            if res.get("updated") and request.app.state.start_scheduler:
                request.app.state.scheduler.notify_translate()
            return JSONResponse(res, status_code=200 if res.get("ok") else 400)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except FulltextError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.exception("Fulltext fetch failed for entry %s", entry_id)
            return JSONResponse({"ok": False, "error": "未能获取全文，请稍后重试"}, status_code=500)

    @app.get("/api/entries/{entry_id}/translation")
    def api_get_entry_translation(request: Request, entry_id: int) -> JSONResponse:
        db: Database = request.app.state.db
        with db.read() as conn:
            row = conn.execute(
                "SELECT url, zh_title, zh_full_translation FROM entries WHERE id = ?",
                (entry_id,),
            ).fetchone()
        if not row:
            return JSONResponse({"ok": False, "error": "找不到该文章"}, status_code=404)
        safe_trans = sanitize_html(
            row["zh_full_translation"] or "",
            base_url=row["url"] or "",
        )
        return JSONResponse(
            {
                "ok": True,
                "entry_id": entry_id,
                "translating": is_entry_translating(db, entry_id),
                "ready": bool(safe_trans),
                "safe_translation_html": safe_trans,
                "zh_title": row["zh_title"] or "",
            }
        )

    @app.post("/api/entries/{entry_id}/translate")
    def api_translate_entry(request: Request, entry_id: int) -> JSONResponse:
        config = _get_config(request.app)
        db: Database = request.app.state.db
        llm = LLMClient(db, config)
        try:
            return JSONResponse(
                {"ok": True, **translate_entry_full(db, config, llm, request.app.state.prompts, entry_id)}
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except LLMError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        except Exception:
            logger.exception("Translation failed for entry %s", entry_id)
            return JSONResponse({"ok": False, "error": "未能生成译文，请稍后重试"}, status_code=500)
        finally:
            llm.close()


def create_app(
    *,
    db_path: Path | None = None,
    config_path: Path | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    resolved_db_path = Path(db_path or default_db_path()).resolve()
    resolved_config_path = Path(config_path or default_config_path()).resolve()

    db = Database(resolved_db_path)
    db.initialize()
    prompts = PromptLoader()
    scheduler = EditorialScheduler(db, resolved_config_path, prompts=prompts)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_scheduler:
            await scheduler.start()
        try:
            yield
        finally:
            if start_scheduler:
                await scheduler.stop()
            close_shared_client()
            db.close()

    app = FastAPI(title="HansBrief", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(_req: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"ok": False, "error": "请求参数格式不正确"}, status_code=422)

    root = _project_root()
    templates = Jinja2Templates(directory=str(root / "templates"))
    hasher = hashlib.sha256()
    for rel in ("static/app.css", "static/app.js"):
        asset_path = root / rel
        if asset_path.exists():
            hasher.update(asset_path.read_bytes())
    templates.env.globals["asset_v"] = hasher.hexdigest()[:8]
    templates.env.filters["local_date"] = lambda v: format_local_date(v, get_zoneinfo(_get_config(app).edition.timezone))
    templates.env.filters["local_dt"] = lambda v: _format_local_dt(v, _get_config(app).edition.timezone)
    templates.env.filters["paragraphs"] = _paragraphs
    templates.env.filters["zh_fulltext_status"] = lambda v: _FULLTEXT_STATUS_ZH.get(v, v or "")

    app.mount("/static", StaticFiles(directory=str(root / "static")), name="static")
    if (root / "assets").exists():
        app.mount("/assets", StaticFiles(directory=str(root / "assets")), name="assets")

    app.state.db = db
    app.state.config_path = resolved_config_path
    app.state.prompts = prompts
    app.state.scheduler = scheduler
    app.state.templates = templates
    app.state.start_scheduler = start_scheduler

    _register_pages(app)
    _register_api(app)
    return app
