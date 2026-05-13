"""Tkinter UI for the Google Maps scraper.

Three tabs:
    * Runs    — history table; create / resume / pause / stop / delete / export
    * Live    — current run's progress bar, counters and live log tail
    * Results — businesses captured by the selected run (or all runs)

The UI never blocks on the scraper: the ``RunnerThread`` pushes events into a
``queue.Queue`` and ``after()`` polls it on the Tk main loop. All controls are
disabled or enabled based on the current run's lifecycle status.
"""
from __future__ import annotations

import csv
import queue
import random
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from .db import Database
from .models import DEDUP_SCOPES, Run
from .prefs import get_list, set_list
from .runner import RunnerThread
from .scraper import LONDON_AREAS, SERVICE_KEYWORDS


DB_PATH = Path(__file__).resolve().parent.parent / "gmaps_data.db"
MAX_LOG_LINES = 1000


# ─── New Run dialog ─────────────────────────────────────────
class NewRunDialog(tk.Toplevel):
    """Modal form to configure and create a new run."""

    def __init__(self, master: tk.Misc):
        super().__init__(master)
        self.title("New scraping run")
        self.transient(master)
        self.resizable(True, True)
        self.result: Optional[Run] = None

        # Sensible defaults pulled from the scraper module.
        self.var_name = tk.StringVar(value="London services run")
        self.var_max_scrolls = tk.IntVar(value=20)
        self.var_concurrency = tk.IntVar(value=10)
        self.var_headless = tk.BooleanVar(value=True)
        self.var_dedup = tk.StringVar(value="global")
        self.var_output = tk.StringVar(value="")
        self.var_import = tk.StringVar(value="")
        self.var_import_info = tk.StringVar(value="")

        self._build()
        self.geometry("780x620")
        self.grab_set()
        self.wait_visibility()
        self.focus_set()

    def _build(self) -> None:
        pad = {"padx": 8, "pady": 4}

        frm_top = ttk.Frame(self)
        frm_top.pack(fill="x", **pad)
        ttk.Label(frm_top, text="Run name:").grid(row=0, column=0, sticky="w")
        ttk.Entry(frm_top, textvariable=self.var_name, width=50).grid(
            row=0, column=1, sticky="ew", padx=4
        )
        frm_top.columnconfigure(1, weight=1)

        # Two side-by-side lists: keywords + areas.
        # Items are loaded from prefs (falling back to defaults) so user
        # removals/additions persist across runs.
        frm_lists = ttk.Frame(self)
        frm_lists.pack(fill="both", expand=True, **pad)

        self.lst_keywords = _LabeledList(
            frm_lists, "Keywords",
            get_list("keywords", SERVICE_KEYWORDS),
            defaults=SERVICE_KEYWORDS,
            preselect_all=True,
        )
        self.lst_keywords.pack(side="left", fill="both", expand=True, padx=(0, 4))

        self.lst_areas = _LabeledList(
            frm_lists, "Areas",
            get_list("areas", LONDON_AREAS),
            defaults=LONDON_AREAS,
            preselect_all=True,
        )
        self.lst_areas.pack(side="left", fill="both", expand=True, padx=(4, 0))

        # Settings
        frm_settings = ttk.LabelFrame(self, text="Settings")
        frm_settings.pack(fill="x", **pad)
        ttk.Label(frm_settings, text="Max scrolls:").grid(row=0, column=0, sticky="w", padx=4, pady=4)
        ttk.Spinbox(
            frm_settings, from_=1, to=200, textvariable=self.var_max_scrolls, width=6
        ).grid(row=0, column=1, sticky="w", padx=4)

        ttk.Label(frm_settings, text="Concurrency:").grid(row=0, column=2, sticky="w", padx=4)
        ttk.Spinbox(
            frm_settings, from_=1, to=100, textvariable=self.var_concurrency, width=6
        ).grid(row=0, column=3, sticky="w", padx=4)

        ttk.Checkbutton(frm_settings, text="Headless", variable=self.var_headless).grid(
            row=0, column=4, sticky="w", padx=12
        )

        ttk.Label(frm_settings, text="Dedup scope:").grid(row=1, column=0, sticky="w", padx=4, pady=4)
        ttk.Combobox(
            frm_settings,
            textvariable=self.var_dedup,
            values=list(DEDUP_SCOPES),
            state="readonly",
            width=10,
        ).grid(row=1, column=1, sticky="w", padx=4)
        ttk.Label(
            frm_settings,
            text="(global = skip records seen in any past run)",
            foreground="gray",
        ).grid(row=1, column=2, columnspan=3, sticky="w", padx=4)

        ttk.Label(frm_settings, text="CSV output (optional):").grid(
            row=2, column=0, sticky="w", padx=4, pady=4
        )
        ttk.Entry(frm_settings, textvariable=self.var_output, width=40).grid(
            row=2, column=1, columnspan=3, sticky="ew", padx=4
        )
        ttk.Button(frm_settings, text="Browse…", command=self._browse_output).grid(
            row=2, column=4, padx=4
        )

        ttk.Label(frm_settings, text="Seed dedup from CSV:").grid(
            row=3, column=0, sticky="w", padx=4, pady=4
        )
        ttk.Entry(frm_settings, textvariable=self.var_import, width=40).grid(
            row=3, column=1, columnspan=3, sticky="ew", padx=4
        )
        ttk.Button(frm_settings, text="Browse…", command=self._browse_import).grid(
            row=3, column=4, padx=4
        )
        ttk.Label(
            frm_settings,
            text="(optional — rows in this CSV will be skipped, on top of the dedup scope above)",
            foreground="gray",
        ).grid(row=4, column=1, columnspan=4, sticky="w", padx=4)
        ttk.Label(frm_settings, textvariable=self.var_import_info, foreground="#0a6").grid(
            row=5, column=1, columnspan=4, sticky="w", padx=4
        )
        frm_settings.columnconfigure(3, weight=1)

        # Buttons
        frm_btns = ttk.Frame(self)
        frm_btns.pack(fill="x", **pad)
        ttk.Button(frm_btns, text="Cancel", command=self.destroy).pack(side="right", padx=4)
        ttk.Button(frm_btns, text="Create", command=self._on_create).pack(side="right")

    def _browse_output(self) -> None:
        p = filedialog.asksaveasfilename(
            parent=self,
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
            initialfile="london_services.csv",
        )
        if p:
            self.var_output.set(p)

    def _browse_import(self) -> None:
        p = filedialog.askopenfilename(
            parent=self,
            filetypes=[("CSV", "*.csv"), ("All files", "*.*")],
            title="Choose a previous CSV to seed dedup",
        )
        if not p:
            return
        self.var_import.set(p)
        # Validate immediately so the user gets feedback before clicking Create.
        try:
            from .csv_import import read_dedup_keys
            keys = read_dedup_keys(p)
        except Exception as exc:
            self.var_import_info.set(f"⚠ Could not read: {exc}")
            return
        if not keys:
            self.var_import_info.set(
                "⚠ No usable rows found — expected a 'name' column (and ideally 'address')."
            )
        else:
            self.var_import_info.set(f"✓ {len(keys):,} dedup keys will be skipped from this CSV.")

    def _on_create(self) -> None:
        keywords = self.lst_keywords.selected()
        areas = self.lst_areas.selected()
        if not keywords:
            messagebox.showerror("Missing input", "Select at least one keyword.", parent=self)
            return
        if not areas:
            messagebox.showerror("Missing input", "Select at least one area.", parent=self)
            return
        name = self.var_name.get().strip() or "Untitled run"
        # Persist the full (post-edit) keyword and area lists so user
        # additions/removals carry over to the next dialog.
        set_list("keywords", self.lst_keywords.all_items())
        set_list("areas", self.lst_areas.all_items())
        self.result = Run(
            name=name,
            keywords=keywords,
            areas=areas,
            max_scrolls=int(self.var_max_scrolls.get()),
            concurrency=int(self.var_concurrency.get()),
            headless=bool(self.var_headless.get()),
            dedup_scope=self.var_dedup.get(),
            output_csv=self.var_output.get().strip(),
            import_csv=self.var_import.get().strip(),
        )
        self.destroy()


class _LabeledList(ttk.Frame):
    """A multi-select listbox with Add / Remove / Reset and a custom-entry field.

    The ``defaults`` list is held separately so "Reset" can restore the
    original built-in items without saving them in prefs.
    """

    def __init__(
        self,
        master: tk.Misc,
        label: str,
        items: list[str],
        defaults: list[str],
        preselect_all: bool = True,
    ):
        super().__init__(master)
        self._defaults = list(defaults)

        header = ttk.Frame(self)
        header.pack(fill="x")
        ttk.Label(header, text=label, font=("TkDefaultFont", 10, "bold")).pack(side="left")
        self.lbl_count = ttk.Label(header, text="", foreground="gray")
        self.lbl_count.pack(side="right")

        # Listbox + scrollbar
        frm = ttk.Frame(self)
        frm.pack(fill="both", expand=True)
        self.lst = tk.Listbox(frm, selectmode="extended", exportselection=False, height=14)
        sb = ttk.Scrollbar(frm, orient="vertical", command=self.lst.yview)
        self.lst.configure(yscrollcommand=sb.set)
        self.lst.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        for it in items:
            self.lst.insert("end", it)
        if preselect_all:
            self.lst.select_set(0, "end")

        # Delete / Backspace removes selected entries.
        self.lst.bind("<Delete>", lambda _e: self._remove_selected())
        self.lst.bind("<BackSpace>", lambda _e: self._remove_selected())
        self.lst.bind("<<ListboxSelect>>", lambda _e: self._update_count())

        # Selection buttons
        row1 = ttk.Frame(self)
        row1.pack(fill="x", pady=(4, 0))
        ttk.Button(row1, text="All", width=6,
                   command=lambda: (self.lst.select_set(0, "end"), self._update_count())).pack(side="left")
        ttk.Button(row1, text="None", width=6,
                   command=lambda: (self.lst.select_clear(0, "end"), self._update_count())).pack(side="left", padx=2)
        ttk.Button(row1, text="Remove", width=8, command=self._remove_selected).pack(side="left", padx=2)
        ttk.Button(row1, text="Reset", width=6, command=self._reset_to_defaults).pack(side="left", padx=2)

        # Add row
        row2 = ttk.Frame(self)
        row2.pack(fill="x", pady=(2, 0))
        self.var_custom = tk.StringVar()
        entry = ttk.Entry(row2, textvariable=self.var_custom)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        entry.bind("<Return>", lambda _e: self._add_custom())
        ttk.Button(row2, text="Add", width=6, command=self._add_custom).pack(side="left")

        self._update_count()

    # ── operations ────────────────────────────────────
    def _add_custom(self) -> None:
        v = self.var_custom.get().strip()
        if not v:
            return
        # Prevent duplicate entries (case-insensitive).
        existing = {self.lst.get(i).lower() for i in range(self.lst.size())}
        if v.lower() in existing:
            self.var_custom.set("")
            return
        self.lst.insert("end", v)
        self.lst.select_set("end")
        self.lst.see("end")
        self.var_custom.set("")
        self._update_count()

    def _remove_selected(self) -> None:
        # Iterate in reverse so indices stay valid as we delete.
        for i in reversed(self.lst.curselection()):
            self.lst.delete(i)
        self._update_count()

    def _reset_to_defaults(self) -> None:
        if not messagebox.askyesno(
            "Reset list",
            "Restore the original built-in items? Your customisations will be discarded.",
            parent=self.winfo_toplevel(),
        ):
            return
        self.lst.delete(0, "end")
        for it in self._defaults:
            self.lst.insert("end", it)
        self.lst.select_set(0, "end")
        self._update_count()

    def _update_count(self) -> None:
        total = self.lst.size()
        sel = len(self.lst.curselection())
        self.lbl_count.configure(text=f"{sel} / {total} selected")

    # ── accessors ─────────────────────────────────────
    def selected(self) -> list[str]:
        return [self.lst.get(i) for i in self.lst.curselection()]

    def all_items(self) -> list[str]:
        return [self.lst.get(i) for i in range(self.lst.size())]


# ─── Main application ───────────────────────────────────────
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Google Maps Scraper")
        self.root.geometry("1100x720")

        self.db = Database(DB_PATH)
        self.event_q: "queue.Queue[dict]" = queue.Queue()
        self.runner: Optional[RunnerThread] = None
        self.active_run_id: Optional[int] = None

        self._build_ui()
        self._refresh_runs()
        self._auto_select_resumable()
        self.root.after(200, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ─── UI construction ───────────────────────────────────
    def _build_ui(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True)

        self._build_runs_tab()
        self._build_live_tab()
        self._build_results_tab()

        # Status bar
        self.status_var = tk.StringVar(value="Idle.")
        ttk.Label(self.root, textvariable=self.status_var, relief="sunken", anchor="w").pack(
            fill="x", side="bottom"
        )

    def _build_runs_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="Runs")

        toolbar = ttk.Frame(tab)
        toolbar.pack(fill="x", padx=8, pady=6)
        ttk.Button(toolbar, text="New run…", command=self._new_run).pack(side="left")
        self.btn_resume = ttk.Button(toolbar, text="Resume", command=self._resume_selected)
        self.btn_resume.pack(side="left", padx=4)
        self.btn_pause = ttk.Button(toolbar, text="Pause", command=self._pause_active, state="disabled")
        self.btn_pause.pack(side="left", padx=4)
        self.btn_stop = ttk.Button(toolbar, text="Stop", command=self._stop_active, state="disabled")
        self.btn_stop.pack(side="left", padx=4)
        ttk.Button(toolbar, text="Continue last", command=self._continue_last).pack(side="left", padx=12)
        ttk.Button(toolbar, text="Refresh", command=self._refresh_runs).pack(side="left", padx=4)
        ttk.Button(toolbar, text="Export CSV…", command=self._export_selected).pack(side="right", padx=4)
        ttk.Button(toolbar, text="Delete", command=self._delete_selected).pack(side="right")

        cols = ("id", "name", "status", "progress", "records", "scope", "created")
        self.tv_runs = ttk.Treeview(tab, columns=cols, show="headings", height=18)
        for c, w in zip(cols, (50, 240, 100, 130, 90, 80, 160)):
            self.tv_runs.heading(c, text=c.title())
            self.tv_runs.column(c, width=w, anchor="w")
        self.tv_runs.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.tv_runs.bind("<<TreeviewSelect>>", self._on_run_select)

    def _build_live_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="Live")

        top = ttk.LabelFrame(tab, text="Current run")
        top.pack(fill="x", padx=8, pady=8)
        self.live_name = tk.StringVar(value="(no active run)")
        ttk.Label(top, textvariable=self.live_name, font=("TkDefaultFont", 11, "bold")).pack(
            anchor="w", padx=8, pady=4
        )
        self.live_status = tk.StringVar(value="—")
        self.live_progress_text = tk.StringVar(value="0 / 0 queries · 0 records")
        ttk.Label(top, textvariable=self.live_status).pack(anchor="w", padx=8)
        ttk.Label(top, textvariable=self.live_progress_text).pack(anchor="w", padx=8)

        self.progress = ttk.Progressbar(top, mode="determinate")
        self.progress.pack(fill="x", padx=8, pady=8)

        log_frm = ttk.LabelFrame(tab, text="Log")
        log_frm.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.txt_log = tk.Text(log_frm, height=20, state="disabled", wrap="word")
        sb = ttk.Scrollbar(log_frm, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=sb.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self._log_line_count = 0

    def _build_results_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="Results")

        toolbar = ttk.Frame(tab)
        toolbar.pack(fill="x", padx=8, pady=6)
        ttk.Label(toolbar, text="Show:").pack(side="left")
        self.var_results_filter = tk.StringVar(value="Selected run")
        ttk.Combobox(
            toolbar,
            textvariable=self.var_results_filter,
            values=["Selected run", "All runs"],
            state="readonly",
            width=15,
        ).pack(side="left", padx=4)
        ttk.Button(toolbar, text="Refresh", command=self._refresh_results).pack(side="left", padx=4)
        self.lbl_results_count = ttk.Label(toolbar, text="0 records")
        self.lbl_results_count.pack(side="right")

        cols = ("name", "phone", "rating", "reviews", "address", "category", "website", "query")
        self.tv_results = ttk.Treeview(tab, columns=cols, show="headings")
        for c, w in zip(cols, (220, 140, 60, 70, 280, 140, 200, 180)):
            self.tv_results.heading(c, text=c.title())
            self.tv_results.column(c, width=w, anchor="w")
        ysb = ttk.Scrollbar(tab, orient="vertical", command=self.tv_results.yview)
        self.tv_results.configure(yscrollcommand=ysb.set)
        self.tv_results.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=(0, 8))
        ysb.pack(side="right", fill="y", pady=(0, 8))

    # ─── Run list operations ───────────────────────────────
    def _refresh_runs(self) -> None:
        for iid in self.tv_runs.get_children():
            self.tv_runs.delete(iid)
        for run in self.db.list_runs():
            progress = f"{run.queries_done}/{run.total_queries}"
            self.tv_runs.insert(
                "",
                "end",
                iid=str(run.id),
                values=(
                    run.id, run.name, run.status, progress,
                    run.records_found, run.dedup_scope, run.created_at,
                ),
            )
        self._sync_buttons()

    def _selected_run_id(self) -> Optional[int]:
        sel = self.tv_runs.selection()
        return int(sel[0]) if sel else None

    def _on_run_select(self, _evt=None) -> None:
        self._sync_buttons()
        self._refresh_results()

    def _sync_buttons(self) -> None:
        is_running = self.runner is not None and self.runner.is_alive()
        active = self.active_run_id
        sel = self._selected_run_id()

        # Resume is valid for any selected run with pending queries when no
        # runner is currently active.
        can_resume = False
        if sel is not None and not is_running:
            run = self.db.get_run(sel)
            if run and run.queries_done < run.total_queries:
                can_resume = True

        self.btn_resume.config(state="normal" if can_resume else "disabled")
        # Pause/Stop apply to the active runner regardless of selection.
        self.btn_pause.config(state="normal" if is_running and active else "disabled")
        self.btn_stop.config(state="normal" if is_running and active else "disabled")

        if is_running and active:
            run = self.db.get_run(active)
            if run:
                self.btn_pause.config(text="Resume" if run.status == "paused" else "Pause")

    def _new_run(self) -> None:
        if self.runner and self.runner.is_alive():
            messagebox.showinfo("Run in progress", "Stop the current run before starting a new one.")
            return
        dlg = NewRunDialog(self.root)
        self.root.wait_window(dlg)
        if dlg.result is None:
            return
        run = dlg.result
        queries = [f"{kw} in {area}" for kw in run.keywords for area in run.areas]
        random.shuffle(queries)
        run_id = self.db.create_run(run, queries)
        self._refresh_runs()
        self.tv_runs.selection_set(str(run_id))
        self._start_runner(run_id)

    def _continue_last(self) -> None:
        if self.runner and self.runner.is_alive():
            messagebox.showinfo("Already running", "A run is already in progress.")
            return
        run = self.db.latest_resumable_run()
        if run is None:
            messagebox.showinfo("Nothing to continue", "No run with pending queries was found.")
            return
        self.tv_runs.selection_set(str(run.id))
        self._start_runner(run.id)

    def _resume_selected(self) -> None:
        rid = self._selected_run_id()
        if rid is None:
            messagebox.showinfo("Select a run", "Select a run to resume.")
            return
        if self.runner and self.runner.is_alive():
            messagebox.showinfo("Already running", "A run is already in progress.")
            return
        self._start_runner(rid)

    def _pause_active(self) -> None:
        if not self.runner or not self.active_run_id:
            return
        run = self.db.get_run(self.active_run_id)
        if run is None:
            return
        if run.status == "paused":
            self.runner.resume()
        else:
            self.runner.pause()

    def _stop_active(self) -> None:
        if not self.runner or not self.runner.is_alive():
            return
        if not messagebox.askyesno("Stop run", "Stop the current run? Progress is saved and can be resumed later."):
            return
        self.runner.stop()
        self._append_log("Stop requested — finishing current query…", "WARN")

    def _delete_selected(self) -> None:
        rid = self._selected_run_id()
        if rid is None:
            return
        if self.active_run_id == rid and self.runner and self.runner.is_alive():
            messagebox.showerror("Run active", "Stop the run before deleting it.")
            return
        if not messagebox.askyesno("Delete run", f"Delete run #{rid} and all its scraped records?"):
            return
        self.db.delete_run(rid)
        self._refresh_runs()
        self._refresh_results()

    def _export_selected(self) -> None:
        rid = self._selected_run_id()
        if rid is None and self.var_results_filter.get() != "All runs":
            messagebox.showinfo("Select a run", "Select a run, or switch filter to 'All runs'.")
            return
        rows = self.db.list_businesses(rid if self.var_results_filter.get() != "All runs" else None)
        if not rows:
            messagebox.showinfo("Nothing to export", "No records to export.")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
            initialfile=f"run_{rid}.csv" if rid else "all_runs.csv",
        )
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "name", "address", "phone", "rating", "reviews",
                "website", "category", "url", "search_query",
            ])
            for b in rows:
                writer.writerow([
                    b.name, b.address, b.phone, b.rating, b.reviews,
                    b.website, b.category, b.url, b.search_query,
                ])
        messagebox.showinfo("Export complete", f"Wrote {len(rows)} rows to:\n{path}")

    # ─── Runner lifecycle ──────────────────────────────────
    def _start_runner(self, run_id: int) -> None:
        run = self.db.get_run(run_id)
        if run is None:
            return
        self.active_run_id = run_id
        self.live_name.set(f"#{run.id} — {run.name}")
        self.live_status.set("status: starting…")
        self._clear_log()
        self._append_log(f"Starting run #{run.id}: {run.name}", "INFO")
        self.notebook.select(1)  # focus Live tab

        self.runner = RunnerThread(run_id, self.db, self.event_q)
        self.runner.start()
        self._sync_buttons()

    def _on_runner_finished(self, status: str) -> None:
        self._append_log(f"Run finished with status: {status}", "INFO")
        # Auto-export CSV if the run requested it.
        run = self.db.get_run(self.active_run_id) if self.active_run_id else None
        if run and run.output_csv:
            try:
                self._dump_csv(run.id, Path(run.output_csv))
                self._append_log(f"CSV written: {run.output_csv}", "INFO")
            except Exception as exc:
                self._append_log(f"CSV export failed: {exc}", "ERROR")
        self.runner = None
        self.active_run_id = None
        self._refresh_runs()
        self._refresh_results()

    def _dump_csv(self, run_id: int, path: Path) -> None:
        rows = self.db.list_businesses(run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([
                "name", "address", "phone", "rating", "reviews",
                "website", "category", "url", "search_query",
            ])
            for b in rows:
                w.writerow([
                    b.name, b.address, b.phone, b.rating, b.reviews,
                    b.website, b.category, b.url, b.search_query,
                ])

    # ─── Event polling ─────────────────────────────────────
    def _poll_events(self) -> None:
        try:
            while True:
                ev = self.event_q.get_nowait()
                self._handle_event(ev)
        except queue.Empty:
            pass
        self.root.after(150, self._poll_events)

    def _handle_event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "log":
            self._append_log(ev.get("message", ""), ev.get("level", "INFO"))
        elif t == "status":
            self.live_status.set(f"status: {ev['status']}")
            self.status_var.set(f"Run status: {ev['status']}")
            self._sync_buttons()
        elif t == "progress":
            done = ev["queries_done"]
            total = ev["total_queries"]
            recs = ev["records_found"]
            self.progress.configure(maximum=max(total, 1), value=done)
            self.live_progress_text.set(f"{done} / {total} queries · {recs} records")
            self.status_var.set(f"{done}/{total} queries · {recs} records")
            self._refresh_runs_inline()
        elif t == "query_started":
            self._append_log(
                f"[{ev['index']}/{ev['total']}] → {ev['query']}", "INFO"
            )
        elif t == "query_done":
            tag = "OK" if ev["status"] == "done" else "FAIL"
            self._append_log(f"  ✓ {tag} ({ev['new_records']} new) — {ev['query']}", "INFO")
        elif t == "finished":
            self._on_runner_finished(ev["status"])

    def _refresh_runs_inline(self) -> None:
        """Update only the active row in the runs table (faster than full refresh)."""
        if self.active_run_id is None:
            return
        run = self.db.get_run(self.active_run_id)
        if run is None:
            return
        iid = str(run.id)
        if not self.tv_runs.exists(iid):
            self._refresh_runs()
            return
        self.tv_runs.item(iid, values=(
            run.id, run.name, run.status,
            f"{run.queries_done}/{run.total_queries}",
            run.records_found, run.dedup_scope, run.created_at,
        ))

    # ─── Log helpers ───────────────────────────────────────
    def _append_log(self, msg: str, level: str = "INFO") -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"[{level}] {msg}\n")
        self._log_line_count += 1
        # Trim from the top so the widget doesn't grow forever.
        if self._log_line_count > MAX_LOG_LINES:
            self.txt_log.delete("1.0", f"{self._log_line_count - MAX_LOG_LINES}.0")
            self._log_line_count = MAX_LOG_LINES
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")
        self._log_line_count = 0

    # ─── Results tab ───────────────────────────────────────
    def _refresh_results(self) -> None:
        for iid in self.tv_results.get_children():
            self.tv_results.delete(iid)
        if self.var_results_filter.get() == "All runs":
            rows = self.db.list_businesses(None)
        else:
            rid = self._selected_run_id()
            rows = self.db.list_businesses(rid) if rid is not None else []
        for b in rows[:5000]:  # cap render to keep UI responsive
            self.tv_results.insert(
                "",
                "end",
                values=(
                    b.name, b.phone, b.rating, b.reviews, b.address,
                    b.category, b.website, b.search_query,
                ),
            )
        self.lbl_results_count.configure(text=f"{len(rows)} records")

    # ─── Misc ──────────────────────────────────────────────
    def _auto_select_resumable(self) -> None:
        run = self.db.latest_resumable_run()
        if run is not None:
            self.tv_runs.selection_set(str(run.id))
            self.status_var.set(
                f"Run #{run.id} has {run.total_queries - run.queries_done} pending queries — Resume to continue."
            )

    def _on_close(self) -> None:
        if self.runner and self.runner.is_alive():
            if not messagebox.askyesno(
                "Run in progress",
                "A scraping run is in progress. Stop it and quit?\nProgress is saved.",
            ):
                return
            self.runner.stop()
            # Give the runner a brief window to wind down.
            self.runner.join(timeout=10)
        self.root.destroy()


def main() -> None:
    import logging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    root = tk.Tk()
    try:
        # Slightly nicer default theme on Windows.
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
