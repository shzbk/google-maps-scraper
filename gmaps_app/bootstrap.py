"""First-launch bootstrap: install Playwright + Chromium with a small UI.

The user should only need a working Python install. On first launch this
module runs ``pip install playwright`` and ``playwright install chromium``
inside the current interpreter, streaming subprocess output to a Tk window.

A marker file in the project directory records a successful setup so later
launches skip straight to the main UI.
"""
from __future__ import annotations

import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable, Optional


# Marker file lives next to the SQLite DB; one successful run is enough.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MARKER_PATH = PROJECT_ROOT / ".gmaps_bootstrap_complete"


# ─── Detection helpers ─────────────────────────────────────
def _playwright_python_installed() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


def _chromium_browser_installed() -> bool:
    """A fast check for the browser binary. Avoids re-running install on every launch."""
    try:
        from playwright._impl._driver import compute_driver_executable  # type: ignore
    except Exception:
        return False

    # Playwright stores browsers under PLAYWRIGHT_BROWSERS_PATH or a user-local dir.
    import os
    candidates: list[Path] = []
    env_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_path:
        candidates.append(Path(env_path))
    if sys.platform.startswith("win"):
        candidates.append(Path.home() / "AppData" / "Local" / "ms-playwright")
    elif sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Caches" / "ms-playwright")
    else:
        candidates.append(Path.home() / ".cache" / "ms-playwright")

    for base in candidates:
        if base.is_dir() and any(p.name.startswith("chromium") for p in base.iterdir()):
            return True
    return False


def needs_bootstrap() -> bool:
    if not _playwright_python_installed():
        return True
    if not _chromium_browser_installed():
        return True
    return not MARKER_PATH.exists()


# ─── Subprocess runner ─────────────────────────────────────
LogCb = Callable[[str], None]


def _run(cmd: list[str], log: LogCb) -> None:
    log(f"$ {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        encoding="utf-8",
        errors="replace",
        # Hide the console window when launched from a windowed Python.
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform.startswith("win") else 0,
    )
    assert proc.stdout is not None
    for line in iter(proc.stdout.readline, ""):
        if not line:
            break
        log(line.rstrip())
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (exit {proc.returncode}): {' '.join(cmd)}")


def _do_setup(log: LogCb) -> None:
    """The heavy lifting — runs on a worker thread."""
    if not _playwright_python_installed():
        log("► Installing 'playwright' Python package…")
        _run([sys.executable, "-m", "pip", "install", "--upgrade", "playwright"], log)
    else:
        log("✓ Playwright Python package already installed.")

    log("► Ensuring Chromium browser is installed (this can take a minute)…")
    _run([sys.executable, "-m", "playwright", "install", "chromium"], log)

    MARKER_PATH.write_text("ok\n", encoding="utf-8")
    log("✓ Setup complete.")


# ─── Tk bootstrap window ───────────────────────────────────
class _BootstrapWindow:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Google Maps Scraper — first-time setup")
        self.root.geometry("680x460")
        try:
            ttk.Style().theme_use("vista")
        except tk.TclError:
            pass

        ttk.Label(
            self.root,
            text="Installing dependencies — this only happens once.",
            font=("TkDefaultFont", 11, "bold"),
        ).pack(padx=14, pady=(14, 4), anchor="w")

        self.var_status = tk.StringVar(value="Starting…")
        ttk.Label(self.root, textvariable=self.var_status).pack(padx=14, pady=2, anchor="w")

        self.pb = ttk.Progressbar(self.root, mode="indeterminate")
        self.pb.pack(fill="x", padx=14, pady=6)
        self.pb.start(12)

        frm = ttk.Frame(self.root)
        frm.pack(fill="both", expand=True, padx=14, pady=(4, 14))
        self.txt = tk.Text(frm, wrap="word", state="disabled", height=18)
        sb = ttk.Scrollbar(frm, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.q: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.error: Optional[Exception] = None
        self.finished = False

        # Closing the window mid-setup cancels the launch.
        self.cancelled = False
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self) -> None:
        if not self.finished:
            if not messagebox.askyesno(
                "Cancel setup",
                "Setup is still running. Cancel and exit?",
                parent=self.root,
            ):
                return
            self.cancelled = True
        self.root.destroy()

    def _append(self, msg: str) -> None:
        self.txt.configure(state="normal")
        self.txt.insert("end", msg + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")
        self.var_status.set(msg[:90])

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append(str(payload))
                elif kind == "done":
                    self.finished = True
                    self.pb.stop()
                    err = payload  # Exception | None
                    if err is None:
                        self.var_status.set("Done — launching app…")
                        self.root.after(500, self.root.destroy)
                    else:
                        self.error = err  # type: ignore[assignment]
                        self.var_status.set(f"Setup failed: {err}")
                        messagebox.showerror(
                            "Setup failed",
                            f"{err}\n\nSee the log for details. You can also install manually:\n\n"
                            f"  {sys.executable} -m pip install playwright\n"
                            f"  {sys.executable} -m playwright install chromium",
                            parent=self.root,
                        )
                    return
        except queue.Empty:
            pass
        if not self.finished:
            self.root.after(100, self._poll)

    def run(self) -> bool:
        def worker() -> None:
            try:
                _do_setup(lambda m: self.q.put(("log", m)))
                self.q.put(("done", None))
            except Exception as exc:
                self.q.put(("done", exc))

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(100, self._poll)
        self.root.mainloop()
        return self.error is None and not self.cancelled


def bootstrap_if_needed() -> bool:
    """Run setup with a UI if anything is missing. Returns False on failure/cancel."""
    if not needs_bootstrap():
        return True
    return _BootstrapWindow().run()
