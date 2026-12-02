"""AI 批量字幕 —— Windows 中文图形界面。

单文件入口：
    python app.py            # 图形界面
    python app.py --headless --input "D:\电影"  # 无界面批处理
    python app.py --self-test
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from core import __version__
from core.applog import AppLogger
from core.config import (
    CONFIG_PATH,
    LOG_PATH,
    STATE_PATH,
    Settings,
    check_environment,
    ensure_runtime_dirs,
    gpu_short_text,
    load_settings,
    save_settings,
)
from core.pipeline import BatchRunner
from core.power import (
    SHUTDOWN_DELAY_SECONDS,
    cancel as cancel_shutdown,
    evaluate as evaluate_shutdown,
    schedule as schedule_shutdown,
    shutdown_available,
    shutdown_now as shutdown_now_immediately,
)
from core.hy_service import (
    BASE_URL as HY_BASE_URL,
    ENGINE_DIR as HY_ENGINE_DIR,
    MODEL_PATH as HY_MODEL_PATH,
    LOG_PATH as HY_LOG_PATH,
    ensure_service as ensure_hy_service,
    service_info as hy_service_info,
    stop_service as stop_hy_service,
)
from core.srt import Cue, has_kana, parse_srt, parse_srt_text, write_srt
from core.state import JOB_VIDEO_SUFFIXES, STATUS_LABELS, Job, QueueInUseError, QueueStore
from core.translator import retranslate_failed_srt, test_translation, translate_srt_file

try:
    from tkinterdnd2 import DND_FILES
except Exception:
    DND_FILES = None
from core.utils import (
    app_root,
    now_text,
    open_file,
    open_folder,
    safe_rmtree,
    sanitize_message,
    work_root,
)

LANGUAGES = {"auto": "自动检测", "ja": "日语 Japanese", "en": "英语 English"}

STATUS_TAGS = {
    "completed": ("#E8F7EF", "#047857"),
    "partial": ("#FFF7E6", "#B45309"),
    "failed": ("#FDECEC", "#B91C1C"),
    "skipped": ("#F1F5F9", "#64748B"),
    "paused": ("#FFF4E5", "#B45309"),
    "pending": ("#FFFFFF", "#334155"),
    "preparing": ("#EAF2FF", "#1D4ED8"),
    "extracting": ("#EAF2FF", "#1D4ED8"),
    "recognizing": ("#EAF2FF", "#1D4ED8"),
    "translating": ("#EAF2FF", "#1D4ED8"),
    "writing": ("#EAF2FF", "#1D4ED8"),
}

SINGLE_INSTANCE_MUTEX = "Local\\AIZimuBatchSubtitlesGui_v1"
_single_instance_handle = None


def acquire_single_instance() -> bool:
    """防止同时打开多个界面实例，避免两个 GPU 任务并行。"""
    global _single_instance_handle
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        handle = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX)
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _single_instance_handle = handle
        return True
    except Exception:
        return True


def enable_windows_dpi() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AIZimu.BatchSubtitles")
    except Exception:
        pass


def _scan_folder(folder: str, include_subfolders: bool, on_error=None) -> list[str]:
    results: list[str] = []
    skip_dirs = {"$RECYCLE.BIN", "System Volume Information", ".git", "__pycache__"}
    try:
        for root, dirs, files in os.walk(folder, onerror=on_error):
            dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
            for name in files:
                p = Path(root) / name
                if p.suffix.lower() in JOB_VIDEO_SUFFIXES:
                    results.append(str(p))
            if not include_subfolders:
                break
    except OSError as exc:
        if on_error:
            on_error(exc)
    results.sort(key=lambda x: x.lower())
    return results


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("AI 批量字幕 · 本地电影中文字幕")
        try:
            self.root.iconbitmap(default=str(app_root() / "assets" / "app.ico"))
        except tk.TclError:
            pass
        self.root.geometry("1280x920")
        self.root.minsize(1100, 760)
        self.root.configure(bg="#F3F6FB")

        ensure_runtime_dirs()
        self.settings = load_settings()
        self._settings_snapshot = self.settings.copy()
        self._settings_lock = threading.RLock()
        self.store = QueueStore(STATE_PATH)
        self.store.load()
        self.event_queue: queue.Queue = queue.Queue()
        self.logger = AppLogger(LOG_PATH, self._on_log_queued)
        self.runner = BatchRunner(
            self.store,
            lambda: self._current_settings(),
            self.logger,
            self._emit_queued,
        )
        self.env_cache: dict | None = None
        self._scanning = False
        self._choosing_input = False
        self._row_cache: dict[str, tuple] = {}
        self._closing = False
        self._last_env_check = 0.0
        self._service_starting = False
        self._patching = False
        self._srt_translations = 0
        self._testing_translation = False
        self._shutdown_armed = False
        self._shutdown_waiting = False
        self._shutdown_dialog: tk.Toplevel | None = None
        self._shutdown_deadline = 0.0
        self._shutdown_tick = ""
        self.service_info_cache: dict | None = None

        self._build_style()
        self._build_ui()
        self._apply_settings_to_ui(self.settings)
        self._refresh_queue(force=True)
        self._update_buttons()
        self._drop = None
        self._drop_enabled = False
        if DND_FILES and hasattr(self.root, "drop_target_register"):
            try:
                self.root.drop_target_register(DND_FILES)
                self.root.dnd_bind("<<Drop>>", self._on_tk_drop)
                self._drop_enabled = True
            except Exception:
                self._drop_enabled = False

        self.logger.session_start(f"AI 批量字幕 v{__version__} 启动 · {now_text()}")
        if self._drop_enabled:
            self.logger.info("已启用资源管理器拖放：可把视频文件/文件夹直接拖入窗口")
        else:
            self.logger.warn("资源管理器拖放初始化失败；仍可用“添加视频/添加文件夹”")
        if self.store.loaded_recovery:
            self.logger.info(f"已恢复上次队列，更新了 {self.store.loaded_recovery} 个任务的状态或输出路径")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(80, self._start_service_async)
        self.root.after(140, self._check_env_async)
        self.root.after(250, self._poll)

    # ----------------------------- 基础设置 -----------------------------
    def _build_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        family = "Microsoft YaHei UI"
        try:
            default_font = tkfont.nametofont("TkDefaultFont")
            default_font.configure(family=family, size=9)
            tkfont.nametofont("TkTextFont").configure(family=family, size=9)
            tkfont.nametofont("TkHeadingFont").configure(family=family, size=9, weight="bold")
        except tk.TclError:
            pass
        style.configure(".", font=(family, 9))
        style.configure("TFrame", background="#F3F6FB")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("TLabel", background="#F3F6FB", foreground="#334155")
        style.configure("Muted.TLabel", background="#F3F6FB", foreground="#64748B")
        style.configure("Card.TLabel", background="#FFFFFF", foreground="#334155")
        style.configure("TLabelframe", background="#F3F6FB", bordercolor="#D8E1EE", relief="solid")
        style.configure("TLabelframe.Label", background="#F3F6FB", foreground="#1E293B", font=(family, 10, "bold"))
        style.configure("TButton", padding=(10, 6), font=(family, 9))
        style.configure("Accent.TButton", background="#2563EB", foreground="#FFFFFF", borderwidth=0, padding=(15, 7))
        style.map("Accent.TButton", background=[("active", "#1D4ED8"), ("disabled", "#93C5FD")])
        style.configure("Danger.TButton", foreground="#B91C1C")
        style.configure("Treeview", background="#FFFFFF", fieldbackground="#FFFFFF", foreground="#0F172A", rowheight=30, borderwidth=0)
        style.configure("Treeview.Heading", background="#E8EEF7", foreground="#334155", font=(family, 9, "bold"), padding=(6, 7))
        style.map("Treeview", background=[("selected", "#DBEAFE")], foreground=[("selected", "#1E3A8A")])
        style.configure("Horizontal.TProgressbar", troughcolor="#E2E8F0", background="#2563EB", bordercolor="#E2E8F0", lightcolor="#2563EB", darkcolor="#2563EB")
        style.configure("TNotebook", background="#F3F6FB", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(12, 7), font=(family, 9))
        style.map("TNotebook.Tab", background=[("selected", "#FFFFFF")], foreground=[("selected", "#1D4ED8")])
        style.configure("TCheckbutton", background="#F3F6FB")
        style.configure("Card.TCheckbutton", background="#FFFFFF")
        style.configure("TSpinbox", padding=4)

    def _build_ui(self) -> None:
        self.root.grid_rowconfigure(1, weight=1)
        self.root.grid_rowconfigure(2, weight=0)
        self.root.grid_columnconfigure(0, weight=1)
        self._build_header()
        self._build_main()
        self._build_log()

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg="#0F172A", height=82)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_propagate(False)
        header.grid_columnconfigure(0, weight=1)
        tk.Label(
            header, text="AI 批量字幕", bg="#0F172A", fg="#FFFFFF",
            font=("Microsoft YaHei UI", 20, "bold"), anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=24, pady=(13, 0))
        tk.Label(
            header, text="日语 / 英语识别  ·  Hy-MT2 本地翻译  ·  只输出 .zh-CN.srt  ·  SMB / 飞牛 NAS",
            bg="#0F172A", fg="#94A3B8", font=("Microsoft YaHei UI", 9), anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=25, pady=(0, 10))

        badges = tk.Frame(header, bg="#0F172A")
        badges.grid(row=0, column=1, rowspan=2, sticky="e", padx=22)
        self.service_badge = tk.Label(
            badges, text="Hy-MT2 8086 启动中…", bg="#1E293B", fg="#FDE68A",
            font=("Microsoft YaHei UI", 8), padx=10, pady=5,
        )
        self.service_badge.pack(side="left", padx=4)
        self.gpu_badge = tk.Label(
            badges, text="GPU 检测中…", bg="#1E293B", fg="#BFDBFE",
            font=("Microsoft YaHei UI", 8), padx=10, pady=5,
        )
        self.gpu_badge.pack(side="left", padx=4)
        self.env_badge = tk.Label(
            badges, text="环境检查中…", bg="#1E293B", fg="#CBD5E1",
            font=("Microsoft YaHei UI", 8), padx=10, pady=5,
        )
        self.env_badge.pack(side="left", padx=4)
        tk.Label(
            badges, text="显卡串行", bg="#172554", fg="#93C5FD",
            font=("Microsoft YaHei UI", 8), padx=10, pady=5,
        ).pack(side="left", padx=4)
        tk.Label(
            badges, text=f"v{__version__}", bg="#0F172A", fg="#64748B",
            font=("Microsoft YaHei UI", 8), padx=6, pady=5,
        ).pack(side="left", padx=(4, 0))

    def _build_main(self) -> None:
        main = ttk.Frame(self.root, padding=(14, 12, 14, 8))
        main.grid(row=1, column=0, sticky="nsew")
        main.grid_rowconfigure(0, weight=1)
        main.grid_columnconfigure(0, weight=1)
        main.grid_columnconfigure(1, minsize=378, weight=0)

        left = ttk.Frame(main)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.grid_rowconfigure(3, weight=1)
        left.grid_columnconfigure(0, weight=1)

        toolbar = ttk.Frame(left)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        self.btn_add_files = ttk.Button(toolbar, text="＋ 添加视频", command=self.add_files)
        self.btn_add_files.pack(side="left", padx=(0, 5))
        self.btn_add_folder = ttk.Button(toolbar, text="＋ 添加文件夹", command=self.add_folder)
        self.btn_add_folder.pack(side="left", padx=5)
        ttk.Button(toolbar, text="移除选中", command=self.remove_selected).pack(side="left", padx=5)
        ttk.Button(toolbar, text="清空队列", command=self.clear_queue).pack(side="left", padx=5)

        runbar = ttk.Frame(left)
        runbar.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.btn_start = ttk.Button(runbar, text="▶ 开始批处理", style="Accent.TButton", command=self.start_batch)
        self.btn_start.pack(side="left", padx=(0, 5))
        self.btn_pause = ttk.Button(runbar, text="⏸ 暂停", command=self.toggle_pause)
        self.btn_pause.pack(side="left", padx=5)
        self.btn_stop = ttk.Button(runbar, text="■ 停止", style="Danger.TButton", command=self.stop_batch)
        self.btn_stop.pack(side="left", padx=5)
        self.btn_retry = ttk.Button(runbar, text="↻ 重试失败", command=self.retry_failed)
        self.btn_retry.pack(side="left", padx=5)

        ttk.Label(
            left,
            text="提示：也可以从资源管理器把视频文件/文件夹直接拖到窗口",
            style="Muted.TLabel",
        ).grid(row=2, column=0, sticky="w", pady=(0, 5))

        table_frame = ttk.Frame(left, style="Card.TFrame")
        table_frame.grid(row=3, column=0, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        columns = ("seq", "name", "status", "progress", "message", "folder")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="extended")
        headings = {
            "seq": "序号", "name": "电影 / 视频", "status": "状态",
            "progress": "进度", "message": "说明 / 失败原因", "folder": "所在目录",
        }
        widths = {"seq": 48, "name": 230, "status": 210, "progress": 64, "message": 250, "folder": 230}
        for c in columns:
            self.tree.heading(c, text=headings[c])
            self.tree.column(c, width=widths[c], minwidth=40, anchor="w" if c in ("name", "message", "folder") else "center", stretch=c in ("name", "message", "folder"))
        for status, (bg, fg) in STATUS_TAGS.items():
            self.tree.tag_configure(status, background=bg, foreground=fg)
        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Button-3>", self._on_tree_right_click)
        self._build_context_menu()

        status_bar = ttk.Frame(left)
        status_bar.grid(row=4, column=0, sticky="ew", pady=(9, 0))
        status_bar.grid_columnconfigure(0, weight=1)
        self.progress_var = tk.DoubleVar(value=0)
        self.progress_bar = ttk.Progressbar(status_bar, variable=self.progress_var, maximum=100, mode="determinate")
        self.progress_bar.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        self.status_var = tk.StringVar(value="就绪 · 可把视频文件/文件夹拖入窗口")
        ttk.Label(status_bar, textvariable=self.status_var, style="Muted.TLabel", width=72, anchor="e").grid(row=0, column=1, sticky="e")

        self._build_settings(main)

    def _build_settings(self, parent) -> None:
        panel = ttk.LabelFrame(parent, text=" 参数设置 ", padding=10)
        panel.grid(row=0, column=1, sticky="nsew")
        panel.grid_rowconfigure(0, weight=1)
        panel.grid_columnconfigure(0, weight=1)
        self.notebook = ttk.Notebook(panel)
        self.notebook.grid(row=0, column=0, sticky="nsew")

        # 识别页
        rec = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(rec, text="识别")
        rec.grid_columnconfigure(1, weight=1)
        self.var_language = tk.StringVar(value=LANGUAGES["auto"])
        ttk.Label(rec, text="输入语言").grid(row=0, column=0, sticky="w", pady=8)
        ttk.Combobox(rec, textvariable=self.var_language, values=list(LANGUAGES.values()),
                     state="readonly", width=18).grid(row=0, column=1, sticky="e")
        ttk.Label(rec, text="输出语言：简体中文（固定）").grid(row=1, column=0, columnspan=2, sticky="w", pady=8)
        self.var_vad = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            rec, text="启用 VAD（默认关闭）", variable=self.var_vad,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 3))
        ttk.Label(
            rec, text="默认按需求关闭 VAD；开启后按静音分段，时间轴更细，但会增加耗时。",
            style="Muted.TLabel", wraplength=315,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(0, 12))
        ttk.Label(rec, text="分段秒数（--chunk-seconds）").grid(row=4, column=0, sticky="w", pady=5)
        self.var_chunk = tk.StringVar(value="30")
        ttk.Spinbox(rec, from_=5, to=120, textvariable=self.var_chunk, width=10).grid(row=4, column=1, sticky="e")
        ttk.Label(rec, text="单行最大字符数（--max-len）").grid(row=5, column=0, sticky="w", pady=5)
        self.var_max_len = tk.StringVar(value="50")
        ttk.Spinbox(rec, from_=20, to=120, textvariable=self.var_max_len, width=10).grid(row=5, column=1, sticky="e")
        self.var_split = tk.BooleanVar(value=True)
        ttk.Checkbutton(rec, text="按句末标点断句（--split-on-punct）", variable=self.var_split).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(8, 10)
        )
        ttk.Separator(rec).grid(row=7, column=0, columnspan=2, sticky="ew", pady=8)
        ttk.Label(rec, text="识别引擎", style="Muted.TLabel").grid(row=8, column=0, sticky="w")
        ttk.Label(rec, text="日语 Cohere Q8_0 / 英语本地 Whisper", style="Card.TLabel", wraplength=315).grid(
            row=9, column=0, columnspan=2, sticky="w", pady=(2, 3)
        )
        ttk.Label(rec, text="CUDA 自动检查显存 · 不足时使用 CPU", style="Muted.TLabel").grid(
            row=10, column=0, columnspan=2, sticky="w", pady=(0, 8)
        )
        ttk.Button(rec, text="重新检查环境", command=self._check_env_async).grid(row=11, column=0, sticky="w", pady=4)

        # 翻译页
        trans = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(trans, text="翻译")
        ttk.Label(trans, text="Hy-MT2-1.8B Q8_0 → 简体中文", style="Card.TLabel").pack(anchor="w", pady=(4, 4))
        ttk.Label(
            trans,
            text="http://127.0.0.1:8086/v1  ·  llama.cpp CUDA\n"
                 "唯一翻译后端：日语 / 英语 → 简体中文\n"
                 "5 条/批 · max_tokens 4096 · 截断自动拆小\n"
                 "2 路并发 · 断点续传 · 不调用在线翻译",
            style="Muted.TLabel", wraplength=315,
        ).pack(anchor="w", pady=(0, 8))
        self.service_status_var = tk.StringVar(value="Hy-MT2 8086：检测中…")
        ttk.Label(trans, textvariable=self.service_status_var, style="Muted.TLabel", wraplength=315).pack(
            anchor="w", pady=(0, 8)
        )
        btn_row = ttk.Frame(trans)
        btn_row.pack(anchor="w", pady=4)
        self.btn_test_trans = ttk.Button(btn_row, text="测试翻译", command=self.test_translation_ui)
        self.btn_test_trans.pack(side="left", padx=(0, 5))
        self.btn_restart_trans = ttk.Button(btn_row, text="重启服务", command=self.restart_translation_service)
        self.btn_restart_trans.pack(side="left", padx=5)
        ttk.Button(btn_row, text="停止服务", command=self.stop_translation_service).pack(side="left", padx=5)
        ttk.Button(trans, text="翻译已有 SRT 字幕…", command=self.translate_srt_ui).pack(anchor="w", pady=(8, 0))
        self.btn_patch = ttk.Button(
            trans, text="补翻译选中任务的失败字幕", command=self.retranslate_selected_partial
        )
        self.btn_patch.pack(anchor="w", pady=(6, 0))
        ttk.Label(
            trans,
            text="服务独立运行；重启只影响 8086，不会停止 8085 千问或 Hermes。",
            style="Muted.TLabel", wraplength=315,
        ).pack(anchor="w", pady=(8, 0))

        # 文件页
        files = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(files, text="文件")
        files.grid_columnconfigure(1, weight=1)
        self.var_skip = tk.BooleanVar(value=True)
        ttk.Checkbutton(files, text="跳过已有同名中文字幕", variable=self.var_skip).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=3
        )
        self.var_cleanup = tk.BooleanVar(value=True)
        ttk.Checkbutton(files, text="成功后清理原文字幕、临时音频和缓存", variable=self.var_cleanup).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=3
        )
        self.var_subfolders = tk.BooleanVar(value=True)
        ttk.Checkbutton(files, text="添加文件夹时包含子文件夹", variable=self.var_subfolders).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=3
        )
        self.var_shutdown = tk.BooleanVar(value=False)
        self.chk_shutdown = ttk.Checkbutton(
            files,
            text="全部任务完成后自动关机（60 秒倒计时，可取消）",
            variable=self.var_shutdown,
            command=self._on_shutdown_toggle,
        )
        self.chk_shutdown.grid(row=3, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Label(
            files,
            text="仅在无待处理、无失败任务时关机；失败任务会保留，不自动关机。",
            style="Muted.TLabel", wraplength=315,
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(0, 4))
        ttk.Label(files, text="中文字幕单行最大显示宽度").grid(row=5, column=0, sticky="w", pady=(8, 3))
        self.var_line_chars = tk.StringVar(value="40")
        ttk.Spinbox(files, from_=16, to=80, textvariable=self.var_line_chars, width=8).grid(row=5, column=1, sticky="e", pady=(8, 3))
        ttk.Label(files, text="术语表（每行：原文=中文，可选）").grid(row=6, column=0, columnspan=2, sticky="w", pady=(9, 3))
        self.txt_glossary = tk.Text(files, height=4, width=34, wrap="word", font=("Microsoft YaHei UI", 9), relief="solid", bd=1)
        self.txt_glossary.grid(row=7, column=0, columnspan=2, sticky="nsew", pady=(0, 8))
        files.grid_rowconfigure(7, weight=1)
        files.grid_columnconfigure(2, weight=0)
        ttk.Button(files, text="打开缓存", command=lambda: open_folder(work_root())).grid(row=8, column=0, sticky="w", pady=4)
        ttk.Button(files, text="清理缓存", command=self.clear_temp_cache).grid(row=8, column=1, sticky="e", pady=4)
        ttk.Button(files, text="打开日志", command=lambda: open_file(LOG_PATH)).grid(row=8, column=2, sticky="e", padx=(6, 0), pady=4)
        ttk.Label(
            files,
            text="字幕与视频保存在同一目录，原视频只读。同名视频的字幕文件名会包含视频扩展名，例如 film.mp4.zh-CN.srt。",
            style="Muted.TLabel", wraplength=320,
        ).grid(row=9, column=0, columnspan=3, sticky="w", pady=(10, 0))

        ttk.Label(
            panel,
            text="提示：参数在点击“开始批处理”时生效。",
            style="Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(8, 0))

    def _build_log(self) -> None:
        frame = ttk.LabelFrame(self.root, text=" 运行日志 ", padding=(10, 6, 10, 8))
        frame.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))
        frame.grid_columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            frame, height=6, wrap="word", bg="#0B1220", fg="#CBD5E1",
            insertbackground="#CBD5E1", relief="flat", font=("Consolas", 9),
            padx=9, pady=7, state="disabled",
        )
        self.log_text.grid(row=0, column=0, sticky="ew")
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.log_text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.tag_configure("INFO", foreground="#CBD5E1")
        self.log_text.tag_configure("WARN", foreground="#FCD34D")
        self.log_text.tag_configure("ERROR", foreground="#FCA5A5")
        self.log_text.tag_configure("OK", foreground="#86EFAC")
        self.log_text.tag_configure("time", foreground="#64748B")

    def _build_context_menu(self) -> None:
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="打开所在文件夹", command=self.open_selected_folder)
        self.context_menu.add_command(label="查看失败原因", command=self.show_selected_error)
        self.context_menu.add_command(label="重试此任务", command=self.retry_selected)
        self.context_menu.add_command(label="补翻译失败字幕", command=self.retranslate_selected_partial)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="从队列移除", command=self.remove_selected)

    # ----------------------------- 设置读写 -----------------------------
    def _apply_settings_to_ui(self, s: Settings) -> None:
        self.var_vad.set(bool(s.use_vad))
        self.var_chunk.set(str(s.chunk_seconds))
        self.var_max_len.set(str(s.max_len))
        self.var_split.set(bool(s.split_on_punct))
        self.var_language.set(LANGUAGES.get(s.language, LANGUAGES["auto"]))
        self.var_skip.set(bool(s.skip_existing))
        self.var_cleanup.set(bool(s.cleanup))
        self.var_subfolders.set(bool(s.include_subfolders))
        self.var_shutdown.set(bool(s.auto_shutdown))
        self.var_line_chars.set(str(s.max_line_chars))
        self.txt_glossary.delete("1.0", "end")
        self.txt_glossary.insert("1.0", s.glossary or "")

    def _read_settings(self) -> Settings:
        s = self.settings.copy()
        try:
            s.use_vad = bool(self.var_vad.get())
            s.chunk_seconds = max(5, min(300, int(float(self.var_chunk.get()))))
            s.max_len = max(10, min(300, int(float(self.var_max_len.get()))))
            s.split_on_punct = bool(self.var_split.get())
            s.language = next(k for k, v in LANGUAGES.items() if v == self.var_language.get())
            s.skip_existing = bool(self.var_skip.get())
            s.cleanup = bool(self.var_cleanup.get())
            s.include_subfolders = bool(self.var_subfolders.get())
            s.auto_shutdown = bool(self.var_shutdown.get())
            s.max_line_chars = max(12, min(80, int(float(self.var_line_chars.get()))))
            s.glossary = self.txt_glossary.get("1.0", "end").strip()
        except Exception as exc:
            raise ValueError(f"参数格式不正确：{exc}")
        return s

    def _persist_settings(self) -> Settings:
        s = self._read_settings()
        save_settings(s)
        with self._settings_lock:
            self.settings = s
            self._settings_snapshot = s.copy()
        return s

    def _current_settings(self) -> Settings:
        with self._settings_lock:
            return self._settings_snapshot.copy()

    # ----------------------------- 自动关机 -----------------------------
    def _on_shutdown_toggle(self) -> None:
        enabled = bool(self.var_shutdown.get())
        if enabled and not shutdown_available():
            self.var_shutdown.set(False)
            messagebox.showwarning("不支持", "自动关机仅支持 Windows。")
            return
        if enabled:
            if not messagebox.askyesno(
                "启用自动关机",
                "勾选后，当队列中所有任务完成、且没有失败任务时，\n"
                "程序会计划 60 秒后自动关机（可随时取消）。\n\n"
                "有失败任务或仍有待处理任务时不会关机。\n\n确定启用吗？",
            ):
                self.var_shutdown.set(False)
                self._shutdown_armed = False
                return
            # 批次已经在运行：立即对本批次生效。
            self._shutdown_armed = True
            self.status_var.set("已勾选：全部任务完成后自动关机")
            self.logger.info("已勾选“全部任务完成后自动关机”（倒计时 60 秒，可在弹窗中取消）")
        else:
            if self._shutdown_deadline and not self._cancel_auto_shutdown():
                return
            self._shutdown_armed = False
            self.status_var.set("已取消：全部任务完成后自动关机")
            self.logger.info("已取消“全部任务完成后自动关机”")
        try:
            self._persist_settings()
        except Exception as exc:
            self.logger.warn(f"保存自动关机设置失败：{exc}")

    def _maybe_auto_shutdown(self) -> None:
        """批次结束时判断是否满足自动关机条件。"""
        self._shutdown_waiting = False
        if self._closing or not self._shutdown_armed or self._shutdown_deadline:
            return
        if self.runner.running or self.runner.stop_requested:
            return
        if (self._scanning or self._choosing_input or self._patching
                or self._srt_translations or self._testing_translation):
            self._shutdown_waiting = True
            return
        allowed, reason = evaluate_shutdown(self.store.counts())
        if not allowed:
            self.status_var.set(f"未自动关机：{reason}")
            self.logger.warn(f"未自动关机：{reason}")
            return
        self.logger.info(f"全部任务完成，准备自动关机：{reason}")
        self._start_shutdown_countdown(reason)

    def _start_shutdown_countdown(self, reason: str) -> None:
        if self._shutdown_dialog is not None:
            return
        if not bool(self.var_shutdown.get()):
            self.logger.info("自动关机已在完成前被取消")
            return
        delay = SHUTDOWN_DELAY_SECONDS
        top = tk.Toplevel(self.root)
        top.title("即将自动关机")
        top.transient(self.root)
        top.resizable(False, False)
        top.protocol("WM_DELETE_WINDOW", self._cancel_auto_shutdown)
        frame = ttk.Frame(top, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="全部任务已完成", font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        ttk.Label(frame, text=reason, style="Muted.TLabel", wraplength=340).pack(anchor="w", pady=(4, 10))
        self._shutdown_tick = tk.StringVar(value=f"{delay} 秒后自动关机…")
        ttk.Label(frame, textvariable=self._shutdown_tick, font=("Microsoft YaHei UI", 11)).pack(anchor="w")
        ttk.Label(
            frame,
            text="如需保留电脑，请在倒计时结束前点击“取消关机”。\n"
                 "取消后已完成的字幕与进度都会保留。",
            style="Muted.TLabel", wraplength=340,
        ).pack(anchor="w", pady=(8, 12))
        row = ttk.Frame(frame)
        row.pack(anchor="e")
        ttk.Button(row, text="立即关机", style="Danger.TButton", command=self._shutdown_now).pack(side="left", padx=(0, 6))
        ttk.Button(row, text="取消关机", command=self._cancel_auto_shutdown).pack(side="left")
        top.lift()
        top.attributes("-topmost", True)
        # 先让窗口完成映射，再设置位置；否则 Windows 会忽略映射前的位置。
        try:
            top.update_idletasks()
            parent_w = max(1, self.root.winfo_width())
            parent_h = max(1, self.root.winfo_height())
            parent_x, parent_y = self.root.winfo_rootx(), self.root.winfo_rooty()
            dlg_w, dlg_h = max(1, top.winfo_reqwidth()), max(1, top.winfo_reqheight())
            pos_x = max(0, parent_x + (parent_w - dlg_w) // 2)
            pos_y = max(0, parent_y + (parent_h - dlg_h) // 2)
            top.geometry(f"{dlg_w}x{dlg_h}+{pos_x}+{pos_y}")
        except tk.TclError:
            pass
        ok, detail = schedule_shutdown(
            delay, "AI 批量字幕：全部任务已完成，即将自动关机"
        )
        if not ok:
            top.destroy()
            self.status_var.set("自动关机失败")
            self.logger.error(f"自动关机失败：{detail}")
            messagebox.showwarning("自动关机失败", detail)
            return
        self._shutdown_dialog = top
        self._shutdown_deadline = time.monotonic() + delay
        self.logger.info(f"已计划 {delay} 秒后自动关机（{reason}）；可点击“取消关机”撤销")
        self.status_var.set(f"{reason}，{delay} 秒后自动关机（可取消）")
        self._update_shutdown_tick()

    def _update_shutdown_tick(self) -> None:
        if self._shutdown_dialog is None:
            return
        remaining = max(0, int(round(self._shutdown_deadline - time.monotonic())))
        try:
            self._shutdown_tick.set(f"{remaining} 秒后自动关机…")
            if remaining <= 0:
                self._shutdown_tick.set("正在关机…")
                return
            self.root.after(500, self._update_shutdown_tick)
        except tk.TclError:
            pass

    def _cancel_auto_shutdown(self, keep_checked: bool = False) -> bool:
        if not self._shutdown_deadline:
            return True
        ok, detail = cancel_shutdown()
        if not ok:
            self.logger.error(f"取消自动关机失败：{detail}")
            self.var_shutdown.set(True)
            self.status_var.set("取消自动关机失败，系统可能仍会关机")
            messagebox.showerror("取消自动关机失败", f"{detail}\n\n系统可能仍会关机。请再次点击“取消关机”。")
            return False
        if self._shutdown_dialog is not None:
            try:
                self._shutdown_dialog.destroy()
            except tk.TclError:
                pass
            self._shutdown_dialog = None
        self._shutdown_deadline = 0.0
        if not keep_checked:
            self._shutdown_armed = False
            self.var_shutdown.set(False)
        self.logger.info(detail)
        self.status_var.set("自动关机倒计时已取消")
        return True

    def _prepare_new_work(self) -> bool:
        if self._shutdown_deadline and not self._cancel_auto_shutdown(keep_checked=True):
            return False
        # 完成事件可能仍在 Tk 队列中。新工作开始后，旧批次不能重新安排关机。
        if not self.runner.running:
            self._shutdown_armed = False
        return True

    def _shutdown_now(self) -> None:
        if not messagebox.askyesno("立即关机", "确定现在关机吗？已完成的字幕和进度都已保存。"):
            return
        self.logger.info("用户选择立即关机")
        ok, detail = shutdown_now_immediately()
        if not ok:
            messagebox.showerror("关机失败", detail)
            self.logger.error(f"立即关机失败：{detail}")

    # ----------------------------- 队列 -----------------------------
    def _choose_input(self, dialog, **options):
        if not self._prepare_new_work():
            return None
        self._choosing_input = True
        try:
            return dialog(**options)
        finally:
            self._choosing_input = False

    def add_files(self) -> None:
        if self._scanning:
            messagebox.showinfo("请稍候", "正在扫描上一个文件夹。")
            return
        video_types = " ".join(f"*{x}" for x in sorted(JOB_VIDEO_SUFFIXES))
        paths = self._choose_input(
            filedialog.askopenfilenames,
            title="选择视频文件（可多选）",
            filetypes=[("视频文件", video_types), ("所有文件", "*.*")],
        )
        if paths:
            self._enqueue_paths(list(paths))

    def add_folder(self) -> None:
        if self._scanning:
            messagebox.showinfo("请稍候", "正在扫描，请稍后再试。")
            return
        folder = self._choose_input(filedialog.askdirectory, title="选择包含电影/视频的文件夹（支持 NAS 网络路径）")
        if not folder:
            return
        self._scanning = True
        self.btn_add_files.state(["disabled"])
        self.btn_add_folder.state(["disabled"])
        self.status_var.set("正在扫描文件夹…")
        include = bool(self.var_subfolders.get())
        self.logger.info(f"扫描文件夹：{folder}（包含子文件夹：{'是' if include else '否'}）")

        def worker() -> None:
            errors = []
            paths = _scan_folder(folder, include, errors.append)
            self.event_queue.put(("scan_done", paths, folder, errors))

        threading.Thread(target=worker, name="FolderScan", daemon=True).start()

    def _on_tk_drop(self, event) -> None:
        try:
            paths = list(self.root.tk.splitlist(event.data))
        except Exception:
            paths = [str(getattr(event, "data", ""))]
        self._handle_drop_paths([p for p in paths if p])

    def _handle_drop_paths(self, paths: list[str]) -> None:
        if self._closing:
            return
        if self._scanning:
            messagebox.showinfo("请稍候", "正在扫描拖入的文件夹，请稍后再拖。")
            return
        if not self._prepare_new_work():
            return
        files: list[str] = []
        folders: list[str] = []
        ignored = 0
        for raw in paths:
            try:
                p = Path(raw)
                if p.is_file() and p.suffix.lower() in JOB_VIDEO_SUFFIXES:
                    files.append(str(p))
                elif p.is_dir():
                    folders.append(str(p))
                else:
                    ignored += 1
            except OSError:
                ignored += 1
        if not files and not folders:
            self.logger.warn("拖入的内容中没有可处理的视频文件（支持 MKV / MP4 / MOV / TS 等）")
            self.status_var.set("拖入的内容不是视频文件")
            return
        if ignored:
            self.logger.warn(f"拖入内容中有 {ignored} 项不是视频/文件夹，已忽略")
        if not folders:
            self.logger.info(f"从资源管理器拖入 {len(files)} 个视频文件")
            self._enqueue_paths(files)
            return

        self._scanning = True
        self.btn_add_files.state(["disabled"])
        self.btn_add_folder.state(["disabled"])
        self.status_var.set(f"正在扫描拖入的 {len(folders)} 个文件夹…")
        self.logger.info(
            f"从资源管理器拖入 {len(files)} 个视频、{len(folders)} 个文件夹，正在扫描"
        )
        include = bool(self.var_subfolders.get())
        base_files = list(files)

        def worker() -> None:
            found = list(base_files)
            errors = []
            for folder in folders:
                found.extend(_scan_folder(folder, include, errors.append))
            self.event_queue.put(("drop_scan_done", found, len(folders), len(files), errors))

        threading.Thread(target=worker, name="DropFolderScan", daemon=True).start()

    def _enqueue_paths(self, paths: list[str], from_scan: bool = False) -> None:
        if not from_scan and not self._prepare_new_work():
            return
        cleaned: list[str] = []
        for p in paths:
            path = Path(p)
            if path.is_file() and path.suffix.lower() in JOB_VIDEO_SUFFIXES:
                cleaned.append(str(path))
        if not cleaned:
            self.logger.warn("没有找到可处理的视频文件（支持 MKV / MP4 / MOV / TS 等）")
            self.status_var.set("未找到视频")
            return
        added, dup = self.store.add_many(
            cleaned, self.settings.output_suffix_safe, skip_existing=bool(self.var_skip.get())
        )
        self.logger.info(f"已加入队列：{added} 个视频" + (f"，{dup} 个重复已忽略" if dup else ""))
        self.status_var.set(f"队列已更新：新增 {added} 个")
        self._refresh_queue(force=True)
        self._update_buttons()

    def remove_selected(self) -> None:
        selected = list(self.tree.selection())
        if not selected:
            return
        current = self.runner.current_job_id
        if current and current in selected:
            messagebox.showwarning("无法移除", "当前正在处理的电影不能移除。请先停止批次。")
            return
        for job_id in selected:
            self.store.remove(job_id)
        self._refresh_queue(force=True)
        self._update_buttons()

    def clear_queue(self) -> None:
        if self.runner.running:
            messagebox.showwarning("无法清空", "批次正在运行，请先停止。")
            return
        if not self.store.jobs:
            return
        if not messagebox.askyesno("清空队列", "只清空处理队列，不会删除任何视频或已生成的字幕文件。\n\n确定继续吗？"):
            return
        self.store.clear_all()
        self._refresh_queue(force=True)
        self.status_var.set("队列已清空")

    def clear_temp_cache(self) -> None:
        if self.runner.running:
            messagebox.showwarning("无法清理", "批次正在运行，请先暂停或停止。")
            return
        root = work_root()
        if not root.exists() or not any(root.iterdir()):
            messagebox.showinfo("缓存为空", "当前没有临时缓存。")
            return
        if not messagebox.askyesno(
            "清理临时缓存",
            "将删除失败/中断任务保留下来的临时音频、原文字幕和翻译缓存。\n\n"
            "不会删除任何已生成的中文字幕或原视频。\n\n确定继续吗？",
        ):
            return
        removed = 0
        for child in list(root.iterdir()):
            try:
                if child.is_dir():
                    if safe_rmtree(child, root):
                        removed += 1
                else:
                    child.unlink()
                    removed += 1
            except OSError:
                pass
        self.logger.info(f"已清理临时缓存：{removed} 项")
        self.status_var.set(f"临时缓存已清理：{removed} 项")

    def retry_failed(self) -> None:
        if self.runner.running or self._patching:
            messagebox.showinfo("请稍候", "当前批次或补翻译仍在运行。")
            return
        if not self._prepare_new_work():
            return
        n = self.store.retry_failed()
        if n:
            self.logger.info(f"已重置 {n} 个失败任务，准备重试")
            self._refresh_queue(force=True)
            self.root.after(120, self.start_batch)
        else:
            messagebox.showinfo("没有失败任务", "当前队列中没有失败任务。")

    def retry_selected(self) -> None:
        if self.runner.running or self._patching:
            messagebox.showinfo("请稍候", "当前批次或补翻译仍在运行。")
            return
        selected = list(self.tree.selection())
        if not selected:
            return
        count = 0
        if not self._prepare_new_work():
            return
        for job_id in selected:
            job = self.store.get(job_id)
            if job and job.status == "failed":
                if self.store.retry(job_id):
                    count += 1
        if count:
            self.logger.info(f"已重置 {count} 个选中任务")
            self._refresh_queue(force=True)
            if not self.runner.running:
                self.root.after(120, self.start_batch)

    def retranslate_selected_partial(self) -> None:
        if self.runner.running or self._patching:
            messagebox.showinfo("请稍候", "当前批次或补翻译仍在运行。")
            return
        selected = list(self.tree.selection())
        if not selected:
            messagebox.showinfo("请选择任务", "请先选中一个“完成（部分字幕翻译失败）”的任务。")
            return
        job = self.store.get(selected[0])
        if not job or job.status != "partial" or not job.failed_cues:
            messagebox.showinfo("无需补翻译", "选中任务没有记录失败字幕。")
            return
        if not job.output or not Path(job.output).exists():
            messagebox.showwarning("找不到字幕", "输出 SRT 不存在，无法补翻译。")
            return
        if not self._prepare_new_work():
            return
        if not messagebox.askyesno(
            "补翻译失败字幕",
            f"只补翻译 {len(job.failed_cues)} 条失败字幕，已成功的字幕不会重译，也不会重新识别视频。\n\n确定继续吗？",
        ):
            return
        try:
            settings = self._persist_settings()
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc))
            return
        job_id = job.id
        failures = list(job.failed_cues)
        output = job.output
        self._patching = True
        self.status_var.set(f"正在补翻译失败字幕：0/{len(failures)}")
        self._set_state(self.btn_patch, False)

        def worker() -> None:
            try:
                ensure_hy_service(self.logger.log, None, 180)
                outcome, remaining = retranslate_failed_srt(
                    output, failures, settings, self.logger.log,
                    progress_cb=lambda done, total: self.event_queue.put(("patch_progress", done, total)),
                )
                self.event_queue.put(("patch_done", job_id, outcome.success_count, remaining, ""))
            except Exception as exc:
                self.event_queue.put(("patch_done", job_id, 0, failures, sanitize_message(str(exc), 800)))

        threading.Thread(target=worker, name="PatchPartial", daemon=True).start()

    def open_selected_folder(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        job = self.store.get(selected[0])
        if job:
            open_folder(job.path)

    def show_selected_error(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        job = self.store.get(selected[0])
        if not job:
            return
        detail = job.error_detail or job.message or "暂无详细信息"
        failed_lines = ""
        if job.failed_cues:
            parts = [f"电影：{job.path}",
                     f"状态：{STATUS_LABELS.get(job.status, job.status)}",
                     f"说明：{job.message}",
                     f"失败字幕：{len(job.failed_cues)} 条", ""]
            for item in job.failed_cues[:200]:
                parts.append(
                    f"#{item.get('index', '?')}  原文：{item.get('source', '')}\n"
                    f"    错误：{item.get('error', '')}（尝试 {item.get('attempts', '?')} 次）"
                )
            if len(job.failed_cues) > 200:
                parts.append(f"... 其余 {len(job.failed_cues) - 200} 条省略")
            failed_lines = "\n".join(parts)
        content = (
            f"电影：{job.path}\n状态：{STATUS_LABELS.get(job.status, job.status)}\n"
            f"说明：{job.message}\n\n{failed_lines or detail}"
        )
        top = tk.Toplevel(self.root)
        top.title(f"失败原因 - {job.name}")
        top.geometry("760x480")
        top.transient(self.root)
        text = tk.Text(top, wrap="word", font=("Consolas", 9), bg="#0B1220", fg="#E2E8F0", padx=10, pady=10)
        text.pack(fill="both", expand=True)
        text.insert("1.0", content)
        text.configure(state="disabled")
        ttk.Button(top, text="关闭", command=top.destroy).pack(pady=8)

    # ----------------------------- 运行控制 -----------------------------
    def _check_env_async(self) -> None:
        self.env_badge.configure(text="环境检查中…")
        snapshot = self._current_settings()

        def worker() -> None:
            try:
                env = check_environment(snapshot)
            except Exception as exc:
                env = {"ok": False, "items": [], "errors": [{"name": "检查", "detail": str(exc)}], "warnings": [], "summary": f"检查失败：{exc}"}
            self.event_queue.put(("env", env))

        threading.Thread(target=worker, name="EnvCheck", daemon=True).start()

    def start_batch(self) -> None:
        if self.runner.running:
            return
        if self._patching:
            messagebox.showinfo("请稍候", "正在补翻译失败字幕，完成后再开始批处理。")
            return
        if not self._prepare_new_work():
            return
        try:
            settings = self._persist_settings()
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc))
            return
        try:
            self._ensure_service_sync()
        except Exception as exc:
            self.service_badge.configure(text="Hy-MT2 8086 ✕", fg="#FCA5A5")
            messagebox.showerror(
                "Hy-MT2 翻译服务不可用",
                f"{exc}\n\n可双击“启动HyMT2翻译服务.cmd”查看服务日志，"
                f"或打开日志：{HY_LOG_PATH}",
            )
            return
        try:
            env = check_environment(settings)
        except Exception as exc:
            messagebox.showerror("环境检查失败", f"无法完成环境检查：\n\n{exc}")
            return
        self.env_cache = env
        self._apply_env(env, log_items=True)
        if not env.get("ok"):
            detail = "\n".join(f"· {x['name']}：{x['detail']}" for x in env.get("errors", []))
            messagebox.showerror("环境检查未通过", f"请先修复以下问题：\n\n{detail}")
            return
        if not settings.skip_existing:
            reset_skip = 0
            for job in self.store.snapshot():
                if job.status == "skipped":
                    self.store.update(job.id, status="pending", progress=0, message="已关闭跳过，重新处理", output="", save=False)
                    reset_skip += 1
            if reset_skip:
                self.store.save()
                self._refresh_queue(force=True)
                self.logger.info(f"已关闭“跳过已有字幕”：重新加入 {reset_skip} 个任务")
        if not self.store.pending_jobs():
            failed = self.store.counts().get("failed", 0)
            if failed:
                if messagebox.askyesno("重试失败任务", f"没有待处理任务，但有 {failed} 个失败任务。\n是否重试？"):
                    self.store.retry_failed()
                    self._refresh_queue(force=True)
                else:
                    return
            else:
                messagebox.showinfo("队列为空", "请先添加视频或文件夹。")
                return
        if not self.runner.start():
            messagebox.showinfo("无法开始", "没有待处理任务，或批次已在运行。")
            return
        self._shutdown_armed = bool(self.var_shutdown.get())
        if self._shutdown_armed:
            self.logger.info("本批次已启用：全部任务完成后自动关机")
        self.status_var.set("批次已开始")
        self.logger.info("用户启动批处理")
        self._update_buttons()

    def toggle_pause(self) -> None:
        if not self.runner.running:
            return
        if self.runner.paused:
            self.runner.resume()
            self.btn_pause.configure(text="⏸ 暂停")
            self.status_var.set("已继续")
        else:
            self.runner.pause()
            self.btn_pause.configure(text="▶ 继续")
            self.status_var.set("已暂停（当前任务已冻结）")
        self._update_buttons()

    def stop_batch(self) -> None:
        if not self.runner.running:
            return
        if not messagebox.askyesno("停止批次", "停止后当前任务会中断，但缓存会保留；下次开始可从断点继续。\n\n确定停止吗？"):
            return
        self.runner.request_stop()
        self.status_var.set("正在停止…")
        self.logger.info("用户停止批处理，等待当前进程退出")

    # ----------------------------- 事件/刷新 -----------------------------
    def _on_log_queued(self, level: str, message: str) -> None:
        self.event_queue.put(("log", level, message))

    def _emit_queued(self, event: dict) -> None:
        self.event_queue.put(("event", event))

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(300):
                try:
                    item = self.event_queue.get_nowait()
                except queue.Empty:
                    break
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1], item[2])
                elif kind == "env":
                    self._apply_env(item[1], log_items=True)
                elif kind == "event":
                    self._handle_event(item[1])
                elif kind == "scan_done":
                    self._scanning = False
                    if item[3]:
                        self._shutdown_armed = False
                        self.logger.warn(f"部分目录扫描失败：{item[3][0]}")
                    self.btn_add_files.state(["!disabled"])
                    self.btn_add_folder.state(["!disabled"])
                    paths, folder = item[1], item[2]
                    if paths:
                        self.logger.info(f"文件夹扫描完成：{folder}，找到 {len(paths)} 个视频")
                        self._enqueue_paths(paths, from_scan=True)
                    else:
                        self.logger.warn(f"文件夹中没有找到视频：{folder}")
                        self.status_var.set("未找到视频")
                elif kind == "drop_scan_done":
                    self._scanning = False
                    if item[4]:
                        self._shutdown_armed = False
                        self.logger.warn(f"部分目录扫描失败：{item[4][0]}")
                    self.btn_add_files.state(["!disabled"])
                    self.btn_add_folder.state(["!disabled"])
                    paths, folder_count, file_count = item[1], int(item[2]), int(item[3])
                    if paths:
                        self.logger.info(
                            f"拖入扫描完成：{file_count} 个文件 + {folder_count} 个文件夹，"
                            f"找到 {len(paths)} 个视频"
                        )
                        self._enqueue_paths(paths, from_scan=True)
                    else:
                        self.logger.warn("拖入的文件夹中没有找到视频")
                        self.status_var.set("拖入内容中未找到视频")
                elif kind == "test_translation":
                    self._testing_translation = False
                    ok, text, detail = item[1], item[2], item[3]
                    self.btn_test_trans.state(["!disabled"])
                    if ok:
                        self.logger.info(f"翻译测试成功（{detail}）：{text}")
                        messagebox.showinfo("翻译测试成功", f"后端：{detail}\n\n{text}")
                    else:
                        self._shutdown_armed = False
                        self.logger.error(f"翻译测试失败：{detail}")
                        messagebox.showerror("翻译测试失败", detail)
                elif kind == "service_progress":
                    msg = str(item[1])
                    self.service_status_var.set(f"Hy-MT2 8086：{msg}")
                    if not self.runner.running:
                        self.status_var.set(msg)
                elif kind == "service":
                    self._on_service_event(bool(item[1]), item[2])
                elif kind == "service_stopped":
                    stopped, detail = bool(item[1]), str(item[2] or "")
                    if stopped:
                        self.service_status_var.set("Hy-MT2 8086：已停止")
                        self.service_badge.configure(text="Hy-MT2 8086 已停止", fg="#CBD5E1")
                        self.logger.info("Hy-MT2 8086 已停止，显存已释放")
                        self.root.after(150, self._check_env_async)
                    else:
                        self.service_status_var.set("Hy-MT2 8086：停止失败")
                        self.logger.warn(f"停止 Hy-MT2 服务：{detail or '未运行或未找到本程序启动的进程'}")
                elif kind == "srt_progress":
                    self.status_var.set(f"翻译 SRT {item[1]}/{item[2]}")
                elif kind == "srt_translation":
                    self._srt_translations -= 1
                    ok, out = bool(item[1]), str(item[2])
                    if ok:
                        success_count, failed_count, skipped_count = map(int, item[3:6])
                        if failed_count:
                            self._shutdown_armed = False
                        self.status_var.set(
                            f"SRT 翻译完成：成功 {success_count} · 失败 {failed_count} · 跳过 {skipped_count}"
                        )
                        self.logger.info(
                            f"SRT 翻译完成：{out}（成功 {success_count}，失败 {failed_count}，跳过 {skipped_count}）"
                        )
                        msg = (
                            f"已生成：\n{out}\n\n成功 {success_count} 条，失败 {failed_count} 条，"
                            f"跳过 {skipped_count} 条。"
                        )
                        if failed_count:
                            msg += "\n失败项已留空，保留时间轴和编号。"
                        messagebox.showinfo("SRT 翻译完成", msg)
                    else:
                        self._shutdown_armed = False
                        self.status_var.set("SRT 翻译失败")
                        self.logger.error(f"SRT 翻译失败：{out}")
                        messagebox.showerror("SRT 翻译失败", out)
                elif kind == "patch_progress":
                    self.status_var.set(f"正在补翻译失败字幕：{item[1]}/{item[2]}")
                elif kind == "patch_done":
                    self._patching = False
                    job_id, success, remaining, err = item[1], int(item[2]), item[3], str(item[4] or "")
                    job = self.store.get(job_id)
                    if err or remaining:
                        self._shutdown_armed = False
                    if err:
                        self.status_var.set("补翻译失败")
                        self.logger.error(f"补翻译失败：{err}")
                        messagebox.showerror("补翻译失败", err)
                    elif job:
                        job.translated_count += success
                        job.failed_count = len(remaining)
                        job.failed_cues = remaining
                        job.error_detail = ""
                        if remaining:
                            job.status = "partial"
                            job.message = (
                                f"完成（部分字幕翻译失败）：成功 {job.translated_count} 条，"
                                f"失败 {len(remaining)} 条；失败项留空"
                            )
                        else:
                            job.status = "completed"
                            job.message = f"完成：{job.translated_count} 条中文字幕（补翻译后全部成功）"
                        job.updated_at = now_text()
                        self.store.save()
                        self._refresh_queue(force=True)
                        self.status_var.set(
                            f"补翻译完成：成功 {success} 条，仍失败 {len(remaining)} 条"
                        )
                        self.logger.info(
                            f"补翻译完成：成功 {success} 条，仍失败 {len(remaining)} 条"
                        )
                        messagebox.showinfo(
                            "补翻译完成",
                            f"本次补成功 {success} 条，仍失败 {len(remaining)} 条。\n\n"
                            "已成功字幕未重译，时间轴/编号保持不变。",
                        )
                    self._set_state(self.btn_patch, True)
        except Exception:
            pass
        if self._shutdown_waiting:
            self._maybe_auto_shutdown()
        self._refresh_queue()
        self._update_buttons()
        self.root.after(350, self._poll)

    def _handle_event(self, event: dict) -> None:
        typ = event.get("type")
        if typ == "batch_started":
            self.status_var.set("批处理运行中")
        elif typ == "batch_finished":
            counts = event.get("counts", {})
            jobs = self.store.snapshot()
            subtitle_ok = sum(j.translated_count for j in jobs)
            subtitle_fail = sum(j.failed_count for j in jobs)
            self.btn_pause.configure(text="⏸ 暂停")
            self.status_var.set(
                f"批次结束：成功 {counts.get('completed', 0)} · "
                f"部分 {counts.get('partial', 0)} · 失败 {counts.get('failed', 0)} · "
                f"跳过 {counts.get('skipped', 0)} · 字幕成功 {subtitle_ok} / 失败 {subtitle_fail}"
            )
            self._refresh_queue(force=True)
            self._maybe_auto_shutdown()
        elif typ == "job_failed":
            self.status_var.set("有任务失败，批次将继续处理下一部")
        elif typ == "paused":
            self.btn_pause.configure(text="▶ 继续")
        elif typ == "resumed":
            self.btn_pause.configure(text="⏸ 暂停")
        self._update_buttons()

    def _apply_env(self, env: dict, log_items: bool = False) -> None:
        self.env_cache = env
        if env.get("ok"):
            self.env_badge.configure(text="环境正常", fg="#86EFAC")
        else:
            self.env_badge.configure(text="环境异常", fg="#FCA5A5")
        self.gpu_badge.configure(text=gpu_short_text(env))
        for item in env.get("items", []):
            if item["name"] == "Hy-MT2 服务":
                if item["status"] == "ok":
                    self.service_badge.configure(text="Hy-MT2 8086 ✓", fg="#86EFAC")
                    self.service_status_var.set(f"Hy-MT2 8086：已就绪 · {item['detail'].split('·')[-1].strip()}")
                elif item["status"] == "warn":
                    if self._service_starting and item["name"] == "Hy-MT2 服务":
                        self.service_badge.configure(text="Hy-MT2 8086 启动中…", fg="#FDE68A")
                        self.service_status_var.set("Hy-MT2 8086：正在加载模型…")
                    else:
                        self.service_badge.configure(text="Hy-MT2 8086 未启动", fg="#FDE68A")
                        self.service_status_var.set("Hy-MT2 8086：未启动，开始批处理时自动启动")
                else:
                    self.service_badge.configure(text="Hy-MT2 8086 ✕", fg="#FCA5A5")
                    self.service_status_var.set(f"Hy-MT2 8086：{item['detail']}")
                break
        if log_items:
            for item in env.get("items", []):
                if self._service_starting and item.get("name") == "Hy-MT2 服务":
                    continue
                if item["status"] == "error":
                    self.logger.error(f"{item['name']}：{item['detail']}")
                elif item["status"] == "warn":
                    self.logger.warn(f"{item['name']}：{item['detail']}")
            self.logger.info(f"环境检查：{env.get('summary', '')}")

    def _refresh_queue(self, force: bool = False) -> None:
        jobs = self.store.snapshot()
        current_ids = {j.id for j in jobs}
        for iid in list(self._row_cache.keys()):
            if iid not in current_ids:
                try:
                    self.tree.delete(iid)
                except tk.TclError:
                    pass
                self._row_cache.pop(iid, None)
        for idx, job in enumerate(jobs, 1):
            status_label = STATUS_LABELS.get(job.status, job.status)
            values = (
                str(idx),
                job.name,
                status_label,
                f"{job.progress:.0f}%",
                job.message or "",
                job.folder,
            )
            old = self._row_cache.get(job.id)
            if old != values or force or not self.tree.exists(job.id):
                if self.tree.exists(job.id):
                    self.tree.item(job.id, values=values, tags=(job.status,))
                else:
                    self.tree.insert("", "end", iid=job.id, values=values, tags=(job.status,))
                self._row_cache[job.id] = values
        self._update_overall(jobs)

    def _update_overall(self, jobs: list[Job]) -> None:
        total = len(jobs)
        counts = {}
        for j in jobs:
            counts[j.status] = counts.get(j.status, 0) + 1
        finished = counts.get("completed", 0) + counts.get("partial", 0) + counts.get("skipped", 0)
        current = self.runner.current_job_id
        active_progress = 0.0
        if current:
            job = self.store.get(current)
            if job:
                active_progress = job.progress
        overall = (finished + active_progress / 100.0) / total * 100 if total else 0
        self.progress_var.set(overall)
        if self._shutdown_deadline:
            return  # 倒计时和取消失败提示应持续可见，直到系统确认撤销。
        if self.runner.running:
            if self.runner.paused:
                state_text = "已暂停"
            else:
                state_text = "运行中"
            job = self.store.get(current) if current else None
            current_name = job.name if job else ""
            message = job.message if job else ""
            self.status_var.set(f"{state_text} · {current_name} · {message}" if current_name else state_text)
        elif total:
            subtitle_success = sum(j.translated_count for j in jobs)
            subtitle_failed = sum(j.failed_count for j in jobs)
            self.status_var.set(
                f"队列 {total} · 成功 {counts.get('completed', 0)} · "
                f"部分 {counts.get('partial', 0)} · 失败 {counts.get('failed', 0)} · "
                f"跳过 {counts.get('skipped', 0)} · 字幕成功 {subtitle_success} / 失败 {subtitle_failed}"
            )
        else:
            self.status_var.set("就绪 · 请添加视频")

    def _update_buttons(self) -> None:
        running = self.runner.running
        pending = bool(self.store.pending_jobs())
        failed = self.store.counts().get("failed", 0)
        partial = self.store.counts().get("partial", 0)
        self._set_state(self.btn_start, not running and not self._patching and (pending or failed))
        self._set_state(self.btn_pause, running)
        self._set_state(self.btn_stop, running)
        self._set_state(self.btn_retry, not running and failed > 0)
        self._set_state(self.btn_patch, not running and not self._patching and partial > 0)
        if running and not self.runner.paused:
            self.btn_pause.configure(text="⏸ 暂停")

    @staticmethod
    def _set_state(button: ttk.Button, enabled: bool) -> None:
        try:
            button.state(["!disabled"] if enabled else ["disabled"])
        except tk.TclError:
            pass

    def _append_log(self, level: str, message: str) -> None:
        level = (level or "INFO").upper()
        if level == "DEBUG":
            return
        self.log_text.configure(state="normal")
        stamp = time.strftime("%H:%M:%S")
        self.log_text.insert("end", f"[{stamp}] ", "time")
        tag = level if level in ("INFO", "WARN", "ERROR", "OK") else "INFO"
        prefix = {"WARN": "警告 ", "ERROR": "错误 "}.get(level, "")
        self.log_text.insert("end", prefix + message + "\n", tag)
        # 控制界面日志长度
        try:
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > 1200:
                self.log_text.delete("1.0", "300.0")
        except Exception:
            pass
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _on_tree_double_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        job = self.store.get(iid)
        if not job:
            return
        if job.status == "failed":
            self.show_selected_error()
        else:
            open_folder(job.path)

    def _on_tree_right_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid:
            if iid not in self.tree.selection():
                self.tree.selection_set(iid)
            try:
                self.context_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.context_menu.grab_release()

    # ----------------------------- 翻译服务 -----------------------------
    def _start_service_async(self) -> None:
        if self._service_starting or self._closing:
            return
        self._service_starting = True
        self.service_status_var.set("Hy-MT2 8086：启动中…")
        self.service_badge.configure(text="Hy-MT2 8086 启动中…", fg="#FDE68A")

        def worker() -> None:
            try:
                info = ensure_hy_service(
                    self.logger.log,
                    lambda msg: self.event_queue.put(("service_progress", msg)),
                    180,
                )
                self.event_queue.put(("service", True, info))
            except Exception as exc:
                self.event_queue.put(("service", False, sanitize_message(str(exc), 1200)))

        threading.Thread(target=worker, name="HyMT2ServiceStart", daemon=True).start()

    def _ensure_service_sync(self) -> dict:
        self.status_var.set("正在确认 Hy-MT2 翻译服务…")
        self.root.update_idletasks()
        info = ensure_hy_service(
            self.logger.log,
            lambda msg: (self.status_var.set(msg), self.root.update_idletasks()),
            180,
        )
        self.service_info_cache = info
        self.service_status_var.set(
            f"Hy-MT2 8086：已就绪 · {info.get('model', 'Hy-MT2-1.8B-Q8_0')}"
        )
        self.service_badge.configure(text="Hy-MT2 8086 ✓", fg="#86EFAC")
        self.logger.info(f"Hy-MT2 服务就绪：{info.get('url')} · {info.get('model')}")
        return info

    def _on_service_event(self, ok: bool, detail) -> None:
        self._service_starting = False
        self.btn_restart_trans.state(["!disabled"])
        if ok:
            info = detail or {}
            self.service_info_cache = info
            self.service_status_var.set(
                f"Hy-MT2 8086：已就绪 · {info.get('model', 'Hy-MT2-1.8B-Q8_0')}"
            )
            self.service_badge.configure(text="Hy-MT2 8086 ✓", fg="#86EFAC")
            self.logger.info(f"Hy-MT2 服务就绪：{info.get('url')} · {info.get('model')}")
            self.root.after(150, self._check_env_async)
        else:
            text = str(detail or "未知错误")
            self.service_status_var.set("Hy-MT2 8086：不可用，查看日志")
            self.service_badge.configure(text="Hy-MT2 8086 ✕", fg="#FCA5A5")
            self.logger.error(f"Hy-MT2 服务不可用：{text}")

    def restart_translation_service(self) -> None:
        if self.runner.running:
            messagebox.showwarning("批次运行中", "请先等待当前批次结束，避免中断正在进行的翻译。")
            return
        if not messagebox.askyesno(
            "重启 Hy-MT2 服务",
            "只会停止并重启 8086 的 Hy-MT2 翻译服务；不会影响 8085 千问或 Hermes。\n\n确定继续吗？",
        ):
            return
        self.btn_restart_trans.state(["disabled"])
        self.service_status_var.set("Hy-MT2 8086：正在重启…")
        self.service_badge.configure(text="Hy-MT2 8086 重启中…", fg="#FDE68A")

        def worker() -> None:
            try:
                stop_hy_service(self.logger.log)
            except Exception as exc:
                self.logger.warn(f"停止旧服务时提示：{exc}")
            try:
                info = ensure_hy_service(
                    self.logger.log,
                    lambda msg: self.event_queue.put(("service_progress", msg)),
                    180,
                )
                self.event_queue.put(("service", True, info))
            except Exception as exc:
                self.event_queue.put(("service", False, sanitize_message(str(exc), 1200)))

        threading.Thread(target=worker, name="HyMT2ServiceRestart", daemon=True).start()

    def stop_translation_service(self) -> None:
        if self.runner.running:
            messagebox.showwarning("批次运行中", "请先等待当前批次结束。")
            return
        if not messagebox.askyesno(
            "停止 Hy-MT2 服务",
            "停止 8086 后会释放显存；下次开始批处理或重启程序时自动启动。\n"
            "不会影响 8085 千问或 Hermes。\n\n确定停止吗？",
        ):
            return

        def worker() -> None:
            try:
                stopped = stop_hy_service(self.logger.log)
                self.event_queue.put(("service_stopped", stopped, ""))
            except Exception as exc:
                self.event_queue.put(("service_stopped", False, sanitize_message(str(exc), 800)))

        threading.Thread(target=worker, name="HyMT2ServiceStop", daemon=True).start()

    # ----------------------------- 翻译配置 -----------------------------
    def test_translation_ui(self) -> None:
        if self.runner.running:
            messagebox.showinfo("批次运行中", "请等待当前批次结束后再单独测试翻译，避免与识别阶段争用显存。")
            return
        if not self._prepare_new_work():
            return
        try:
            settings = self._read_settings()
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc))
            return
        self._testing_translation = True
        self.btn_test_trans.state(["disabled"])
        self.status_var.set("正在确认 Hy-MT2 服务…")
        sample = "今日はとてもいい天気ですね。一緒に映画を観に行きましょう。"
        if settings.language == "en":
            sample = "We are running out of time. Trust me, I will get you home."

        def worker() -> None:
            try:
                ensure_hy_service(self.logger.log, None, 180)
                text, provider = test_translation(settings, sample, self.logger.log)
                self.event_queue.put(("test_translation", True, text, provider))
            except Exception as exc:
                self.event_queue.put(("test_translation", False, "", sanitize_message(str(exc), 800)))

        threading.Thread(target=worker, name="TestTranslation", daemon=True).start()

    def translate_srt_ui(self) -> None:
        if self.runner.running:
            messagebox.showinfo("批次运行中", "请等待当前批次结束后再翻译字幕文件。")
            return
        path = self._choose_input(
            filedialog.askopenfilename,
            title="选择要翻译的 SRT 字幕",
            filetypes=[("SubRip 字幕", "*.srt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            settings = self._read_settings()
            cues = parse_srt(path)
            if not cues:
                messagebox.showerror("字幕为空", "这个 SRT 没有可翻译的字幕。")
                return
            joined = "\n".join(c.text for c in cues[:300])
            settings.language = "ja" if has_kana(joined) else (
                "en" if any(ch.isascii() and ch.isalpha() for ch in joined) else "ja"
            )
        except Exception as exc:
            messagebox.showerror("读取字幕失败", str(exc))
            return
        destination = Path(path).with_name(Path(path).stem + ".zh-CN.srt")
        if destination.exists() and not messagebox.askyesno(
            "目标已存在", f"{destination.name} 已存在，是否覆盖？"
        ):
            return
        self.status_var.set("正在翻译 SRT 字幕…")
        self._srt_translations += 1

        def worker() -> None:
            try:
                ensure_hy_service(self.logger.log, None, 180)
                out, outcome = translate_srt_file(
                    settings, path, destination, self.logger.log,
                    progress_cb=lambda done, total: self.event_queue.put(("srt_progress", done, total)),
                )
                self.event_queue.put(
                    ("srt_translation", True, str(out), outcome.success_count,
                     outcome.failed_count, outcome.skipped_count)
                )
            except Exception as exc:
                self.event_queue.put(("srt_translation", False, sanitize_message(str(exc), 800)))

        threading.Thread(target=worker, name="SRTTranslation", daemon=True).start()

    # ----------------------------- 关闭 -----------------------------
    def on_close(self) -> None:
        if self._closing:
            return
        if self.runner.running:
            if not messagebox.askyesno(
                "退出程序",
                "批次正在运行。退出会中断当前任务；缓存会保留，下次启动可恢复。\n\n确定退出吗？",
            ):
                return
            self.logger.info("用户关闭程序，正在停止批次")
            self.runner.shutdown()
        if self._shutdown_deadline and not self._cancel_auto_shutdown():
            return
        try:
            self._persist_settings()
        except Exception as exc:
            self.logger.warn(f"退出时保存设置失败：{exc}")
        self.logger.info("程序退出")
        self._closing = True
        if self._drop is not None:
            try:
                self._drop.close()
            except Exception:
                pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# ----------------------------- 无界面/自检 -----------------------------
def _headless(args) -> int:
    store = QueueStore(Path(args.state) if args.state else STATE_PATH)
    try:
        try:
            store.load()
        except (OSError, QueueInUseError) as exc:
            print(f"无法打开队列：{exc}", file=sys.stderr)
            return 2
        return _run_headless(args, store)
    finally:
        store.close()


def _run_headless(args, store: QueueStore) -> int:
    ensure_runtime_dirs()
    settings = load_settings()
    if args.no_cleanup:
        settings.cleanup = False
    if args.language:
        settings.language = args.language
    if args.vad:
        settings.use_vad = True
    if args.chunk:
        settings.chunk_seconds = args.chunk
    if args.retry_failed:
        n = store.retry_failed()
        if n:
            print(f"已重置失败任务：{n}")
    if not settings.skip_existing:
        reset = 0
        for job in store.snapshot():
            if job.status == "skipped":
                store.update(job.id, status="pending", progress=0, message="已关闭跳过，重新处理", output="", save=False)
                reset += 1
        if reset:
            store.save()
            print(f"已关闭跳过，重新加入：{reset}")
    inputs = list(args.input or [])
    video_paths: list[str] = []
    for inp in inputs:
        p = Path(inp)
        if p.is_dir():
            video_paths.extend(_scan_folder(str(p), settings.include_subfolders))
        elif p.is_file():
            video_paths.append(str(p))
    if not video_paths:
        if not store.pending_jobs():
            print("没有找到输入视频，队列中也没有待处理任务。")
            return 2
        print("未提供新输入，继续处理队列中已有任务。")
    added, dup = store.add_many(video_paths, settings.output_suffix_safe, skip_existing=settings.skip_existing)
    print(f"队列：新增 {added}，重复 {dup}，总计 {len(store.jobs)}")
    try:
        print("正在确认 Hy-MT2 8086 翻译服务…")
        ensure_hy_service(lambda level, msg: print(f"[{level}] {msg}", flush=True),
                          lambda msg: print(msg, flush=True), 180)
    except Exception as exc:
        print(f"Hy-MT2 翻译服务不可用：{exc}")
        return 3
    try:
        env = check_environment(settings)
    except Exception as exc:
        print(f"环境检查失败：{exc}")
        return 3
    print(f"环境：{env['summary']}")
    for item in env["items"]:
        print(f"  [{item['status']}] {item['name']}：{item['detail']}")
    if not env["ok"]:
        return 3
    logger = AppLogger(LOG_PATH)
    logger.session_start(f"无界面批处理 v{__version__}")
    runner = BatchRunner(store, lambda: settings, logger, lambda event: None)
    if not runner.start():
        print("没有待处理任务。")
        return 1 if store.counts().get("failed") else 0
    last_status = ""
    while runner.running:
        time.sleep(0.5)
        current = runner.current_job_id
        if current:
            job = store.get(current)
            if job:
                line = f"{job.name} · {STATUS_LABELS.get(job.status, job.status)} · {job.progress:.0f}% · {job.message}"
                if line != last_status:
                    print(line, flush=True)
                    last_status = line
    counts = store.counts()
    print(
        "完成：%s，部分完成：%s，跳过：%s，失败：%s，待处理：%s"
        % (
            counts.get("completed", 0),
            counts.get("partial", 0),
            counts.get("skipped", 0),
            counts.get("failed", 0),
            counts.get("pending", 0),
        )
    )
    for job in store.jobs:
        if job.status == "failed":
            print(f"失败：{job.path}\n  原因：{job.message}")
        elif job.status == "partial":
            print(
                f"部分完成：{job.path}\n  成功 {job.translated_count} 条，失败 {job.failed_count} 条；"
                f"输出：{job.output}"
            )
    if args.shutdown_after:
        _headless_maybe_shutdown(args, counts, logger)
    return 0 if counts.get("failed", 0) == 0 and counts.get("pending", 0) == 0 else 1


def _headless_maybe_shutdown(args, counts: dict, logger) -> None:
    """无界面模式：--shutdown-after 时按同一套规则计划关机。"""
    if not getattr(args, "shutdown_after", False):
        return
    allowed, reason = evaluate_shutdown(counts)
    if not allowed:
        print(f"未自动关机：{reason}")
        logger.warn(f"未自动关机：{reason}")
        return
    ok, detail = schedule_shutdown(
        SHUTDOWN_DELAY_SECONDS, "AI 批量字幕：全部任务已完成，即将自动关机"
    )
    if ok:
        print(
            f"自动关机：{reason}，{SHUTDOWN_DELAY_SECONDS} 秒后关机。"
            "取消请运行：shutdown /a"
        )
        logger.info(f"已计划 {SHUTDOWN_DELAY_SECONDS} 秒后自动关机（{reason}）")
    else:
        print(f"自动关机失败：{detail}")
        logger.error(f"自动关机失败：{detail}")


def _self_test() -> int:
    print(f"AI 批量字幕 v{__version__} 自检")
    settings = load_settings()
    try:
        print("正在确认 Hy-MT2 8086 翻译服务…")
        info = ensure_hy_service(lambda level, msg: print(f"[{level}] {msg}", flush=True),
                                 lambda msg: print(msg, flush=True), 180)
        print(f"Hy-MT2 服务：{info.get('url')} · {info.get('model')}")
    except Exception as exc:
        print(f"Hy-MT2 服务启动失败：{exc}")
        return 3
    try:
        env = check_environment(settings)
    except Exception as exc:
        print(f"环境检查失败：{exc}")
        return 3
    print(f"环境：{env['summary']}")
    for item in env["items"]:
        print(f"  [{item['status']}] {item['name']}：{item['detail']}")
    # SRT 往返
    sample = "1\n00:00:00,100 --> 00:00:01,200\nこんにちは。\n\n2\n00:00:01,200 --> 00:00:03,400\n今日はいい天気ですね。\n"
    cues = parse_srt_text(sample)
    cues2 = parse_srt_text(_cues_to_text(cues))
    if len(cues) != len(cues2) or any(a.start_ms != b.start_ms or a.end_ms != b.end_ms for a, b in zip(cues, cues2)):
        print("SRT 时间轴往返失败")
        return 1
    print("SRT 时间轴往返：通过")
    try:
        ok_done, _ = evaluate_shutdown({"completed": 2, "partial": 1, "skipped": 0, "failed": 0, "pending": 0})
        ok_failed, _ = evaluate_shutdown({"completed": 2, "failed": 1, "pending": 0})
        ok_pending, _ = evaluate_shutdown({"completed": 2, "pending": 1})
        if not (ok_done and not ok_failed and not ok_pending):
            print("自动关机判定：失败")
            return 1
        print("自动关机判定：通过（完成才关机；有失败/待处理不关机）")
    except Exception as exc:
        print(f"自动关机判定失败：{exc}")
        return 1
    try:
        text, provider = test_translation(settings, "今日はとてもいい天気ですね。", None)
        print(f"翻译测试（{provider}）：{text}")
        if not text.strip():
            return 1
    except Exception as exc:
        print(f"翻译测试失败：{exc}")
        return 1
    return 0 if env["ok"] else 3


def _cues_to_text(cues: list[Cue]) -> str:
    from core.srt import cues_to_srt

    return cues_to_srt(cues)


def _gui_check() -> int:
    try:
        enable_windows_dpi()
        root = tk.Tk()
        root.withdraw()
        app = App(root)
        root.update_idletasks()
        root.update()
        # 基础部件检查
        assert app.tree is not None
        assert app.notebook is not None
        assert app.chk_shutdown is not None
        assert app.var_shutdown.get() in (True, False)
        root.destroy()
        app.store.close()
        print("GUI 自检：通过")
        return 0
    except Exception:
        traceback.print_exc()
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="AI 批量字幕：本地日英识别 + Hy-MT2 简体中文翻译")
    parser.add_argument("--headless", action="store_true", help="不显示界面，直接批处理")
    parser.add_argument("--input", nargs="*", default=[], help="输入视频/文件夹（可多个）")
    parser.add_argument("--state", default="", help="队列状态文件路径（测试用）")
    parser.add_argument("--language", choices=["auto", "ja", "en"], default="")
    parser.add_argument("--chunk", type=int, default=0, help="关闭 VAD 时的分段秒数")
    parser.add_argument("--vad", action="store_true", help="启用 VAD")
    parser.add_argument("--no-cleanup", action="store_true", help="保留临时缓存（调试）")
    parser.add_argument("--retry-failed", action="store_true", help="重试队列中的失败任务")
    parser.add_argument("--shutdown-after", action="store_true",
                        help=f"全部任务完成后自动关机（{SHUTDOWN_DELAY_SECONDS} 秒倒计时，可用 shutdown /a 取消）")
    parser.add_argument("--translate-srt", default="", help="翻译已有 SRT 文件（日语/英语 -> 简体中文）")
    parser.add_argument("--output", default="", help="--translate-srt 的输出路径")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--gui-check", action="store_true", help="仅创建并销毁界面，用于自检")
    parser.add_argument("--start-translator", action="store_true", help="启动 8086 Hy-MT2 服务并退出")
    parser.add_argument("--stop-translator", action="store_true", help="停止本程序启动的 8086 服务")
    parser.add_argument("--restart-translator", action="store_true", help="重启 8086 Hy-MT2 服务")
    parser.add_argument("--translator-status", action="store_true", help="查看 8086 服务状态")
    parser.add_argument("--version", action="version", version=f"AI 批量字幕 {__version__}")
    args = parser.parse_args()
    if args.translator_status:
        info = hy_service_info(timeout=3)
        print(f"URL: {HY_BASE_URL}")
        print(f"健康: {info.get('health')}  模型: {info.get('model') or '-'}")
        print(f"引擎: {HY_ENGINE_DIR}")
        print(f"模型: {HY_MODEL_PATH}")
        print(f"日志: {HY_LOG_PATH}")
        if info.get("error"):
            print(f"错误: {info['error']}")
        return 0 if info.get("ok") else 1
    if args.stop_translator:
        try:
            print("已停止" if stop_hy_service(lambda level, msg: print(f"[{level}] {msg}", flush=True)) else "服务未运行")
            return 0
        except Exception as exc:
            print(f"停止失败：{exc}")
            return 1
    if args.start_translator or args.restart_translator:
        try:
            if args.restart_translator:
                try:
                    stop_hy_service(lambda level, msg: print(f"[{level}] {msg}", flush=True))
                except Exception as exc:
                    print(f"停止旧服务提示：{exc}")
            info = ensure_hy_service(lambda level, msg: print(f"[{level}] {msg}", flush=True),
                                     lambda msg: print(msg, flush=True), 180)
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(f"启动失败：{exc}")
            return 1
    if args.translate_srt:
        settings = load_settings()
        if args.language:
            settings.language = args.language
        else:
            settings.language = "auto"
        if args.output:
            destination = Path(args.output)
        else:
            destination = Path(args.translate_srt).with_name(
                Path(args.translate_srt).stem + ".zh-CN.srt"
            )
        try:
            ensure_hy_service(lambda level, msg: print(f"[{level}] {msg}", flush=True),
                              lambda msg: print(msg, flush=True), 180)
            out, outcome = translate_srt_file(settings, args.translate_srt, destination,
                                              lambda level, msg: print(f"[{level}] {msg}", flush=True))
            print(
                f"完成：{out}（成功 {outcome.success_count} 条，失败 {outcome.failed_count} 条，"
                f"跳过 {outcome.skipped_count} 条，时间轴保持不变；失败项留空）"
            )
            return 0
        except Exception as exc:
            print(f"SRT 翻译失败：{exc}")
            return 1
    if args.self_test:
        return _self_test()
    if args.gui_check:
        return _gui_check()
    if args.headless:
        return _headless(args)

    enable_windows_dpi()
    if not acquire_single_instance():
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "AI 批量字幕已经在运行。\n\n为避免两个显卡任务同时占用显存，只允许打开一个窗口。",
                "AI 批量字幕 - 已在运行",
                0x40,
            )
        except Exception:
            pass
        return 0
    try:
        from tkinterdnd2 import TkinterDnD
        root = TkinterDnD.Tk()
    except Exception:
        root = tk.Tk()
    try:
        app = App(root)
    except QueueInUseError as exc:
        root.withdraw()
        messagebox.showwarning("队列正在使用", str(exc), parent=root)
        root.destroy()
        return 2
    except Exception:
        err = traceback.format_exc()
        try:
            (app_root() / "日志").mkdir(parents=True, exist_ok=True)
            (app_root() / "日志" / "启动失败.txt").write_text(err, encoding="utf-8")
        except Exception:
            pass
        try:
            messagebox.showerror("启动失败", f"程序启动失败：\n\n{err[-1500:]}")
        except Exception:
            print(err, file=sys.stderr)
        return 1
    try:
        root.mainloop()
    finally:
        app.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
