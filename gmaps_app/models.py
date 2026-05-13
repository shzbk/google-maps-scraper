"""Core data models used across the scraper, DB and UI layers."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


# Status values used in DB and UI.
RUN_STATUSES = ("pending", "running", "paused", "completed", "stopped", "failed")
QUERY_STATUSES = ("pending", "in_progress", "done", "failed")

# Dedup scopes:
#   "global"  — skip records that already exist in any prior run
#   "run"     — only dedup within the current run (re-scrape across runs)
DEDUP_SCOPES = ("global", "run")


@dataclass
class Business:
    name: str = ""
    address: str = ""
    phone: str = ""
    rating: str = ""
    reviews: str = ""
    website: str = ""
    category: str = ""
    url: str = ""
    search_query: str = ""

    def is_valid(self) -> bool:
        return bool(self.name.strip())

    @property
    def dedup_key(self) -> str:
        return f"{self.name.strip().lower()}|{self.address.strip().lower()}"


@dataclass
class Run:
    id: int = 0
    name: str = ""
    status: str = "pending"
    keywords: List[str] = field(default_factory=list)
    areas: List[str] = field(default_factory=list)
    max_scrolls: int = 20
    concurrency: int = 10
    headless: bool = True
    dedup_scope: str = "global"
    output_csv: str = ""
    import_csv: str = ""  # optional CSV whose entries seed the dedup set
    created_at: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    total_queries: int = 0
    queries_done: int = 0
    records_found: int = 0

    @property
    def is_active(self) -> bool:
        return self.status in ("running", "paused")


@dataclass
class QueryRow:
    id: int = 0
    run_id: int = 0
    query: str = ""
    status: str = "pending"
    records_found: int = 0
    error: str = ""
