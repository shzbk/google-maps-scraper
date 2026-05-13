"""Parse a previously-produced CSV and extract dedup keys.

A "dedup key" is ``name|address`` lower-cased and stripped — the same shape as
``Business.dedup_key``. We tolerate variants in column naming so the same
helper works against CSVs produced by this app, the original
``gmaps_scraper (1).py`` script, or hand-edited exports.
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Optional


# Header variants we accept. Matched case-insensitively, with surrounding
# whitespace stripped, against the CSV's first row.
_NAME_HEADERS = {"name", "business", "business name", "title"}
_ADDR_HEADERS = {"address", "location", "addr"}


def _normalise_header(h: str) -> str:
    return (h or "").strip().lower()


def _pick(reader_fieldnames: list[str], allowed: set[str]) -> Optional[str]:
    for h in reader_fieldnames:
        if _normalise_header(h) in allowed:
            return h
    return None


def read_dedup_keys(path: str | Path) -> set[str]:
    """Return the set of dedup keys derived from a CSV file.

    Raises ``FileNotFoundError`` if the path is missing. Returns an empty set
    if the file has no rows with a usable ``name`` column; rows with no name
    are skipped (they could not be deduplicated reliably anyway).
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(p))

    keys: set[str] = set()
    with open(p, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return keys
        name_col = _pick(reader.fieldnames, _NAME_HEADERS)
        addr_col = _pick(reader.fieldnames, _ADDR_HEADERS)
        if name_col is None:
            return keys
        for row in reader:
            name = (row.get(name_col) or "").strip().lower()
            if not name:
                continue
            addr = (row.get(addr_col) or "").strip().lower() if addr_col else ""
            keys.add(f"{name}|{addr}")
    return keys
