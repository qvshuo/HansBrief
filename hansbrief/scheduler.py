from __future__ import annotations

import asyncio
import logging
import threading
import time as monotonic_time
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from hansbrief.actions import translate_entry_full
from hansbrief.config import CACHE_TTL_DAYS, AppConfig, get_zoneinfo, load_config
from hansbrief.db import Database, utc_now_iso
from hansbrief.edition import ProgressStep, count_unbriefed_entries, generate_edition
from hansbrief.llm import LLMClient
from hansbrief.prompts import PromptLoader
from hansbrief.sync import sync_feeds

logger = logging.getLogger(__name__)

_STEP_INDEX: dict[str, int] = {
    "sync": 1,
    "select": 2,
    "write": 3,
}


@dataclass(frozen=True)
class JobStatus:
    state: str = "idle"
    step: str = ""
    step_index: int = 0
    step_total: int = 3
    stage: str = ""
    started_at: str = ""
    last_error: str = ""
    last_result: str = ""


class EditorialScheduler:
    def __init__(self, db: Database, config_path: Path, prompts: PromptLoader | None = None) -> None:
        self.db = db
        self.config_path = config_path
        self.prompts = prompts or PromptLoader()
        self._stop_event = asyncio.Event()
        self._translate_wakeup = asyncio.Event()
        self._thread_stop_event = threading.Event()
        self._loop_ref: asyncio.AbstractEventLoop | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._translate_task: asyncio.Task[None] | None = None
        self._active_jobs: set[asyncio.Task[None]] = set()
        self._status_lock = threading.Lock()
        self._translate_retry_after: dict[int, float] = {}
        self._status = JobStatus()
        self._translate_llm_lock = threading.Lock()
        self._translate_llm_state: tuple[tuple[str, str, str], LLMClient] | None = None
        self._last_maint_check: datetime | None = None
        self.running = False

    def _get_config(self) -> AppConfig:
        return load_config(self.config_path)

    def _try_start(self, *, state: str, step: ProgressStep, stage: str) -> bool:
        with self._status_lock:
            if self._status.state != "idle":
                return False
            self._status = JobStatus(
                state=state,
                step=step,
                step_index=_STEP_INDEX.get(step, 0),
                stage=stage,
                started_at=utc_now_iso(),
            )
            return True

    def _advance(self, *, state: str, step: ProgressStep, stage: str) -> None:
        with self._status_lock:
            self._status = JobStatus(
                state=state,
                step=step,
                step_index=_STEP_INDEX.get(step, 0),
                stage=stage,
                started_at=self._status.started_at or utc_now_iso(),
            )

    def _finish(self, *, last_result: str = "") -> None:
        with self._status_lock:
            self._status = JobStatus(last_result=last_result)

    def _fail(self, *, last_error: str, last_result: str = "error") -> None:
        with self._status_lock:
            self._status = JobStatus(last_error=last_error, last_result=last_result)

    def clear_error(self) -> None:
        with self._status_lock:
            if self._status.state == "idle" and self._status.last_error:
                self._status = JobStatus()

    def get_status(self, config: AppConfig) -> dict[str, Any]:
        with self._status_lock:
            st = self._status
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM feeds WHERE enabled = 1 AND consecutive_errors > 0) AS failed_feeds,
                    (SELECT COUNT(*) FROM entries WHERE status = 'inbox') AS unbriefed_count,
                    (SELECT id FROM editions ORDER BY edition_no DESC LIMIT 1) AS latest_id,
                    (SELECT edition_no FROM editions ORDER BY edition_no DESC LIMIT 1) AS latest_no
                """
            ).fetchone()
        return {
            "state": st.state,
            "stage": st.stage,
            "step": st.step,
            "step_index": st.step_index,
            "step_total": st.step_total,
            "started_at": st.started_at,
            "unbriefed_count": int(row["unbriefed_count"]) if row else 0,
            "last_error": st.last_error,
            "last_result": st.last_result,
            "llm_ready": config.is_llm_ready(),
            "failed_feeds": int(row["failed_feeds"]) if row else 0,
            "latest_edition_id": int(row["latest_id"]) if row and row["latest_id"] is not None else None,
            "latest_edition_no": int(row["latest_no"]) if row and row["latest_no"] is not None else 0,
        }

    async def start(self) -> None:
        self._stop_event.clear()
        self._translate_wakeup.clear()
        self._thread_stop_event.clear()
        self._loop_ref = asyncio.get_running_loop()
        self.running = True
        self._runner_task = asyncio.create_task(self._loop(), name="hansbrief-scheduler")
        self._translate_task = asyncio.create_task(
            self._translate_loop(), name="hansbrief-translator"
        )

    async def stop(self) -> None:
        self.running = False
        self._stop_event.set()
        self._translate_wakeup.set()
        self._thread_stop_event.set()
        for task in (self._runner_task, self._translate_task):
            if task:
                try:
                    await asyncio.wait_for(task, timeout=10.0)
                except asyncio.TimeoutError:
                    task.cancel()
        if self._active_jobs:
            await asyncio.gather(*self._active_jobs, return_exceptions=True)
        self._close_translate_llm()

    def _get_translate_llm(self, config: AppConfig) -> LLMClient:
        profile = config.llm.get_profile("translate_content")
        sig = (profile.base_url, profile.model, profile.resolve_api_key())
        with self._translate_llm_lock:
            if self._translate_llm_state is not None:
                old_sig, old_client = self._translate_llm_state
                if old_sig == sig:
                    old_client.config = config
                    return old_client
                old_client.close()
            client = LLMClient(self.db, config, stop_event=self._thread_stop_event)
            self._translate_llm_state = (sig, client)
            return client

    def _close_translate_llm(self) -> None:
        with self._translate_llm_lock:
            if self._translate_llm_state is not None:
                self._translate_llm_state[1].close()
                self._translate_llm_state = None

    def notify_translate(self) -> None:
        self._translate_retry_after.clear()
        loop = self._loop_ref
        if loop and loop.is_running():
            loop.call_soon_threadsafe(self._translate_wakeup.set)

    def _translate_one(self, entry_id: int, config: AppConfig, llm: LLMClient) -> dict[str, Any]:
        return translate_entry_full(self.db, config, llm, self.prompts, entry_id)

    async def _translate_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                while not self._stop_event.is_set():
                    with self._status_lock:
                        is_editing = self._status.state == "editing"
                    if is_editing:
                        break
                    config = self._get_config()
                    if not config.is_llm_ready("translate_content"):
                        break
                    _, article_workers = config.llm.translate_concurrency()
                    with self.db.read() as conn:
                        rows = conn.execute(
                            """
                            SELECT id FROM entries
                            WHERE language != 'zh' AND zh_full_translation = '' AND plain_text != ''
                            ORDER BY published_at DESC, id DESC
                            LIMIT 20
                            """
                        ).fetchall()
                    now_ts = monotonic_time.monotonic()
                    batch_ids = [
                        int(r["id"])
                        for r in rows
                        if self._translate_retry_after.get(int(r["id"]), 0.0) <= now_ts
                    ][:article_workers]
                    if not batch_ids:
                        break
                    llm = self._get_translate_llm(config)
                    if len(batch_ids) == 1:
                        target_id = batch_ids[0]
                        try:
                            res = await asyncio.to_thread(self._translate_one, target_id, config, llm)
                            if res.get("source") != "original_zh" and not res.get("safe_translation_html"):
                                self._translate_retry_after[target_id] = monotonic_time.monotonic() + 600.0
                            else:
                                self._translate_retry_after.pop(target_id, None)
                        except Exception as exc:
                            logger.warning("Auto-translation failed for entry %s: %s", target_id, exc)
                            self._translate_retry_after[target_id] = monotonic_time.monotonic() + 600.0
                    else:
                        results = await asyncio.gather(
                            *(asyncio.to_thread(self._translate_one, eid, config, llm) for eid in batch_ids),
                            return_exceptions=True,
                        )
                        for eid, res in zip(batch_ids, results):
                            if isinstance(res, Exception):
                                logger.warning("Auto-translation failed for entry %s: %s", eid, res)
                                self._translate_retry_after[eid] = monotonic_time.monotonic() + 600.0
                            elif res.get("source") != "original_zh" and not res.get("safe_translation_html"):
                                self._translate_retry_after[eid] = monotonic_time.monotonic() + 600.0
                            else:
                                self._translate_retry_after.pop(eid, None)
            except Exception as exc:
                logger.exception("Auto-translator loop error: %s", exc)

            self._translate_wakeup.clear()
            try:
                await asyncio.wait_for(self._translate_wakeup.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                pass

    def _is_busy(self) -> bool:
        with self._status_lock:
            return self._status.state != "idle"

    def trigger_sync(self, *, force: bool = False) -> bool:
        if not self._try_start(state="syncing", step="sync", stage="正在刷新订阅"):
            return False
        job = asyncio.create_task(asyncio.to_thread(self._run_sync_sync, force))
        self._active_jobs.add(job)
        job.add_done_callback(self._active_jobs.discard)
        return True

    def trigger_edition(self, *, sync_first: bool = True) -> bool:
        if not self._try_start(
            state="syncing" if sync_first else "editing",
            step="sync" if sync_first else "select",
            stage="正在刷新订阅" if sync_first else "正在准备更新",
        ):
            return False
        job = asyncio.create_task(asyncio.to_thread(self._run_edition_sync, sync_first))
        self._active_jobs.add(job)
        job.add_done_callback(self._active_jobs.discard)
        return True

    def _run_sync_sync(self, force: bool) -> None:
        try:
            sync_feeds(
                self.db,
                force=force,
                on_progress=lambda stage: self._advance(
                    state="syncing", step="sync", stage=stage
                ),
            )
            self._finish()
            self.notify_translate()
        except Exception as exc:
            logger.exception("Background feed sync failed: %s", exc)
            self._fail(last_error=f"刷新失败：{str(exc)[:120]}")

    def _run_edition_sync(self, sync_first: bool) -> dict[str, Any]:
        config = self._get_config()
        if sync_first:
            self._advance(state="syncing", step="sync", stage="正在刷新订阅")
            try:
                sync_feeds(
                    self.db,
                    force=True,
                    on_progress=lambda stage: self._advance(
                        state="syncing", step="sync", stage=stage
                    ),
                )
            except Exception as exc:
                logger.warning("Pre-edition sync failed, continuing with pool: %s", exc)

        self._advance(state="editing", step="select", stage="正在准备更新")
        llm = LLMClient(self.db, config, stop_event=self._thread_stop_event)
        try:
            res = generate_edition(
                self.db,
                config,
                llm,
                self.prompts,
                on_progress=lambda step, stage: self._advance(
                    state="editing", step=step, stage=stage
                ),
            )
            self._finish(last_result=res["status"])
            self.notify_translate()
            return res
        except Exception as exc:
            logger.exception("Edition generation failed: %s", exc)
            self._fail(last_error=f"更新失败：{str(exc)[:160]}")
            raise
        finally:
            llm.close()

    def _is_schedule_due(self, config: AppConfig, now_utc: datetime) -> bool:
        tz = get_zoneinfo(config.edition.timezone)
        now_local = now_utc.astimezone(tz)
        hh, mm = map(int, config.edition.schedule_time.split(":"))
        scheduled_local = datetime.combine(now_local.date(), time(hh, mm), tzinfo=tz)
        if now_local < scheduled_local:
            return False
        scheduled_utc_iso = scheduled_local.astimezone(timezone.utc).isoformat(timespec="seconds")
        with self.db.read() as conn:
            hit = conn.execute(
                "SELECT 1 FROM editions WHERE created_at >= ? LIMIT 1",
                (scheduled_utc_iso,),
            ).fetchone()
        return hit is None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if not self._is_busy():
                    config = self._get_config()
                    now_utc = datetime.now(timezone.utc)
                    now_iso = now_utc.isoformat(timespec="seconds")

                    with self.db.read() as conn:
                        due_feed = conn.execute(
                            """
                            SELECT 1 FROM feeds
                            WHERE enabled = 1 AND (next_check_at IS NULL OR next_check_at <= ?)
                            LIMIT 1
                            """,
                            (now_iso,),
                        ).fetchone()
                    if due_feed and self._try_start(
                        state="syncing", step="sync", stage="正在刷新订阅"
                    ):
                        await asyncio.to_thread(self._run_sync_sync, False)

                    if (
                        not self._is_busy()
                        and config.is_llm_ready()
                        and self._is_schedule_due(config, now_utc)
                        and count_unbriefed_entries(self.db) > 0
                        and self._try_start(
                            state="editing", step="select", stage="正在准备更新"
                        )
                    ):
                        try:
                            await asyncio.to_thread(self._run_edition_sync, False)
                        except Exception:
                            pass

                    if self._last_maint_check is None or (
                        now_utc - self._last_maint_check
                    ) >= timedelta(hours=24):
                        self._last_maint_check = now_utc
                        await asyncio.to_thread(
                            self.db.maintenance,
                            cache_ttl_days=CACHE_TTL_DAYS,
                        )
            except Exception as exc:
                logger.exception("Scheduler loop error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass
