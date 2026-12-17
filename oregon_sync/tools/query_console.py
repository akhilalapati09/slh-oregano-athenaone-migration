"""Oregon query console - desktop window for the signed query pack pipeline, so nobody has to type tool commands:

    1 Queries   edit the SQL in 4_ehr_audit / 5_ehr_reports (built-in editor, live read-only check), add a new report
    2 Build     sign a new pack version from the folders (pick the daytime queries)
    3 Publish   upload the pack to S3, where the agent on ONA0067 fetches it
    4 Run       send run_report commands over SQS and wait for the CSVs
    5 Results   the saved CSVs in query_results/<date>/
    plus a health light (Ping / Deep check) and a local history of what was sent.

    py -m oregon_sync.tools.query_console          (uses the AWS profile slh-oregano-agent unless changed in the window)

The logic lives in query_console_core.py (unit-tested); this file is only the window. The pack key and AWS keys are read
from their files / profile and never shown. Report contents are never shown here - only file names, sizes and row counts."""
from __future__ import annotations

import base64
import os
import queue
import re
import threading
import tkinter as tk
import traceback
from datetime import date, datetime
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from typing import Any

from oregon_sync.common import agent_release as ar
from oregon_sync.common import query_pack as qp
from oregon_sync.tools import agent_release_tool as release_tool
from oregon_sync.tools import query_console_core as core
from oregon_sync.tools import query_pack_tool as tool

ERROR_LOG = core.CONSOLE_DIR / "query_console_errors.log"
APP_ID = "SmartlinkHealth.OregonQueryConsole"            # Windows taskbar identity; equals the shortcut's AppUserModel.ID
BRAND, BRAND_DARK, GREEN, AMBER, RED, BLUE, GREY, MUTED = (
    "#315C98", "#244677", "#2f7d4f", "#a86200", "#b23a3a", "#2f6fd0", "#8a96a0", "#5b6b75")
BG, CARD, LINE = "#f4f6f9", "#ffffff", "#d5dbe3"
SQL_WORDS = re.compile(
    r"\b(SELECT|FROM|WHERE|AND|OR|NOT|IN|IS|NULL|AS|ON|JOIN|LEFT|RIGHT|INNER|OUTER|FULL|GROUP|BY|ORDER|HAVING|WITH|UNION|ALL"
    r"|DISTINCT|CASE|WHEN|THEN|ELSE|END|COUNT|SUM|MIN|MAX|AVG|EXISTS|BETWEEN|LIKE|OVER|PARTITION|NVL|DECODE|TRUNC|TO_CHAR"
    r"|TO_DATE|SUBSTR|UPPER|LOWER|ROUND|DESC|ASC|FETCH|FIRST|ROWS|ONLY|ROWNUM)\b", re.IGNORECASE)
STEPS = (("1", "Queries", "Edit and check the SQL"), ("2", "Build", "Sign a new pack version"),
         ("3", "Publish", "Upload the pack to S3"), ("4", "Run", "Send reports to the agent"),
         ("5", "Results", "CSV files on this PC"))


def console_logo(size: int, k: int = 8) -> Any:
    """The console's own logo (so it is never mistaken for the agent's tray icon or the migration monitor): a brand-blue
    tile with a white database and an amber 'run' badge. Drawn on a 64-unit grid at k-times size, then scaled down for
    clean edges. Returns a PIL image, or None without Pillow."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    n = size * k
    u = n / 64
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([u, u, 63 * u, 63 * u], radius=14 * u, fill=BRAND, outline=BRAND_DARK, width=int(1.5 * u))
    x0, x1, h, line = 13 * u, 41 * u, 8 * u, int(1.6 * u)
    for top in (34 * u, 24 * u, 14 * u):                   # three stacked discs, bottom first
        d.rectangle([x0, top + h / 2, x1, top + h / 2 + 9 * u], fill="#ffffff")
        d.ellipse([x0, top + 9 * u, x1, top + 9 * u + h], fill="#ffffff" if top == 34 * u else "#d6e2f3")
        d.ellipse([x0, top, x1, top + h], fill="#ffffff")
        d.arc([x0, top + 8.5 * u, x1, top + 8.5 * u + h], 0, 180, fill=BRAND, width=line)
    d.ellipse([x0, 14 * u, x1, 14 * u + h], fill="#ffffff", outline=BRAND, width=line)
    cx, cy, r = 45 * u, 45 * u, 13.5 * u                   # run badge in SmartLink amber, ringed in tile blue
    d.ellipse([cx - r - 2 * u, cy - r - 2 * u, cx + r + 2 * u, cy + r + 2 * u], fill=BRAND)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill="#e8a317")
    d.polygon([(cx - 4.5 * u, cy - 7 * u), (cx - 4.5 * u, cy + 7 * u), (cx + 7.5 * u, cy)], fill="#ffffff")
    return im.resize((size, size), Image.LANCZOS)


def smartlink_mark(size: int = 16) -> Any:
    """The SmartLink Health logo (same pixels as the agent's tray icon) as a PIL image, or None without Pillow."""
    try:
        from PIL import Image

        from oregon_sync.agent.tray_logo import LOGO_BGRA_B64
    except ImportError:
        return None
    return Image.frombytes("RGBA", (size, size), base64.b64decode(LOGO_BGRA_B64[size]), "raw", "BGRA")


class ConsoleApp(tk.Tk):
    def __init__(self, queries: Path = tool.DEFAULT_QUERIES, packs: Path = tool.DEFAULT_OUT,
                 results: Path = tool.DEFAULT_RESULTS, key_file: Path = tool.DEFAULT_KEY_FILE,
                 settings_file: Path = core.SETTINGS_FILE, history: core.History | None = None) -> None:
        super().__init__()
        self.queries, self.packs_dir, self.results_dir, self.key_file = queries, packs, results, key_file
        self.settings_file = settings_file
        self.settings = core.load_settings(settings_file)
        self.history = history or core.History()
        self.done: queue.Queue = queue.Queue()
        self.aws: core.ConsoleAws | None = None
        self.published: set[str] | None = None
        self.health_state = "unknown"                     # unknown / checking / ok / partial / down
        self.in_window: bool | None = None
        self.busy: set[str] = set()                        # areas with work in flight: publish, run, health, s3
        self.runs: list[dict] = []
        self.current_file: Path | None = None
        self.loaded_text = ""
        self.daytime: set[str] = set()
        self.title("Oregon query console")
        self.geometry("1320x860")
        self.minsize(1100, 700)
        self._style()
        self._icon()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind_all("<Control-s>", lambda _e: self._save())
        self._timer = self.after(100, self._drain)
        self.after_idle(self.reload_all)

    # ---------- background work: fn runs on a thread, on_done(value, error) runs back on the UI thread
    def _bg(self, area: str, fn, on_done, *args) -> None:
        self.busy.add(area)
        self._refresh_buttons()

        def work() -> None:
            try:
                self.done.put((area, on_done, fn(*args), None))
            except Exception as exc:  # noqa: BLE001 - a failed task is shown, never kills the window
                self._log_error(exc)
                self.done.put((area, on_done, None, _plain(exc)))
        threading.Thread(target=work, daemon=True).start()

    def _drain(self) -> None:
        try:
            while True:
                area, on_done, value, err = self.done.get_nowait()
                self.busy.discard(area)
                try:
                    on_done(value, err)
                except Exception as exc:  # noqa: BLE001 - one failing handler must not stop the UI loop
                    self._log_error(exc)
                    self.status.set(f"Internal error: {_plain(exc)} (logged to {ERROR_LOG})")
                self._refresh_buttons()
                self._refresh_cards()
        except queue.Empty:
            pass
        self._timer = self.after(150, self._drain)

    def _post(self, fn, *args) -> None:
        """Run fn(*args) on the UI thread (from a worker)."""
        self.done.put(("", lambda _v, _e: fn(*args), None, None))

    @staticmethod
    def _log_error(exc: BaseException) -> None:
        try:
            ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
            with ERROR_LOG.open("a", encoding="utf-8") as fh:
                fh.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S}\n{''.join(traceback.format_exception(exc))}")
        except OSError:
            pass

    def report_callback_exception(self, exc, val, tb) -> None:
        self._log_error(val)
        self.status.set(f"Internal error: {_plain(val)} (logged to {ERROR_LOG})")

    # ---------- look
    def _style(self) -> None:
        import tkinter.font as tkfont
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            tkfont.nametofont(name).configure(family="Segoe UI", size=10)
        s = ttk.Style(self)
        s.theme_use("clam")
        self.configure(bg=BG)
        s.configure(".", background=BG, font=("Segoe UI", 10))
        for w in ("TFrame", "TLabel", "TCheckbutton", "TRadiobutton"):
            s.configure(w, background=BG)
        s.configure("TLabelframe", background=BG, bordercolor=LINE)
        s.configure("TLabelframe.Label", background=BG, foreground=BRAND_DARK, font=("Segoe UI", 10, "bold"))
        s.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 0, 0, 0))
        s.configure("TNotebook.Tab", padding=(18, 7), background="#e6ebf1", foreground="#45535d", borderwidth=0,
                    lightcolor="#e6ebf1", darkcolor="#e6ebf1", bordercolor=LINE)
        s.map("TNotebook.Tab", background=[("selected", CARD), ("active", "#eef2f7")],
              lightcolor=[("selected", CARD)], darkcolor=[("selected", CARD)],
              foreground=[("selected", BRAND_DARK)], expand=[("selected", (0, 0, 0, 0))])
        for w in ("TEntry", "TCombobox", "TSpinbox"):
            s.configure(w, fieldbackground=CARD, bordercolor=LINE, lightcolor=CARD, darkcolor=CARD, padding=(6, 3))
            s.map(w, bordercolor=[("focus", BRAND)])
        s.map("TCombobox", fieldbackground=[("readonly", CARD)], selectbackground=[("readonly", CARD)],
              selectforeground=[("readonly", "#1d2b36")])
        s.configure("Treeview", rowheight=26, fieldbackground=CARD, background=CARD)
        s.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), background="#e3e8ef", padding=(6, 4))
        s.map("Treeview", background=[("selected", "#cfe0f5")], foreground=[("selected", "#1d2b36")])
        s.configure("TButton", padding=(12, 5), background=CARD, foreground="#1d2b36", bordercolor="#c3ccd7",
                    lightcolor=CARD, darkcolor=CARD, focuscolor=CARD, relief="solid", borderwidth=1)
        s.map("TButton", background=[("disabled", "#f1f3f6"), ("pressed", "#dfe7f2"), ("active", "#eef3fa")],
              bordercolor=[("active", BRAND)], foreground=[("disabled", "#9aa5ae")])
        s.configure("Accent.TButton", background=BRAND, foreground="#ffffff", font=("Segoe UI", 10, "bold"),
                    bordercolor=BRAND, lightcolor=BRAND, darkcolor=BRAND, focuscolor=BRAND, padding=(16, 6))
        s.map("Accent.TButton", background=[("disabled", "#9fb3cf"), ("pressed", "#1c3860"), ("active", BRAND_DARK)],
              bordercolor=[("disabled", "#9fb3cf"), ("active", BRAND_DARK)], foreground=[("disabled", "#eef2f7")])
        s.configure("Muted.TLabel", foreground=MUTED)
        s.configure("Head.TLabel", font=("Segoe UI", 15, "bold"), foreground=BRAND_DARK)
        s.configure("Bold.TLabel", font=("Segoe UI", 10, "bold"))

    def _icon(self) -> None:
        self.logo = self.mark = None
        try:
            from PIL import ImageTk
        except ImportError:
            return
        icons = [ImageTk.PhotoImage(console_logo(s), master=self) for s in (64, 48, 32, 16)]
        self.iconphoto(True, *icons)
        self.icons = icons                                 # keep references or Tk drops the images
        self.logo = ImageTk.PhotoImage(console_logo(40), master=self)
        self.mark = ImageTk.PhotoImage(smartlink_mark(16), master=self)

    # ---------- layout
    def _build(self) -> None:
        top = ttk.Frame(self, padding=(14, 10, 14, 6))
        top.pack(fill="x")
        if self.logo is not None:
            ttk.Label(top, image=self.logo).pack(side="left", padx=(0, 10))
        titles = ttk.Frame(top)
        titles.pack(side="left")
        ttk.Label(titles, text="Oregon query console", style="Head.TLabel").pack(anchor="w")
        ttk.Label(titles, text=" SmartLink Health  ·  signed query packs over SQS", image=self.mark or "", compound="left",
                  style="Muted.TLabel").pack(anchor="w")
        self.deep_btn = ttk.Button(top, text="Deep check", command=lambda: self._health(True))
        self.deep_btn.pack(side="right")
        self.ping_btn = ttk.Button(top, text="Ping agent", command=lambda: self._health(False))
        self.ping_btn.pack(side="right", padx=6)
        self.update_btn = ttk.Button(top, text="Update agent", command=self._update_agent)
        self.update_btn.pack(side="right", padx=(0, 6))
        self.health_lbl = ttk.Label(top, text="Agent: not checked", style="Bold.TLabel")
        self.health_lbl.pack(side="right", padx=(4, 10))
        self.health_dot = tk.Canvas(top, width=14, height=14, bg=BG, highlightthickness=0)
        self.health_dot.pack(side="right")
        self.bucket_var = tk.StringVar(value=self.settings["bucket"])
        box = ttk.Combobox(top, textvariable=self.bucket_var, values=core.BUCKETS, width=14, state="readonly")
        box.pack(side="right", padx=(4, 18))
        box.bind("<<ComboboxSelected>>", lambda _e: self._aws_changed())
        ttk.Label(top, text="Bucket").pack(side="right")
        self.profile_var = tk.StringVar(value=self.settings["profile"])
        prof = ttk.Entry(top, textvariable=self.profile_var, width=20)
        prof.pack(side="right", padx=(4, 12))
        prof.bind("<FocusOut>", lambda _e: self._aws_changed())
        prof.bind("<Return>", lambda _e: self._aws_changed())
        ttk.Label(top, text="AWS profile").pack(side="right")

        strip = ttk.Frame(self, padding=(14, 4, 14, 0))
        strip.pack(fill="x")
        self.cards = []
        for i, (num, title, hint) in enumerate(STEPS):
            card = tk.Frame(strip, bg=CARD, highlightthickness=1, highlightbackground=LINE, cursor="hand2")
            card.grid(row=0, column=2 * i, sticky="nsew")
            strip.columnconfigure(2 * i, weight=1, uniform="card")
            if i < len(STEPS) - 1:
                tk.Label(strip, text="›", bg=BG, fg=GREY, font=("Segoe UI", 18)).grid(row=0, column=2 * i + 1, padx=4)
            bar = tk.Frame(card, bg=GREY, height=4)
            bar.pack(fill="x")
            head = tk.Label(card, text=f"{num}  {title}", bg=CARD, fg=BRAND_DARK, font=("Segoe UI", 11, "bold"), anchor="w")
            head.pack(fill="x", padx=10, pady=(6, 0))
            text = tk.Label(card, text=hint, bg=CARD, fg=MUTED, font=("Segoe UI", 9), anchor="w", justify="left",
                            wraplength=210)
            text.pack(fill="x", padx=10, pady=(0, 8))
            for w in (card, head, text, bar):
                w.bind("<Button-1>", lambda _e, n=i: self.nb.select(min(n, 1) if n < 2 else n - 1))
            self.cards.append((bar, text))

        self.nb = ttk.Notebook(self, padding=(14, 10))
        self.nb.pack(fill="both", expand=True)
        self.nb.add(self._queries_tab(), text="1  Queries")
        self.nb.add(self._packs_tab(), text="2-3  Build and publish")
        self.nb.add(self._run_tab(), text="4  Run")
        self.nb.add(self._results_tab(), text="5  Results")
        self.nb.add(self._history_tab(), text="History")

        self.status = tk.StringVar(value="Loading...")
        ttk.Label(self, textvariable=self.status, padding=(14, 4), anchor="w", relief="sunken").pack(fill="x", side="bottom")
        self._paint_health()

    @staticmethod
    def _tree(parent, cols: tuple[tuple[str, str, int], ...], select: str = "browse", height: int = 10) -> ttk.Treeview:
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[c for c, _, _ in cols], show="headings", selectmode=select, height=height)
        for c, title, width in cols:
            tree.heading(c, text=title, anchor="w")
            tree.column(c, width=width, anchor="w", stretch=c == cols[-1][0])
        ys = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        for tag, color in (("bad", RED), ("changed", AMBER), ("ok", GREEN), ("running", BLUE), ("muted", MUTED)):
            tree.tag_configure(tag, foreground=color)
        return tree

    # ---------- 1 Queries
    def _queries_tab(self) -> ttk.Frame:
        tab = ttk.Frame(self.nb, padding=8)
        pane = ttk.PanedWindow(tab, orient="horizontal")
        pane.pack(fill="both", expand=True)
        left = ttk.Frame(pane, padding=(0, 0, 8, 0))
        bar = ttk.Frame(left)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="+ New report", command=self._new_report).pack(side="left")
        ttk.Button(bar, text="Reload", command=self.reload_all).pack(side="left", padx=6)
        self.q_summary = ttk.Label(bar, text="", style="Muted.TLabel")
        self.q_summary.pack(side="left", padx=6)
        self.q_tree = ttk.Treeview(left, columns=("ids", "state"), show="tree headings", selectmode="browse")
        self.q_tree.heading("#0", text="File", anchor="w")
        self.q_tree.heading("ids", text="Query ids", anchor="w")
        self.q_tree.heading("state", text="State", anchor="w")
        self.q_tree.column("#0", width=290)
        self.q_tree.column("ids", width=120)
        self.q_tree.column("state", width=150)
        for tag, color in (("bad", RED), ("changed", AMBER), ("ok", GREEN), ("group", BRAND_DARK)):
            self.q_tree.tag_configure(tag, foreground=color)
        self.q_tree.tag_configure("group", font=("Segoe UI", 10, "bold"))
        self.q_tree.pack(fill="both", expand=True)
        self.q_tree.bind("<<TreeviewSelect>>", lambda _e: self._open_selected())
        pane.add(left, weight=2)

        right = ttk.Frame(pane, padding=(8, 0, 0, 0))
        head = ttk.Frame(right)
        head.pack(fill="x", pady=(0, 6))
        self.file_lbl = ttk.Label(head, text="Pick a query on the left", style="Bold.TLabel")
        self.file_lbl.pack(side="left")
        self.dirty_lbl = ttk.Label(head, text="", foreground=AMBER)
        self.dirty_lbl.pack(side="left", padx=8)
        self.save_btn = ttk.Button(head, text="Save  (Ctrl+S)", style="Accent.TButton", command=self._save)
        self.save_btn.pack(side="right")
        ttk.Button(head, text="Revert", command=self._revert).pack(side="right", padx=6)
        ttk.Button(head, text="Check", command=self._check_editor).pack(side="right")
        box = ttk.Frame(right)
        box.pack(fill="both", expand=True)
        self.editor = tk.Text(box, wrap="none", undo=True, font=("Consolas", 10), bg=CARD, relief="flat",
                              highlightthickness=1, highlightbackground=LINE, highlightcolor=BRAND, padx=8, pady=6,
                              state="disabled")
        ys = ttk.Scrollbar(box, orient="vertical", command=self.editor.yview)
        xs = ttk.Scrollbar(box, orient="horizontal", command=self.editor.xview)
        self.editor.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.editor.pack(fill="both", expand=True)
        self.editor.tag_configure("kw", foreground=BRAND, font=("Consolas", 10, "bold"))
        self.editor.tag_configure("comment", foreground="#6a8a6a")
        self.editor.tag_configure("string", foreground="#a0522d")
        self.editor.bind("<<Modified>>", self._edited)
        self.check_lbl = tk.Label(right, text="", bg=BG, anchor="w", justify="left", font=("Segoe UI", 9))
        self.check_lbl.pack(fill="x", pady=(6, 0))
        self._highlight_job = None
        pane.add(right, weight=3)
        return tab

    def _fill_queries(self, files: list[core.QueryFile], changes: dict[str, str]) -> None:
        keep = self.current_file
        self.q_tree.delete(*self.q_tree.get_children())
        groups = {f: self.q_tree.insert("", "end", text=f, open=True, tags=("group",)) for f in core.FOLDERS}
        errors = changed = 0
        for f in files:
            moved = sorted({changes[i] for i in f.ids if i in changes})
            if f.error:
                state, tag, errors = "fails check", "bad", errors + 1
            elif moved:
                state, tag, changed = ", ".join(moved) + " - not in a pack", "changed", changed + 1
            else:
                state, tag = "ok", "ok"
            self.q_tree.insert(groups[f.folder], "end", iid=self._iid(f.path), text=f.path.name, values=(" ".join(f.ids), state),
                               tags=(tag,))
        removed = sorted(i for i, c in changes.items() if c == "removed")
        self.q_summary.config(text=f"{len(files)} files · {changed} changed · {errors} failing"
                              + (f" · removed: {', '.join(removed)}" if removed else ""))
        self.q_stats = (len(files), changed + len(removed), errors)
        if keep and self.q_tree.exists(self._iid(keep)):
            self.q_tree.selection_set(self._iid(keep))

    @staticmethod
    def _iid(path: Path) -> str:
        """Tree id of a query file: folder/name (Tk mangles backslashes, so never the Windows path)."""
        return f"{path.parent.name}/{path.name}"

    def _open_selected(self) -> None:
        sel = self.q_tree.selection()
        if not sel or not sel[0].endswith(".sql"):
            return
        path = self.queries / sel[0]
        if path == self.current_file:
            return
        if self._dirty() and not self._confirm_discard():
            self.q_tree.selection_set(self._iid(self.current_file))
            return
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            messagebox.showerror("Cannot open", f"{path.name}: {_plain(exc)}", parent=self)
            return
        self.current_file, self.loaded_text = path, text
        self.editor.configure(state="normal")
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", text)
        self.editor.edit_reset()
        self.editor.edit_modified(False)
        self.file_lbl.config(text=f"{path.parent.name} / {path.name}")
        self._highlight()
        self._check_editor()
        self._paint_dirty()

    def _editor_text(self) -> str:
        return self.editor.get("1.0", "end-1c")

    def _dirty(self) -> bool:
        return self.current_file is not None and self._editor_text() != self.loaded_text

    def _confirm_discard(self) -> bool:
        answer = messagebox.askyesnocancel("Unsaved changes", f"Save the changes to {self.current_file.name} first?",
                                           parent=self)
        if answer is None:
            return False
        return self._save() if answer else True

    def _edited(self, _e=None) -> None:
        if not self.editor.edit_modified():
            return
        self.editor.edit_modified(False)
        self._paint_dirty()
        if self._highlight_job:
            self.after_cancel(self._highlight_job)
        self._highlight_job = self.after(350, self._highlight)

    def _paint_dirty(self) -> None:
        self.dirty_lbl.config(text="● unsaved changes" if self._dirty() else "")

    def _highlight(self) -> None:
        self._highlight_job = None
        text = self._editor_text()
        for tag in ("kw", "comment", "string"):
            self.editor.tag_remove(tag, "1.0", "end")
        for tag, pattern in (("kw", SQL_WORDS), ("string", re.compile(r"'(?:[^']|'')*'")),
                             ("comment", re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL))):
            for m in pattern.finditer(text):
                self.editor.tag_add(tag, f"1.0+{m.start()}c", f"1.0+{m.end()}c")

    def _check_editor(self) -> list[core.QueryCheck]:
        if self.current_file is None:
            return []
        checks = core.check_text(self.current_file.name, self._editor_text())
        good = all(c.ok for c in checks)
        lines = [f"{'✓' if c.ok else '✗'} {c.id}: {c.message}" for c in checks]
        self.check_lbl.config(text="\n".join(lines) + "\nOutput columns are checked by the agent when it runs "
                              "(no patient identifiers).", fg=GREEN if good else RED)
        return checks

    def _save(self) -> bool:
        if self.current_file is None or not self._dirty():
            return True
        checks = self._check_editor()
        if not all(c.ok for c in checks) and not messagebox.askyesno(
                "Check failed", "This SQL fails the pack check, so Build will refuse it. Save anyway?", parent=self):
            return False
        try:
            core.save_query(self.queries, self.current_file, self._editor_text())
        except (core.ConsoleError, OSError) as exc:
            messagebox.showerror("Not saved", _plain(exc), parent=self)
            return False
        self.loaded_text = self._editor_text()
        self._paint_dirty()
        self.status.set(f"Saved {self.current_file.name}")
        self.reload_queries()
        return True

    def _revert(self) -> None:
        if self.current_file is None or not self._dirty():
            return
        if messagebox.askyesno("Revert", f"Throw away the edits to {self.current_file.name}?", parent=self):
            path, self.current_file = self.current_file, None
            self.q_tree.selection_remove(self.q_tree.selection())
            self.q_tree.selection_set(self._iid(path))

    def _new_report(self) -> None:
        if self._dirty() and not self._confirm_discard():
            return
        rid = core.next_report_id(self.queries)
        title = simpledialog.askstring("New report", f"Title for report {rid} (e.g. 'visits by year'):", parent=self)
        if not title:
            return
        try:
            path = core.new_report(self.queries, rid, title)
        except core.ConsoleError as exc:
            messagebox.showerror("Not created", _plain(exc), parent=self)
            return
        self.history.add(kind="new_report", target=rid, status="ok", detail=path.name)
        self.reload_queries()
        self.q_tree.selection_set(self._iid(path))
        self.q_tree.see(self._iid(path))

    # ---------- 2-3 Build and publish
    def _packs_tab(self) -> ttk.Frame:
        tab = ttk.Frame(self.nb, padding=8)
        build = ttk.Labelframe(tab, text="2  Build and sign a new pack", padding=10)
        build.pack(side="left", fill="both", expand=True, padx=(0, 8))
        row = ttk.Frame(build)
        row.pack(fill="x")
        ttk.Label(row, text="Version").pack(side="left")
        self.version_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.version_var, width=14).pack(side="left", padx=6)
        self.build_btn = ttk.Button(row, text="Build pack", style="Accent.TButton", command=self._build_pack)
        self.build_btn.pack(side="left", padx=6)
        self.build_lbl = ttk.Label(build, text="", style="Muted.TLabel", wraplength=520, justify="left")
        self.build_lbl.pack(fill="x", pady=(6, 6))
        ttk.Label(build, text="Queries in the next pack - click 'Runs' to allow one in clinic hours (daytime)",
                  style="Bold.TLabel").pack(anchor="w")
        self.day_tree = self._tree(build, (("id", "Id", 80), ("runs", "Runs", 130), ("change", "Since last pack", 140),
                                           ("origin", "File", 300)))
        self.day_tree.bind("<Button-1>", self._toggle_daytime)

        pub = ttk.Labelframe(tab, text="3  Packs on this PC - publish to S3", padding=10)
        pub.pack(side="left", fill="both", expand=True)
        row = ttk.Frame(pub)
        row.pack(fill="x", pady=(0, 6))
        self.publish_btn = ttk.Button(row, text="Publish selected", style="Accent.TButton", command=self._publish)
        self.publish_btn.pack(side="left")
        self.s3_btn = ttk.Button(row, text="Check S3", command=self.reload_s3)
        self.s3_btn.pack(side="left", padx=6)
        self.pub_lbl = ttk.Label(pub, text="", style="Muted.TLabel", wraplength=520, justify="left")
        self.pub_lbl.pack(fill="x", pady=(0, 6))
        self.pack_tree = self._tree(pub, (("version", "Version", 110), ("queries", "Queries", 70), ("daytime", "Daytime", 160),
                                          ("created", "Built (UTC)", 150), ("live", "In S3", 120)))
        return tab

    def _fill_packs(self, packs: list[core.PackInfo], changes: dict[str, str]) -> None:
        self.local = packs
        self.version_var.set(core.next_version([p.version for p in packs] + sorted(self.published or ()), date.today()))
        if not self.daytime and packs:
            self.daytime = set(packs[0].daytime)
        last = packs[0].version if packs else None
        pending = len(changes)
        self.build_lbl.config(text=(f"{pending} change(s) since pack {last}." if last else "No pack built on this PC yet.")
                              + (" Nothing new to build." if last and not pending else "")
                              + f"  Signs with the key in {self.key_file}.")
        self.day_tree.delete(*self.day_tree.get_children())
        for f in self.q_files:
            if f.error:
                continue
            for qid in f.ids:
                self.day_tree.insert("", "end", iid=qid, values=(qid, self._runs_text(qid), changes.get(qid, ""), f.path.name),
                                     tags=("changed",) if qid in changes else ())
        self._fill_pack_tree()
        self._fill_run_packs()

    def _runs_text(self, qid: str) -> str:
        return "☀ daytime + night" if qid in self.daytime else "☾ night only"

    def _toggle_daytime(self, event) -> None:
        if self.day_tree.identify_column(event.x) != "#2":
            return
        qid = self.day_tree.identify_row(event.y)
        if not qid:
            return
        self.daytime ^= {qid}
        self.day_tree.set(qid, "runs", self._runs_text(qid))

    def _fill_pack_tree(self) -> None:
        self.pack_tree.delete(*self.pack_tree.get_children())
        for p in getattr(self, "local", []):
            live = "?" if self.published is None else ("yes" if p.version in self.published else "no")
            self.pack_tree.insert("", "end", iid=p.version, values=(p.version, p.count, " ".join(p.daytime) or "-",
                                                                    p.created_at.replace("T", " ").rstrip("Z"), live),
                                  tags=("ok",) if live == "yes" else ("changed",) if live == "no" else ("muted",))
        if self.published is None:
            self.pub_lbl.config(text=f"S3 status not known yet - press 'Check S3' (bucket {self.bucket_var.get()}).")
        else:
            self.pub_lbl.config(text=f"Bucket {self.bucket_var.get()}: {len(self.published)} pack(s) live. Versions are "
                                     "immutable - to change a published pack, build the next version.")

    def _build_pack(self) -> None:
        if self._dirty() and not self._confirm_discard():
            return
        version = self.version_var.get().strip()
        try:
            key = tool.read_key(self.key_file)
            heavy = tool.default_heavy_ids(q.id for q in tool.collect(self.queries))
            folder = tool.build(self.queries, self.packs_dir, version, key, set(self.daytime), heavy=heavy)
        except (tool.ToolError, qp.PackError) as exc:
            messagebox.showerror("Build refused", _plain(exc), parent=self)
            self.history.add(kind="build", target=version, status="failed", detail=_plain(exc))
            return
        prev = tool.previous_pack(self.packs_dir, version)
        lines = tool.changes(prev, folder) if prev else ["first pack"]
        self.history.add(kind="build", target=version, status="ok", detail=f"{len(lines)} change(s)")
        self.status.set(f"Built pack {version}. Next: publish it (step 3).")
        messagebox.showinfo("Pack built", f"Pack {version} is signed and ready to publish.\n\n" + "\n".join(lines[:25]),
                            parent=self)
        self.reload_queries()
        if self.pack_tree.exists(version):
            self.pack_tree.selection_set(version)

    def _publish(self) -> None:
        sel = self.pack_tree.selection()
        if not sel:
            messagebox.showinfo("Publish", "Select a pack in the list first.", parent=self)
            return
        version = sel[0]
        if self.published and version in self.published:
            messagebox.showinfo("Publish", f"{version} is already live in {self.bucket_var.get()}.", parent=self)
            return
        aws = self._aws_or_warn()
        if aws is None:
            return
        pack = next(p for p in self.local if p.version == version)
        if not messagebox.askyesno("Publish pack", f"Upload pack {version} ({pack.count} queries) to\n"
                                   f"s3://{aws.bucket}/{aws.client}/query-packs/{version}/ ?\n\n"
                                   "The agent can run its queries as soon as it is there. A published version cannot be "
                                   "changed.", parent=self):
            return
        self.status.set(f"Publishing {version} ...")

        def done(files, err) -> None:
            ok = err is None
            self.history.add(kind="publish", target=version, status="ok" if ok else "failed",
                             detail=f"{len(files)} files to {aws.bucket}" if ok else err)
            if ok:
                self.status.set(f"Published {version} to {aws.bucket}. Next: run reports (step 4).")
                self.published = (self.published or set()) | {version}
                self._fill_pack_tree()
                self._fill_run_packs(select=version)
            else:
                self.status.set(f"Publish failed: {err}")
                messagebox.showerror("Publish failed", err, parent=self)
        self._bg("publish", aws.publish, done, self.packs_dir / version)

    # ---------- 4 Run
    def _run_tab(self) -> ttk.Frame:
        tab = ttk.Frame(self.nb, padding=8)
        left = ttk.Labelframe(tab, text="Pick reports", padding=10)
        left.pack(side="left", fill="both", expand=True, padx=(0, 8))
        row = ttk.Frame(left)
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Pack").pack(side="left")
        self.run_pack_var = tk.StringVar()
        self.run_pack_box = ttk.Combobox(row, textvariable=self.run_pack_var, width=14, state="readonly")
        self.run_pack_box.pack(side="left", padx=6)
        self.run_pack_box.bind("<<ComboboxSelected>>", lambda _e: self._fill_run_reports())
        ttk.Label(row, text="Wait up to (min)").pack(side="left", padx=(12, 0))
        self.wait_var = tk.IntVar(value=int(self.settings["wait_min"]))
        ttk.Spinbox(row, from_=1, to=600, textvariable=self.wait_var, width=5).pack(side="left", padx=6)
        self.run_btn = ttk.Button(row, text="Run selected", style="Accent.TButton", command=self._run)
        self.run_btn.pack(side="right")
        self.run_lbl = ttk.Label(left, text="Ctrl/Shift-click to pick several. They run one after another on the agent.",
                                 style="Muted.TLabel", wraplength=520, justify="left")
        self.run_lbl.pack(fill="x", pady=(0, 6))
        self.report_tree = self._tree(left, (("id", "Id", 80), ("runs", "Runs", 110), ("origin", "File", 320)),
                                      select="extended")
        right = ttk.Labelframe(tab, text="Runs this session", padding=10)
        right.pack(side="left", fill="both", expand=True)
        row = ttk.Frame(right)
        row.pack(fill="x", pady=(0, 6))
        ttk.Button(row, text="Open CSV", command=lambda: self._open_path(self._run_file())).pack(side="left")
        self.runs_tree = self._tree(right, (("time", "Sent", 80), ("report", "Report", 70), ("pack", "Pack", 100),
                                            ("status", "Status", 170), ("rows", "Rows", 70), ("file", "File", 240)))
        self.runs_tree.bind("<Double-1>", lambda _e: self._open_path(self._run_file()))
        return tab

    def _fill_run_packs(self, select: str | None = None) -> None:
        versions = [p.version for p in getattr(self, "local", [])]
        live = [v for v in versions if self.published and v in self.published]
        self.run_pack_box.config(values=versions)
        current = select or (self.run_pack_var.get() if self.run_pack_var.get() in versions else None)
        current = current or (live[0] if live else versions[0] if versions else "")
        self.run_pack_var.set(current)
        self._fill_run_reports()

    def _fill_run_reports(self) -> None:
        self.report_tree.delete(*self.report_tree.get_children())
        pack = next((p for p in getattr(self, "local", []) if p.version == self.run_pack_var.get()), None)
        if pack is None:
            return
        for q in pack.queries:
            self.report_tree.insert("", "end", iid=q.id, values=(q.id, "☾ night only" if q.after_hours else "☀ any time",
                                                                 q.origin))
        live = self.published is not None and pack.version in self.published
        note = "" if live else ("  ⚠ This pack is not published yet - the agent cannot run it." if self.published is not None
                                else "  (S3 status unknown - press 'Check S3' on the Build and publish tab.)")
        window = {True: "Agent is inside its night window.", False: "Agent is OUTSIDE its night window: only ☀ queries run "
                  "now; ☾ ones fail with OUTSIDE_WINDOW.", None: "Ping the agent to see whether it is inside its window."}
        self.run_lbl.config(text=f"{window[self.in_window]}{note}")

    def _run(self) -> None:
        reports = list(self.report_tree.selection())
        pack = self.run_pack_var.get()
        if not reports or not pack:
            messagebox.showinfo("Run", "Pick a pack and at least one report.", parent=self)
            return
        aws = self._aws_or_warn()
        if aws is None:
            return
        wait_s = max(int(self.wait_var.get() or 1), 1) * 60
        if not messagebox.askyesno("Run reports", f"Send {len(reports)} report(s) from pack {pack} to the agent on ONA0067?\n"
                                   f"{', '.join(reports)}\n\nEach waits up to {wait_s // 60} min for its result.",
                                   parent=self):
            return
        self.settings["wait_min"] = wait_s // 60
        core.save_settings(self.settings_file, self.settings)
        out = self.results_dir / datetime.now().strftime("%Y%m%d")
        rows = []
        for rid in reports:
            row = {"time": datetime.now().strftime("%H:%M:%S"), "report": rid, "pack": pack, "status": "queued", "rows": "",
                   "file": ""}
            row["iid"] = self.runs_tree.insert("", 0, values=self._run_values(row), tags=("muted",))
            rows.append(row)
            self.runs.append(row)

        def work() -> int:
            failures = 0
            for n, row in enumerate(rows, start=1):
                self._post(self._update_run, row, {"status": f"running ({n} of {len(rows)})"})
                try:
                    path = aws.run_report(pack, row["report"], out, wait_s)
                    count = core.data_rows(path)
                    self._post(self._update_run, row, {"status": "done", "rows": count, "file": str(path)})
                    self.history.add(kind="run_report", target=f"{row['report']} ({pack})", status="ok",
                                     detail=f"{path.name}, {count} rows")
                except Exception as exc:  # noqa: BLE001 - one failed report must not stop the rest
                    failures += 1
                    self._post(self._update_run, row, {"status": f"failed: {_plain(exc)[:120]}"})
                    self.history.add(kind="run_report", target=f"{row['report']} ({pack})", status="failed",
                                     detail=_plain(exc))
            return failures

        def done(failures, err) -> None:
            self.status.set(err or f"Run finished: {len(rows) - failures} done, {failures} failed. CSVs in {out}")
            self.reload_results()
            self._fill_history()
        self.status.set(f"Sent {len(rows)} report(s); waiting for the agent ...")
        self._bg("run", work, done)

    @staticmethod
    def _run_values(row: dict) -> tuple:
        return row["time"], row["report"], row["pack"], row["status"], row["rows"], Path(row["file"]).name if row["file"] else ""

    def _update_run(self, row: dict, changes: dict) -> None:
        row.update(changes)
        status = row["status"]
        tag = "ok" if status == "done" else "bad" if status.startswith("failed") else "running"
        self.runs_tree.item(row["iid"], values=self._run_values(row), tags=(tag,))
        self._refresh_cards()

    def _run_file(self) -> Path | None:
        sel = self.runs_tree.selection()
        row = next((r for r in self.runs if sel and r["iid"] == sel[0]), None)
        return Path(row["file"]) if row and row["file"] else None

    # ---------- 5 Results
    def _results_tab(self) -> ttk.Frame:
        tab = ttk.Frame(self.nb, padding=8)
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=(0, 6))
        ttk.Button(row, text="Open CSV", style="Accent.TButton", command=lambda: self._open_path(self._result_file())).pack(
            side="left")
        ttk.Button(row, text="Open folder", command=lambda: self._open_path(
            (self._result_file() or self.results_dir / "x").parent)).pack(side="left", padx=6)
        ttk.Button(row, text="Refresh", command=self.reload_results).pack(side="left")
        ttk.Label(row, text=f"Folder: {self.results_dir}  ·  counts-only reports; patient-level files stay on ONA0067",
                  style="Muted.TLabel").pack(side="left", padx=10)
        self.res_tree = self._tree(tab, (("day", "Day", 90), ("file", "File", 420), ("rows", "Rows", 90), ("size", "Size", 90),
                                         ("modified", "Saved", 150)))
        self.res_tree.bind("<Double-1>", lambda _e: self._open_path(self._result_file()))
        return tab

    def _fill_results(self, files: list[tuple[core.ResultFile, int | None]]) -> None:
        self.res_tree.delete(*self.res_tree.get_children())
        self.res_paths = {}
        for n, (f, rows) in enumerate(files):
            self.res_paths[f"r{n}"] = f.path
            self.res_tree.insert("", "end", iid=f"r{n}", values=(f.day, f.path.name, "" if rows is None else f"{rows:,}",
                                                                     _size(f.size), f"{f.modified:%Y-%m-%d %H:%M}"))
        self.result_stats = files

    def _result_file(self) -> Path | None:
        sel = self.res_tree.selection()
        return self.res_paths.get(sel[0]) if sel else None

    # ---------- history
    def _history_tab(self) -> ttk.Frame:
        tab = ttk.Frame(self.nb, padding=8)
        ttk.Label(tab, text=f"What this console did (kept in {self.history.path}; no report data).",
                  style="Muted.TLabel").pack(anchor="w", pady=(0, 6))
        self.hist_tree = self._tree(tab, (("at", "When", 150), ("kind", "Action", 110), ("target", "Target", 200),
                                          ("status", "Status", 80), ("detail", "Detail", 500)))
        return tab

    def _fill_history(self) -> None:
        self.hist_tree.delete(*self.hist_tree.get_children())
        for r in self.history.read():
            self.hist_tree.insert("", "end", values=(r.get("at", ""), r.get("kind", ""), r.get("target", ""),
                                                     r.get("status", ""), r.get("detail", "")),
                                  tags=("bad",) if r.get("status") == "failed" else ())

    # ---------- health
    def _health(self, deep: bool) -> None:
        aws = self._aws_or_warn()
        if aws is None:
            return
        self.health_state = "checking"
        self._paint_health("Agent: checking ..." + (" (EHR + PM too)" if deep else ""))

        def done(lines, err) -> None:
            if err:
                self.health_state, self.in_window = "down", None
                self._paint_health("Agent: NOT answering")
                self.history.add(kind="deep_check" if deep else "ping", target="agent", status="failed", detail=err)
                messagebox.showwarning("Agent not answering", f"{err}\n\nIt may be stopped, signed out, or the machine "
                                       "restarted. On ONA0067 run 6_restart.cmd.", parent=self)
            else:
                failed = any("FAILED" in x or "NOT set" in x for x in lines)
                self.health_state = "partial" if failed else "ok"
                self.in_window = any(x == "inside the night window: yes" for x in lines)
                self._paint_health("Agent: " + ("running, with problems" if failed else "running"))
                self.history.add(kind="deep_check" if deep else "ping", target="agent",
                                 status="partial" if failed else "ok", detail="; ".join(lines))
                messagebox.showinfo("Agent health", "\n".join(lines), parent=self)
            self._fill_run_reports()
            self._fill_history()
        self._bg("health", aws.health, done, deep)

    def _update_agent(self) -> None:
        """Restart the agent on the latest published release (its launcher starts the new version): the running and the
        latest version are checked first, the update needs a yes, then the console waits until the agent answers again."""
        aws = self._aws_or_warn()
        if aws is None:
            return
        self.health_state = "checking"
        self._paint_health("Agent: checking versions ...")

        def got(versions, err) -> None:
            if err:
                self.health_state = "down"
                self._paint_health("Agent: NOT answering")
                messagebox.showwarning("Update agent", f"{err}\n\nThe agent must be running to update it. On ONA0067 run "
                                       "6_restart.cmd.", parent=self)
                return
            running, latest = versions
            self.health_state = "ok"
            self._paint_health(f"Agent: running {running}")
            vkey = lambda v: ar.version_key(v) if v and ar.is_release_version(v) else (-1, -1, -1)
            built = core.newest_built_release(release_tool.DEFAULT_OUT)
            to_publish = built if vkey(built) > vkey(latest) else None
            target = to_publish or latest
            if not target or vkey(target) <= vkey(running):
                messagebox.showinfo("Update agent", f"The agent already runs {running}; there is no newer release (published: "
                                    f"{latest or 'none'}, built on this PC: {built or 'none'}).\n\nBuild a new release "
                                    "first (agent_release_tool build).", parent=self)
                return
            first = f"Publish {target} (built on this PC) and update" if to_publish else "Update"
            if not messagebox.askyesno("Update agent", f"{first} the agent from {running} to {target}, then restart it?\n\n"
                                       "It installs the release, answers, stops and starts again on the new version "
                                       "(about 1-5 minutes). A command it is running now finishes first.", parent=self):
                return
            self.health_state = "checking"
            self._paint_health(f"Agent: {'publishing and ' if to_publish else ''}updating to {target} ...")
            self._bg("health", publish_and_update, done, target, to_publish)

        def publish_and_update(version: str, to_publish: str | None) -> list[str]:
            lines = aws.publish_release(release_tool.DEFAULT_OUT / to_publish) if to_publish else []
            return lines + aws.update_agent(version)

        def done(lines, err) -> None:
            ok = not err and lines[-1].startswith("agent restarted")
            self.health_state = "ok" if ok else "partial"
            self._paint_health(lines[-1].replace("agent restarted: ", "Agent: ") if ok else "Agent: update not finished")
            self.history.add(kind="update_agent", target="agent", status="ok" if ok else "failed",
                             detail=err or "; ".join(lines))
            self._fill_history()
            (messagebox.showinfo if ok else messagebox.showwarning)("Update agent", err or "\n".join(lines), parent=self)
        self._bg("health", aws.agent_versions, got)

    def _paint_health(self, text: str | None = None) -> None:
        color = {"ok": GREEN, "partial": AMBER, "down": RED, "checking": BLUE}.get(self.health_state, GREY)
        self.health_dot.delete("all")
        self.health_dot.create_oval(1, 1, 13, 13, fill=color, outline=color)
        if text:
            self.health_lbl.config(text=text)

    # ---------- AWS
    def _aws_changed(self) -> None:
        profile, bucket = self.profile_var.get().strip(), self.bucket_var.get()
        if self.aws and (self.settings["profile"], self.settings["bucket"]) == (profile, bucket):
            return
        self.settings.update(profile=profile, bucket=bucket)
        core.save_settings(self.settings_file, self.settings)
        self.aws, self.published = None, None
        self._fill_pack_tree()
        self._fill_run_packs()
        self.reload_s3()

    def _aws_or_warn(self) -> core.ConsoleAws | None:
        if self.aws is None:
            try:
                self.aws = core.ConsoleAws.from_profile(self.profile_var.get().strip(), self.bucket_var.get())
            except Exception as exc:  # noqa: BLE001 - missing profile or bad AWS config file
                messagebox.showerror("AWS profile", f"Cannot use profile '{self.profile_var.get()}': {_plain(exc)}",
                                     parent=self)
                return None
        return self.aws

    # ---------- reloads
    def reload_all(self) -> None:
        self.reload_queries()
        self.reload_results()
        self._fill_history()
        self.reload_s3()

    def reload_queries(self) -> None:
        self.q_files = core.query_files(self.queries)
        changes = core.pending_changes(self.queries, self.packs_dir)
        self._fill_queries(self.q_files, changes)
        self._fill_packs(core.local_packs(self.packs_dir), changes)
        self._refresh_cards()

    def reload_results(self) -> None:
        def work() -> list:
            out = []
            for f in core.result_files(self.results_dir)[:500]:
                try:
                    out.append((f, core.data_rows(f.path)))
                except OSError:
                    out.append((f, None))
            return out
        self._bg("results", work, lambda files, err: self._fill_results(files or []))

    def reload_s3(self) -> None:
        if "s3" in self.busy:
            return
        try:
            aws = self.aws or core.ConsoleAws.from_profile(self.profile_var.get().strip(), self.bucket_var.get())
        except Exception as exc:  # noqa: BLE001 - missing profile or bad AWS config file
            self.status.set(f"AWS profile '{self.profile_var.get()}' not usable: {_plain(exc)}")
            return
        self.aws = aws

        def done(published, err) -> None:
            self.published = published
            if published is None or err:
                self.status.set(f"Could not list packs in {aws.bucket} (permission or network).")
            else:
                self.status.set(f"Ready. {len(published)} pack(s) live in {aws.bucket}.")
            self.version_var.set(core.next_version([p.version for p in self.local] + sorted(published or ()), date.today()))
            self._fill_pack_tree()
            self._fill_run_packs()
        self._bg("s3", aws.published, done)

    # ---------- pipeline cards and buttons
    def _refresh_cards(self) -> None:
        files, changed, errors = getattr(self, "q_stats", (0, 0, 0))
        local = getattr(self, "local", [])
        newest = local[0].version if local else None
        live = None if self.published is None or newest is None else newest in self.published
        running = [r for r in self.runs if r["status"].startswith(("running", "queued"))]
        last = self.runs[-1] if self.runs else None
        results = getattr(self, "result_stats", [])
        today = datetime.now().strftime("%Y%m%d")
        cards = [
            (RED if errors else AMBER if changed else GREEN,
             f"{files} files · {changed} not in a pack" + (f" · {errors} failing" if errors else "")),
            (AMBER if changed else GREEN if newest else GREY,
             f"{changed} change(s) to build" if changed else f"up to date ({newest})" if newest else "no pack yet"),
            (GREY if live is None else GREEN if live else AMBER,
             "S3 status unknown" if live is None else f"{newest} live in {self.bucket_var.get()}" if live
             else f"{newest} not published"),
            (BLUE if running else GREY if not last else GREEN if last["status"] == "done" else RED,
             f"{len(running)} running / queued" if running else
             f"last: {last['report']} {last['status'][:40]}" if last else "nothing sent yet"),
            (GREEN if results else GREY,
             f"{sum(1 for f, _ in results if f.day == today)} file(s) today · {len(results)} total"),
        ]
        for (bar, text), (color, line) in zip(self.cards, cards, strict=True):
            bar.config(bg=color)
            text.config(text=line)

    def _refresh_buttons(self) -> None:
        for btn, area in ((self.publish_btn, "publish"), (self.run_btn, "run"), (self.ping_btn, "health"),
                          (self.deep_btn, "health"), (self.update_btn, "health"), (self.s3_btn, "s3")):
            btn.state(["disabled"] if area in self.busy else ["!disabled"])

    # ---------- misc
    def _open_path(self, path: Path | None) -> None:
        if path is None:
            messagebox.showinfo("Open", "Select a file first.", parent=self)
            return
        if not path.exists():
            messagebox.showerror("Open", f"Not found: {path}", parent=self)
            return
        os.startfile(path)

    def destroy(self) -> None:
        self.after_cancel(self._timer)
        super().destroy()

    def _close(self) -> None:
        if self._dirty() and not self._confirm_discard():
            return
        if "run" in self.busy and not messagebox.askyesno(
                "Reports running", "Reports are still running. Close anyway? (They keep running on the agent; their CSVs "
                "stay in S3 and can be fetched again.)", parent=self):
            return
        self.destroy()


def _plain(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def set_taskbar_identity() -> None:
    """Own taskbar button (logo, pin, grouping) instead of Python's. Must run before the first window exists; the Start
    menu shortcut made by make_console_shortcut.py carries the same id, so a pinned shortcut and the window share a button."""
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError):
        pass


def main() -> None:
    set_taskbar_identity()
    ConsoleApp().mainloop()


if __name__ == "__main__":
    main()
