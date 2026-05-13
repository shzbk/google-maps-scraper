"""SQLite persistence layer for runs, queries and scraped businesses.

The DB owns all state needed to pause/resume a scraping session:
    * runs       — one row per session (config + status + counters)
    * queries    — one row per (run, keyword × area); status drives resume
    * businesses — one row per scraped business; (run_id, dedup_key) unique

A connection is opened on demand per public method so the module is safe to
call from either the UI thread or the runner thread without sharing handles.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator, List, Optional

from .models import Business, QueryRow, Run


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL,
    status          TEXT    NOT NULL,
    keywords_json   TEXT    NOT NULL,
    areas_json      TEXT    NOT NULL,
    max_scrolls     INTEGER NOT NULL,
    concurrency     INTEGER NOT NULL,
    headless        INTEGER NOT NULL,
    dedup_scope     TEXT    NOT NULL,
    output_csv      TEXT    NOT NULL DEFAULT '',
    import_csv      TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    started_at      TEXT,
    finished_at     TEXT,
    total_queries   INTEGER NOT NULL DEFAULT 0,
    queries_done    INTEGER NOT NULL DEFAULT 0,
    records_found   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS queries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL,
    query           TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'pending',
    records_found   INTEGER NOT NULL DEFAULT 0,
    error           TEXT    NOT NULL DEFAULT '',
    UNIQUE(run_id, query),
    FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_queries_run_status ON queries(run_id, status);

CREATE TABLE IF NOT EXISTS businesses (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL,
    dedup_key       TEXT    NOT NULL,
    name            TEXT    NOT NULL,
    address         TEXT    NOT NULL DEFAULT '',
    phone           TEXT    NOT NULL DEFAULT '',
    rating          TEXT    NOT NULL DEFAULT '',
    reviews         TEXT    NOT NULL DEFAULT '',
    website         TEXT    NOT NULL DEFAULT '',
    category        TEXT    NOT NULL DEFAULT '',
    url             TEXT    NOT NULL DEFAULT '',
    search_query    TEXT    NOT NULL DEFAULT '',
    scraped_at      TEXT    NOT NULL,
    UNIQUE(run_id, dedup_key),
    FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_biz_dedup ON businesses(dedup_key);
CREATE INDEX IF NOT EXISTS idx_biz_run ON businesses(run_id);
"""


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


class Database:
    """Thin SQLite repo. One instance per app; threads share via short-lived connections."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        # A lock protects writes — SQLite allows concurrent reads but we want
        # the runner and UI to coordinate cleanly.
        self._write_lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            conn.commit()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Apply additive column migrations for older DBs."""
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "import_csv" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN import_csv TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    # ─── Runs ──────────────────────────────────────────────
    def create_run(self, run: Run, queries: Iterable[str]) -> int:
        """Create a run plus its pending query rows. Returns the new run id."""
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO runs
                   (name, status, keywords_json, areas_json, max_scrolls,
                    concurrency, headless, dedup_scope, output_csv, import_csv,
                    created_at, total_queries)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run.name,
                    "pending",
                    json.dumps(run.keywords),
                    json.dumps(run.areas),
                    run.max_scrolls,
                    run.concurrency,
                    1 if run.headless else 0,
                    run.dedup_scope,
                    run.output_csv,
                    run.import_csv,
                    _now(),
                    0,
                ),
            )
            run_id = cur.lastrowid
            rows = [(run_id, q) for q in queries]
            conn.executemany(
                "INSERT OR IGNORE INTO queries (run_id, query) VALUES (?,?)",
                rows,
            )
            conn.execute(
                "UPDATE runs SET total_queries = (SELECT COUNT(*) FROM queries WHERE run_id=?) WHERE id=?",
                (run_id, run_id),
            )
            conn.commit()
            return run_id

    def get_run(self, run_id: int) -> Optional[Run]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return self._row_to_run(row) if row else None

    def list_runs(self) -> List[Run]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY id DESC").fetchall()
        return [self._row_to_run(r) for r in rows]

    def latest_resumable_run(self) -> Optional[Run]:
        """Most recent run that still has pending queries."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT r.* FROM runs r
                   WHERE r.status IN ('paused','stopped','failed','running')
                   AND EXISTS (SELECT 1 FROM queries q WHERE q.run_id=r.id AND q.status='pending')
                   ORDER BY r.id DESC LIMIT 1"""
            ).fetchone()
        return self._row_to_run(row) if row else None

    def set_run_status(self, run_id: int, status: str) -> None:
        with self._write_lock, self._connect() as conn:
            if status == "running":
                conn.execute(
                    "UPDATE runs SET status=?, started_at=COALESCE(started_at, ?) WHERE id=?",
                    (status, _now(), run_id),
                )
            elif status in ("completed", "stopped", "failed"):
                conn.execute(
                    "UPDATE runs SET status=?, finished_at=? WHERE id=?",
                    (status, _now(), run_id),
                )
            else:
                conn.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))
            conn.commit()

    def delete_run(self, run_id: int) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute("DELETE FROM runs WHERE id=?", (run_id,))
            conn.commit()

    # ─── Queries ───────────────────────────────────────────
    def pending_queries(self, run_id: int) -> List[QueryRow]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM queries WHERE run_id=? AND status='pending' ORDER BY id",
                (run_id,),
            ).fetchall()
        return [self._row_to_query(r) for r in rows]

    def mark_query(self, query_id: int, status: str, records_found: int = 0, error: str = "") -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE queries SET status=?, records_found=?, error=? WHERE id=?",
                (status, records_found, error, query_id),
            )
            # Recompute the parent run's counters in the same transaction.
            row = conn.execute("SELECT run_id FROM queries WHERE id=?", (query_id,)).fetchone()
            if row:
                run_id = row["run_id"]
                conn.execute(
                    """UPDATE runs SET
                         queries_done = (SELECT COUNT(*) FROM queries
                                         WHERE run_id=? AND status IN ('done','failed')),
                         records_found = (SELECT COUNT(*) FROM businesses WHERE run_id=?)
                       WHERE id=?""",
                    (run_id, run_id, run_id),
                )
            conn.commit()

    def reset_in_progress_to_pending(self, run_id: int) -> None:
        """Re-queue queries left in 'in_progress' (e.g. after a crash)."""
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE queries SET status='pending' WHERE run_id=? AND status='in_progress'",
                (run_id,),
            )
            conn.commit()

    def query_counts(self, run_id: int) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM queries WHERE run_id=? GROUP BY status",
                (run_id,),
            ).fetchall()
        return {r["status"]: r["c"] for r in rows}

    # ─── Businesses ────────────────────────────────────────
    def insert_business(self, run_id: int, biz: Business) -> bool:
        """Insert a single business. Returns False if duplicate within run."""
        with self._write_lock, self._connect() as conn:
            try:
                conn.execute(
                    """INSERT INTO businesses
                       (run_id, dedup_key, name, address, phone, rating, reviews,
                        website, category, url, search_query, scraped_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        run_id, biz.dedup_key, biz.name, biz.address, biz.phone,
                        biz.rating, biz.reviews, biz.website, biz.category,
                        biz.url, biz.search_query, _now(),
                    ),
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def seen_keys(self, run_id: int, scope: str) -> set[str]:
        """Load dedup keys to skip. 'global' = all runs, 'run' = this run only."""
        with self._connect() as conn:
            if scope == "global":
                rows = conn.execute("SELECT DISTINCT dedup_key FROM businesses").fetchall()
            else:
                rows = conn.execute(
                    "SELECT dedup_key FROM businesses WHERE run_id=?", (run_id,)
                ).fetchall()
        return {r["dedup_key"] for r in rows}

    def list_businesses(self, run_id: Optional[int] = None) -> List[Business]:
        with self._connect() as conn:
            if run_id is None:
                rows = conn.execute(
                    "SELECT * FROM businesses ORDER BY id DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM businesses WHERE run_id=? ORDER BY id DESC",
                    (run_id,),
                ).fetchall()
        return [
            Business(
                name=r["name"], address=r["address"], phone=r["phone"],
                rating=r["rating"], reviews=r["reviews"], website=r["website"],
                category=r["category"], url=r["url"], search_query=r["search_query"],
            )
            for r in rows
        ]

    def business_count(self, run_id: Optional[int] = None) -> int:
        with self._connect() as conn:
            if run_id is None:
                row = conn.execute("SELECT COUNT(*) AS c FROM businesses").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM businesses WHERE run_id=?", (run_id,)
                ).fetchone()
        return row["c"]

    # ─── Row → dataclass converters ────────────────────────
    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> Run:
        return Run(
            id=row["id"],
            name=row["name"],
            status=row["status"],
            keywords=json.loads(row["keywords_json"]),
            areas=json.loads(row["areas_json"]),
            max_scrolls=row["max_scrolls"],
            concurrency=row["concurrency"],
            headless=bool(row["headless"]),
            dedup_scope=row["dedup_scope"],
            output_csv=row["output_csv"],
            import_csv=row["import_csv"] if "import_csv" in row.keys() else "",
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            total_queries=row["total_queries"],
            queries_done=row["queries_done"],
            records_found=row["records_found"],
        )

    @staticmethod
    def _row_to_query(row: sqlite3.Row) -> QueryRow:
        return QueryRow(
            id=row["id"],
            run_id=row["run_id"],
            query=row["query"],
            status=row["status"],
            records_found=row["records_found"],
            error=row["error"],
        )
