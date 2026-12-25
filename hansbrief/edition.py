from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from itertools import batched, islice
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, Field, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError

from hansbrief.config import (
    DAILY_LOOKBACK_HOURS,
    EDITION_DEEP_LIMIT,
    EDITION_MAX_THEMES,
    EDITION_MIN_THEME_STORIES,
    EDITION_RECONCILE_MIN_STORIES,
    EDITION_SELECT_BATCH,
    EDITION_WRITE_BATCH,
    EDITION_MEMORY_COUNT,
    AppConfig,
    get_zoneinfo,
)
from hansbrief.db import Database, json_dumps, json_loads
from hansbrief.fulltext import refresh_fulltexts
from hansbrief.llm import LLMClient, LLMContextLengthError, LLMError, LLMLengthError
from hansbrief.prompts import PromptLoader
from hansbrief.text_utils import format_local_date, format_local_dt, prepare_analysis_text

logger = logging.getLogger(__name__)

ProgressStep = Literal["sync", "select", "write"]
ProgressCallback = Callable[[ProgressStep, str], None]


class PlannedStory(BaseModel):
    theme: str
    priority: int = Field(default=0, ge=0, le=100)
    depth: Literal["deep", "pulse"] = "pulse"
    entry_ids: list[int] = Field(min_length=1)
    prior_edition_id: int | None = None
    working_angle: str = ""


class Exclusion(BaseModel):
    entry_id: int
    reason: Literal["rule", "ad", "repeat"]


class EditorialPlanOutput(BaseModel):
    stories: list[PlannedStory]
    excluded: list[Exclusion] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_sources(self, info: ValidationInfo) -> Self:
        ids = [eid for story in self.stories for eid in story.entry_ids]
        ids.extend(item.entry_id for item in self.excluded)
        counts = Counter(ids)
        dups = sorted(eid for eid, cnt in counts.items() if cnt > 1)
        if dups:
            raise PydanticCustomError(
                "model_feedback",
                "同一来源被重复分配",
                {"hint": f"以下文章编号被重复引用：{json_dumps(dups)}，每个编号只能出现一次"},
            )
        if info.context:
            unknown = sorted(set(ids) - info.context["allowed_ids"])
            if unknown:
                raise PydanticCustomError(
                    "model_feedback",
                    "选题引用了未知文章",
                    {"hint": f"以下编号不在本批输入中：{json_dumps(unknown)}，请核对本批文章编号"},
                )
            allowed_reasons = info.context["reasons"]
            if any(item.reason not in allowed_reasons for item in self.excluded):
                raise PydanticCustomError(
                    "model_feedback",
                    "排除原因无效",
                    {"hint": f"排除原因仅允许：{'、'.join(sorted(allowed_reasons))}"},
                )
        return self


class ReconciledStory(BaseModel):
    story_ids: list[int] = Field(min_length=1)
    priority: int | None = Field(default=None, ge=0, le=100)
    depth: Literal["deep", "pulse"] | None = None
    working_angle: str = ""


class ReconciledGroup(BaseModel):
    theme: EditorialText
    stories: list[ReconciledStory] = Field(min_length=1)


class ReconciledPlanOutput(BaseModel):
    groups: list[ReconciledGroup] = Field(min_length=1)

    @model_validator(mode="after")
    def check_plan(self, info: ValidationInfo) -> Self:
        if any(not grp.theme.strip() for grp in self.groups):
            raise PydanticCustomError(
                "model_feedback",
                "存在空栏目名",
                {"hint": "每个分组都必须填写有效的中文栏目名"},
            )
        ids = [sid for grp in self.groups for st in grp.stories for sid in st.story_ids]
        if info.context:
            expected_count = info.context["expected_count"]
            expected = Counter(range(1, expected_count + 1))
            actual = Counter(ids)
            if actual != expected:
                missing = sorted((expected - actual).elements())
                extra = sorted((actual - expected).elements())
                raise PydanticCustomError(
                    "model_feedback",
                    "归并后的选题编号与输入不一致",
                    {
                        "hint": f"遗漏的 story_id 为 {json_dumps(missing)}，重复或未知的为 {json_dumps(extra)}。"
                        "每个输入编号 1..N 必须且只能出现一次"
                    },
                )
        theme_counts: Counter[str] = Counter()
        for grp in self.groups:
            theme_counts[grp.theme.strip()] += len(grp.stories)
        total_stories = sum(theme_counts.values())
        strict_themes = not info.context or info.context.get("strict_themes", True)
        if total_stories >= EDITION_RECONCILE_MIN_STORIES and strict_themes:
            if len(theme_counts) > EDITION_MAX_THEMES:
                if info.context:
                    info.context["strict_themes"] = False
                raise PydanticCustomError(
                    "model_feedback",
                    "栏目数量超出上限",
                    {
                        "hint": f"当前共有 {len(theme_counts)} 个栏目，请归并到不超过 {EDITION_MAX_THEMES} 个基本层次栏目"
                    },
                )
            if len(theme_counts) > 1:
                singletons = [name for name, cnt in theme_counts.items() if cnt < EDITION_MIN_THEME_STORIES]
                if singletons:
                    if info.context:
                        info.context["strict_themes"] = False
                    raise PydanticCustomError(
                        "model_feedback",
                        "存在单篇孤立栏目",
                        {
                            "hint": f"以下栏目不足 {EDITION_MIN_THEME_STORIES} 条选题：{', '.join(singletons)}。"
                            "请沿分类层次向上归并到对应的父级基本栏目"
                        },
                    )
        return self


_RE_MULTI_WS = re.compile(r"\s+")
_RE_LEAKED_INTERNAL_ID = re.compile(
    r"(?:\[\s*(?:entry_id\s*=\s*\d+|#\d+)\s*\]|"
    r"\(\s*(?:entry_id\s*=\s*\d+|entry\s+#?\d+|#\d+)\s*\)|"
    r"（\s*(?:entry_id\s*=\s*\d+|entry\s+#?\d+|条目\s*#?\d+|#\d+)\s*）|"
    r"\[?\bentry_ids\s*[:=]\s*\[\s*\d+(?:\s*,\s*\d+)*\s*\]\]?|"
    r"\[?\b(?:entry|edition|prior_edition)_id\s*(?:[:=]\s*)?\d+\b\]?|"
    r"\bentry\s+#?\d+\b)",
    re.IGNORECASE,
)


def _strip_internal_ids(text: str | None) -> str:
    cleaned = _RE_LEAKED_INTERNAL_ID.sub("", text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


EditorialText = Annotated[str, AfterValidator(_strip_internal_ids)]


class FactClaim(BaseModel):
    claim: EditorialText
    source: EditorialText = ""


class EditionItemOutput(BaseModel):
    title: EditorialText
    summary: EditorialText
    delta_note: EditorialText = ""
    signal_score: int = Field(default=60, ge=0, le=100)
    confidence_score: int = Field(default=70, ge=0, le=100)
    facts: list[FactClaim] = Field(default_factory=list)
    divergence: EditorialText = ""
    entry_ids: list[int] = Field(min_length=1)


class EditionGroupOutput(BaseModel):
    theme: EditorialText
    items: list[EditionItemOutput] = Field(min_length=1)


class EditionOutput(BaseModel):
    title: EditorialText = ""
    lead: EditorialText = ""
    groups: list[EditionGroupOutput] = Field(min_length=1)

    @field_validator("groups")
    @classmethod
    def _check_sources(cls, groups: list[EditionGroupOutput], info: ValidationInfo) -> list[EditionGroupOutput]:
        items = [item for group in groups for item in group.items]
        if info.context:
            expected = info.context["stories"]
            actual = Counter(tuple(sorted(item.entry_ids)) for item in items)
            if actual != expected:
                missing = list((expected - actual).elements())
                extra = list((actual - expected).elements())
                raise PydanticCustomError(
                    "model_feedback",
                    "日报引用与选题不一致",
                    {
                        "hint": f"遗漏的 entry_ids 为 {json_dumps(missing)}，多出或重复的为 {json_dumps(extra)}。"
                        "每个选题的来源组合必须完整保留且只出现一次"
                    },
                )
        if any(not item.summary for item in items):
            raise ValueError("报道缺少摘要")
        return groups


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


def _cutoff_iso(now: datetime | None, lookback_hours: int) -> str:
    return (
        (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        - timedelta(hours=lookback_hours)
    ).isoformat(timespec="seconds")


def count_unbriefed_entries(
    db: Database,
    *,
    now: datetime | None = None,
    lookback_hours: int = DAILY_LOOKBACK_HOURS,
) -> int:
    cutoff = _cutoff_iso(now, lookback_hours)
    with db.read() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM entries
            WHERE status = 'inbox'
              AND (datetime(published_at) IS NULL OR datetime(published_at) >= datetime(?))
            """,
            (cutoff,),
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


def _retire_entries(conn: sqlite3.Connection, entry_ids: list[int]) -> None:
    if not entry_ids:
        return
    placeholders = ",".join("?" for _ in entry_ids)
    cursor = conn.execute(
        f"UPDATE entries SET status = 'archived' WHERE status = 'inbox' AND id IN ({placeholders})",
        entry_ids,
    )
    if cursor.rowcount != len(entry_ids):
        raise LLMError("候选文章已变更，请重新生成日报")


def _format_memory_text(memory: list[dict[str, Any]], tz: Any) -> str:
    if not memory:
        return "（尚无往期日报）"
    lines: list[str] = []
    budget = 12000
    for ed in memory:
        ed_date = format_local_date(ed["created_at"], tz, with_weekday=False)
        lines.append(
            f"[edition_id={ed['edition_id']}] 第 {ed['edition_no']} 期（{ed_date}）："
        )
        for it in ed["items"]:
            line = f"  - {it['title']}：{it['summary']}"
            budget -= len(line)
            if budget < 0:
                return "\n".join(lines)
            lines.append(line)
    return "\n".join(lines)


def _load_inbox(
    db: Database,
    *,
    now: datetime | None = None,
    lookback_hours: int = DAILY_LOOKBACK_HOURS,
) -> list[dict[str, Any]]:
    cutoff = _cutoff_iso(now, lookback_hours)
    with db.read() as conn:
        return [
            dict(row)
            for row in conn.execute(
                """
                SELECT e.id, e.feed_id, e.feed_title, e.url, e.raw_title, e.zh_title,
                       substr(e.plain_text, 1, 420) AS snippet, length(e.plain_text) AS chars,
                       e.fulltext_status, e.published_at, f.fetch_fulltext
                FROM entries e JOIN feeds f ON f.feed_id = e.feed_id
                WHERE e.status = 'inbox'
                  AND (datetime(e.published_at) IS NULL OR datetime(e.published_at) >= datetime(?))
                ORDER BY row_number() OVER (
                    PARTITION BY e.feed_id ORDER BY datetime(e.published_at) DESC, e.id DESC
                ), datetime(e.published_at) DESC, e.id DESC
                """,
                (cutoff,),
            )
        ]


def _selection_batches(rows: list[dict[str, Any]], size: int) -> Iterator[tuple[dict[str, Any], ...]]:
    by_feed: dict[int, list[int]] = {}
    for index, row in enumerate(rows):
        by_feed.setdefault(row["feed_id"], []).append(index)

    batches: list[list[int]] = []
    overflow: list[int] = []
    for indices in sorted(by_feed.values(), key=len, reverse=True):
        if len(indices) > size:
            overflow.extend(indices)
            continue
        for batch in batches:
            if len(batch) + len(indices) <= size:
                batch.extend(indices)
                break
        else:
            batches.append(indices)

    remaining = iter(sorted(overflow))
    for batch in batches:
        batch.extend(islice(remaining, size - len(batch)))
        yield tuple(rows[i] for i in sorted(batch))
    for batch in batched(remaining, size):
        yield tuple(rows[i] for i in batch)


def _complete_batch[T, R](
    batch: tuple[T, ...], complete: Callable[[tuple[T, ...], int], R], cap: int,
) -> list[R]:
    try:
        return [complete(batch, cap)]
    except LLMLengthError as exc:
        if len(batch) > 1:
            mid = len(batch) // 2
            return _complete_batch(batch[:mid], complete, cap) + _complete_batch(batch[mid:], complete, cap)
        if isinstance(exc, LLMContextLengthError) and cap > 120:
            return _complete_batch(batch, complete, cap // 2)
        raise


def _format_select_prompt(
    excludes_str: str,
    memory_text: str,
    pool_rows: tuple[dict[str, Any], ...],
    cap: int,
    tz: Any,
) -> str:
    lines: list[str] = []
    for row in pool_rows:
        snippet = _RE_MULTI_WS.sub(" ", row["snippet"]).strip()[:cap]
        meta = [f"#{int(row['id'])}", row["feed_title"] or "RSS"]
        meta.append(format_local_dt(row["published_at"], tz))
        meta.append(f"{row['chars']}字")
        title = (row["raw_title"] or "").strip()
        lines.append(f"[{' | '.join(meta)}] {title}\n{snippet}")
    return (
        f"过滤规则：{excludes_str}\n"
        f"读者已知记忆（往期日报）：\n{memory_text}\n\n"
        f"待编未汇报文章池（共 {len(pool_rows)} 篇）：\n" + "\n\n".join(lines)
    )


def _needs_reconcile(stories: list[PlannedStory], select_batches: int) -> bool:
    if len(stories) < 2:
        return False
    if select_batches > 1:
        return True
    if len(stories) < EDITION_RECONCILE_MIN_STORIES:
        return False
    theme_counts = Counter(story.theme.strip() or "其他" for story in stories)
    return len(theme_counts) > EDITION_MAX_THEMES or (
        len(theme_counts) > 1 and min(theme_counts.values()) < EDITION_MIN_THEME_STORIES
    )


def _format_reconcile_prompt(
    stories: list[PlannedStory],
    pool_by_id: dict[int, dict[str, Any]],
    cap: int,
) -> str:
    title_cap = max(40, cap // 2)
    blocks: list[str] = []
    for idx, st in enumerate(stories, 1):
        feeds = list(dict.fromkeys((pool_by_id[eid]["feed_title"] or "RSS") for eid in st.entry_ids))
        hdr = (
            f"[S{idx} | theme={st.theme} "
            f"| depth={st.depth} | priority={st.priority} | {'、'.join(feeds[:3])}]"
        )
        titles = [
            f"标题：{_RE_MULTI_WS.sub(' ', (pool_by_id[eid]['zh_title'] or pool_by_id[eid]['raw_title'] or '')).strip()[:title_cap]}"
            for eid in st.entry_ids[:3]
        ]
        if len(st.entry_ids) > 3:
            titles.append(f"其余 {len(st.entry_ids) - 3} 篇来源略")
        angle = _RE_MULTI_WS.sub(" ", st.working_angle).strip()
        if angle:
            detail = f"摘要：{angle[:cap]}"
        else:
            snippet = _RE_MULTI_WS.sub(" ", pool_by_id[st.entry_ids[0]]["snippet"] or "").strip()
            detail = f"摘要：{snippet[:cap]}" if snippet else ""
        parts = [hdr, *titles]
        if detail:
            parts.append(detail)
        blocks.append("\n".join(parts))
    return f"待归并候选选题（共 {len(stories)} 条，编号 S1..S{len(stories)}）：\n\n" + "\n\n".join(blocks)


def _apply_reconcile(
    stories: list[PlannedStory],
    reconciled: ReconciledPlanOutput,
) -> list[PlannedStory]:
    merged: list[PlannedStory] = []
    for group in reconciled.groups:
        theme = group.theme.strip()
        for item in group.stories:
            members = [stories[sid - 1] for sid in item.story_ids]
            entry_ids = list(dict.fromkeys(eid for m in members for eid in m.entry_ids))
            priority = item.priority if item.priority is not None else max(m.priority for m in members)
            depth = item.depth or ("deep" if any(m.depth == "deep" for m in members) else "pulse")
            prior_edition_id = next((m.prior_edition_id for m in members if m.prior_edition_id is not None), None)
            angle = item.working_angle.strip() or "；".join(
                dict.fromkeys(m.working_angle.strip() for m in members if m.working_angle.strip())
            )
            merged.append(
                PlannedStory(
                    theme=theme,
                    priority=priority,
                    depth=depth,
                    entry_ids=entry_ids,
                    prior_edition_id=prior_edition_id,
                    working_angle=angle,
                )
            )
    return merged


def _format_write_prompt(
    ref_memory_text: str,
    stories: tuple[PlannedStory, ...],
    pool_by_id: dict[int, dict[str, Any]],
    bodies: dict[int, str],
    cap: int,
    tz: Any,
) -> str:
    blocks: list[str] = []
    for idx, st in enumerate(stories, 1):
        hdr = f"=== 选题 {idx} [entry_ids={json_dumps(st.entry_ids)} | theme={st.theme} | depth={st.depth}"
        if st.prior_edition_id is not None:
            hdr += f" | prior_edition_id={st.prior_edition_id}"
        if st.working_angle:
            hdr += f" | angle={st.working_angle}"
        hdr += "] ==="
        art_blocks = []
        for eid in st.entry_ids:
            row = pool_by_id[eid]
            limit = cap if st.depth == "deep" else min(cap, 1500)
            body, truncated = prepare_analysis_text(bodies[eid], limit)
            published = format_local_dt(row["published_at"], tz)
            flag = " | 节选" if truncated else ""
            art_blocks.append(
                f"--- 文章 [entry_id={eid} | {row['feed_title'] or 'RSS'} | {published}{flag}] "
                f"{row['raw_title'].strip()} ---\n{body}"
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
    stop_event: threading.Event | None = None,
    on_progress: ProgressCallback | None = None,
    select_batch_size: int = EDITION_SELECT_BATCH,
    write_batch_size: int = EDITION_WRITE_BATCH,
    memory_editions: int = EDITION_MEMORY_COUNT,
    lookback_hours: int = DAILY_LOOKBACK_HOURS,
) -> dict[str, Any]:
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz = get_zoneinfo(config.edition.timezone)
    rows = _load_inbox(db, now=now_dt, lookback_hours=lookback_hours)
    if not rows:
        return {"status": "empty", "pool_count": 0, "edition": None}

    pool = {row["id"]: row for row in rows}
    memory = _load_reader_memory(db, memory_editions)
    memory_by_id = {m["edition_id"]: m for m in memory}
    memory_text = _format_memory_text(memory, tz)
    excludes = "、".join(config.editorial.excludes) or "无"
    reasons = {"ad"}
    if config.editorial.excludes:
        reasons.add("rule")
    if memory:
        reasons.add("repeat")

    select_prompt = prompts.get("editorial_select")

    def select(batch: tuple[dict[str, Any], ...], cap: int) -> EditorialPlanOutput:
        plan, _ = llm.complete_json(
            task_name="editorial_select",
            system_prompt=select_prompt.content,
            prompt_version=select_prompt.version,
            schema_cls=EditorialPlanOutput,
            user_prompt=_format_select_prompt(excludes, memory_text, batch, cap, tz),
            context={"allowed_ids": {r["id"] for r in batch}, "reasons": reasons},
        )
        return plan

    stories: list[PlannedStory] = []
    excluded: list[Exclusion] = []
    select_batches = 0
    if on_progress:
        on_progress("select", "整理稿件中")
    for batch in _selection_batches(rows, select_batch_size):
        select_batches += 1
        for plan in _complete_batch(batch, select, 420):
            stories.extend(plan.stories)
            excluded.extend(plan.excluded)

    archived_ids = [item.entry_id for item in excluded]
    accounted = {eid for story in stories for eid in story.entry_ids}.union(archived_ids)
    for eid in pool:
        if eid not in accounted:
            stories.append(PlannedStory(theme="简讯", entry_ids=[eid]))
    logger.info(
        "日报整理：收到 %d 篇，补入简讯 %d 篇，排除 %s",
        len(rows), len(pool) - len(accounted), dict(Counter(item.reason for item in excluded)),
    )
    if not stories:
        with db.transaction() as conn:
            _retire_entries(conn, archived_ids)
        return {"status": "no_signal", "pool_count": len(rows), "edition": None}

    if _needs_reconcile(stories, select_batches):
        if on_progress:
            on_progress("select", "归并选题中")
        reconcile_prompt = prompts.get("editorial_reconcile")
        cap = 180
        while True:
            try:
                reconciled, _ = llm.complete_json(
                    task_name="editorial_reconcile",
                    system_prompt=reconcile_prompt.content,
                    prompt_version=reconcile_prompt.version,
                    schema_cls=ReconciledPlanOutput,
                    user_prompt=_format_reconcile_prompt(stories, pool, cap),
                    context={"expected_count": len(stories), "strict_themes": True},
                )
                stories = _apply_reconcile(stories, reconciled)
                break
            except LLMContextLengthError:
                if cap <= 45:
                    logger.warning("全局归并上下文过长，沿用初选结果继续")
                    break
                cap //= 2
            except LLMLengthError:
                logger.warning("全局归并输出被截断，沿用初选结果继续")
                break

    stories.sort(key=lambda story: (story.depth == "deep", story.priority), reverse=True)
    for index, story in enumerate(stories):
        if index >= EDITION_DEEP_LIMIT:
            story.depth = "pulse"
        if story.prior_edition_id not in memory_by_id:
            story.prior_edition_id = None
    story_by_entry = {eid: story for story in stories for eid in story.entry_ids}
    fulltext_targets = [
        eid for eid in story_by_entry if pool[eid]["fetch_fulltext"]
        and pool[eid]["fulltext_status"] == "none" and pool[eid]["url"]
    ]
    if fulltext_targets:
        if on_progress:
            on_progress("write", "补充全文中")
        refresh_fulltexts(db, fulltext_targets, transport=fulltext_transport, stop_event=stop_event)

    write_prompt = prompts.get("editorial_write")

    def write(batch: tuple[PlannedStory, ...], cap: int) -> EditionOutput:
        ids = [eid for story in batch for eid in story.entry_ids]
        placeholders = ",".join("?" for _ in ids)
        with db.read() as conn:
            bodies = dict(conn.execute(f"SELECT id, plain_text FROM entries WHERE id IN ({placeholders})", ids))
        if len(bodies) != len(ids):
            raise LLMError("候选文章已变更，请重新生成日报")
        references = {story.prior_edition_id for story in batch if story.prior_edition_id}
        ref_text = _format_memory_text([memory_by_id[mid] for mid in sorted(references)], tz)
        draft, _ = llm.complete_json(
            task_name="editorial_write",
            system_prompt=write_prompt.content,
            prompt_version=write_prompt.version,
            schema_cls=EditionOutput,
            user_prompt=_format_write_prompt(ref_text, batch, pool, bodies, cap, tz),
            context={"stories": Counter(tuple(sorted(st.entry_ids)) for st in batch)},
        )
        return draft

    drafts = []
    if on_progress:
        on_progress("write", "撰写日报中")
    for batch in batched(stories, write_batch_size):
        drafts.extend(_complete_batch(batch, write, 6000))

    groups = _hydrate_and_rank(drafts, pool, story_by_entry, memory_by_id)
    return _commit_edition(
        db, drafts[0], groups,
        selected_entry_ids=set(story_by_entry),
        archived_ids=archived_ids,
        pool_count=len(rows),
        now_iso=now_dt.isoformat(timespec="seconds"),
        local_date_str=now_dt.astimezone(tz).date().isoformat(),
    )


def _hydrate_and_rank(
    drafts: list[EditionOutput], pool_by_id: dict[int, dict[str, Any]],
    story_by_entry: dict[int, PlannedStory], memory_by_id: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    by_theme: dict[str, list[dict[str, Any]]] = {}

    for grp in (group for draft in drafts for group in draft.groups):
        for it in grp.items:
            story = story_by_entry[it.entry_ids[0]]
            theme = (story.theme if story.theme and story.theme != "简讯" else "") or grp.theme or "本期动态"
            sources = []
            for eid in it.entry_ids:
                src_row = pool_by_id[eid]
                url = src_row["url"]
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
            sources.sort(key=lambda s: s.get("published_at") or "", reverse=True)
            feed_titles = list({src["feed_id"]: src["feed_title"] for src in sources}.values())
            item_title = it.title or sources[0]["title"]
            depth = story.depth
            prior_id = story.prior_edition_id
            prior_no = memory_by_id[prior_id]["edition_no"] if prior_id is not None else None
            facts = [fact.model_dump() for fact in it.facts if fact.claim]
            divergence = it.divergence
            if depth == "pulse" or (len(sources) < 2 and prior_id is None):
                divergence = ""
            item_dict = {
                "primary_entry_id": sources[0]["entry_id"],
                "depth": depth,
                "title": item_title,
                "summary": it.summary,
                "delta_note": it.delta_note if depth == "deep" and prior_id is not None else "",
                "prior_edition_id": prior_id,
                "prior_edition_no": prior_no,
                "signal_score": it.signal_score,
                "confidence_score": it.confidence_score,
                "facts": facts if depth == "deep" else [],
                "divergence": divergence,
                "feed_titles": feed_titles,
                "distinct_feed_count": len(feed_titles),
                "article_count": len(sources),
                "sources": sources,
            }
            by_theme.setdefault(theme, []).append(item_dict)

    def rank(item: dict[str, Any]) -> tuple[bool, int, int, int]:
        return (item["depth"] == "deep", item["signal_score"], item["distinct_feed_count"], item["confidence_score"])

    groups = []
    for theme, items in by_theme.items():
        items.sort(key=rank, reverse=True)
        groups.append({"theme": theme, "items": items})
    groups.sort(key=lambda group: rank(group["items"][0]), reverse=True)
    return groups


def _commit_edition(
    db: Database, written: EditionOutput, hydrated_groups: list[dict[str, Any]],
    *,
    selected_entry_ids: set[int],
    archived_ids: list[int],
    pool_count: int,
    now_iso: str,
    local_date_str: str,
) -> dict[str, Any]:
    edition_title = written.title
    edition_lead = written.lead
    items = [item for group in hydrated_groups for item in group["items"]]
    total_items = len(items)
    est_minutes = _estimate_reading_minutes(edition_lead, items)
    with db.transaction() as conn:
        max_row = conn.execute("SELECT COALESCE(MAX(edition_no), 0) AS m FROM editions").fetchone()
        edition_no = int(max_row["m"]) + 1
        snapshot: dict[str, Any] = {
            "edition_no": edition_no,
            "title": edition_title,
            "lead": edition_lead,
            "item_count": total_items,
            "estimated_minutes": est_minutes,
            "pool_count": pool_count,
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

        _retire_entries(conn, archived_ids)
        placeholders = ",".join("?" for _ in selected_entry_ids)
        cursor = conn.execute(
            f"UPDATE entries SET briefed_edition_id = ?, status = 'briefed' "
            f"WHERE status = 'inbox' AND id IN ({placeholders})",
            (edition_id, *selected_entry_ids),
        )
        if cursor.rowcount != len(selected_entry_ids):
            raise LLMError("候选文章已变更，请重新生成日报")

        body_text = " ".join(
            f"{it['title']} {it['summary']} {it['delta_note']}"
            for it in items
        )
        db.upsert_search_doc(
            conn,
            "edition",
            edition_id,
            f"第 {edition_no} 期 {edition_title}".strip(),
            f"{edition_lead} {body_text}".strip(),
            local_date_str,
        )

    return {"status": "ready", "pool_count": pool_count, "edition": snapshot}
