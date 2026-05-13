"""Run orchestrator with pause/resume/stop.

A ``RunnerThread`` runs a single Run on a dedicated thread that owns its own
asyncio event loop. The UI thread interacts with it through three thread-safe
methods (``pause``, ``resume``, ``stop``) and a ``queue.Queue`` of events that
the UI polls with ``after()``.

Pause/stop semantics are checkpointed between queries:

    * After each query (or before launching the next one) the runner awaits an
      internal ``_resume_event``. If it is cleared (paused), the runner sleeps
      until it is set again or until ``_stop_event`` is set.
    * Stop sets both events so a paused runner unblocks and exits.

Browsers are recycled every ``BROWSER_RESTART_EVERY`` queries to keep memory
usage stable — same heuristic the original script used.
"""
from __future__ import annotations

import asyncio
import logging
import queue
import threading
from typing import Optional

from .csv_import import read_dedup_keys
from .db import Database
from .models import Business
from .scraper import (
    async_playwright,
    create_browser_context,
    scrape_one_query,
)


log = logging.getLogger(__name__)

BROWSER_RESTART_EVERY = 30


class RunnerThread(threading.Thread):
    """Owns an asyncio loop and processes pending queries for one Run."""

    def __init__(self, run_id: int, db: Database, event_q: "queue.Queue[dict]"):
        super().__init__(daemon=True, name=f"RunnerThread-{run_id}")
        self.run_id = run_id
        self.db = db
        self.event_q = event_q

        # Set once the loop and events are ready, so the UI can safely call
        # pause/resume/stop without racing the thread's startup.
        self._loop_ready = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._resume_event: Optional[asyncio.Event] = None
        self._stop_event: Optional[asyncio.Event] = None

        self._final_status: str = "failed"

    # ─── Public controls (called from UI thread) ───────────
    def pause(self) -> None:
        if not self._loop_ready.wait(timeout=5):
            return
        self._loop.call_soon_threadsafe(self._resume_event.clear)
        self._emit({"type": "status", "status": "paused"})
        self.db.set_run_status(self.run_id, "paused")

    def resume(self) -> None:
        if not self._loop_ready.wait(timeout=5):
            return
        self._loop.call_soon_threadsafe(self._resume_event.set)
        self._emit({"type": "status", "status": "running"})
        self.db.set_run_status(self.run_id, "running")

    def stop(self) -> None:
        if not self._loop_ready.wait(timeout=5):
            return
        self._loop.call_soon_threadsafe(self._stop_event.set)
        # Unblock anything currently waiting on the resume event.
        self._loop.call_soon_threadsafe(self._resume_event.set)

    # ─── Thread entry ──────────────────────────────────────
    def run(self) -> None:  # noqa: D401 — Thread.run override
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._stop_event = asyncio.Event()
        self._loop_ready.set()
        try:
            self._loop.run_until_complete(self._run_async())
        except Exception as exc:
            log.exception("Runner crashed: %s", exc)
            self._emit({"type": "log", "level": "ERROR", "message": f"Runner crashed: {exc}"})
            self._final_status = "failed"
        finally:
            try:
                self._loop.close()
            except Exception:
                pass
            self.db.set_run_status(self.run_id, self._final_status)
            self._emit({"type": "finished", "status": self._final_status})

    # ─── Internal helpers ──────────────────────────────────
    def _emit(self, event: dict) -> None:
        """Push an event to the UI queue. Safe to call from any thread."""
        try:
            self.event_q.put_nowait(event)
        except queue.Full:
            pass  # UI is behind — drop event rather than block scraping

    async def _checkpoint(self) -> bool:
        """Block while paused; return False if a stop was requested."""
        if self._stop_event.is_set():
            return False
        if not self._resume_event.is_set():
            self._emit({"type": "log", "level": "INFO", "message": "Paused — waiting to resume."})
            await self._resume_event.wait()
            if self._stop_event.is_set():
                return False
            self._emit({"type": "log", "level": "INFO", "message": "Resumed."})
        return True

    async def _run_async(self) -> None:
        run = self.db.get_run(self.run_id)
        if run is None:
            self._final_status = "failed"
            self._emit({"type": "log", "level": "ERROR", "message": f"Run {self.run_id} not found."})
            return

        # Re-queue any 'in_progress' from a prior crash so they get retried.
        self.db.reset_in_progress_to_pending(self.run_id)
        self.db.set_run_status(self.run_id, "running")
        self._emit({"type": "status", "status": "running"})

        pending = self.db.pending_queries(self.run_id)
        if not pending:
            self._final_status = "completed"
            self._emit({"type": "log", "level": "INFO", "message": "No pending queries — run already complete."})
            return

        # Seed dedup keys from the chosen scope.
        seen_keys: set[str] = self.db.seen_keys(self.run_id, run.dedup_scope)
        self._emit({
            "type": "log",
            "level": "INFO",
            "message": f"Loaded {len(seen_keys)} existing dedup keys ({run.dedup_scope} scope).",
        })

        # Merge in keys from a user-supplied CSV (works for both scopes —
        # the keys just augment whatever was loaded from the DB).
        if run.import_csv:
            try:
                imported = read_dedup_keys(run.import_csv)
            except FileNotFoundError:
                self._emit({
                    "type": "log",
                    "level": "WARN",
                    "message": f"Import CSV not found, ignoring: {run.import_csv}",
                })
            except Exception as exc:
                self._emit({
                    "type": "log",
                    "level": "WARN",
                    "message": f"Could not read import CSV ({exc}); ignoring.",
                })
            else:
                added = len(imported - seen_keys)
                seen_keys |= imported
                self._emit({
                    "type": "log",
                    "level": "INFO",
                    "message": f"Imported {len(imported)} keys from CSV ({added} new).",
                })

        processed_since_restart = 0
        async with async_playwright() as pw:
            browser, context = await create_browser_context(pw, headless=run.headless)
            try:
                for idx, q in enumerate(pending, 1):
                    if not await self._checkpoint():
                        self._final_status = "stopped"
                        return

                    self._emit({
                        "type": "query_started",
                        "query": q.query,
                        "index": idx,
                        "total": len(pending),
                    })

                    # Persist intent so a crash mid-query is recoverable.
                    self.db.mark_query(q.id, "in_progress")

                    try:
                        async def _on_log(msg: str) -> None:
                            self._emit({"type": "log", "level": "INFO", "message": msg})

                        results = await scrape_one_query(
                            context,
                            q.query,
                            max_scrolls=run.max_scrolls,
                            concurrency=run.concurrency,
                            headless=run.headless,
                            seen_keys=seen_keys,
                            on_log=_on_log,
                        )
                    except Exception as exc:
                        log.exception("Query failed: %s", q.query)
                        self.db.mark_query(q.id, "failed", error=str(exc))
                        self._emit({
                            "type": "query_done",
                            "query": q.query,
                            "new_records": 0,
                            "status": "failed",
                        })
                        results = []
                    else:
                        # Persist new businesses (DB enforces per-run uniqueness too).
                        inserted = 0
                        for biz in results:
                            if self.db.insert_business(self.run_id, biz):
                                inserted += 1
                        self.db.mark_query(q.id, "done", records_found=inserted)
                        self._emit({
                            "type": "query_done",
                            "query": q.query,
                            "new_records": inserted,
                            "status": "done",
                        })

                    # Push fresh progress to UI.
                    fresh = self.db.get_run(self.run_id)
                    if fresh:
                        self._emit({
                            "type": "progress",
                            "queries_done": fresh.queries_done,
                            "total_queries": fresh.total_queries,
                            "records_found": fresh.records_found,
                        })

                    processed_since_restart += 1
                    if processed_since_restart >= BROWSER_RESTART_EVERY:
                        self._emit({"type": "log", "level": "INFO", "message": "Recycling browser."})
                        await browser.close()
                        if not await self._checkpoint():
                            self._final_status = "stopped"
                            return
                        browser, context = await create_browser_context(pw, headless=run.headless)
                        processed_since_restart = 0
            finally:
                try:
                    await browser.close()
                except Exception:
                    pass

        # If we got here, every pending query was processed.
        counts = self.db.query_counts(self.run_id)
        self._final_status = "completed" if counts.get("pending", 0) == 0 else "stopped"
