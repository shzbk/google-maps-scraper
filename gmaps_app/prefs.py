"""Tiny JSON prefs store for user-customised keyword and area lists.

Keeping these out of the SQLite DB so that user edits (add/remove) survive
across runs without coupling to scraping state.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional


PREFS_PATH = Path(__file__).resolve().parent.parent / "gmaps_prefs.json"


def load_prefs() -> dict:
    if not PREFS_PATH.exists():
        return {}
    try:
        with open(PREFS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_prefs(data: dict) -> None:
    try:
        with open(PREFS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        # Prefs are best-effort; don't crash the UI if disk write fails.
        pass


def get_list(key: str, default: list[str]) -> list[str]:
    val = load_prefs().get(key)
    if isinstance(val, list) and all(isinstance(x, str) for x in val):
        return val
    return list(default)


def set_list(key: str, items: list[str]) -> None:
    data = load_prefs()
    data[key] = list(items)
    save_prefs(data)
