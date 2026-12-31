from __future__ import annotations
import colorsys
import hashlib
import math
import os
import queue
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime
from tkinter import filedialog, font as tkfont, messagebox, ttk
from typing import Callable, Dict, List, Optional
# Comparison engine: scan, compare by path, group by fingerprint.
OK = "OK"
MISSING = "MISSING"
SIZE_DIFF = "SIZE_DIFF"
HASH_DIFF = "HASH_DIFF"
EXTRA = "EXTRA"
ABSENT = "ABSENT"
STATUS_TEXT = {
    OK: "Same",
    MISSING: "Missing",
    SIZE_DIFF: "Size differs",
    HASH_DIFF: "Content differs",
    EXTRA: "Extra",
    ABSENT: "—",
}
CAT_TEXT = {
    "path_diff": "Differs",
    "path_missing": "Missing",
    "path_diff_missing": "Differs/missing",
    "path_extra": "Extra",
    "path_same": "Same",
}
CELL_PAD = 26
BASE_LABEL = "Baseline"
SAMPLE_BLOCK_SIZE = 64 * 1024
FULL_BLOCK_SIZE = 4 * 1024 * 1024
SAMPLE_WINDOW_COUNT = 5
# Seconds allowed after scanning ends to catch up on backlogged rows
ROW_DISPLAY_MAX_LAG_S = 0.1
# Overall progress: baseline listing / baseline compare / extra listing / extra compare
PROGRESS_BASE_LISTING_WEIGHT = 0.03
PROGRESS_BASE_COMPARE_WEIGHT = 0.80
PROGRESS_EXTRA_LISTING_WEIGHT = 0.02
PROGRESS_EXTRA_COMPARE_WEIGHT = 0.15
# Within comparison: stat / sample hash / full hash
STAGE_WEIGHT_STAT = 1
STAGE_WEIGHT_SAMPLE = 4
STAGE_WEIGHT_FULL = 16
# Dynamic chunking: target scan time per batch (seconds) and count limits by hash mode
BATCH_TARGET_SECONDS = {"none": 0.3, "sample": 0.5, "full": 0.8}
BATCH_MIN_SIZE = 16
BATCH_MAX_SIZE = {"none": 64, "sample": 96, "full": 128}
BATCH_INITIAL_SIZE = {"none": 16, "sample": 24, "full": 32}
# Result pump cadence
PUMP_TICK_MS = 20
PUMP_MAX_ROWS_PER_TICK = 500
# Highest stage weight needed by one source/path pair under this hash mode
def stage_weight_total(hash_mode: str) -> int:
    weight = STAGE_WEIGHT_STAT
    if hash_mode != "none":
        weight += STAGE_WEIGHT_SAMPLE
    if hash_mode == "full":
        weight += STAGE_WEIGHT_FULL
    return weight
# Initial batch size (later adjusted from measured elapsed time)
def initial_batch_size(hash_mode: str, remaining: int) -> int:
    if remaining <= 0:
        return 0
    return max(1, min(BATCH_INITIAL_SIZE.get(hash_mode, BATCH_INITIAL_SIZE["full"]), remaining))
# Adjust next batch size toward the target duration; at most 2x growth or 1/2 shrink per batch
def adapt_batch_size(current: int, elapsed: float, hash_mode: str, remaining: int) -> int:
    if remaining <= 0:
        return 0
    min_size = BATCH_MIN_SIZE
    max_size = BATCH_MAX_SIZE.get(hash_mode, BATCH_MAX_SIZE["full"])
    target = BATCH_TARGET_SECONDS.get(hash_mode, BATCH_TARGET_SECONDS["full"])
    if current <= 0:
        current = min_size
    if elapsed > 0:
        ideal = current * target / elapsed
    else:
        ideal = current * 2.0
    ideal = max(current * 0.5, min(current * 2.0, ideal))
    size = max(min_size, min(max_size, int(round(ideal))))
    return max(1, min(size, remaining))
# File snapshot: path, size, mtime, SHA-256
@dataclass
class FileStat:
    size: Optional[int] = None
    mtime: Optional[float] = None
    sha256: Optional[str] = None
# Comparison status of one relative path across sources
@dataclass
class DiffRow:
    rel_path: str
    statuses: List[str]
    stats: List[Optional[FileStat]]
    summary: str
# Summary of one directory comparison
@dataclass
class CompareResult:
    rows: List[DiffRow] = field(default_factory=list)
    total_files: int = 0
    same_count: int = 0
    diff_count: int = 0
    diff_missing_count: int = 0
    missing_count: int = 0
    extra_count: int = 0
    errors: List[str] = field(default_factory=list)

# SHA-256 of an empty file
def empty_sha256() -> str:
    return hashlib.sha256(b"").hexdigest()
# Merge overlapping or adjacent sample ranges
def _merge_ranges(ranges: List[tuple[int, int]]) -> List[tuple[int, int]]:
    if not ranges:
        return []
    ranges = sorted((max(0, start), end) for start, end in ranges if end > start)
    merged: List[tuple[int, int]] = []
    for start, end in ranges:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    return merged
# Build sampled ranges for basic mode
def sample_ranges(file_size: int, block_size: int = SAMPLE_BLOCK_SIZE,
                  window_count: int = SAMPLE_WINDOW_COUNT) -> List[tuple[int, int]]:
    if file_size <= 0:
        return []
    ranges: List[tuple[int, int]] = [(0, min(block_size, file_size))]
    if file_size > block_size:
        ranges.append((max(0, file_size - block_size), file_size))
    if window_count >= 3 and file_size > block_size * 2:
        middle_count = max(1, window_count - 2)
        for i in range(1, middle_count + 1):
            pos = int(file_size * i / (middle_count + 1))
            start = max(0, pos - block_size // 2)
            end = min(file_size, start + block_size)
            ranges.append((start, end))
    return _merge_ranges(ranges)
# Stream file SHA-256: sequential reader + bounded queue backpressure, real-time pause, clean abort
def sha256_of_file(
    path: str,
    chunk_size: int = FULL_BLOCK_SIZE,
    sample_only: bool = False,
    progress_cb: Optional[Callable[[float], None]] = None,
    should_pause: Optional[Callable[[], bool]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> str:
    h = hashlib.sha256()
    def report(done: int, total: int):
        if progress_cb and total > 0:
            progress_cb(min(1.0, max(0.0, done / total)))
    def read_plan(f: object):
        file_size = os.fstat(f.fileno()).st_size
        if sample_only:
            ranges = sample_ranges(file_size)
            planned = sum(end - start for start, end in ranges)
            yield ("total", planned)
            for start, end in ranges:
                f.seek(start)
                remaining = end - start
                while remaining > 0:
                    buf = f.read(min(chunk_size, remaining))
                    if not buf:
                        break
                    yield ("data", buf)
                    remaining -= len(buf)
        else:
            yield ("total", file_size)
            while True:
                buf = f.read(chunk_size)
                if not buf:
                    break
                yield ("data", buf)
    q: queue.Queue = queue.Queue(maxsize=50)
    sentinel = object()
    cancel = threading.Event()
    read_error: List[Optional[BaseException]] = [None]
    def reader():
        try:
            with open(path, "rb") as f:
                for item in read_plan(f):
                    while True:
                        if cancel.is_set():
                            return
                        try:
                            q.put(item, timeout=0.05)
                            break
                        except queue.Full:
                            continue
        except BaseException as exc:
            read_error[0] = exc
        finally:
            while not cancel.is_set():
                try:
                    q.put(sentinel, timeout=0.05)
                    break
                except queue.Full:
                    continue
    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    done = 0
    total = 0
    try:
        while True:
            if should_stop and should_stop():
                raise InterruptedError("File hashing stopped")
            if should_pause and not should_pause():
                raise InterruptedError("File hashing stopped")
            try:
                item = q.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is sentinel:
                break
            kind, payload = item
            if kind == "total":
                total = payload
                continue
            if read_error[0] is not None:
                raise read_error[0]
            h.update(payload)
            done += len(payload)
            report(done, total)
        if read_error[0] is not None:
            raise read_error[0]
    finally:
        cancel.set()
        reader_thread.join(timeout=0.2)
        while not q.empty():
            try:
                q.get_nowait()
            except queue.Empty:
                break
    return h.hexdigest()
# Enumerate only relative paths under a directory, without reading file contents, for incremental per-path comparison
def list_directory(
    root: str,
    progress_cb: Optional[Callable[[dict], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    should_pause: Optional[Callable[[], bool]] = None,
) -> List[str]:
    root = os.path.abspath(root)
    if os.path.isfile(root):
        if should_stop and should_stop():
            return []
        name = os.path.basename(root)
        if progress_cb:
            progress_cb({"rel": name, "index": 1, "phase": "listing"})
        return [name]
    files: List[str] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        if should_stop and should_stop():
            break
        for name in filenames:
            if should_stop and should_stop():
                break
            if should_pause and not should_pause():
                break
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            files.append(rel)
            if progress_cb:
                progress_cb({"rel": rel, "index": len(files), "phase": "listing"})
        if should_stop and should_stop():
            break
        if should_pause and not should_pause():
            break
    return files
# Scan a single file: stat + optional SHA-256, for incremental per-path comparison
def scan_file(
    root: str,
    rel_path: str,
    hash_mode: str = "none",
    progress_cb: Optional[Callable[[float], None]] = None,
    should_pause: Optional[Callable[[], bool]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    root_is_file: Optional[bool] = None,
) -> FileStat:
    root = os.path.abspath(root)
    if root_is_file is None:
        root_is_file = os.path.isfile(root)
    full = root if root_is_file else os.path.join(root, *rel_path.split("/"))
    st = os.stat(full)
    if not os.access(full, os.R_OK):
        raise PermissionError("cannot read")
    file_stat = FileStat(size=st.st_size, mtime=st.st_mtime, sha256=None)
    if hash_mode == "sample":
        file_stat.sha256 = sha256_of_file(
            full,
            sample_only=True,
            should_pause=should_pause,
            should_stop=should_stop,
            progress_cb=progress_cb,
        )
    elif hash_mode == "full":
        file_stat.sha256 = empty_sha256() if st.st_size == 0 else sha256_of_file(
            full,
            should_pause=should_pause,
            should_stop=should_stop,
            progress_cb=progress_cb,
        )
    return file_stat
# Compare one file between two sources
def _compare_one(other: FileStat, base: FileStat, use_hash: bool) -> str:
    if other.size != base.size:
        return SIZE_DIFF
    if use_hash and other.sha256 and base.sha256 and other.sha256 != base.sha256:
        return HASH_DIFF
    return OK
# Classify one path into one of five categories
def path_cat_key(statuses: List[str]) -> str:
    if all(s == OK for s in statuses):
        return "path_same"
    diff = any(s in (SIZE_DIFF, HASH_DIFF) for s in statuses)
    if diff and MISSING in statuses:
        return "path_diff_missing"
    if diff:
        return "path_diff"
    if EXTRA in statuses:
        return "path_extra"
    return "path_missing"
# Compress multi-source statuses into one summary, matching the category text exactly
def _summarize(statuses: List[str]) -> str:
    return CAT_TEXT[path_cat_key(statuses)]
# Build one comparison row from one file snapshot per source
def make_diff_row(
    rel_path: str,
    stats: List[Optional[FileStat]],
    use_hash: bool = False,
    base_idx: Optional[int] = None,
) -> DiffRow:
    statuses: List[str] = []
    base: Optional[FileStat] = None
    strict_base = False
    if base_idx is not None and 0 <= base_idx < len(stats):
        base = stats[base_idx]
        strict_base = True
    if base is None and not strict_base:
        base = next((s for s in stats if s is not None), None)
    for st in stats:
        if st is None:
            # Primary also lacks it: another source lacking it agrees with primary (none), not missing
            statuses.append(ABSENT if strict_base and base is None else MISSING)
        elif base is None:
            statuses.append(OK if not strict_base else EXTRA)
        else:
            statuses.append(_compare_one(st, base, use_hash))
    return DiffRow(
        rel_path=rel_path,
        statuses=statuses,
        stats=stats,
        summary=_summarize(statuses),
    )
# Record one row into the summary counts
def record_row(result: CompareResult, row: DiffRow) -> None:
    result.rows.append(row)
    key = path_cat_key(row.statuses)
    if key == "path_same":
        result.same_count += 1
    elif key == "path_diff":
        result.diff_count += 1
    elif key == "path_diff_missing":
        result.diff_missing_count += 1
    elif key == "path_extra":
        result.extra_count += 1
    else:
        result.missing_count += 1
# GUI
TAG_OK = "ok"
TAG_MISSING = "missing"
TAG_DIFF = "diff"
TAG_EXTRA = "extra"
TAG_BG = {
    TAG_OK: "#eafbe7",
    TAG_MISSING: "#f0f0f0",
    TAG_DIFF: "#fdecea",
    TAG_EXTRA: "#e8f0fe",
}
FADE_STEPS = 7
FADE_INTERVAL_MS = 70
MAX_FRESH_ROWS = 200
# Color interpolation/darkening for new-row and selected-row category highlights
def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)
def _blend_hex(start: str, end: str, ratio: float) -> str:
    sr, sg, sb = _hex_to_rgb(start)
    er, eg, eb = _hex_to_rgb(end)
    r = round(sr + (er - sr) * ratio)
    g = round(sg + (eg - sg) * ratio)
    b = round(sb + (eb - sb) * ratio)
    return f"#{r:02x}{g:02x}{b:02x}"
def _deepen_color(color: str) -> str:
    r, g, b = (v / 255 for v in _hex_to_rgb(color))
    hue, sat, val = colorsys.rgb_to_hsv(r, g, b)
    if sat < 0.05:
        return _blend_hex(color, "#000000", 0.35)
    r, g, b = colorsys.hsv_to_rgb(hue, max(sat, 0.55), val * 0.88)
    return f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"
def _text_for_bg(color: str) -> str:
    r, g, b = _hex_to_rgb(color)
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    return "#ffffff" if luminance < 0.55 else "#000000"
TAG_HIGHLIGHT = {
    TAG_OK: "#4caf50",
    TAG_MISSING: "#757575",
    TAG_DIFF: "#f44336",
    TAG_EXTRA: "#2196f3",
}
# Format byte count into human-readable units
def fmt_size(num):
    if num is None:
        return "-"
    n = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}TB"
# Format timestamp into a date-time string
def fmt_mtime(ts):
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
# Main window: paths, progress, pause/stop, results
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Multi-file Comparison Tool - SHA-256")
        self.geometry("720x760")
        self.minsize(620, 560)
        self.rows: list[dict] = []
        self.current_rows: list[DiffRow] = []
        self.current_paths: list[str] = []
        self.comparing = False
        self.stop_flag = False
        self.paused = False
        self.pause_event = threading.Event()
        self.pause_event.set()
        self.result_queue: queue.Queue[tuple] = queue.Queue()
        self._pump_active = False
        self.live_base_idx: int | None = None
        self.live_result: CompareResult | None = None
        self.result_paths: List[str] = []
        self.result_base_idx: int | None = None
        self.result_hash_mode: str = ""
        self.result_stopped = False
        self._col_w: Dict[str, int] = {}
        self._fresh_rows: Dict[str, tuple[str, int]] = {}
        self._fade_job: Optional[str] = None
        self._fade_tags: Dict[tuple[str, int], str] = {}
        self._poll_job: Optional[str] = None
        self._pump_job: Optional[str] = None
        self._selected_iid: Optional[str] = None
        self._follow_bottom = True
        self._progress_target = 0.0
        self._progress_display = 0.0
        self._progress_job: Optional[str] = None
        self._char_width_cache: Dict[str, int] = {}
        self.font = tkfont.Font(font=ttk.Style().lookup("Treeview", "font") or "TkDefaultFont")
        self.label_line_height = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        self.row_height = self.font.metrics("linespace") + 8
        self.style = ttk.Style()
        self.style.configure("Treeview", rowheight=self.row_height)
        self.style.map(
            "Treeview",
            background=[("selected", TAG_HIGHLIGHT[TAG_OK])],
            foreground=[("selected", _text_for_bg(TAG_HIGHLIGHT[TAG_OK]))],
        )
        self._build_ui()
        self.add_row(is_primary=True)
        self.add_row()
    def destroy(self):
        for attr in ("_poll_job", "_pump_job", "_fade_job", "_progress_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        super().destroy()
    def _build_ui(self):
        top = ttk.LabelFrame(self, text="Paths (at least two; check one primary baseline)")
        top.pack(fill="x", padx=10, pady=(10, 6))
        canvas = tk.Canvas(top, height=100, highlightthickness=0)
        vbar = ttk.Scrollbar(top, orient="vertical", command=canvas.yview)
        self.path_inner = ttk.Frame(canvas)
        self.path_inner.bind(
            "<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        path_win = canvas.create_window((0, 0), window=self.path_inner, anchor="nw")
        canvas.bind(
            "<Configure>", lambda e: canvas.itemconfigure(path_win, width=e.width)
        )
        canvas.configure(yscrollcommand=vbar.set)
        canvas.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        vbar.pack(side="right", fill="y", pady=8)
        def _on_wheel(e):
            canvas.yview_scroll(int(-e.delta / 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _on_wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        ctrl1 = ttk.Frame(self)
        ctrl1.pack(fill="x", padx=10, pady=(4, 2))
        self.btn_add = ttk.Button(ctrl1, text="Add path", command=self.add_row)
        self.btn_add.pack(side="left")
        self.btn_pause = ttk.Button(
            ctrl1, text="Pause comparison", command=self.toggle_pause, state="disabled"
        )
        self.btn_pause.pack(side="left", padx=8)
        self.btn_stop = ttk.Button(
            ctrl1, text="Stop comparison", command=self.stop_compare, state="disabled"
        )
        self.btn_stop.pack(side="left", padx=8)
        self.btn_start = ttk.Button(ctrl1, text="Start comparison", command=self.on_start)
        self.btn_start.pack(side="left", padx=8)
        ctrl2 = ttk.Frame(self)
        ctrl2.pack(fill="x", padx=10, pady=2)
        self.hash_mode_var = tk.StringVar(value="none")
        self.hash_buttons = []
        rb = ttk.Radiobutton(
            ctrl2, text="No hash", variable=self.hash_mode_var, value="none",
            command=self._on_settings_changed,
        )
        rb.grid(row=0, column=0, sticky="w")
        self.hash_buttons.append(rb)
        rb = ttk.Radiobutton(
            ctrl2, text="Basic: sampled SHA-256 pre-filter", variable=self.hash_mode_var, value="sample",
            command=self._on_settings_changed,
        )
        rb.grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.hash_buttons.append(rb)
        rb = ttk.Radiobutton(
            ctrl2, text="Advanced: full SHA-256 fingerprint", variable=self.hash_mode_var, value="full",
            command=self._on_settings_changed,
        )
        rb.grid(row=0, column=2, sticky="w", padx=(12, 0))
        self.hash_buttons.append(rb)
        cat_box = ttk.LabelFrame(self, text="Result category filter (multi-select; only checked categories are shown)")
        cat_box.pack(fill="x", padx=10, pady=2)
        self.cat_vars: Dict[str, tk.BooleanVar] = {}
        cat_items = [
            ("path_diff", "Differs"),
            ("path_missing", "Missing"),
            ("path_diff_missing", "Differs/missing"),
            ("path_extra", "Extra"),
            ("path_same", "Same"),
        ]
        for idx, (key, label) in enumerate(cat_items):
            var = tk.BooleanVar(value=key != "path_same")
            self.cat_vars[key] = var
            ttk.Checkbutton(
                cat_box, text=label, variable=var, command=self._apply_category_filter
            ).grid(row=0, column=idx, sticky="w", padx=10, pady=1)
        self.file_info_box = ttk.Frame(self)
        self.file_info_box.configure(height=self.label_line_height * 2 + 2)
        self.file_info_box.pack(fill="x", padx=10, pady=(4, 2))
        self.file_info_box.pack_propagate(False)
        self.file_info = ttk.Label(
            self.file_info_box,
            text="Current directory: —　Current file progress: 0%　Processed 0/0",
            anchor="w",
            foreground="#333",
            justify="left",
        )
        self.file_info.pack(fill="both", expand=True)
        progress_box = ttk.Frame(self)
        progress_box.pack(fill="x", padx=10, pady=(0, 4))
        ttk.Label(progress_box, text="Total progress", width=14, anchor="w").pack(side="left")
        self.progress = ttk.Progressbar(progress_box, mode="determinate", maximum=1000)
        self.progress.pack(side="left", fill="x", expand=True, padx=(8, 8))
        self.progress_percent_label = ttk.Label(progress_box, text="0%", width=6, anchor="e")
        self.progress_percent_label.pack(side="right")
        self.progress_label = ttk.Label(progress_box, text="0/0", width=9, anchor="e")
        self.progress_label.pack(side="right", padx=(8, 0))
        result_frame = ttk.LabelFrame(self, text="Comparison results")
        result_header = ttk.Frame(result_frame)
        result_header.pack(fill="x", padx=6, pady=(4, 0))
        self.result_state = ttk.Label(
            result_header, text="Result status: no result", anchor="w",
            foreground="#666", justify="left",
        )
        self.result_state.pack(side="left", fill="x", expand=True)
        self.error_button = ttk.Button(
            result_header, text="Read failures", command=self._show_errors
        )
        wrap = ttk.Frame(result_frame)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, show="headings", height=8, selectmode="browse")
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self._on_vertical_scroll)
        hsb = ttk.Scrollbar(wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        vsb.pack(side="right", fill="y")
        hsb.pack(side="bottom", fill="x")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<MouseWheel>", self._on_tree_wheel)
        self.tree.bind("<KeyRelease>", self._on_tree_key)
        for tag, color in TAG_BG.items():
            self.tree.tag_configure(tag, background=color)
        self._init_fade_tags()
        detail_frame = ttk.Frame(self)
        self.detail = ttk.Label(
            detail_frame, text="", anchor="nw", foreground="#444",
            justify="left",
        )
        self.detail.pack(fill="x")
        self.status_box = ttk.Frame(self)
        self.status_box.configure(height=self.label_line_height * 3 + 8)
        self.status_box.pack(fill="x", side="bottom")
        self.status_box.pack_propagate(False)
        self.status = ttk.Label(self.status_box, text="Ready", anchor="w", relief="sunken", padding=4, justify="left")
        self.status.pack(fill="both", expand=True)
        detail_frame.pack(fill="x", padx=12, pady=(2, 0), side="bottom")
        result_frame.pack(fill="both", expand=True, padx=10, pady=6)
        self.bind("<Configure>", self._on_window_resize)
        self.after(50, self._update_wrap_lengths)
    def _on_window_resize(self, _event=None):
        self._update_wrap_lengths()
    def _update_wrap_lengths(self):
        width = self.winfo_width()
        if width <= 1:
            return
        self.file_info.configure(wraplength=max(200, width - 40))
        self.result_state.configure(wraplength=max(200, width - 160))
        self.detail.configure(wraplength=max(200, width - 44))
        self.status.configure(wraplength=max(200, width - 24))
    def _on_tree_wheel(self, event):
        delta = -1 if event.delta > 0 else 1
        yview = self.tree.yview()
        xview = self.tree.xview()
        v_can = yview[0] > 0.0 or yview[1] < 1.0
        h_can = xview[0] > 0.0 or xview[1] < 1.0
        scrolled_vertical = False
        if v_can and not h_can:
            self.tree.yview_scroll(delta, "units")
            scrolled_vertical = True
        elif h_can and not v_can:
            self.tree.xview_scroll(delta * self.row_height, "units")
        elif v_can and h_can:
            if event.state & 0x0001:
                self.tree.xview_scroll(delta * self.row_height, "units")
            else:
                self.tree.yview_scroll(delta, "units")
                scrolled_vertical = True
        else:
            self.tree.yview_scroll(delta, "units")
            scrolled_vertical = True
        if scrolled_vertical:
            self._sync_follow_bottom()
        return "break"
    def _init_fade_tags(self):
        for base_tag, base_color in TAG_BG.items():
            for step in range(FADE_STEPS):
                ratio = step / (FADE_STEPS - 1)
                bg = _blend_hex(TAG_HIGHLIGHT[base_tag], base_color, ratio)
                tag = f"fresh_{base_tag}_{step}"
                self.tree.tag_configure(tag, background=bg, foreground=_text_for_bg(bg))
                self._fade_tags[(base_tag, step)] = tag
    def _mark_row_fresh(self, iid: str, base_tag: str):
        while len(self._fresh_rows) >= MAX_FRESH_ROWS:
            oldest = next(iter(self._fresh_rows))
            self._finish_fresh_row(oldest)
        self._fresh_rows[iid] = (base_tag, 0)
        self.tree.item(iid, tags=(self._fade_tags[(base_tag, 0)],))
        if self._fade_job is None:
            self._fade_job = self.after(FADE_INTERVAL_MS, self._fade_tick)
    def _finish_fresh_row(self, iid: str):
        state = self._fresh_rows.pop(iid, None)
        if state is not None and self.tree.exists(iid):
            self.tree.item(iid, tags=(state[0],))
    def _fade_tick(self):
        self._fade_job = None
        if not self._fresh_rows:
            return
        finished = []
        for iid, (base_tag, step) in list(self._fresh_rows.items()):
            if not self.tree.exists(iid):
                finished.append(iid)
                continue
            step += 1
            if step >= FADE_STEPS:
                self.tree.item(iid, tags=(base_tag,))
                finished.append(iid)
            else:
                self._fresh_rows[iid] = (base_tag, step)
                self.tree.item(iid, tags=(self._fade_tags[(base_tag, step)],))
        for iid in finished:
            self._fresh_rows.pop(iid, None)
        if self._fresh_rows:
            self._fade_job = self.after(FADE_INTERVAL_MS, self._fade_tick)
    def _reset_fresh_highlighting(self):
        self._fresh_rows.clear()
        if self._fade_job is not None:
            try:
                self.after_cancel(self._fade_job)
            except tk.TclError:
                pass
            self._fade_job = None
    def _tree_at_bottom(self) -> bool:
        if not self.tree.get_children():
            return True
        try:
            return self.tree.yview()[1] >= 0.999
        except tk.TclError:
            return True
    def _sync_follow_bottom(self):
        self._follow_bottom = self._tree_at_bottom()
    def _on_vertical_scroll(self, *args):
        self.tree.yview(*args)
        self._sync_follow_bottom()
    def _on_tree_key(self, _event=None):
        self.after_idle(self._sync_follow_bottom)
    def _row_for_iid(self, iid: str) -> Optional[DiffRow]:
        if not iid.startswith("path:"):
            return None
        rel = iid.split(":", 1)[1]
        return next((r for r in self.current_rows if r.rel_path == rel), None)
    def _set_selection_highlight(self, base_tag: Optional[str]):
        color = TAG_HIGHLIGHT.get(base_tag or TAG_OK, TAG_HIGHLIGHT[TAG_OK])
        self.style.map(
            "Treeview",
            background=[("selected", color)],
            foreground=[("selected", _text_for_bg(color))],
        )
    def _start_deselect_fade(self, iid: str):
        row = self._row_for_iid(iid)
        if row is not None and self.tree.exists(iid):
            self._mark_row_fresh(iid, self._worst_tag(row.statuses))
    def _on_tree_click(self, event):
        region = self.tree.identify_region(event.x, event.y)
        if region in ("heading", "separator"):
            return
        self.tree.focus_set()
        iid = self.tree.identify_row(event.y)
        selected = self.tree.selection()
        if not iid:
            if selected:
                self.tree.selection_set(())
                self.on_select()
            return "break"
        if len(selected) == 1 and selected[0] == iid:
            self.tree.selection_set(())
        else:
            self.tree.selection_set((iid,))
            self.tree.focus(iid)
        self.on_select()
        return "break"
    def add_row(self, path: str = "", is_primary: bool = False):
        row_frame = ttk.Frame(self.path_inner)
        row_frame.pack(fill="x", padx=6, pady=3)
        row_frame.columnconfigure(2, weight=1)
        lbl_no = ttk.Label(row_frame, text="", anchor="w")
        lbl_no.grid(row=0, column=0, sticky="w")
        base_var = tk.BooleanVar(value=is_primary)
        chk_base = ttk.Checkbutton(row_frame, text="Primary", variable=base_var, width=8)
        chk_base.grid(row=0, column=1, sticky="w", padx=(4, 0))
        path_var = tk.StringVar()
        entry = ttk.Entry(row_frame, width=40, textvariable=path_var)
        entry.grid(row=0, column=2, sticky="ew", padx=6)
        btn_browse = ttk.Button(row_frame, text="Browse...", width=10, command=lambda: self.browse(entry))
        btn_browse.grid(row=0, column=3, sticky="e")
        btn_del = ttk.Button(row_frame, text="✕", width=3, command=lambda: self.remove_row(row_data))
        btn_del.grid(row=0, column=4, sticky="e", padx=(6, 0))
        if path:
            entry.insert(0, path)
        row_data = {
            "frame": row_frame,
            "label": lbl_no,
            "entry": entry,
            "path_var": path_var,
            "base_var": base_var,
            "btn_browse": btn_browse,
            "btn_del": btn_del,
            "chk_base": chk_base,
        }
        path_var.trace_add("write", lambda *args: self._on_settings_changed())
        chk_base.configure(command=lambda rd=row_data: self._on_base_toggle(rd))
        self.rows.append(row_data)
        self._renumber_rows()
        self._refresh_row_controls()
    def remove_row(self, row_data: dict):
        was_primary = row_data["base_var"].get()
        row_data["frame"].destroy()
        self.rows.remove(row_data)
        if was_primary and self.rows:
            self.rows[0]["base_var"].set(True)
        self._renumber_rows()
        self._refresh_row_controls()
    def _renumber_rows(self):
        for i, r in enumerate(self.rows):
            r["label"].configure(text=f"Source {i + 1}")
        if hasattr(self, "tree") and not self.comparing and self.live_result is not None:
            self.clear_result()
    def _on_base_toggle(self, row_data: dict):
        for r in self.rows:
            r["base_var"].set(r is row_data)
        if self._maybe_rebase_cached_result():
            self._apply_category_filter()
            self._sync_live_status(stopped=self.result_stopped)
        self._refresh_result_state()
    def _current_setting_paths(self) -> List[str]:
        paths: List[str] = []
        for row in self.rows:
            raw = row["entry"].get().strip().strip('"')
            paths.append(os.path.abspath(raw) if raw else "")
        return paths
    def _current_base_idx(self) -> int:
        for i, row in enumerate(self.rows):
            if row["base_var"].get():
                return i
        return 0
    def _on_settings_changed(self):
        self._refresh_result_state()
    def _result_matches_current_settings(self) -> bool:
        if self.live_result is None:
            return False
        return (
            self._current_setting_paths() == self.result_paths
            and self._current_base_idx() == self.result_base_idx
            and self.hash_mode_var.get() == self.result_hash_mode
        )
    def _remember_result_meta(
        self, paths: List[str], base_idx: Optional[int],
        hash_mode: str, stopped: bool,
    ):
        self.result_paths = list(paths)
        self.result_base_idx = base_idx
        self.result_hash_mode = hash_mode
        self.result_stopped = stopped
    # On baseline change, reuse cached snapshots to rebuild the table if paths and hash mode are unchanged
    def _maybe_rebase_cached_result(self) -> bool:
        if self.comparing or self.live_result is None:
            return False
        if self._current_setting_paths() != self.result_paths:
            return False
        if self.hash_mode_var.get() != self.result_hash_mode:
            return False
        new_base = self._current_base_idx()
        if new_base == self.result_base_idx:
            return False
        old_result = self.live_result
        use_hash = self.result_hash_mode != "none"
        new_result = CompareResult(
            total_files=old_result.total_files,
            errors=list(old_result.errors),
        )
        for row in old_result.rows:
            new_row = make_diff_row(
                row.rel_path, row.stats, use_hash=use_hash, base_idx=new_base
            )
            record_row(new_result, new_row)
        self.live_result = new_result
        self.current_rows = new_result.rows
        self.live_base_idx = new_base
        self.result_base_idx = new_base
        self._update_source_column_widths(self.current_paths, new_base)
        self._selected_iid = None
        self._set_selection_highlight(None)
        self.detail.configure(text="")
        self.tree.selection_set(())
        return True
    def _refresh_result_state(self):
        if not hasattr(self, "result_state"):
            return
        if self.comparing:
            state_text, color = "Result status: scanning...", "#666"
        elif self.live_result is None:
            state_text, color = "Result status: no result", "#666"
        elif not self._result_matches_current_settings():
            state_text, color = "Result status: stale (settings changed; click Start comparison to refresh)", "#b35c00"
        elif self.result_stopped:
            state_text, color = "Result status: stopped (partial results)", "#b35c00"
        else:
            state_text, color = "Result status: up to date", "#2e7d32"
        self.result_state.configure(text=state_text, foreground=color)
        self._refresh_error_button()
    def _refresh_error_button(self):
        result = self.live_result
        count = len(result.errors) if result is not None else 0
        if count:
            self.error_button.configure(text=f"Read failures: {count}")
            if not self.error_button.winfo_manager():
                self.error_button.pack(side="right", padx=(8, 0))
        elif self.error_button.winfo_manager():
            self.error_button.pack_forget()
    def _show_errors(self):
        result = self.live_result
        if result is None or not result.errors:
            return
        shown = result.errors[:100]
        text = "\n".join(shown)
        if len(result.errors) > len(shown):
            text += f"\n... {len(result.errors) - len(shown)} more"
        messagebox.showwarning("Read failure details", text)
    def _refresh_del_buttons(self):
        state = "disabled" if self.comparing or len(self.rows) <= 2 else "normal"
        for r in self.rows:
            r["btn_del"].configure(state=state)
    def _refresh_row_controls(self):
        state = "disabled" if self.comparing else "normal"
        for r in self.rows:
            r["entry"].configure(state=state)
            r["btn_browse"].configure(state=state)
            r["chk_base"].configure(state=state)
        for btn in self.hash_buttons:
            btn.configure(state=state)
        self._refresh_del_buttons()
    def browse(self, entry: ttk.Entry):
        chosen = filedialog.askdirectory(title="Select backup directory")
        if chosen:
            entry.delete(0, tk.END)
            entry.insert(0, chosen)
    def _collect_paths(self):
        paths: list[str] = []
        base_idx: int | None = None
        seen: set[str] = set()
        for i, row in enumerate(self.rows):
            raw = row["entry"].get().strip().strip('"')
            if not raw:
                messagebox.showwarning("Notice", f"Path {i + 1} is empty. Fill it in or remove the entry.")
                return None, None
            if not (os.path.isdir(raw) or os.path.isfile(raw)):
                messagebox.showerror("Invalid path", f"Path {i + 1} does not exist:\n{raw}")
                return None, None
            abs_p = os.path.abspath(raw)
            if abs_p in seen:
                messagebox.showwarning("Notice", f"Path {i + 1} duplicates an earlier path:\n{abs_p}")
                return None, None
            seen.add(abs_p)
            paths.append(abs_p)
            if row["base_var"].get() and base_idx is None:
                base_idx = i
        if base_idx is None and self.rows:
            base_idx = 0
        return paths, base_idx
    def on_start(self):
        if self.comparing:
            return
        paths, base_idx = self._collect_paths()
        if paths is None:
            return
        hash_mode = self.hash_mode_var.get()
        use_hash = hash_mode != "none"
        self.stop_flag = False
        self.paused = False
        self.pause_event.set()
        self.result_queue = queue.Queue()
        self.live_base_idx = base_idx
        self.live_result = None
        self.comparing = True
        self._set_running_buttons()
        self.clear_result()
        self._refresh_result_state()
        self._follow_bottom = True
        self._prepare_live_table(paths, base_idx)
        self._reset_progress_display()
        self.progress_label.configure(text="—")
        self.file_info.configure(text="Current directory: —　Current file progress: 0%　Processed 0/0")
        self.status.configure(text=f"Scanning {len(paths)} sources, please wait...")
        self._worker_state = {
            "done": False, "stopped": False, "done_time": 0.0, "elapsed": 0.0,
            "result": None,
            "paths": paths, "base": base_idx, "hash_mode": hash_mode,
            "scanned": 0, "total": len(paths), "current": "",
            "phase": "listing", "stage": "base_listing", "listed": 0,
            "stage_total": 0, "stage_done": 0, "extra_listed_sources": 0,
            "file_index": 0, "file_total": 0, "file_rel": "",
            "file_ratio": 0.0, "file_phase": "",
        }
        threading.Thread(
            target=self._worker,
            args=(paths, base_idx, use_hash, hash_mode),
            daemon=True,
        ).start()
        self._poll_job = self.after(80, self._poll_worker)
        self._pump_active = True
        self._pump_job = self.after(20, self._pump_result_queue)
    def toggle_pause(self):
        if not self.comparing:
            return
        self.paused = not self.paused
        if self.paused:
            self.pause_event.clear()
            self.btn_pause.configure(text="Resume comparison")
            self.status.configure(text="Paused. Click \"Resume comparison\" to continue.")
        else:
            self.pause_event.set()
            self.btn_pause.configure(text="Pause comparison")
            self.status.configure(text="Resuming comparison...")
    def stop_compare(self):
        if self.comparing:
            self.stop_flag = True
            self.paused = False
            self.pause_event.set()
            self.btn_pause.configure(text="Pause comparison", state="disabled")
            self.btn_stop.configure(state="disabled")
            self.status.configure(text="Stopping; generated results will be retained...")
    def _set_running_buttons(self):
        self.btn_start.configure(state="disabled")
        self.btn_add.configure(state="disabled")
        self.btn_pause.configure(state="normal", text="Pause comparison")
        self.btn_stop.configure(state="normal")
        self._refresh_row_controls()
        self.btn_pause.focus_set()
    def _set_idle_buttons(self):
        self.comparing = False
        self.paused = False
        self.pause_event.set()
        self.btn_start.configure(state="normal")
        self.btn_add.configure(state="normal")
        self.btn_pause.configure(state="disabled", text="Pause comparison")
        self.btn_stop.configure(state="disabled")
        self._refresh_row_controls()
        self.btn_start.focus_set()
    def _abort(self):
        st = self._worker_state
        self._set_idle_buttons()
        self.stop_flag = False
        while not self.result_queue.empty():
            try:
                kind, payload = self.result_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "row":
                self._insert_path_row(payload)
            self.result_queue.task_done()
        if st.get("result") is not None:
            self.live_result = st["result"]
            self.current_rows = st["result"].rows
            self._remember_result_meta(
                st["paths"], st["base"], st.get("hash_mode", ""), True
            )
            if self._maybe_rebase_cached_result():
                self._apply_category_filter()
        self._set_progress_target(self._progress_target_from_state(st))
        if st.get("phase") == "compare":
            self.progress_label.configure(
                text=f"{st.get('file_index', 0)}/{st.get('file_total', 0)}"
            )
        else:
            self.progress_label.configure(text="—")
        self._sync_live_status(stopped=True)
        self._refresh_result_state()
    def _progress_target_from_state(self, st: dict) -> float:
        stage = st.get("stage", "base_listing")
        base_end = PROGRESS_BASE_LISTING_WEIGHT + PROGRESS_BASE_COMPARE_WEIGHT
        extra_end = base_end + PROGRESS_EXTRA_LISTING_WEIGHT
        if stage == "base_compare":
            total = st.get("stage_total", 0)
            done = st.get("stage_done", 0)
            frac = 1.0 if total <= 0 else min(1.0, done / total)
            return PROGRESS_BASE_LISTING_WEIGHT + PROGRESS_BASE_COMPARE_WEIGHT * frac
        if stage == "extra_listing":
            source_total = max(1, st.get("total", 0) - 1)
            listed = max(0, min(source_total, st.get("extra_listed_sources", 0)))
            return base_end + PROGRESS_EXTRA_LISTING_WEIGHT * (listed / source_total)
        if stage == "extra_compare":
            total = st.get("stage_total", 0)
            done = st.get("stage_done", 0)
            frac = 1.0 if total <= 0 else min(1.0, done / total)
            return extra_end + PROGRESS_EXTRA_COMPARE_WEIGHT * frac
        return 0.0
    def _set_progress_target(self, target: float):
        target = min(1.0, max(self._progress_target, target))
        if target <= self._progress_target:
            return
        self._progress_target = target
        if self._progress_job is None:
            self._progress_job = self.after(25, self._animate_progress)
    def _animate_progress(self):
        self._progress_job = None
        diff = self._progress_target - self._progress_display
        if abs(diff) < 0.0005:
            self._progress_display = self._progress_target
            self._update_progress_widgets()
            return
        step = diff * 0.25
        if abs(step) < 0.002:
            step = 0.002 if diff > 0 else -0.002
        self._progress_display = max(
            0.0, min(self._progress_target, self._progress_display + step)
        )
        self._update_progress_widgets()
        self._progress_job = self.after(25, self._animate_progress)
    def _update_progress_widgets(self):
        self.progress.configure(value=self._progress_display * 1000)
        self.progress_percent_label.configure(text=f"{self._progress_display * 100:.0f}%")
    def _reset_progress_display(self):
        if self._progress_job is not None:
            try:
                self.after_cancel(self._progress_job)
            except tk.TclError:
                pass
            self._progress_job = None
        self._progress_target = 0.0
        self._progress_display = 0.0
        self._update_progress_widgets()
        self.progress_label.configure(text="0/0")
    def _poll_worker(self):
        self._poll_job = None
        st = self._worker_state
        compare_phase = st.get("phase") == "compare"
        file_total = st.get("file_total", 0)
        file_index = st.get("file_index", 0)
        self._set_progress_target(self._progress_target_from_state(st))
        if compare_phase:
            self.progress_label.configure(text=f"{file_index}/{file_total}")
        else:
            self.progress_label.configure(text="—")
        file_ratio = st.get("file_ratio", 0.0)
        file_phase = st.get("file_phase", "")
        if compare_phase and file_total > 0:
            shown_ratio = 1.0 if file_phase == "done" else file_ratio
            current_dir = st.get("current", "—")
            self.file_info.configure(
                text=(
                    f"Current directory (Source {st.get('current_idx', 0) + 1}): {current_dir}　"
                    f"Current file progress: {shown_ratio * 100:.0f}%　"
                    f"Processed {file_index}/{file_total}"
                )
            )
        elif st["current"]:
            extra = f"　Files found: {st.get('listed', 0)}" if not compare_phase else ""
            self.file_info.configure(
                text=(
                    f"Current directory (Source {st.get('current_idx', 0) + 1}): {st['current']}　"
                    f"Current file progress: 0%　Processed 0/0{extra}"
                )
            )
        if self.paused:
            self.status.configure(text="Paused. Click \"Resume comparison\" to continue.")
        elif st["current"]:
            if compare_phase:
                current_rel = st.get("file_rel") or "—"
                self.status.configure(
                    text=f"Comparing {file_index}/{file_total}: {current_rel}"
                )
            else:
                self.status.configure(
                    text=f"Scanning directory {st.get('current_idx', 0) + 1}/{st['total']}: {st['current']}"
                )
        if not st["done"]:
            self._poll_job = self.after(80, self._poll_worker)
            return
        if self.comparing:
            # Worker finished but paced row display is still draining: wait for the pump before finishing
            self._poll_job = self.after(20, self._finish_when_pumped)
            return
        if not self._pump_active and not self.result_queue.empty():
            while True:
                item = self._take_next_row()
                if item is None:
                    break
                if item[0] == "row":
                    self._insert_path_row(item[1])
        if st["stopped"]:
            self._abort()
        else:
            self._finish_result(st["result"], st["paths"], st["base"])
    def _finish_when_pumped(self):
        self._poll_job = None
        st = self._worker_state
        if self._pump_active and self.result_queue.empty():
            if self._pump_job is not None:
                try:
                    self.after_cancel(self._pump_job)
                except tk.TclError:
                    pass
                self._pump_job = None
            self._pump_active = False
            if st.get("stopped"):
                self._abort()
            else:
                self._finish_result(st["result"], st["paths"], st["base"])
            return
        if self._pump_active or not self.result_queue.empty():
            self._poll_job = self.after(20, self._finish_when_pumped)
            return
        if st.get("stopped"):
            self._abort()
        else:
            self._finish_result(st["result"], st["paths"], st["base"])
    def _wait_if_paused(self):
        while not self.pause_event.is_set() and not self.stop_flag:
            self.pause_event.wait(timeout=0.1)
        return not self.stop_flag
    def _enqueue_row(self, row: DiffRow):
        self.result_queue.put(("row", row))
    def _take_next_row(self) -> Optional[tuple]:
        try:
            item = self.result_queue.get_nowait()
        except queue.Empty:
            return None
        self.result_queue.task_done()
        return item
    # Result pump: adapt to the lag budget; speed up automatically when backlog piles up
    def _pump_result_queue(self):
        self._pump_job = None
        if not self._pump_active:
            return
        st = self._worker_state
        now = time.monotonic()
        remaining = self.result_queue.qsize()
        if remaining > 0:
            if st.get("done"):
                deadline = st.get("done_time", now) + ROW_DISPLAY_MAX_LAG_S
            else:
                deadline = now + ROW_DISPLAY_MAX_LAG_S
            time_left = max(deadline - now, 0.001)
            tick = PUMP_TICK_MS / 1000.0
            if time_left <= tick:
                rows_now = remaining
            else:
                rows_now = math.ceil(remaining * tick / time_left)
            rows_now = max(1, min(remaining, rows_now, PUMP_MAX_ROWS_PER_TICK))
            follow = self._follow_bottom
            last_iid = None
            for _ in range(rows_now):
                item = self._take_next_row()
                if item is None:
                    break
                kind, payload = item
                if kind == "row":
                    iid = self._insert_path_row(payload, scroll=False)
                    if iid is not None:
                        last_iid = iid
            if follow and last_iid is not None:
                self.tree.see(last_iid)
        pending = self._pump_active and (
            self.comparing or not self.result_queue.empty()
        )
        if pending:
            self._pump_job = self.after(PUMP_TICK_MS, self._pump_result_queue)
        else:
            self._pump_active = False
    def _worker(
        self, paths: list[str], base_idx: int | None,
        use_hash: bool, hash_mode: str,
    ):
        st = self._worker_state
        started = time.monotonic()
        total = len(paths)
        if base_idx is None:
            base_idx = 0
        source_is_file = [os.path.isfile(p) for p in paths]
        source_single_rel = [
            os.path.basename(os.path.abspath(p)) if source_is_file[i] else None
            for i, p in enumerate(paths)
        ]
        stopped = False
        result = CompareResult()

        def on_hash_progress(ratio: float):
            st["file_ratio"] = ratio

        def scan_source(rel: str, i: int, mode: str) -> Optional[FileStat]:
            if source_is_file[i] and rel != source_single_rel[i]:
                return None
            try:
                return scan_file(
                    paths[i], rel, hash_mode=mode,
                    progress_cb=on_hash_progress,
                    should_pause=self._wait_if_paused,
                    should_stop=lambda: self.stop_flag,
                    root_is_file=source_is_file[i],
                )
            except FileNotFoundError:
                return None

        def set_position(i: int, rel: str, phase: str):
            st["current"] = paths[i]
            st["current_idx"] = i
            st["file_rel"] = rel
            st["file_ratio"] = 0.0
            st["file_phase"] = phase

        def process_batch(batch: list[str], phase: str, mode: str) -> bool:
            nonlocal stopped
            batch_stats = {rel: [None] * total for rel in batch}
            pair_count = len(batch) * total
            w_sample = STAGE_WEIGHT_SAMPLE if mode != "none" else 0
            w_full = STAGE_WEIGHT_FULL if mode == "full" else 0
            pair_weight = stage_weight_total(mode)

            # The processed label is weighted too, in equivalent processed path pairs
            def sync_file_index():
                st["file_index"] = int(round(st.get("stage_done", 0) / pair_weight))

            # Stage 1: stat only; resolve sources that already differ at the low level
            for i in range(total):
                if not self._wait_if_paused():
                    stopped = True
                    break
                for rel in batch:
                    if not self._wait_if_paused():
                        stopped = True
                        break
                    set_position(i, rel, "stat")
                    try:
                        fs = None
                        if not (phase == "extra_compare" and i == base_idx):
                            fs = scan_source(rel, i, "none")
                    except InterruptedError:
                        stopped = True
                        break
                    except OSError as exc:
                        result.errors.append(f"{rel}: {exc}")
                        fs = None
                    batch_stats[rel][i] = fs
                    st["stage_done"] = st.get("stage_done", 0) + STAGE_WEIGHT_STAT
                    sync_file_index()
                    st["file_ratio"] = 1.0
                    st["file_phase"] = "done"
                if stopped:
                    break
            if stopped:
                return False

            # Only same-size sources with an existing baseline proceed to sampled hashing
            sample_targets: dict[str, list[int]] = {}
            if mode != "none":
                for rel in batch:
                    base_fs = batch_stats[rel][base_idx]
                    if base_fs is None:
                        continue
                    targets: list[int] = []
                    for i in range(total):
                        if i == base_idx:
                            continue
                        fs = batch_stats[rel][i]
                        if fs is not None and fs.size == base_fs.size:
                            targets.append(i)
                    if targets:
                        targets.append(base_idx)
                        sample_targets[rel] = targets
            sample_pairs = sum(len(v) for v in sample_targets.values())
            st["stage_done"] = st.get("stage_done", 0) + (
                (pair_count - sample_pairs) * (w_sample + w_full)
            )
            sync_file_index()
            if self.stop_flag:
                stopped = True
                return False

            # Stage 2: sampled hash; a source with a sampled difference skips the later full hash
            full_targets: dict[str, list[int]] = {}
            if sample_targets:
                for i in range(total):
                    if not self._wait_if_paused():
                        stopped = True
                        break
                    for rel in batch:
                        targets = sample_targets.get(rel)
                        if not targets or i not in targets:
                            continue
                        if not self._wait_if_paused():
                            stopped = True
                            break
                        set_position(i, rel, "sample")
                        try:
                            fs = scan_source(rel, i, "sample")
                        except InterruptedError:
                            stopped = True
                            break
                        except OSError as exc:
                            result.errors.append(f"{rel}: {exc}")
                            fs = None
                        batch_stats[rel][i] = fs
                        st["stage_done"] = st.get("stage_done", 0) + w_sample
                        sync_file_index()
                        st["file_ratio"] = 1.0
                        st["file_phase"] = "done"
                    if stopped:
                        break
                if stopped:
                    return False
                if mode == "full":
                    for rel, targets in sample_targets.items():
                        base_fs = batch_stats[rel][base_idx]
                        if base_fs is None or not base_fs.sha256:
                            continue
                        same_sources: list[int] = []
                        for i in targets:
                            if i == base_idx:
                                continue
                            fs = batch_stats[rel][i]
                            if (
                                fs is not None
                                and fs.sha256 is not None
                                and fs.sha256 == base_fs.sha256
                            ):
                                same_sources.append(i)
                        if same_sources:
                            same_sources.append(base_idx)
                            full_targets[rel] = same_sources
            full_pairs = sum(len(v) for v in full_targets.values())
            st["stage_done"] = st.get("stage_done", 0) + (
                (sample_pairs - full_pairs) * w_full
            )
            sync_file_index()
            if self.stop_flag:
                stopped = True
                return False

            # Stage 3: full hash only for sources with matching size and sampled hash
            if full_targets:
                for i in range(total):
                    if not self._wait_if_paused():
                        stopped = True
                        break
                    for rel in batch:
                        targets = full_targets.get(rel)
                        if not targets or i not in targets:
                            continue
                        if not self._wait_if_paused():
                            stopped = True
                            break
                        set_position(i, rel, "full")
                        try:
                            fs = scan_source(rel, i, "full")
                        except InterruptedError:
                            stopped = True
                            break
                        except OSError as exc:
                            result.errors.append(f"{rel}: {exc}")
                            fs = None
                        batch_stats[rel][i] = fs
                        st["stage_done"] = st.get("stage_done", 0) + w_full
                        sync_file_index()
                        st["file_ratio"] = 1.0
                        st["file_phase"] = "done"
                    if stopped:
                        break
                if stopped:
                    return False
            if self.stop_flag:
                stopped = True
                return False

            for rel in batch:
                row = make_diff_row(
                    rel, batch_stats[rel], use_hash=use_hash, base_idx=base_idx
                )
                record_row(result, row)
                self._enqueue_row(row)
            if self.stop_flag:
                stopped = True
                return False
            return True

        def run_phase(path_list: list[str], phase: str):
            nonlocal stopped
            count = len(path_list)
            if count <= 0:
                return
            start = 0
            batch_size = initial_batch_size(hash_mode, count)
            while start < count:
                if not self._wait_if_paused():
                    stopped = True
                    break
                batch = path_list[start:start + batch_size]
                batch_started = time.monotonic()
                ok = process_batch(batch, phase, hash_mode)
                elapsed = time.monotonic() - batch_started
                if not ok:
                    break
                start += len(batch)
                remaining = count - start
                batch_size = adapt_batch_size(len(batch), elapsed, hash_mode, remaining)

        # Enumerate only the baseline first; later enumerate other sources to discover extra files,
        # so baseline files can be compared and displayed as soon as each batch is checked.
        st["phase"] = "listing"
        st["stage"] = "base_listing"
        st["current"] = paths[base_idx]
        st["current_idx"] = base_idx
        st["file_rel"] = ""
        st["file_ratio"] = 0.0
        st["file_phase"] = "listing"
        st["listed"] = 0
        st["stage_total"] = 0
        st["stage_done"] = 0
        st["extra_listed_sources"] = 0
        st["file_total"] = 0
        st["file_index"] = 0

        def on_base_list_progress(info: dict):
            st["listed"] = info.get("index", 0)
            st["file_rel"] = info.get("rel", "")

        base_files = list_directory(
            paths[base_idx],
            progress_cb=on_base_list_progress,
            should_stop=lambda: self.stop_flag,
            should_pause=self._wait_if_paused,
        )
        base_paths = sorted(base_files)
        base_set = set(base_paths)
        st["listed"] = len(base_paths)
        st["scanned"] = 1
        st["elapsed"] = time.monotonic() - started
        if self.stop_flag:
            stopped = True
        result.total_files = len(base_paths)

        # Baseline paths: batch size adapts to measured elapsed time
        if not stopped:
            st["phase"] = "compare"
            st["stage"] = "base_compare"
            base_pair_total = len(base_paths) * total
            st["file_total"] = base_pair_total
            st["file_index"] = 0
            st["stage_total"] = base_pair_total * stage_weight_total(hash_mode)
            st["stage_done"] = 0
            run_phase(base_paths, "base_compare")
            if not stopped:
                st["file_index"] = st.get("file_total", 0)

        extra_paths: list[str] = []
        if not stopped:
            st["phase"] = "listing"
            st["stage"] = "extra_listing"
            st["file_total"] = 0
            st["file_index"] = 0
            st["file_rel"] = ""
            st["file_ratio"] = 0.0
            st["file_phase"] = "listing"
            st["extra_listed_sources"] = 0
            extra_set: set[str] = set()
            for i, p in enumerate(paths):
                if i == base_idx:
                    continue
                if not self._wait_if_paused():
                    stopped = True
                    break
                st["current"] = p
                st["current_idx"] = i
                st["listed"] = 0

                def on_extra_list_progress(info: dict):
                    st["listed"] = info.get("index", 0)
                    st["file_rel"] = info.get("rel", "")

                files = list_directory(
                    p,
                    progress_cb=on_extra_list_progress,
                    should_stop=lambda: self.stop_flag,
                    should_pause=self._wait_if_paused,
                )
                for rel in files:
                    if rel not in base_set:
                        extra_set.add(rel)
                st["listed"] = len(files)
                st["extra_listed_sources"] = st.get("extra_listed_sources", 0) + 1
                st["elapsed"] = time.monotonic() - started
                if self.stop_flag:
                    stopped = True
                    break
            extra_paths = sorted(extra_set)
            result.total_files = len(base_paths) + len(extra_paths)

        if not stopped:
            st["phase"] = "compare"
            st["stage"] = "extra_compare"
            extra_pair_total = len(extra_paths) * total
            st["file_total"] = extra_pair_total
            st["file_index"] = 0
            st["stage_total"] = extra_pair_total * stage_weight_total(hash_mode)
            st["stage_done"] = 0
            run_phase(extra_paths, "extra_compare")
            if not stopped:
                st["file_index"] = st.get("file_total", 0)

        if stopped:
            result.total_files = len(result.rows)
        st["result"] = result
        st["stopped"] = stopped
        st["elapsed"] = time.monotonic() - started
        st["done_time"] = time.monotonic()
        st["done"] = True
    def _prepare_live_table(self, paths: list[str], base_idx: int | None):
        self.current_paths = paths
        self.current_rows = []
        self.live_base_idx = base_idx
        n = len(paths)
        columns = ["kind", "rel"] + [c for i in range(n) for c in (f"src{i}", f"src{i}_size")]
        self.tree.configure(columns=columns)
        self._col_w = {"kind": self._widest(["Difference type"] + list(CAT_TEXT.values()))}
        self._col_w["rel"] = self._widest(["Relative path"])
        self._update_source_column_widths(paths, base_idx)
        self.tree.heading("kind", text="Difference type")
        self.tree.heading("rel", text="Relative path")
        for i, p in enumerate(paths):
            self.tree.heading(f"src{i}", text=f"Source {i + 1}")
            self.tree.heading(f"src{i}_size", text="Size")
    def _update_source_column_widths(self, paths: list[str], base_idx: int | None):
        size_texts = ["—", "1023B", "1023.9KB", "1023.9MB", "1023.9GB", "1023.9TB"]
        status_texts = list(STATUS_TEXT.values())
        for i in range(len(paths)):
            if i == base_idx:
                self._col_w[f"src{i}"] = (
                    max(self._measure(f"Source {i + 1}"), self._measure(BASE_LABEL)) + 14
                )
            else:
                self._col_w[f"src{i}"] = self._widest([f"Source {i + 1}"] + status_texts)
            self._col_w[f"src{i}_size"] = self._widest(["Size"] + size_texts)
        self._apply_col_widths()
    # Tk font widths are additive per character; cache single-character widths
    # instead of measuring every path string repeatedly.
    def _measure(self, text: str) -> int:
        if not text:
            return 0
        cache = self._char_width_cache
        total = 0
        for ch in text:
            width = cache.get(ch)
            if width is None:
                width = self.font.measure(ch)
                cache[ch] = width
            total += width
        return total
    def _widest(self, texts) -> int:
        return max(self._measure(t) for t in texts) + CELL_PAD
    def _bump_rel_width(self, text: str):
        width = self._measure(text) + CELL_PAD
        if width > self._col_w.get("rel", 0):
            self._col_w["rel"] = width
            self.tree.column("rel", width=width, minwidth=width, stretch=False, anchor="w")
    def _apply_col_widths(self):
        for col, width in self._col_w.items():
            anchor = "center" if col.endswith("_size") else "w"
            self.tree.column(col, width=width, minwidth=width, stretch=False, anchor=anchor)
    def _row_values(self, row: DiffRow) -> list[str]:
        values = [row.summary, row.rel_path]
        base = self.live_base_idx
        for i, code in enumerate(row.statuses):
            if base is not None and i == base:
                values.append("—" if code == ABSENT else BASE_LABEL)
            else:
                values.append(STATUS_TEXT.get(code, code))
            st = row.stats[i] if i < len(row.stats) else None
            values.append(fmt_size(st.size) if st is not None and st.size is not None else "—")
        return values
    def _insert_path_row(self, row: DiffRow, scroll: bool = True) -> Optional[str]:
        follow = self._follow_bottom
        self.current_rows.append(row)
        rendered_iid = None
        if self._path_visible(row):
            self._bump_rel_width(row.rel_path)
            iid = self._render_path_row(row, self._row_values(row))
            rendered_iid = iid
            self._mark_row_fresh(iid, self._worst_tag(row.statuses))
            if follow and scroll:
                self.tree.see(iid)
        return rendered_iid
    def _render_path_row(self, row: DiffRow, values: list[str]) -> str:
        iid = f"path:{row.rel_path}"
        base_tag = self._worst_tag(row.statuses)
        self.tree.insert(
            "", "end", iid=iid,
            values=values, tags=(base_tag,),
        )
        return iid
    def _path_visible(self, row: DiffRow) -> bool:
        return self.cat_vars[self._path_cat_key(row)].get()
    @staticmethod
    def _path_cat_key(row: DiffRow) -> str:
        return path_cat_key(row.statuses)
    def _apply_category_filter(self):
        if not hasattr(self, "tree"):
            return
        at_bottom = self._follow_bottom
        self._selected_iid = None
        self._set_selection_highlight(None)
        self.detail.configure(text="")
        self._reset_fresh_highlighting()
        self.tree.delete(*self.tree.get_children())
        for row in self.current_rows:
            if self._path_visible(row):
                self._bump_rel_width(row.rel_path)
                self._render_path_row(row, self._row_values(row))
        if at_bottom:
            self.tree.yview_moveto(1.0)
    def _sync_live_status(self, stopped: bool = False):
        result = self.live_result
        if result is None:
            self.status.configure(text="Comparison stopped; generated results remain in the table.")
            return
        status_text = (
            f"Total files: {result.total_files}. Same: {result.same_count}; "
            f"differs: {result.diff_count}; differs/missing: {result.diff_missing_count}; "
            f"extra: {result.extra_count}; missing: {result.missing_count}"
            + (f"; {len(result.errors)} read errors (counted as missing)" if result.errors else "")
        )
        if stopped:
            status_text = "Comparison stopped; results retained. " + status_text
        self.status.configure(text=status_text)
    def _finish_result(
        self,
        result: CompareResult,
        paths: list[str],
        base_idx: int | None,
    ):
        self.live_result = result
        self.live_base_idx = base_idx
        self.current_rows = result.rows
        self.current_paths = paths
        self._remember_result_meta(
            paths, base_idx,
            self._worker_state.get("hash_mode", self.hash_mode_var.get()),
            False,
        )
        self._set_idle_buttons()
        if self._maybe_rebase_cached_result():
            self._apply_category_filter()
        self._apply_col_widths()
        self._set_progress_target(1.0)
        self.progress_label.configure(text="—")
        self._sync_live_status(stopped=False)
        self._refresh_result_state()
    @staticmethod
    def _worst_tag(statuses: list[str]) -> str:
        if any(s in (SIZE_DIFF, HASH_DIFF) for s in statuses):
            return TAG_DIFF
        if EXTRA in statuses:
            return TAG_EXTRA
        if MISSING in statuses:
            return TAG_MISSING
        return TAG_OK
    def on_select(self, _event=None):
        sel = self.tree.selection()
        current_iid = sel[0] if sel else None
        previous_iid = self._selected_iid
        if (
            previous_iid is not None
            and previous_iid != current_iid
            and self.tree.exists(previous_iid)
        ):
            self._start_deselect_fade(previous_iid)
        self._selected_iid = current_iid
        if current_iid is None:
            self._set_selection_highlight(None)
            self.detail.configure(text="")
            return
        row = self._row_for_iid(current_iid)
        if row is None:
            self._set_selection_highlight(None)
            return
        self._set_selection_highlight(self._worst_tag(row.statuses))
        n = len(self.current_paths)
        if current_iid.startswith("path:"):
            rel = current_iid.split(":", 1)[1]
            lines = [f"File: {rel}"]
            base_idx = self.live_base_idx
            primary_has = base_idx is not None and base_idx < len(row.stats) and row.stats[base_idx] is not None
            for i, st in enumerate(row.stats):
                path = self.current_paths[i] if i < n else "-"
                tag = f"Source {i + 1} (primary)" if base_idx is not None and i == base_idx else f"Source {i + 1}"
                if st is None:
                    state = "—" if (base_idx is not None and i == base_idx) or not primary_has else "missing"
                    lines.append(f"  {tag}: {state} | {path}")
                else:
                    state = "—" if base_idx is not None and i == base_idx else STATUS_TEXT.get(row.statuses[i], row.statuses[i])
                    lines.append(
                        f"  {tag}: {state} | "
                        f"{fmt_size(st.size)} | {fmt_mtime(st.mtime)} | {path}"
                    )
            self.detail.configure(text="\n".join(lines))
            return
    def clear_result(self):
        self._selected_iid = None
        self._reset_fresh_highlighting()
        self.tree.delete(*self.tree.get_children())
        self.current_rows = []
        self.current_paths = []
        self.live_result = None
        self.result_paths = []
        self.result_base_idx = None
        self.result_hash_mode = ""
        self.result_stopped = False
        self.detail.configure(text="")
        if not self.comparing:
            self._reset_progress_display()
            self.file_info.configure(text="Current directory: —　Current file progress: 0%　Processed 0/0")
            self._set_idle_buttons()
            self.status.configure(text="Ready")
        self._refresh_result_state()
if __name__ == "__main__":
    App().mainloop()

# About the Author
# Author: 心情复杂 / ikun20110317
# Email: ikunjnsjstm@qq.com
