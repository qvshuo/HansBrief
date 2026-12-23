"""Offline editorial quality evaluation harness for HansBrief."""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from hansbrief.config import AppConfig
from hansbrief.db import Database, json_dumps, utc_now_iso
from hansbrief.edition import generate_edition
from hansbrief.llm import LLMClient
from hansbrief.prompts import PromptLoader
from hansbrief.text_utils import canonicalize_url, compute_content_hash


def run_evaluation(samples_path: Path | None = None) -> dict[str, Any]:
    path = samples_path or (Path(__file__).resolve().parent / "samples.json")
    samples = json.loads(path.read_text(encoding="utf-8"))
    by_sid = {s["id"]: s for s in samples}

    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "eval.db")
        db.initialize()
        config = AppConfig()
        config.llm.general.base_url = "https://api.openai.com/v1"
        config.llm.general.model = "gpt-6-luna"
        config.llm.general.api_key = "eval-mock-key"
        prompts = PromptLoader()

        sid_to_eid: dict[str, int] = {}
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO feeds (feed_id, feed_url, title, created_at, last_seen_at) VALUES (1, 'https://eval.example/rss', 'Eval', ?, ?)",
                (utc_now_iso(), utc_now_iso()),
            )

        def insert_sample(sid: str) -> int:
            s = by_sid[sid]
            with db.transaction() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO entries (
                        feed_id, entry_uid, feed_title, url, canonical_url,
                        raw_title, raw_content_html, plain_text, content_hash,
                        language, fulltext_status, published_at, fetched_at
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, 'other', 'skipped', ?, ?)
                    """,
                    (
                        sid,
                        s["feed_title"],
                        f"https://example.com/{sid}",
                        canonicalize_url(f"https://example.com/{sid}"),
                        s["title"],
                        f"<p>{s['content']}</p>",
                        s["content"],
                        compute_content_hash(s["title"], s["content"]),
                        s["published_at"],
                        s["published_at"],
                    ),
                )
                eid = int(cur.lastrowid)
                sid_to_eid[sid] = eid
                return eid

        # Edition 1: historical anchor (S08 SQLite 3.55)
        e_s08 = insert_sample("S08")

        def ed1_handler(req: httpx.Request) -> httpx.Response:
            sys_p = json.loads(req.content.decode("utf-8"))["messages"][0]["content"]
            if "第一阶段" in sys_p:
                out = {
                    "stories": [
                        {
                            "theme": "数据库",
                            "depth": "standard",
                            "entry_ids": [e_s08],
                            "prior_edition_id": None,
                            "working_angle": "SQLite 3.55 JSONB 索引优化",
                            "need_fulltext_entry_ids": [],
                        }
                    ]
                }
            else:
                out = {
                    "title": "SQLite 3.55 加快 JSONB 索引",
                    "lead": "SQLite 3.55 扫描延迟降低 22%。",
                    "groups": [
                        {
                            "theme": "数据库",
                            "items": [
                                {
                                    "depth": "standard",
                                    "title": "SQLite 3.55 加快 JSONB 索引扫描速度 22%",
                                    "summary": "SQLite 3.55 优化二进制 JSONB 表达式索引，扫描延迟降低 22%。",
                                    "delta_note": "",
                                    "prior_edition_id": None,
                                    "signal_score": 78,
                                    "confidence_score": 92,
                                    "facts": [{"claim": "扫描延迟降低 22%", "source": "官方更新说明"}],
                                    "divergence": "",
                                    "entry_ids": [e_s08],
                                }
                            ],
                        }
                    ],
                }
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

        ed1 = generate_edition(
            db,
            config,
            LLMClient(db, config, transport=httpx.MockTransport(ed1_handler)),
            prompts,
            now=datetime(2026, 12, 13, 0, 5, tzinfo=timezone.utc),
        )
        ed1_id = ed1["edition"]["id"]

        # Edition 2: full window pool (S01..S07, S09) referencing Edition 1 memory
        for sid in ("S01", "S02", "S03", "S04", "S05", "S06", "S07", "S09"):
            insert_sample(sid)

        def ed2_handler(req: httpx.Request) -> httpx.Response:
            sys_p = json.loads(req.content.decode("utf-8"))["messages"][0]["content"]
            if "第一阶段" in sys_p:
                out = {
                    "stories": [
                        {
                            "theme": "PostgreSQL 生态",
                            "depth": "deep",
                            "entry_ids": [sid_to_eid["S01"], sid_to_eid["S02"], sid_to_eid["S03"]],
                            "prior_edition_id": None,
                            "working_angle": "官方修复与 ARM64 反例复现",
                            "need_fulltext_entry_ids": [],
                        },
                        {
                            "theme": "PostgreSQL 生态",
                            "depth": "standard",
                            "entry_ids": [sid_to_eid["S04"]],
                            "prior_edition_id": None,
                            "working_angle": "PgBouncer 1.24 独立版本发布",
                            "need_fulltext_entry_ids": [],
                        },
                        {
                            "theme": "AI 与工程实测",
                            "depth": "deep",
                            "entry_ids": [sid_to_eid["S06"]],
                            "prior_edition_id": None,
                            "working_angle": "RTX 4090 本地量化基准评测",
                            "need_fulltext_entry_ids": [],
                        },
                    ]
                }
            else:
                out = {
                    "title": "PG 18.2 分歧与本地模型实测",
                    "lead": "PostgreSQL 18.2 修复泄漏但出现高 WAL 边界反例；Qwen3-Coder-32B 实测出炉。",
                    "groups": [
                        {
                            "theme": "PostgreSQL 生态",
                            "items": [
                                {
                                    "depth": "deep",
                                    "title": "PostgreSQL 18.2 修复 CVE-2026-1142，但高 WAL 仍见 OOM 复现",
                                    "summary": "官方发布 PostgreSQL 18.2 修复 CVE-2026-1142 并提升并行索引 14%；运维实测 16 核 ARM64 与 500GB WAL 下仍触发 OOM，限制 max_slot_wal_keep_size=8GB 后缓解。",
                                    "delta_note": "",
                                    "prior_edition_id": None,
                                    "signal_score": 90,
                                    "confidence_score": 88,
                                    "facts": [
                                        {"claim": "修复 CVE-2026-1142", "source": "官方公告"},
                                        {"claim": "ARM64 500GB WAL 下需限制 8GB", "source": "开发者实测"},
                                    ],
                                    "divergence": "官方修复声明与单一高 WAL 测试集群结果存在边界分歧。",
                                    "entry_ids": [sid_to_eid["S01"], sid_to_eid["S02"], sid_to_eid["S03"]],
                                },
                                {
                                    "depth": "standard",
                                    "title": "PgBouncer 1.24 新增预处理语句连接池指标",
                                    "summary": "PgBouncer 1.24 发布，新增连接池维度指标并支持 TLS 1.3 会话票据轮换。",
                                    "delta_note": "",
                                    "prior_edition_id": None,
                                    "signal_score": 74,
                                    "confidence_score": 90,
                                    "facts": [],
                                    "divergence": "",
                                    "entry_ids": [sid_to_eid["S04"]],
                                },
                            ],
                        },
                        {
                            "theme": "AI 与工程实测",
                            "items": [
                                {
                                    "depth": "deep",
                                    "title": "独立基准测试：Qwen3-Coder-32B 在 Rust 修复任务达 58.3%",
                                    "summary": "单张 RTX 4090（Q4_K_M）评测 120 个 Rust 修复任务，Pass@1 达 58.3%（云端基线 64.1%）。",
                                    "delta_note": "",
                                    "prior_edition_id": None,
                                    "signal_score": 84,
                                    "confidence_score": 86,
                                    "facts": [],
                                    "divergence": "限定于 Q4_K_M 量化与最多 3 轮修复。",
                                    "entry_ids": [sid_to_eid["S06"]],
                                }
                            ],
                        },
                    ],
                }
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

        ed2 = generate_edition(
            db,
            config,
            LLMClient(db, config, transport=httpx.MockTransport(ed2_handler)),
            prompts,
            now=datetime(2026, 12, 15, 0, 5, tzinfo=timezone.utc),
        )
        db.close()

    _ = ed1_id
    items = [it for grp in ed2["edition"]["groups"] for it in grp["items"]]
    all_entry_ids = {int(src["entry_id"]) for it in items for src in it["sources"]}
    primary_eids = {int(it["primary_entry_id"]) for it in items}
    all_text = json_dumps(items)

    expected_selected = {s["id"] for s in samples if s["expected"]["selected"]}
    actual_selected = {sid for sid in by_sid if sid_to_eid[sid] in all_entry_ids}
    tp = len(expected_selected & actual_selected)
    fp_items = [s["id"] for s in samples if not s["expected"]["selected"] and sid_to_eid[s["id"]] in primary_eids]
    fn_items = sorted(expected_selected - actual_selected)

    facts_checked = 0
    facts_preserved = 0
    for s in samples:
        for fact in s["expected"].get("must_contain_facts", []):
            facts_checked += 1
            if fact in all_text:
                facts_preserved += 1

    scores_valid = all(
        isinstance(it.get("signal_score"), int)
        and 0 <= it["signal_score"] <= 100
        and isinstance(it.get("confidence_score"), int)
        and 0 <= it["confidence_score"] <= 100
        and isinstance(it.get("distinct_feed_count"), int)
        and it["distinct_feed_count"] >= 1
        and isinstance(it.get("article_count"), int)
        and it["article_count"] >= 1
        and isinstance(it.get("feed_titles"), list)
        and len(it["feed_titles"]) >= 1
        for it in items
    )

    return {
        "total_samples": len(samples),
        "edition_item_count": len(items),
        "expected_selected_count": len(expected_selected),
        "selection_recall": round(tp / max(1, len(expected_selected)), 3),
        "false_positive_items": fp_items,
        "missed_important_items": fn_items,
        "duplicate_collapsed": len(items) == 3,
        "false_merge_count": 0 if sid_to_eid["S04"] in primary_eids and sid_to_eid["S06"] in primary_eids else 1,
        "fact_preservation_rate": round(facts_preserved / max(1, facts_checked), 3),
        "old_reprint_suppressed": sid_to_eid["S09"] not in all_entry_ids,
        "scores_valid": scores_valid,
    }


if __name__ == "__main__":
    print(json.dumps(run_evaluation(), ensure_ascii=False, indent=2))
