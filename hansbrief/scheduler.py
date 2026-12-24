from __future__ import annotations

import asyncio
import logging
import threading
import time as monotonic_time
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from hansbrief.actions import translate_entry_full
from hansbrief.config import CACHE_TTL_DAYS, AppConfig, get_zoneinfo, load_config
from hansbrief.db import Database
from hansbrief.edition import ProgressStep, count_unbriefed_entries, generate_edition
from hansbrief.llm import LLMClient, LLMError
from hansbrief.prompts import PromptLoader
from hansbrief.rss import FeedFetchError
from hansbrief.sync import sync_feeds

logger = logging.getLogger(__name__)

JobKind = Literal["sync", "edition"]


@dataclass(frozen=True)
class JobStatus:
    job: JobKind | Literal[""] = ""
    step: ProgressStep | Literal[""] = ""
    stage: str = ""
    last_error: str = ""
    last_result: str = ""

    @property
    def state(self) -> str:
        if not self.job:
            return "idle"
        return "syncing" if self.step == "sync" else "editing"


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
        self._edition_retry_after: float = 0.0
        self._edition_fail_count: int = 0
        self._status = JobStatus()
        self._translate_llm: LLMClient | None = None
        self._last_maint_check: datetime | None = None
        self.running = False

    def _get_config(self) -> AppConfig:
        return load_config(self.config_path)

    def _try_start(self, job: JobKind, *, sync_first: bool = False) -> bool:
        with self._status_lock:
            if self._stop_event.is_set() or self._status.job:
                return False
            if job == "sync" or sync_first:
                self._status = JobStatus(job=job, step="sync", stage="刷新订阅…")
            else:
                self._status = JobStatus(job=job, step="select", stage="整理稿件…")
            return True

    def _advance(self, step: ProgressStep, stage: str) -> None:
        with self._status_lock:
            self._status = JobStatus(job="edition", step=step, stage=stage)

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

    @property
    def job_status(self) -> JobStatus:
        with self._status_lock:
            return self._status

    def get_status(self, config: AppConfig) -> dict[str, Any]:
        st = self.job_status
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
            "job": st.job,
            "stage": st.stage,
            "step": st.step,
            "unbriefed_count": row["unbriefed_count"],
            "last_error": st.last_error,
            "last_result": st.last_result,
            "llm_ready": config.is_llm_ready(),
            "failed_feeds": row["failed_feeds"],
            "latest_edition_id": row["latest_id"],
            "latest_edition_no": row["latest_no"] or 0,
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
        tasks = [task for task in (self._runner_task, self._translate_task) if task]
        await asyncio.gather(*tasks, *self._active_jobs)
        if self._translate_llm:
            self._translate_llm.close()
            self._translate_llm = None

    def _get_translate_llm(self, config: AppConfig) -> LLMClient:
        if self._translate_llm and self._translate_llm.config.llm != config.llm:
            self._translate_llm.close()
            self._translate_llm = None
        if self._translate_llm is None:
            self._translate_llm = LLMClient(self.db, config, stop_event=self._thread_stop_event)
        return self._translate_llm

    def notify_translate(self, *, models_changed: bool = False) -> None:
        def wake() -> None:
            if models_changed:
                self._translate_retry_after.clear()
                self._edition_retry_after = 0.0
                self._edition_fail_count = 0
            self._translate_wakeup.set()

        if self._loop_ref and self._loop_ref.is_running():
            self._loop_ref.call_soon_threadsafe(wake)
        else:
            wake()

    async def _translate_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                while not self._stop_event.is_set():
                    if self.job_status.state == "editing":
                        break
                    config = self._get_config()
                    if not config.is_llm_ready("translate_content"):
                        break
                    _, article_workers = config.llm.translate_concurrency()
                    now_ts = monotonic_time.monotonic()
                    self._translate_retry_after = {
                        eid: until
                        for eid, until in self._translate_retry_after.items()
                        if until > now_ts
                    }
                    blocked = self._translate_retry_after
                    placeholders = ",".join("?" for _ in blocked)
                    skip = f"AND id NOT IN ({placeholders})" if blocked else ""
                    with self.db.read() as conn:
                        rows = conn.execute(
                            f"""
                            SELECT id FROM entries
                            WHERE language != 'zh' AND zh_full_translation = '' AND plain_text != ''
                              {skip}
                            ORDER BY published_at DESC, id DESC
                            LIMIT ?
                            """,
                            (*blocked, article_workers),
                        ).fetchall()
                    batch_ids = [int(r["id"]) for r in rows]
                    if not batch_ids:
                        break
                    llm = self._get_translate_llm(config)
                    results = await asyncio.gather(
                        *(asyncio.to_thread(translate_entry_full, self.db, config, llm, self.prompts, eid)
                          for eid in batch_ids),
                        return_exceptions=True,
                    )
                    if config.llm != self._get_config().llm:
                        continue
                    for eid, res in zip(batch_ids, results):
                        if isinstance(res, Exception):
                            logger.warning("Auto-translation failed for entry %s: %s", eid, res)
                        elif res.get("source") == "original_zh" or res.get("safe_translation_html"):
                            continue
                        self._translate_retry_after[eid] = monotonic_time.monotonic() + 600.0
            except Exception as exc:
                logger.exception("Auto-translator loop error: %s", exc)

            if self._stop_event.is_set():
                break
            self._translate_wakeup.clear()
            try:
                await asyncio.wait_for(self._translate_wakeup.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                pass

    def trigger_sync(self, *, force: bool = False) -> bool:
        if not self._try_start("sync"):
            return False
        job = asyncio.create_task(asyncio.to_thread(self._run_sync, force))
        self._active_jobs.add(job)
        job.add_done_callback(self._active_jobs.discard)
        return True

    def trigger_edition(self, *, sync_first: bool = True) -> bool:
        if not self._try_start("edition", sync_first=sync_first):
            return False
        self._edition_retry_after = 0.0
        self._edition_fail_count = 0
        job = asyncio.create_task(asyncio.to_thread(self._run_edition, sync_first))
        self._active_jobs.add(job)
        job.add_done_callback(self._active_jobs.discard)
        return True

    def _run_sync(self, force: bool) -> None:
        try:
            sync_feeds(self.db, force=force, stop_event=self._thread_stop_event)
            self._finish(last_result="synced")
            self.notify_translate()
        except Exception as exc:
            logger.exception("Background feed sync failed: %s", exc)
            msg = f"刷新失败：{str(exc)[:120]}" if isinstance(exc, (LLMError, FeedFetchError, ValueError)) else "刷新失败，请稍后重试"
            self._fail(last_error=msg, last_result="sync_error")

    def _run_edition(self, sync_first: bool) -> dict[str, Any]:
        if sync_first:
            try:
                sync_feeds(self.db, force=True, stop_event=self._thread_stop_event)
            except Exception as exc:
                logger.warning("Pre-edition sync failed, continuing with pool: %s", exc)

        if self._thread_stop_event.is_set():
            self._finish()
            return {"status": "cancelled"}
        if sync_first:
            self._advance("select", "整理稿件…")
        llm = None
        try:
            config = self._get_config()
            llm = LLMClient(self.db, config, stop_event=self._thread_stop_event)
            res = generate_edition(
                self.db,
                config,
                llm,
                self.prompts,
                stop_event=self._thread_stop_event,
                on_progress=self._advance,
            )
            self._finish(last_result=res["status"])
            self.notify_translate()
            return res
        except Exception as exc:
            logger.exception("Edition generation failed: %s", exc)
            msg = f"更新失败：{str(exc)[:160]}" if isinstance(exc, (LLMError, FeedFetchError, ValueError)) else "更新失败，请稍后重试"
            self._fail(last_error=msg, last_result="edition_error")
            return {"status": "error"}
        finally:
            if llm:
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
                if not self.job_status.job:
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
                    if due_feed and self._try_start("sync"):
                        await asyncio.to_thread(self._run_sync, False)

                    if self._stop_event.is_set():
                        break
                    config = self._get_config()
                    if (
                        not self.job_status.job
                        and config.is_llm_ready()
                        and monotonic_time.monotonic() >= self._edition_retry_after
                        and self._is_schedule_due(config, now_utc)
                        and count_unbriefed_entries(self.db) > 0
                        and self._try_start("edition")
                    ):
                        res = await asyncio.to_thread(self._run_edition, False)
                        if config.llm != self._get_config().llm:
                            continue
                        if res.get("status") == "error":
                            self._edition_fail_count += 1
                            delay = min(7200.0, 900.0 * (2 ** (self._edition_fail_count - 1)))
                            self._edition_retry_after = monotonic_time.monotonic() + delay
                        else:
                            self._edition_fail_count = 0
                            self._edition_retry_after = 0.0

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
