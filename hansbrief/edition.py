from __future__ import annotations

import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from hansbrief.config import (
    EDITION_MAX_ITEMS,
    EDITION_MAX_POOL,
    EDITION_MEMORY_COUNT,
    AppConfig,
    get_zoneinfo,
)
from hansbrief.db import Database, json_dumps, json_loads
from hansbrief.fulltext import refresh_entry_fulltext
from hansbrief.llm import LLMClient, LLMContextLengthError, LLMError
from hansbrief.prompts import PromptLoader
from hansbrief.text_utils import format_local_date, format_local_dt, prepare_analysis_text

logger = logging.getLogger(__name__)

ProgressStep = Literal["sync", "select", "write"]
ProgressCallback = Callable[[ProgressStep, str], None]


class PlannedStory(BaseModel):
    theme: str
    depth: Literal["deep", "standard", "pulse"] = "standard"
    entry_ids: list[int] = Field(default_factory=list)
    prior_edition_id: int | None = None
    working_angle: str = ""


class EditorialPlanOutput(BaseModel):
    stories: list[PlannedStory] = Field(default_factory=list)


_DEPTH_RANK = {"deep": 2, "standard": 1, "pulse": 0}


class FactClaim(BaseModel):
    claim: str
    source: str = ""


class EditionItemOutput(BaseModel):
    depth: Literal["deep", "standard", "pulse"] = "standard"
    title: str
    summary: str = ""
    delta_note: str = ""
    prior_edition_id: int | None = None
    signal_score: int = Field(default=60, ge=0, le=100)
    confidence_score: int = Field(default=70, ge=0, le=100)
    facts: list[FactClaim] = Field(default_factory=list)
    divergence: str = ""
    entry_ids: list[int] = Field(default_factory=list)


class EditionGroupOutput(BaseModel):
    theme: str
    items: list[EditionItemOutput] = Field(default_factory=list)


class EditionOutput(BaseModel):
    title: str = ""
    lead: str = ""
    groups: list[EditionGroupOutput] = Field(default_factory=list)


_RE_READABLE_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_RE_READABLE_WORD = re.compile(r"[A-Za-z0-9]+(?:[._'-][A-Za-z0-9]+)*")
_READING_UNITS_PER_MINUTE = 400


def _count_readable_units(text: str) -> int:
    if not text:
        return 0
    return len(_RE_READABLE_CJK.findall(text)) + len(_RE_READABLE_WORD.findall(text))


def _estimate_reading_minutes(lead: str, items: list[dict[str, Any]]) -> int:
    parts: list[str] = [lead]
    for it in items:
        parts.append(it.get("title") or "")
        parts.append(it.get("summary") or "")
        parts.append(it.get("delta_note") or "")
        parts.append(it.get("divergence") or "")
        for fact in it.get("facts") or []:
            parts.append(fact.get("claim") or "")
    total_units = sum(_count_readable_units(p) for p in parts if p)
    return max(1, round(total_units / _READING_UNITS_PER_MINUTE))


def count_unbriefed_entries(db: Database) -> int:
    with db.read() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM entries WHERE status = 'inbox'"
        ).fetchone()
    return int(row["cnt"]) if row else 0


def _load_reader_memory(db: Database, limit_editions: int) -> list[dict[str, Any]]:
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT id, edition_no, created_at, snapshot_json
            FROM editions
            ORDER BY edition_no DESC
            LIMIT ?
            """,
            (limit_editions,),
        ).fetchall()

    memory: list[dict[str, Any]] = []
    for row in rows:
        snap = json_loads(row["snapshot_json"], {})
        items: list[dict[str, Any]] = []
        for grp in snap.get("groups", []):
            theme = grp.get("theme", "")
            for it in grp.get("items", []):
                items.append(
                    {
                        "theme": theme,
                        "title": it.get("title", ""),
                        "summary": (it.get("summary") or "")[:120],
                    }
                )
        memory.append(
            {
                "edition_id": int(row["id"]),
                "edition_no": int(row["edition_no"]),
                "created_at": row["created_at"],
                "items": items,
            }
        )
    return memory


def _retire_entries(db: Database, entry_ids: list[int]) -> None:
    if not entry_ids:
        return
    placeholders = ",".join("?" for _ in entry_ids)
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE entries SET status = 'archived' WHERE id IN ({placeholders})",
            tuple(entry_ids),
        )


def _format_memory_text(memory: list[dict[str, Any]], tz: Any) -> str:
    if not memory:
        return "（尚无往期日报）"
    lines: list[str] = []
    for ed in memory:
        ed_date = format_local_date(ed["created_at"], tz, with_weekday=False)
        lines.append(
            f"[edition_id={ed['edition_id']}] 第 {ed['edition_no']} 期（{ed_date}）："
        )
        for it in ed["items"]:
            lines.append(f"  - {it['title']}：{it['summary']}")
    return "\n".join(lines)


_RE_MULTI_WS = re.compile(r"\s+")
_RE_SHINGLE_STRIP = re.compile(r"[\s\W_]+", re.UNICODE)
_RE_LEAKED_INTERNAL_ID = re.compile(
    r"(?:\[\s*(?:entry_id\s*=\s*\d+|#\d+)\s*\]|"
    r"\(\s*(?:entry_id\s*=\s*\d+|entry\s+#?\d+|#\d+)\s*\)|"
    r"（\s*(?:entry_id\s*=\s*\d+|entry\s+#?\d+|条目\s*#?\d+|#\d+)\s*）|"
    r"\bentry_id\s*[:=]\s*\d+\b|"
    r"\bentry\s+#?\d+\b)",
    re.IGNORECASE,
)


def _strip_internal_ids(text: str | None) -> str:
    cleaned = _RE_LEAKED_INTERNAL_ID.sub("", text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def _text_shingles(row: dict[str, Any], k: int = 3) -> set[str]:
    raw = f"{row.get('raw_title') or ''} {(row.get('plain_text') or '')[:300]}".lower()
    compact = _RE_SHINGLE_STRIP.sub("", raw)
    if len(compact) < k:
        return set()
    return {compact[i : i + k] for i in range(len(compact) - k + 1)}


def _dedup_near_duplicates(
    rows: list[dict[str, Any]], *, threshold: float = 0.72, min_shingles: int = 20
) -> tuple[list[dict[str, Any]], list[int]]:
    kept: list[tuple[dict[str, Any], set[str]]] = []
    suppressed: list[int] = []
    for row in rows:
        shingles = _text_shingles(row)
        dup_idx = -1
        if len(shingles) >= min_shingles:
            for idx, (_, existing_sh) in enumerate(kept):
                if len(existing_sh) < min_shingles:
                    continue
                inter = len(shingles & existing_sh)
                if inter == 0:
                    continue
                union = len(shingles) + len(existing_sh) - inter
                if inter / union >= threshold:
                    dup_idx = idx
                    break
        if dup_idx < 0:
            kept.append((row, shingles))
            continue
        existing_row, _ = kept[dup_idx]
        cur_len = len((row.get("plain_text") or "").strip())
        ex_len = len((existing_row.get("plain_text") or "").strip())
        if cur_len > ex_len:
            suppressed.append(int(existing_row["id"]))
            kept[dup_idx] = (row, shingles)
        else:
            suppressed.append(int(row["id"]))
    return [r for r, _ in kept], suppressed


def _interleave_by_feed(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    buckets: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        fid = int(row["feed_id"]) if row.get("feed_id") is not None else -1
        buckets.setdefault(fid, []).append(row)

    feed_order = sorted(
        buckets.keys(),
        key=lambda fid: (
            buckets[fid][0].get("published_at") or "",
            int(buckets[fid][0]["id"]),
        ),
        reverse=True,
    )

    selected: list[dict[str, Any]] = []
    round_idx = 0
    while len(selected) < limit:
        added_this_round = False
        for fid in feed_order:
            bucket = buckets[fid]
            if round_idx < len(bucket):
                selected.append(bucket[round_idx])
                added_this_round = True
                if len(selected) >= limit:
                    break
        if not added_this_round:
            break
        round_idx += 1
    return selected


def _load_stratified_pool(db: Database, limit: int) -> tuple[list[dict[str, Any]], list[int]]:
    fetch_cap = max(limit * 6, 400)
    with db.read() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT e.id, e.feed_id, e.feed_title, e.url, e.raw_title, e.zh_title,
                       e.plain_text, e.fulltext_status, e.published_at,
                       COALESCE(f.fetch_fulltext, 0) AS feed_fetch_fulltext
                FROM entries e
                LEFT JOIN feeds f ON f.feed_id = e.feed_id
                WHERE e.status = 'inbox'
                ORDER BY e.published_at DESC, e.id DESC
                LIMIT ?
                """,
                (fetch_cap,),
            ).fetchall()
        ]
    deduped, suppressed_ids = _dedup_near_duplicates(rows)
    return _interleave_by_feed(deduped, limit), suppressed_ids


def _complete_adaptive(
    llm: LLMClient,
    *,
    task_name: str,
    step: ProgressStep,
    stage_label: str,
    system_prompt: str,
    prompt_version: str,
    schema_cls: type[BaseModel],
    limits: tuple[int | None, ...],
    build_prompt: Callable[[int | None], str],
    cache_hint: str,
    on_progress: ProgressCallback | None = None,
) -> Any:
    def _stream_cb(content_chars: int, thinking_chars: int) -> None:
        if not on_progress:
            return
        if content_chars > 0:
            on_progress(step, f"{stage_label} · 已生成 {content_chars} 字")
        elif thinking_chars > 0:
            on_progress(step, f"{stage_label} · 思考中")

    for idx, lim in enumerate(limits):
        try:
            out, _ = llm.complete_json(
                task_name=task_name,
                system_prompt=system_prompt,
                user_prompt=build_prompt(lim),
                prompt_version=prompt_version,
                schema_cls=schema_cls,
                cache_hint=f"{cache_hint}:lim={lim}",
                on_progress=_stream_cb if on_progress else None,
            )
            return out
        except LLMContextLengthError:
            if idx >= len(limits) - 1:
                raise
            logger.warning("%s exceeded context window at limit=%s, shrinking", task_name, lim)
    raise LLMError("内容过长，超出模型上下文限制")


def _format_select_prompt(
    excludes_str: str,
    memory_text: str,
    max_items: int,
    pool_rows: list[dict[str, Any]],
    slimit: int | None,
    tz: Any,
) -> str:
    cap = slimit or 420
    lines: list[str] = []
    for row in pool_rows:
        plain = (row["plain_text"] or "").strip()
        snippet = _RE_MULTI_WS.sub(" ", plain)[:cap]
        meta = [f"#{int(row['id'])}", row["feed_title"] or "RSS"]
        meta.append(format_local_dt(row["published_at"], tz))
        meta.append(f"{len(plain)}字")
        title = (row["raw_title"] or "").strip()
        lines.append(f"[{' | '.join(meta)}] {title}\n{snippet}")
    return (
        f"过滤规则：{excludes_str}\n"
        f"本期条目上限：{max_items}\n\n"
        f"读者已知记忆（往期日报）：\n{memory_text}\n\n"
        f"待编未汇报文章池（共 {len(pool_rows)} 篇）：\n" + "\n\n".join(lines)
    )


def _format_write_prompt(
    ref_memory_text: str,
    stories_data: list[dict[str, Any]],
    cap: int | None,
    tz: Any,
) -> str:
    blocks: list[str] = []
    for idx, st in enumerate(stories_data, 1):
        hdr = f"=== 选题 {idx} [theme={st['theme']} | depth={st['depth']}"
        if st["prior_edition_id"] is not None:
            hdr += f" | prior_edition_id={st['prior_edition_id']}"
        if st["working_angle"]:
            hdr += f" | angle={st['working_angle']}"
        hdr += "] ==="
        art_blocks = []
        for art in st["articles"]:
            body = art["body"]
            truncated = False
            if cap is not None and len(body) > cap:
                body, truncated = prepare_analysis_text(body, cap)
            flag = " | 节选" if truncated else ""
            art_blocks.append(
                f"--- 文章 [entry_id={art['entry_id']} | {art['feed']} | {format_local_dt(art['published_at'], tz)}{flag}] {art['title']} ---\n{body}"
            )
        blocks.append(hdr + "\n" + "\n\n".join(art_blocks))
    return (
        f"相关往期日报上下文：\n{ref_memory_text}\n\n"
        f"已定稿选题与文章正文：\n" + "\n\n".join(blocks)
    )


def generate_edition(
    db: Database,
    config: AppConfig,
    llm: LLMClient,
    prompts: PromptLoader,
    *,
    now: datetime | None = None,
    fulltext_transport: Any = None,
    on_progress: ProgressCallback | None = None,
    max_pool: int = EDITION_MAX_POOL,
    max_items: int = EDITION_MAX_ITEMS,
    memory_editions: int = EDITION_MEMORY_COUNT,
) -> dict[str, Any]:
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")
    tz = get_zoneinfo(config.edition.timezone)
    local_date_str = now_dt.astimezone(tz).date().isoformat()

    pool_rows, suppressed_dup_ids = _load_stratified_pool(db, max_pool)

    if not pool_rows:
        _retire_entries(db, suppressed_dup_ids)
        return {"status": "empty", "pool_count": 0, "edition": None}

    pool_by_id = {int(r["id"]): r for r in pool_rows}
    pool_ids = list(pool_by_id.keys())
    memory = _load_reader_memory(db, memory_editions)
    memory_by_id = {int(m["edition_id"]): m for m in memory}
    memory_text = _format_memory_text(memory, tz)
    excludes_str = "、".join(config.editorial.excludes) or "无"
    cache_hint = f"pool:{','.join(str(i) for i in sorted(pool_ids))}:mem:{memory[0]['edition_id'] if memory else 0}"

    if on_progress:
        on_progress("select", f"正在精选内容 · {len(pool_rows)} 篇")
    select_prompt = prompts.get("editorial_select")
    plan = _complete_adaptive(
        llm,
        task_name="editorial_select",
        step="select",
        stage_label="正在精选内容",
        system_prompt=select_prompt.content,
        prompt_version=select_prompt.version,
        schema_cls=EditorialPlanOutput,
        limits=(420, 220, 120, 60),
        build_prompt=lambda lim: _format_select_prompt(
            excludes_str, memory_text, max_items, pool_rows, lim, tz
        ),
        cache_hint=cache_hint,
        on_progress=on_progress,
    )

    used_entry_ids: set[int] = set()
    valid_stories: list[PlannedStory] = []
    fulltext_targets: set[int] = set()
    deep_count = 0

    for st in plan.stories:
        clean_ids: list[int] = []
        for eid in st.entry_ids:
            if eid in pool_by_id and eid not in used_entry_ids:
                used_entry_ids.add(eid)
                clean_ids.append(eid)
        if not clean_ids:
            continue
        depth = st.depth
        if depth == "deep":
            if deep_count >= 4:
                depth = "standard"
            else:
                deep_count += 1
        prior_id = st.prior_edition_id if st.prior_edition_id in memory_by_id else None
        for eid in clean_ids:
            row = pool_by_id[eid]
            if (
                bool(row.get("feed_fetch_fulltext"))
                and (row["fulltext_status"] or "none") == "none"
                and (row["url"] or "").strip()
            ):
                fulltext_targets.add(eid)
        valid_stories.append(
            PlannedStory(
                theme=(st.theme or "本期动态").strip()[:16] or "本期动态",
                depth=depth,
                entry_ids=clean_ids,
                prior_edition_id=prior_id,
                working_angle=(st.working_angle or "").strip(),
            )
        )
        if len(valid_stories) >= max_items:
            break

    if not valid_stories:
        _retire_entries(db, pool_ids + suppressed_dup_ids)
        return {"status": "no_signal", "pool_count": len(pool_rows), "edition": None}

    if fulltext_targets:
        if on_progress:
            on_progress("write", f"正在补充全文 · {len(fulltext_targets)} 篇")
        ft_workers = max(1, min(4, len(fulltext_targets)))
        with ThreadPoolExecutor(max_workers=ft_workers) as pool:
            futs = [
                pool.submit(
                    refresh_entry_fulltext,
                    db,
                    eid,
                    transport=fulltext_transport,
                )
                for eid in sorted(fulltext_targets)
            ]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception as exc:
                    logger.debug("Lazy fulltext fetch failed: %s", exc)

        placeholders = ",".join("?" for _ in fulltext_targets)
        with db.read() as conn:
            refreshed = conn.execute(
                f"""
                SELECT id, feed_id, feed_title, url, raw_title, zh_title,
                       plain_text, fulltext_status, published_at
                FROM entries WHERE id IN ({placeholders})
                """,
                tuple(fulltext_targets),
            ).fetchall()
        for r in refreshed:
            pool_by_id[int(r["id"])] = dict(r)

    if on_progress:
        on_progress("write", "正在撰写日报")
    referenced_mem_ids = sorted(
        {st.prior_edition_id for st in valid_stories if st.prior_edition_id is not None}
    )
    ref_memory_text = _format_memory_text([memory_by_id[mid] for mid in referenced_mem_ids], tz)

    stories_data: list[dict[str, Any]] = []
    for st in valid_stories:
        articles = []
        for eid in st.entry_ids:
            row = pool_by_id[eid]
            body = (row["plain_text"] or "").strip()
            articles.append(
                {
                    "entry_id": eid,
                    "feed": row["feed_title"] or "RSS",
                    "published_at": row["published_at"],
                    "title": (row["raw_title"] or "").strip(),
                    "body": body,
                }
            )
        stories_data.append(
            {
                "theme": st.theme,
                "depth": st.depth,
                "prior_edition_id": st.prior_edition_id,
                "working_angle": st.working_angle,
                "articles": articles,
            }
        )

    planned_depth_by_eid: dict[int, Literal["deep", "standard", "pulse"]] = {
        eid: st.depth for st in valid_stories for eid in st.entry_ids
    }
    write_prompt = prompts.get("editorial_write")
    written = _complete_adaptive(
        llm,
        task_name="editorial_write",
        step="write",
        stage_label="正在撰写日报",
        system_prompt=write_prompt.content,
        prompt_version=write_prompt.version,
        schema_cls=EditionOutput,
        limits=(None, 6000, 3000, 1500, 800),
        build_prompt=lambda cap: _format_write_prompt(
            ref_memory_text, stories_data, cap, tz
        ),
        cache_hint=f"write:{cache_hint}:sel={','.join(str(i) for i in sorted(used_entry_ids))}",
        on_progress=on_progress,
    )

    selected_entry_ids: set[int] = set()
    used_pass2_ids: set[int] = set()
    hydrated_groups: list[dict[str, Any]] = []
    all_items_flat: list[dict[str, Any]] = []
    single_zh_titles: dict[int, str] = {}

    for grp in written.groups:
        theme = _strip_internal_ids(grp.theme or "本期动态") or "本期动态"
        hydrated_items: list[dict[str, Any]] = []
        for it in grp.items:
            sources: list[dict[str, Any]] = []
            seen_urls: set[str] = set()
            valid_eids: list[int] = []
            for eid in it.entry_ids:
                if eid not in pool_by_id or eid in used_pass2_ids:
                    continue
                used_pass2_ids.add(eid)
                valid_eids.append(eid)
                selected_entry_ids.add(eid)
                src_row = pool_by_id[eid]
                url = (src_row["url"] or "").strip()
                if url and url in seen_urls:
                    continue
                if url:
                    seen_urls.add(url)
                sources.append(
                    {
                        "entry_id": eid,
                        "feed_id": src_row["feed_id"],
                        "feed_title": src_row["feed_title"] or "RSS",
                        "title": (src_row["zh_title"] or src_row["raw_title"] or "").strip(),
                        "url": url,
                        "published_at": src_row["published_at"],
                    }
                )
            if not sources:
                continue
            sources.sort(key=lambda s: s.get("published_at") or "", reverse=True)
            feed_titles: list[str] = []
            seen_feeds: set[str] = set()
            for s in sources:
                ft = (s.get("feed_title") or "RSS").strip() or "RSS"
                if ft not in seen_feeds:
                    seen_feeds.add(ft)
                    feed_titles.append(ft)

            item_title = _strip_internal_ids(it.title) or sources[0]["title"]
            if len(valid_eids) == 1 and item_title:
                single_zh_titles[valid_eids[0]] = item_title

            signal_score = max(0, min(100, int(it.signal_score)))
            confidence_score = max(0, min(100, int(it.confidence_score)))
            planned_ranks = [
                _DEPTH_RANK[planned_depth_by_eid[eid]]
                for eid in valid_eids
                if eid in planned_depth_by_eid
            ]
            depth = it.depth
            if planned_ranks and _DEPTH_RANK.get(depth, 1) > max(planned_ranks):
                max_rank = max(planned_ranks)
                depth = "deep" if max_rank == 2 else ("standard" if max_rank == 1 else "pulse")
            if depth == "deep" and (confidence_score < 50 or signal_score < 45):
                depth = "standard"

            prior_id = it.prior_edition_id if it.prior_edition_id in memory_by_id else None
            prior_no = memory_by_id[prior_id]["edition_no"] if prior_id is not None else None
            facts = [
                {"claim": _strip_internal_ids(f.claim), "source": _strip_internal_ids(f.source)}
                for f in it.facts
                if _strip_internal_ids(f.claim)
            ]
            divergence = _strip_internal_ids(it.divergence)
            if len(sources) < 2 and prior_id is None:
                divergence = ""
            item_dict = {
                "primary_entry_id": sources[0]["entry_id"],
                "depth": depth,
                "title": item_title,
                "summary": _strip_internal_ids(it.summary),
                "delta_note": _strip_internal_ids(it.delta_note),
                "prior_edition_id": prior_id,
                "prior_edition_no": prior_no,
                "signal_score": signal_score,
                "confidence_score": confidence_score,
                "facts": facts,
                "divergence": divergence,
                "feed_titles": feed_titles,
                "distinct_feed_count": len(feed_titles),
                "article_count": len(sources),
                "sources": sources,
            }
            hydrated_items.append(item_dict)
            all_items_flat.append(item_dict)

        if hydrated_items:
            hydrated_groups.append({"theme": theme, "items": hydrated_items})

    if not hydrated_groups:
        _retire_entries(db, pool_ids + suppressed_dup_ids)
        return {"status": "no_signal", "pool_count": len(pool_rows), "edition": None}

    all_items_flat.sort(
        key=lambda x: (
            _DEPTH_RANK.get(x["depth"], 1),
            x["signal_score"],
            x["distinct_feed_count"],
            x["confidence_score"],
        ),
        reverse=True,
    )
    deep_used = 0
    feed_single_counts: dict[str, int] = {}
    feed_single_deep: dict[str, int] = {}
    effective_scores: dict[int, float] = {}
    for item in all_items_flat:
        score = float(item["signal_score"])
        if item["distinct_feed_count"] == 1:
            ft = item["feed_titles"][0]
            cnt = feed_single_counts.get(ft, 0) + 1
            feed_single_counts[ft] = cnt
            if item["depth"] == "deep":
                dc = feed_single_deep.get(ft, 0) + 1
                feed_single_deep[ft] = dc
                if dc > 2:
                    item["depth"] = "standard"
            if cnt > 3:
                score *= 0.72 ** (cnt - 3)
        if item["depth"] == "deep":
            if deep_used >= 4:
                item["depth"] = "standard"
            else:
                deep_used += 1
        effective_scores[id(item)] = score

    for grp in hydrated_groups:
        grp["items"].sort(
            key=lambda x: (
                _DEPTH_RANK.get(x["depth"], 1),
                effective_scores[id(x)],
                x["distinct_feed_count"],
                x["confidence_score"],
            ),
            reverse=True,
        )
    hydrated_groups.sort(
        key=lambda g: (
            max(effective_scores[id(it)] for it in g["items"]),
            max(_DEPTH_RANK.get(it["depth"], 1) for it in g["items"]),
            len(g["items"]),
        ),
        reverse=True,
    )

    total_items = len(all_items_flat)
    edition_title = _strip_internal_ids(written.title)
    edition_lead = _strip_internal_ids(written.lead)
    est_minutes = _estimate_reading_minutes(edition_lead, all_items_flat)
    archived_ids = [eid for eid in pool_ids if eid not in selected_entry_ids] + suppressed_dup_ids

    with db.transaction() as conn:
        max_row = conn.execute("SELECT COALESCE(MAX(edition_no), 0) AS m FROM editions").fetchone()
        edition_no = int(max_row["m"]) + 1
        snapshot: dict[str, Any] = {
            "edition_no": edition_no,
            "title": edition_title,
            "lead": edition_lead,
            "item_count": total_items,
            "estimated_minutes": est_minutes,
            "pool_count": len(pool_rows),
            "groups": hydrated_groups,
            "created_at": now_iso,
        }
        cur = conn.execute(
            """
            INSERT INTO editions (
                edition_no, title, lead, snapshot_json,
                item_count, estimated_minutes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                edition_no,
                edition_title,
                edition_lead,
                json_dumps(snapshot),
                total_items,
                est_minutes,
                now_iso,
            ),
        )
        edition_id = int(cur.lastrowid)
        snapshot["id"] = edition_id

        for eid in selected_entry_ids:
            zh_t = single_zh_titles.get(eid, "")
            if zh_t:
                conn.execute(
                    """
                    UPDATE entries
                    SET briefed_edition_id = ?,
                        status = 'briefed',
                        zh_title = CASE WHEN zh_title = '' THEN ? ELSE zh_title END
                    WHERE id = ?
                    """,
                    (edition_id, zh_t, eid),
                )
                db.index_entry(conn, eid)
            else:
                conn.execute(
                    "UPDATE entries SET briefed_edition_id = ?, status = 'briefed' WHERE id = ?",
                    (edition_id, eid),
                )

        if archived_ids:
            placeholders = ",".join("?" for _ in archived_ids)
            conn.execute(
                f"UPDATE entries SET status = 'archived' WHERE id IN ({placeholders})",
                tuple(archived_ids),
            )

        body_text = " ".join(
            f"{it['title']} {it['summary']} {it['delta_note']}"
            for grp in hydrated_groups
            for it in grp["items"]
        )
        db.upsert_search_doc(
            conn,
            "edition",
            edition_id,
            f"第 {edition_no} 期 {edition_title}".strip(),
            f"{edition_lead} {body_text}".strip(),
            local_date_str,
        )

    return {"status": "ready", "pool_count": len(pool_rows), "edition": snapshot}
