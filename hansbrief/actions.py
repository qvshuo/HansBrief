from __future__ import annotations

import html
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from hansbrief.config import AppConfig
from hansbrief.db import Database, json_loads
from hansbrief.llm import LLMClient, LLMContextLengthError, LLMError
from hansbrief.prompts import PromptLoader
from hansbrief.text_utils import (
    detect_language,
    html_to_text,
    is_simplified_chinese_text,
    sanitize_html,
    split_html_blocks,
    split_into_chunks,
)

logger = logging.getLogger(__name__)


class ExcludeRuleOutput(BaseModel):
    rule: str


_EXCLUDE_PREFIX_RE = re.compile(r"^(?:屏蔽|过滤|不看|排除|禁止|忽略)[：:\s]*")
_EXCLUDE_TRAILING_RE = re.compile(r"[。，,；;！!、.\s]+$")
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_IMG_PLACEHOLDER_RE = re.compile(r"<img\b[^>]*hb-img\.local/(\d+)[^>]*>", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:html)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)
_VERBATIM_HEAD_RE = re.compile(r"^\s*<(?:pre|hr)\b", re.IGNORECASE)
_TRANSLATE_CHUNK_CHARS = 3200
_TRANSLATE_LOCK = threading.Lock()


@dataclass
class _InflightTranslation:
    event: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: BaseException | None = None


_TRANSLATE_INFLIGHT: dict[tuple[Path, int], _InflightTranslation] = {}


def is_entry_translating(db: Database, entry_id: int) -> bool:
    key = (db.path.resolve(), entry_id)
    with _TRANSLATE_LOCK:
        return key in _TRANSLATE_INFLIGHT


def get_translating_entry_ids(db: Database) -> set[int]:
    db_key = db.path.resolve()
    with _TRANSLATE_LOCK:
        return {eid for path, eid in _TRANSLATE_INFLIGHT if path == db_key}


def _clean_exclude_rule(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    cleaned = cleaned.strip("\"'「」『』《》“”‘’ ")
    cleaned = _EXCLUDE_PREFIX_RE.sub("", cleaned)
    cleaned = _EXCLUDE_TRAILING_RE.sub("", cleaned)
    cleaned = cleaned.strip("\"'「」『』《》“”‘’ ")
    return cleaned[:24].strip()


def _strip_code_fence(text: str) -> str:
    cleaned = (text or "").strip()
    m = _CODE_FENCE_RE.match(cleaned)
    return m.group(1).strip() if m else cleaned


def _clean_translated_title(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    cleaned = _strip_code_fence(cleaned)
    return cleaned.strip("\"'「」『』“”‘’ ").strip()


def _is_truncation_error(exc: Exception) -> bool:
    if isinstance(exc, LLMContextLengthError):
        return True
    if isinstance(exc, LLMError):
        low = str(exc).lower()
        return "finish_reason=length" in low or "truncated" in low or "截断" in str(exc)
    return False


def _is_verbatim_block(block: str) -> bool:
    if _VERBATIM_HEAD_RE.match(block):
        return True
    return not html_to_text(block).strip()


def _wrap_plain_paragraphs(plain_text: str) -> str:
    paras = [p.strip() for p in re.split(r"\n\s*\n", (plain_text or "").strip()) if p.strip()]
    return "".join(f"<p>{html.escape(p, quote=False).replace(chr(10), '<br />')}</p>" for p in paras)


def _protect_images(chunk_html: str) -> tuple[str, dict[str, str]]:
    mapping: dict[str, str] = {}

    def _repl(match: re.Match[str]) -> str:
        idx = str(len(mapping))
        mapping[idx] = match.group(0)
        return f'<img src="https://hb-img.local/{idx}" />'

    return _IMG_TAG_RE.sub(_repl, chunk_html), mapping


def _restore_images(translated_html: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return translated_html
    seen: set[str] = set()

    def _repl(match: re.Match[str]) -> str:
        idx = match.group(1)
        if idx in mapping:
            seen.add(idx)
            return mapping[idx]
        return match.group(0)

    restored = _IMG_PLACEHOLDER_RE.sub(_repl, translated_html)
    missing = [tag for idx, tag in mapping.items() if idx not in seen]
    if missing:
        restored = restored + "".join(f"<p>{tag}</p>" for tag in missing)
    return restored


def summarize_exclude_rule(
    db: Database,
    config: AppConfig,
    llm: LLMClient,
    prompts: PromptLoader,
    entry_id: int,
) -> dict[str, Any]:
    with db.read() as conn:
        row = conn.execute(
            "SELECT raw_title, zh_title, feed_title, plain_text, raw_meta_json FROM entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
    if not row:
        raise ValueError("找不到该文章")

    existing = "、".join(config.editorial.excludes) or "无"
    title = (row["zh_title"] or row["raw_title"] or "").strip()
    summary = (row["plain_text"] or "").strip()[:500]
    feed_title = (row["feed_title"] or "未知来源").strip()
    raw_tags = json_loads(row["raw_meta_json"], {}).get("tags") or []
    tags_str = "、".join(str(t).strip() for t in raw_tags[:8] if str(t).strip()) or "无"

    loaded = prompts.get("exclude_rule")
    user_prompt = (
        f"已有过滤规则：{existing}\n\n"
        f"来源：{feed_title}\n"
        f"标题：{title}\n"
        f"标签：{tags_str}\n"
        f"摘要：{summary}"
    )
    result, cached = llm.complete_json(
        task_name="exclude_rule",
        system_prompt=loaded.content,
        user_prompt=user_prompt,
        prompt_version=loaded.version,
        schema_cls=ExcludeRuleOutput,
        cache_hint=f"entry:{entry_id}",
    )
    rule = _clean_exclude_rule(result.rule)
    if not rule:
        raise LLMError("暂时无法提炼过滤规则，请稍后重试")
    return {"rule": rule, "cached": cached}


def _translate_html_blocks(
    llm: LLMClient,
    system_prompt: str,
    prompt_version: str,
    blocks: list[str],
    cache_prefix: str,
) -> str:
    joined = "\n".join(blocks)
    protected, img_map = _protect_images(joined)
    try:
        raw_out, _ = llm.complete_text(
            task_name="translate_content",
            system_prompt=system_prompt,
            user_prompt=protected,
            prompt_version=prompt_version,
            cache_hint=cache_prefix,
        )
        cleaned = _strip_code_fence(raw_out)
        return _restore_images(cleaned, img_map)
    except Exception as exc:
        if not _is_truncation_error(exc):
            raise
        if len(blocks) > 1:
            mid = len(blocks) // 2
            left = _translate_html_blocks(
                llm, system_prompt, prompt_version, blocks[:mid], f"{cache_prefix}:L"
            )
            right = _translate_html_blocks(
                llm, system_prompt, prompt_version, blocks[mid:], f"{cache_prefix}:R"
            )
            return f"{left}\n{right}"
        plain = html_to_text(joined)
        if not plain:
            return joined
        sub_chunks = split_into_chunks(plain, chunk_size=max(800, len(plain) // 2))
        parts: list[str] = []
        for idx, sub in enumerate(sub_chunks):
            out, _ = llm.complete_text(
                task_name="translate_content",
                system_prompt=system_prompt,
                user_prompt=_wrap_plain_paragraphs(sub),
                prompt_version=prompt_version,
                cache_hint=f"{cache_prefix}:p{idx}",
            )
            parts.append(_strip_code_fence(out))
        return _restore_images("\n".join(parts), img_map)


def translate_entry_full(
    db: Database,
    _config: AppConfig,
    llm: LLMClient,
    prompts: PromptLoader,
    entry_id: int,
) -> dict[str, Any]:
    key = (db.path.resolve(), entry_id)
    owner = False
    with _TRANSLATE_LOCK:
        flight = _TRANSLATE_INFLIGHT.get(key)
        if flight is None:
            flight = _InflightTranslation()
            _TRANSLATE_INFLIGHT[key] = flight
            owner = True
    if not owner:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        return dict(flight.result or {})
    try:
        res = _translate_entry_full_impl(db, _config, llm, prompts, entry_id)
        flight.result = res
        return dict(res)
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _TRANSLATE_LOCK:
            if _TRANSLATE_INFLIGHT.get(key) is flight:
                del _TRANSLATE_INFLIGHT[key]
        flight.event.set()


def _translate_entry_full_impl(
    db: Database,
    _config: AppConfig,
    llm: LLMClient,
    prompts: PromptLoader,
    entry_id: int,
) -> dict[str, Any]:
    with db.read() as conn:
        entry = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry:
        raise ValueError("找不到该文章")

    raw_title = (entry["raw_title"] or "").strip()
    existing_zh_title = (entry["zh_title"] or "").strip()
    entry_url = (entry["url"] or "").strip()
    safe_source = sanitize_html(entry["raw_content_html"] or "", base_url=entry_url)
    plain_text = (entry["plain_text"] or html_to_text(safe_source)).strip()
    if not safe_source and plain_text:
        safe_source = _wrap_plain_paragraphs(plain_text)

    if detect_language(raw_title, plain_text) == "zh":
        if entry["language"] != "zh":
            with db.transaction() as conn:
                conn.execute("UPDATE entries SET language = 'zh' WHERE id = ?", (entry_id,))
        return {
            "entry_id": entry_id,
            "translation": safe_source,
            "safe_translation_html": safe_source,
            "zh_title": existing_zh_title or raw_title,
            "source": "original_zh",
            "cached": True,
        }

    if entry["zh_full_translation"]:
        cached_html = sanitize_html(entry["zh_full_translation"], base_url=entry_url)
        return {
            "entry_id": entry_id,
            "translation": cached_html,
            "safe_translation_html": cached_html,
            "zh_title": existing_zh_title,
            "source": "cached",
            "cached": True,
        }

    chunk_workers, _ = _config.llm.translate_concurrency()
    need_title = bool(
        raw_title
        and not is_simplified_chinese_text(raw_title, is_title=True)
        and (not existing_zh_title or existing_zh_title == raw_title)
    )

    content_prompt = prompts.get("translate_content")
    blocks = split_html_blocks(safe_source)
    if not blocks and safe_source:
        blocks = [safe_source]

    slots: list[str] = []
    batches: list[tuple[int, int, list[str]]] = []
    batch: list[str] = []
    batch_len = 0
    batch_idx = 0

    def _flush_batch() -> None:
        nonlocal batch, batch_len, batch_idx
        if not batch:
            return
        slot_idx = len(slots)
        slots.append("")
        batches.append((slot_idx, batch_idx, list(batch)))
        batch = []
        batch_len = 0
        batch_idx += 1

    for block in blocks:
        if _is_verbatim_block(block):
            _flush_batch()
            slots.append(block)
            continue
        protected_len = len(_IMG_TAG_RE.sub('<img src="https://hb-img.local/0" />', block))
        if batch and batch_len + protected_len > _TRANSLATE_CHUNK_CHARS:
            _flush_batch()
        batch.append(block)
        batch_len += protected_len
    _flush_batch()

    def _do_title() -> str:
        title_prompt = prompts.get("translate_title")
        try:
            title_out, _ = llm.complete_text(
                task_name="translate_title",
                system_prompt=title_prompt.content,
                user_prompt=raw_title,
                prompt_version=title_prompt.version,
                cache_hint=f"title:{entry_id}",
            )
            return _clean_translated_title(title_out) or existing_zh_title
        except Exception as exc:
            logger.warning("Title translation failed for entry %s: %s", entry_id, exc)
            return existing_zh_title

    def _do_batch(b_idx: int, b_blocks: list[str]) -> str:
        return _translate_html_blocks(
            llm,
            content_prompt.content,
            content_prompt.version,
            b_blocks,
            f"entry:{entry_id}:b{b_idx}",
        )

    final_zh_title = existing_zh_title
    total_tasks = len(batches) + (1 if need_title else 0)
    if chunk_workers > 1 and total_tasks > 1:
        with ThreadPoolExecutor(max_workers=min(chunk_workers, total_tasks)) as pool:
            title_fut = pool.submit(_do_title) if need_title else None
            batch_futs = [(slot_idx, pool.submit(_do_batch, b_idx, b_blocks)) for slot_idx, b_idx, b_blocks in batches]
            if title_fut is not None:
                final_zh_title = title_fut.result()
            for slot_idx, fut in batch_futs:
                slots[slot_idx] = fut.result()
    else:
        if need_title:
            final_zh_title = _do_title()
        for slot_idx, b_idx, b_blocks in batches:
            slots[slot_idx] = _do_batch(b_idx, b_blocks)

    full_html = sanitize_html("\n".join(p for p in slots if p.strip()), base_url=entry_url)
    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE entries
            SET zh_full_translation = ?,
                zh_title = ?
            WHERE id = ?
            """,
            (full_html, final_zh_title, entry_id),
        )
        db.index_entry(
            conn,
            entry_id,
            raw_title=entry["raw_title"],
            zh_title=final_zh_title,
            plain_text=entry["plain_text"],
            feed_title=entry["feed_title"],
            author=entry["author"],
        )

    return {
        "entry_id": entry_id,
        "translation": full_html,
        "safe_translation_html": full_html,
        "zh_title": final_zh_title,
        "source": "llm",
        "cached": False,
    }
