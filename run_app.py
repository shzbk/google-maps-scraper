"""Entry point.

Just run:  python run_app.py
(or double-click start.bat on Windows)

On first launch, dependencies (playwright + chromium) install automatically.
"""
from __future__ import annotations

import sys


def _abort(msg: str) -> None:
    # Best-effort: try Tk dialog, fall back to stderr.
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw()
        messagebox.showerror("Google Maps Scraper", msg)
        r.destroy()
    except Exception:
        pass
    print(msg, file=sys.stderr)
    sys.exit(1)


def main() -> None:
    if sys.version_info < (3, 10):
        _abort("Python 3.10 or newer is required.")

    from gmaps_app.bootstrap import bootstrap_if_needed
    if not bootstrap_if_needed():
        _abort("Setup did not complete. Please re-run the app.")

    # Import the UI only after dependencies are guaranteed.
    from gmaps_app.ui import main as ui_main
    ui_main()


if __name__ == "__main__":
    main()
