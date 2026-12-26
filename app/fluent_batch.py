from __future__ import annotations

import run_policy
import workbench
import hashlib
import json
import os
import queue
import socket
import re
import threading
import tkinter as tk
from dataclasses import asdict, dataclass, field as dc_field, replace
from pathlib import Path
from multiprocessing import get_context
from tempfile import NamedTemporaryFile
from tkinter import filedialog, messagebox, ttk, simpledialog
from case_info import inspect_case, name_pressure, verify_table, index_tables, match_table, table_files

from quality import inspect_saved, summary as quality_summary
from queue_paths import Route, portable_route, resolve, default_archive_roots
from archive_dialog import (ArchiveSettings, config_path, load_settings, save_settings,
                            choose_archive_settings, initial_directory)
from portable import available_cpus, discover_cases, find_fluent, open_folder, preferences_dir
from run_outputs import MissingRunInput, RunOutputs, file_stamp, read_run_manifest
from postprocess_batch import PostOptions, post_completed, process_saved_case, result_directory
from solver_batch import BatchJob, IterationControl, QueueSlot, plan_stem
from windows_fluent_gui import WindowsFluentWindow, NativeWait


FONT = "Microsoft YaHei UI"
BG = "#eef3f7"
SURFACE = "#ffffff"
BORDER = "#dbe4ec"
INK = "#183047"
MUTED = "#51687b"
NAVY = "#172d45"
ACCENT = "#087c73"
SETTINGS = ("grid", "model", "pressure", "secondary", "variant", "extra")


@dataclass
class CaseRow:
    case: Path
    route: Route
    data: Path | None = None
    iterations: int | None = None
    folder: Path | None = None
    pdf_table: Path | None = None
    grid: str = ""
    model: str = ""
    pressure: str = ""
    secondary: str = ""
    variant: str = ""
    extra: str = ""
    post_only: bool = False
    report_beside: bool | None = None
    state: str = ""
    message: str = ""
    saved_data: Path | None = None
    saved_stamp: list | None = None
    resume_stamp: list | None = None
    overwrite_data: bool = False
    quality: dict | None = None
    checkpoint: dict | None = None

    def refresh_route(self, output_root: Path | None = None) -> None:
        self.route = portable_route(
            self.case, folder=self.data.parent if self.overwrite_data and self.data else self.folder or output_root,
            **{field: getattr(self, field) for field in SETTINGS},
        )


def positive_integer(text: str) -> int:
    if not (text.isascii() and text.isdecimal() and 1 <= int(text) <= 2_147_483_647):
        raise ValueError("迭代次数请输入 1 至 2147483647 的整数。")
    return int(text)


def parallel_limits(cores: str, cases: str, limit: int) -> tuple[int, int]:
    try:
        processors, sessions = positive_integer(cores.strip()), positive_integer(cases.strip())
    except ValueError:
        raise ValueError("每例核数和同时运行案例数都必须是正整数。") from None
    if processors * sessions > limit:
        raise ValueError(f"{sessions} 个案例 × {processors} 核需要 {sessions * processors} 核，"
                         f"本机可用 {limit} 核。请减少同时运行案例数或每例核数。")
    return processors, sessions


def budget_label(parent, cores, cases, limit):
    label = ttk.Label(parent)
    def refresh(*_):
        try:
            p, n = parallel_limits(cores.get(), cases.get(), limit)
        except ValueError:
            label.configure(text=f"请调整分配（可用 {limit} 核）", foreground="#a52a2a")
        else:
            label.configure(text=f"最多用 {n*p} / {limit} 核", foreground=ACCENT)
    for variable in (cores, cases):
        variable.trace_add("write", refresh)
    refresh()
    return label


def path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def ask_resume(parent, count):
    class ResumeDialog(simpledialog.Dialog):
        def body(self, frame):
            self.configure(background=BG)
            frame.configure(background=BG, padx=10, pady=8)
            self.overwrite = tk.BooleanVar(self, False)
            ttk.Label(frame, text=f"已选 {count} 个案例，每个案例再迭代").grid(row=0, column=0, sticky="w")
            self.steps = ttk.Entry(frame, width=11, justify="center")
            self.steps.grid(row=0, column=1, padx=8)
            ttk.Label(frame, text="步").grid(row=0, column=2)
            ttk.Radiobutton(frame, variable=self.overwrite, value=False, text="另存新 Data（保留原文件）").grid(
                row=1, column=0, columnspan=3, sticky="w", pady=(14, 6))
            ttk.Radiobutton(frame, variable=self.overwrite, value=True, text="覆盖原 Data（仅 .dat.h5）").grid(
                row=2, column=0, columnspan=3, sticky="w")
            ttk.Label(frame, text="覆盖时沿用原路径。中途停止的部分结果始终另存。", foreground=MUTED).grid(
                row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
            return self.steps

        def buttonbox(self):
            buttons = ttk.Frame(self, padding=8)
            buttons.pack(fill="x")
            ttk.Button(buttons, text="加入队列", command=self.ok, style="Primary.TButton").pack(side="right")
            ttk.Button(buttons, text="取消", command=self.cancel).pack(side="right", padx=6)
            self.bind("<Return>", self.ok)
            self.bind("<Escape>", self.cancel)

        def validate(self):
            try:
                self.result = positive_integer(self.steps.get().strip()), self.overwrite.get()
            except ValueError as error:
                messagebox.showwarning("新增步数有误", str(error), parent=self)
                return False
            return True

    return ResumeDialog(parent, title="选中结果续算").result


class CompletionLog:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def marker(self, data_out: Path) -> Path:
        key = hashlib.sha256(path_key(data_out).encode("utf-8")).hexdigest()
        return self.directory / f"{key}.json"

    def matches(self, case_out: Path, data_out: Path, signature: list) -> bool:
        try:
            expected = [signature, file_stamp(case_out), file_stamp(data_out)]
            return json.loads(self.marker(data_out).read_text(encoding="utf-8")) == expected
        except (OSError, ValueError):
            return False

    def record(self, case_out: Path, data_out: Path, signature: list) -> None:
        record = [signature, file_stamp(case_out), file_stamp(data_out)]
        self.directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", encoding="utf-8", dir=self.directory, delete=False) as handle:
            temp_path = Path(handle.name)
        try:
            temp_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp_path, self.marker(data_out))
        finally:
            temp_path.unlink(missing_ok=True)


@dataclass
class ReadyRow:
    row: CaseRow
    iterations: int
    stem: str
    case_out: Path
    data_out: Path
    signature: list
    post_only: bool = False
    slot: QueueSlot = dc_field(default_factory=QueueSlot, compare=False)
    control: IterationControl | None = dc_field(default=None, compare=False)
    window: WindowsFluentWindow | None = dc_field(default=None, compare=False)


class BatchWindow:
    def __init__(self, root: tk.Tk, completion_log: CompletionLog) -> None:
        self.root = root
        self.completion_log = completion_log
        self.rows: list[CaseRow] = []
        self.events: queue.Queue = queue.Queue()
        self.running = False
        self.refresh_id: str | None = None
        self.ready: list[ReadyRow] = []
        self.next_wave: list[ReadyRow] = []
        self.locked_rows: set[int] = set()
        self.default_iterations = tk.StringVar(value="500")
        self.default_processors = min(4, available_cpus())
        self.max_sessions = 1
        self.active_cases: dict[int, ReadyRow] = {}
        self.parallel_errors = []
        self.processors = self.default_processors
        self.output_options = RunOutputs()
        self.show_fluent_gui = os.name == "nt"
        self.batch_show_fluent_gui = self.show_fluent_gui
        self.native_window = None
        self.iteration_control = IterationControl()
        self.fluent_path = None
        self.output_root = None
        self.preferences = preferences_dir() / "preferences.json"
        self.policy = dict(run_policy.DEFAULTS)
        self.checkpoint_every = 0
        self.read_preferences()
        self.archive_config = config_path(Path(__file__).resolve().parent, self.preferences.parent)
        try:
            self.archive = load_settings(self.archive_config)
        except (ValueError,OSError):
            self.archive = ArchiveSettings(default_archive_roots())
        self.tracing = False
        self.gui_driver=None
        self.post_options = PostOptions()
        self.post_summary = tk.StringVar(value="未勾选输出模块")
        self.notice = tk.StringVar(value="请选择要运行的 Case 文件。")
        self.details = tk.StringVar(value="选中一行可查看完整保存路径。")

        root.title("Fluent 批处理与后处理 v4.5.0 · 统一版")
        width = max(880, min(1200, root.winfo_screenwidth() - 72))
        height = max(560, min(724, root.winfo_screenheight() - 104))
        root.geometry(f"{width}x{height}")
        root.minsize(880, 560)
        root.configure(background=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.build_ui()
        workbench.configure(self)
        self.default_iterations.trace_add("write", self.default_changed)
        root.after(120, self.handle_events)

    def read_preferences(self) -> None:
        try:
            obj = json.loads(self.preferences.read_text(encoding="utf-8"))
            if obj.get("processor_host") not in (None, socket.gethostname()):
                return
            self.fluent_path = Path(obj["fluent_path"]) if obj.get("fluent_path") else None
            self.output_root = Path(obj["output_root"]) if obj.get("output_root") else None
            out = obj.get("outputs", {})
            out = {**out, **{key:tuple(out.get(key, ())) for key in ("monitor_names","animation_names")}}
            self.output_options = RunOutputs(**out)
            if obj.get("processor_host") in (None, socket.gethostname()):
                saved = obj.get("default_processors", obj.get("processors", self.default_processors))
                if type(saved) is int and saved > 0:
                    self.default_processors = min(available_cpus(), saved)
                count = obj.get("max_sessions", 1)
                if type(count) is int and count > 0:
                    self.max_sessions = count
            self.policy = run_policy.validate(obj.get("policy",{}))
            self.checkpoint_every = max(0,int(obj.get("checkpoint_every",0)))
            visible = obj.get("show_fluent_gui")
            if type(visible) is bool:
                self.show_fluent_gui = visible
            self.processors = self.default_processors
        except (OSError, ValueError, TypeError):
            pass

    def save_preferences(self) -> bool:
        try:
            self.preferences.parent.mkdir(parents=True,exist_ok=True)
            with NamedTemporaryFile("w",encoding="utf-8",dir=self.preferences.parent,delete=False) as handle:
                json.dump({"fluent_path":str(self.fluent_path) if self.fluent_path else "",
                           "policy":self.policy,
                           "checkpoint_every":self.checkpoint_every,
                           "output_root":str(self.output_root) if self.output_root else "",
                           "outputs":asdict(self.output_options),
                           "processors":self.default_processors,
                           "default_processors":self.default_processors,
                           "max_sessions":self.max_sessions,
                           "processor_host":socket.gethostname(),
                           "show_fluent_gui":self.show_fluent_gui},handle,ensure_ascii=False,indent=2)
                tmp=Path(handle.name)
            os.replace(tmp,self.preferences)
            return True
        except (OSError, TypeError) as error:
            self.notice.set(f"本次可运行，但无法记住设置：{error}")
            return False

    def open_run_settings(self) -> None:
        if self.running:
            return
        dialog=tk.Toplevel(self.root);dialog.title("运行与保存设置");dialog.transient(self.root);dialog.grab_set()
        frame=ttk.Frame(dialog,padding=16);frame.pack(fill="both",expand=True);frame.columnconfigure(1,weight=1)
        opt=self.output_options
        path=tk.StringVar(value=str(self.fluent_path or "")); dest=tk.StringVar(value=str(self.output_root or ""))
        monitors=tk.BooleanVar(value=opt.monitors); animations=tk.BooleanVar(value=opt.animations)
        transcript=tk.BooleanVar(value=opt.transcript);video=tk.BooleanVar(value=opt.video)
        beside=tk.BooleanVar(value=opt.reports_beside_case)
        mon_names=tk.StringVar(value="、".join(opt.monitor_names))
        anim_names=tk.StringVar(value="、".join(opt.animation_names))
        frequency=tk.StringVar(value=str(opt.animation_every));fps=tk.StringVar(value=str(opt.fps))
        default_cores=tk.StringVar(value=str(self.default_processors))
        sessions=tk.StringVar(value=str(self.max_sessions))
        visible=tk.BooleanVar(value=self.show_fluent_gui)
        limit=available_cpus()
        ttk.Label(frame,text=f"每个案例使用核数（1–{limit}）").grid(row=12,column=0,sticky="w",pady=4)
        ttk.Entry(frame,textvariable=default_cores,width=12).grid(row=12,column=1,sticky="w",padx=7)
        ttk.Label(frame,text="同时运行案例数（1 为顺序运行）").grid(row=13,column=0,sticky="w",pady=4)
        ttk.Spinbox(frame,from_=1,to=limit,textvariable=sessions,width=10).grid(row=13,column=1,sticky="w",padx=7)
        budget_label(frame,default_cores,sessions,limit).grid(row=13,column=1,sticky="e",padx=7)
        for i,label,var in [(0,"Fluent 程序或安装目录（空＝自动）",path),(1,"全局输出目录（空＝Case 同级）",dest),
                            (4,"监控名称筛选（空＝全部已启用）",mon_names),(6,"动画名称筛选（空＝全部已定义）",anim_names),
                            (7,"动画每隔多少迭代（0＝沿用 Case）",frequency),(8,"MP4 播放帧率",fps)]:
            ttk.Label(frame,text=label).grid(row=i,column=0,sticky="w",pady=4)
            ttk.Entry(frame,textvariable=var,width=43).grid(row=i,column=1,sticky="ew",padx=7)
        def choose_exe():
            chosen=filedialog.askopenfilename(parent=dialog,title="选择 fluent / fluent.exe")
            if chosen:path.set(chosen)
        def choose_dest():
            chosen=filedialog.askdirectory(parent=dialog,title="选择全局结果目录")
            if chosen:dest.set(chosen)
        ttk.Button(frame,text="选择程序",command=choose_exe).grid(row=0,column=2)
        ttk.Button(frame,text="选择目录",command=choose_dest).grid(row=1,column=2)
        ttk.Label(frame,text="默认另存 Data 和 run.json。续算时可选覆盖原 Data，原 Case 保留。").grid(row=2,column=0,columnspan=3,sticky="w",pady=7)
        ttk.Checkbutton(frame,text="保存原生 Report File 监控",variable=monitors).grid(row=3,column=0,columnspan=3,sticky="w")
        ttk.Checkbutton(frame,text="保存 Case 已定义的动画帧",variable=animations).grid(row=5,column=0,columnspan=3,sticky="w")
        ttk.Checkbutton(frame,text="有 FFmpeg 时生成 MP4",variable=video).grid(row=9,column=0,columnspan=3,sticky="w")
        ttk.Checkbutton(frame,text="保留 Fluent transcript / 残差源文件",variable=transcript).grid(row=10,column=0,columnspan=3,sticky="w")
        ttk.Checkbutton(frame,text="Report Files 保存到各自 Case 同级（全队列默认）",variable=beside).grid(row=11,column=0,columnspan=3,sticky="w")
        ttk.Checkbutton(frame,text="求解时显示 Fluent 原生窗口（看迭代与监控曲线）",
                        variable=visible).grid(row=14,column=0,columnspan=3,sticky="w",pady=4)
        def check():
            try:
                found=find_fluent(path.get().strip() or None)
                from importlib import import_module
                for mod in ("ansys.fluent.core","h5py","numpy","scipy","matplotlib"):
                    import_module(mod)
                messagebox.showinfo("本机预检",f"{found.executable}\n可用 {available_cpus()} 核。\n尚未验证软件许可证或启动。",parent=dialog)
            except (OSError, ValueError, ImportError) as exc:
                messagebox.showerror("本机预检",str(exc),parent=dialog)
        def commit():
            try:
                processors,count=parallel_limits(default_cores.get(),sessions.get(),limit)
                new=RunOutputs(monitors=monitors.get(),monitor_names=tuple(x.strip() for x in re.split(r"[、,，]",mon_names.get()) if x.strip()),
                               animations=animations.get(),animation_names=tuple(x.strip() for x in re.split(r"[、,，]",anim_names.get()) if x.strip()),
                               animation_every=int(frequency.get()),video=video.get(),fps=int(fps.get()),transcript=transcript.get(),
                               reports_beside_case=beside.get())
            except ValueError as exc:
                messagebox.showerror("设置有误",str(exc),parent=dialog)
                return
            self.output_options=new
            self.default_processors=self.processors=processors
            self.max_sessions=count
            self.show_fluent_gui=visible.get()
            self.fluent_path=Path(path.get().strip()).expanduser() if path.get().strip() else None
            self.output_root=Path(dest.get().strip()).expanduser() if dest.get().strip() else None
            for row in self.rows:
                if not row.post_only:
                    row.refresh_route(self.output_root)
                row.state=row.message=""
            saved=self.save_preferences()
            if not saved:
                messagebox.showwarning("设置仅本次生效", self.notice.get(),parent=dialog)
            dialog.destroy()
            self.render()
            if saved:
                mode = "显示 Fluent 原生窗口" if self.show_fluent_gui else "后台求解"
                self.notice.set(f"已记住同时运行 {count} 个案例，每例 {processors} 核，{mode}。")
        buttons=ttk.Frame(frame);buttons.grid(row=15,column=0,columnspan=3,sticky="e",pady=(12,0))
        ttk.Button(buttons,text="检查本机",command=check).pack(side="left",padx=5)
        ttk.Button(buttons,text="取消",command=dialog.destroy).pack(side="left",padx=5)
        ttk.Button(buttons,text="应用",command=commit,style="Primary.TButton").pack(side="left")

    def configure_styles(self) -> None:
        from postprocess_dialog import configure_checkboxes

        style = ttk.Style(self.root)
        style.theme_use("clam")
        configure_checkboxes(self.root)
        style.configure(".", font=(FONT, 10), foreground=INK, bordercolor=BORDER,
                        lightcolor=BORDER, darkcolor=BORDER)
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Header.TFrame", background=NAVY)
        style.configure("Title.TLabel", background=NAVY, foreground=SURFACE, font=(FONT, 21, "bold"))
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("Card.TLabel", background=SURFACE)
        style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED)
        style.configure("Section.TLabel", background=SURFACE, font=(FONT, 11, "bold"))
        style.configure("DialogTitle.TLabel", background=BG, font=(FONT, 15, "bold"))
        style.configure("TNotebook", background=BG, bordercolor=BORDER, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", padding=(13, 7), background="#e2ebf2", foreground=MUTED)
        style.map("TNotebook.Tab", background=[("selected", SURFACE), ("active", "#edf5f7")],
                  foreground=[("selected", "#08645d")])
        style.configure("TCheckbutton", background=BG, padding=(2, 2))
        style.map("TCheckbutton", background=[("active", "#e0f1ef")])
        style.configure("Module.TCheckbutton", background=SURFACE, padding=(3, 4))
        style.map("Module.TCheckbutton", background=[("active", "#eaf6f3")])
        style.configure("TLabelframe", background=BG, bordercolor=BORDER)
        style.configure("TLabelframe.Label", background=BG, foreground=INK, font=(FONT, 10, "bold"))
        style.configure("TEntry", padding=(8, 6), fieldbackground=SURFACE)
        style.configure("TButton", background=SURFACE, padding=(11, 6), focusthickness=2)
        style.map("TButton", background=[("disabled", "#f5f7f9"), ("pressed", "#e4eef3"), ("active", "#edf4f7")],
                  foreground=[("disabled", "#748797")])
        style.configure("Add.TButton", foreground="#08645d", bordercolor="#b1d6ce", background="#eaf6f3")
        style.map("Add.TButton", background=[("disabled", "#f5f7f9"), ("active", "#d7eee9")])
        style.configure("Primary.TButton", background=ACCENT, foreground=SURFACE, bordercolor=ACCENT,
                        lightcolor=ACCENT, darkcolor=ACCENT, padding=(15, 8), font=(FONT, 10, "bold"))
        style.map("Primary.TButton", background=[("disabled", "#496275"), ("pressed", "#09635d"), ("active", "#086a63")],
                  foreground=[("disabled", "#edf3f7")], bordercolor=[("disabled", "#496275")])
        style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, rowheight=34,
                        borderwidth=0, relief="flat")
        style.configure("Treeview.Heading", background="#eaf0f5", foreground="#365169",
                        padding=(7, 7), font=(FONT, 10, "bold"), relief="flat")
        style.map("Treeview", background=[("selected", "#d7efeb")], foreground=[("selected", INK)])

    def build_ui(self) -> None:
        self.configure_styles()

        header = ttk.Frame(self.root, padding=(24, 14), style="Header.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="Fluent 批处理与后处理", style="Title.TLabel").pack(side="left")
        self.start_button = ttk.Button(header, text="开始批跑…", command=self.start_batch, style="Primary.TButton")
        self.start_button.pack(side="right")
        from paper_dialog import open_paper
        self.paper_button=ttk.Button(header,text="论文后处理…",command=lambda:open_paper(self))
        self.paper_button.pack(side="right",padx=8)
        from tracer_dialog import open_tracer
        self.trace_button = ttk.Button(header,text="二次风示踪…",command=lambda:open_tracer(self))
        self.trace_button.pack(side="right")
        self.start_button.state(["disabled"])

        body = ttk.Frame(self.root, padding=(24, 16))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        options = ttk.Frame(body, style="Card.TFrame", padding=(14, 9), borderwidth=1, relief="solid")
        options.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        options.columnconfigure(3, weight=1)
        ttk.Label(options, text="统一迭代数", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.iteration_entry = ttk.Entry(options, textvariable=self.default_iterations, width=8, justify="center")
        self.iteration_entry.grid(row=0, column=1, padx=(12, 16))
        ttk.Separator(options, orient="vertical").grid(row=0, column=2, sticky="ns", padx=(0, 16), pady=3)
        post_status = ttk.Label(options, textvariable=self.post_summary, style="CardMuted.TLabel", justify="left")
        post_status.grid(row=0, column=3, sticky="ew", padx=(0, 12))
        post_status.bind("<Configure>", lambda event: post_status.configure(wraplength=event.width))
        self.post_button = ttk.Button(options, text="后处理设置…", command=self.open_post_options)
        self.post_button.grid(row=0, column=4, sticky="e")
        self.run_settings_button = ttk.Button(options, command=self.open_run_settings)
        self.run_settings_button.grid(row=0,column=5,padx=(6,0),sticky="e")
        self.update_run_label()

        queue_card = ttk.Frame(body, style="Card.TFrame", borderwidth=1, relief="solid")
        queue_card.grid(row=1, column=0, sticky="nsew")
        queue_card.columnconfigure(0, weight=1)
        queue_card.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(queue_card, style="Card.TFrame", padding=(14, 10))
        toolbar.grid(row=0, column=0, sticky="ew")
        toolbar.columnconfigure(3, weight=1)
        ttk.Label(toolbar, text="算例队列", style="Section.TLabel").grid(row=0, column=0, padx=(0, 14))
        self.edit_controls = []
        for index, (label, command, column) in enumerate((
            ("添加 Case…", self.choose_cases, 1), ("移出队列", self.remove_case, 7),
            ("↑", lambda: self.move_case(-1), 4), ("↓", lambda: self.move_case(1), 5),
            ("单项设置…", self.edit_case, 6),
        )):
            button = ttk.Button(toolbar, text=label, command=command, style="Add.TButton" if index == 0 else "TButton")
            if index in (2,3):
                button.configure(width=3)
            button.grid(row=0, column=column, padx=(6, 0) if index else 0)
            if index:
                button.state(["disabled"])
            self.edit_controls.append(button)
        self.add_existing_button = ttk.Button(toolbar, text="已算 Case", style="Add.TButton",
                                              command=lambda: self.choose_cases(post_only=True))
        self.add_existing_button.grid(row=0, column=2, padx=(6, 0))
        self.manifest_button = ttk.Button(toolbar, text="读清单", command=self.choose_manifest)
        self.manifest_button.grid(row=0,column=3,padx=(6,0),sticky="w")
        self.import_folder_button = ttk.Button(toolbar, text="导入目录", command=self.choose_case_folder)
        self.import_folder_button.grid(row=0,column=8,padx=(6,0),sticky="w")

        actions = ttk.Frame(toolbar, style="Card.TFrame")
        actions.grid(row=1,column=0,columnspan=10,sticky="ew",pady=(8,0))
        ttk.Button(actions, text="批量设置…", command=self.edit_batch).pack(side="left")
        ttk.Button(actions, text="按压力匹配 PDF…", command=self.assign_tables).pack(side="left",padx=6)
        ttk.Button(actions, text="选中结果续算…", command=self.resume_selection).pack(side="left")
        ttk.Button(actions,text="归档目录…",command=self.archive_options).pack(side="left",padx=6)
        ttk.Button(actions, text="质量筛查", command=self.check_quality).pack(side="left")
        self.more = tk.Menu(actions, tearoff=False)
        self.more.add_command(label="自动续算与容错…", command=lambda:run_policy.configure(self))
        self.more.add_command(label="选中需观察的案例", command=self.select_watch)
        ttk.Menubutton(actions, text="更多功能", menu=self.more).pack(side="left", padx=6)
        table = ttk.Frame(queue_card, style="Card.TFrame")
        table.grid(row=1, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ("index", "case", "model", "pressure", "iterations", "route", "folder", "state")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended")
        for name, heading, width, minimum in (
            ("index", "顺序", 58, 58), ("case", "输入 Case", 237, 130),
            ("model","模型",72,58), ("pressure","压力",96,74),
            ("iterations", "步数", 65, 55), ("route", "结果名", 195, 105),
            ("folder", "保存目录", 290, 130), ("state", "状态 / 进度", 120, 120),
        ):
            anchor = "center" if width == minimum else "w"
            self.tree.heading(name, text=heading, anchor=anchor)
            self.tree.column(name, width=width, minwidth=minimum, stretch=width != minimum, anchor=anchor)
        self.tree.tag_configure("problem", foreground="#82393c", background="#fff4f4")
        self.tree.tag_configure("saved", foreground="#185b49", background="#f1f8f4")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroller = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scroller.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroller.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self.selection_changed())
        self.tree.bind("<Double-1>", lambda event: self.edit_case() if self.tree.identify_region(event.x, event.y) == "cell" else None)

        detail_card = ttk.Frame(body, style="Card.TFrame", padding=(14, 10), borderwidth=1, relief="solid")
        detail_card.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        detail_card.columnconfigure(0, weight=1)
        ttk.Label(detail_card, text="当前算例", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.result_button = ttk.Button(detail_card, text="打开结果目录", command=self.open_result_folder)
        self.result_button.grid(row=0, column=1, sticky="e")
        self.result_button.state(["disabled"])
        label = ttk.Label(detail_card, wraplength=900, textvariable=self.details, style="CardMuted.TLabel", justify="left")
        label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        label.bind("<Configure>", lambda event: label.configure(wraplength=event.width))

        status = ttk.Frame(body, padding=(0, 11, 0, 0))
        status.grid(row=3, column=0, sticky="ew")
        status.columnconfigure(1, weight=1)
        ttk.Label(status, text="运行状态", font=(FONT, 10, "bold")).grid(row=0, column=0, sticky="nw", padx=(0, 12))
        notice = ttk.Label(status, textvariable=self.notice, style="Muted.TLabel", justify="left")
        notice.grid(row=0, column=1, sticky="ew")
        notice.bind("<Configure>", lambda event: notice.configure(wraplength=event.width))
        self.pause_button = ttk.Button(status, text="暂停", command=self.toggle_pause)
        self.pause_button.grid(row=0, column=2, sticky="ne", padx=(8, 0))
        self.stop_button = ttk.Button(status, text="停止迭代并保存", command=self.stop_iterations)
        self.stop_button.grid(row=0, column=3, sticky="ne", padx=(6, 0))
        self.native_window_button = ttk.Button(status, text="显示 Fluent 窗口", command=self.show_running_fluent)
        if os.name == "nt":
            self.native_window_button.grid(row=0, column=4, sticky="ne", padx=(6, 0))
        self.update_iteration_buttons()

    def update_run_label(self):
        self.run_settings_button.configure(
            text=f"运行与保存…（{self.max_sessions} 例 × {self.default_processors} 核）")

    @property
    def independent(self):
        return self.max_sessions > 1 or self.policy["isolate"]

    def selected_controls(self):
        if not self.running or not self.independent:
            return self.iteration_control, self.native_window
        selected = self.tree.selection()
        if len(selected) == 1:
            item = self.active_cases.get(id(self.rows[int(selected[0])]))
            if item:
                return item.control, item.window
        return None, None

    def show_running_fluent(self) -> None:
        _, window = self.selected_controls()
        if window is None or not window.reveal():
            self.notice.set("请选中一个已启动原生窗口的运行中案例。")

    def update_iteration_buttons(self) -> None:
        control, window = self.selected_controls()
        parallel = self.running and self.independent
        self.native_window_button.state(["!disabled"] if window is not None else ["disabled"])
        active, state = control.status() if control else (False, "")
        enabled = active and state != "stop"
        label = {"pause": "取消暂停", "paused": "继续"}.get(state, "暂停")
        self.pause_button.configure(text=label + ("选中项" if parallel else ""))
        self.stop_button.configure(text="停止选中项并保存" if parallel else "停止迭代并保存")
        for button in (self.pause_button, self.stop_button):
            button.state(["!disabled"] if enabled else ["disabled"])

    def toggle_pause(self) -> None:
        control, _ = self.selected_controls()
        if not control:
            return
        control.toggle_pause()
        active, state = control.status()
        if active and state != "stop":
            self.notice.set("等待当前小段迭代完成后暂停。" if state == "pause" else "已请求继续当前 Case。")
        self.update_iteration_buttons()

    def stop_iterations(self) -> None:
        control, _ = self.selected_controls()
        if not control:
            return
        control.stop()
        if control.status()[1] == "stop":
            self.notice.set("已请求停止选中项并保存，其他案例继续，空位会自动补入下一项。" if self.independent
                            else "已请求停止：当前小段结束后保存，后续 Case 不会自动启动。")
        self.update_iteration_buttons()

    def selected_index(self) -> int | None:
        selected = self.tree.selection()
        return int(selected[0]) if selected else None

    def archive_options(self):
        settings = choose_archive_settings(self.root, self.archive)
        if not settings:
            return
        try:
            save_settings(self.archive_config,settings)
        except OSError as exc:
            messagebox.showerror("目录配置",str(exc),parent=self.root)
            return
        self.archive = settings
        rows = self.editable_solve_rows()
        matches = []
        for row in rows:
            if row.folder or row.data:
                continue
            route = resolve(row.case, roots=settings.roots,grid=row.route.grid,model=row.route.model,
                            secondary=row.route.secondary,pressure=row.route.pressure,variant=row.route.variant)
            if route.folder and not route.issues:
                matches.append((row,route.folder))
        if matches and messagebox.askyesno("使用归档目录",
                f"本次匹配 {len(matches)} 行，是否将它们的输出目录设为匹配到的归档目录？请在队列核对。未匹配行保留现有路径。",
                parent=self.root):
            for row,folder in matches:
                row.folder=folder
                row.refresh_route()
            self.render()
        else:
            self.notice.set("已保存归档设置。当前输出目录保持不变。")

    def choose_cases(self, *, post_only: bool = False) -> None:
        title = "选择已算完的 Fluent Case" if post_only else "选择 Fluent Case 文件"
        file_pattern = "*.cas.h5" if post_only else "*.cas.h5 *.cas *.cas.gz"
        chosen = filedialog.askopenfilenames(parent=self.root, title=title,
                                            filetypes=[("Fluent Case", file_pattern)],**initial_directory(self.archive.case_input))
        self.add_to_queue(chosen, post_only=post_only)

    def choose_case_folder(self) -> None:
        folder = filedialog.askdirectory(parent=self.root, title="递归导入文件夹中的 Fluent Case", mustexist=True,**initial_directory(self.archive.case_input))
        if not folder:
            return
        try:
            cases = discover_cases(Path(folder))
        except (OSError, ValueError) as exc:
            messagebox.showerror("目录无法导入", str(exc), parent=self.root)
            return
        if cases:
            self.add_to_queue(cases, post_only=False)
        else:
            self.notice.set("该目录没有找到可导入的 Fluent Case。")

    def add_to_queue(self, chosen, *, post_only) -> None:
        existing = {(path_key(row.case), row.post_only) for row in self.rows}
        first_new = len(self.rows)
        for filename in chosen:
            path = Path(filename)
            if post_only and not path.name.lower().endswith(".cas.h5"):
                continue
            key = (path_key(path), post_only)
            if key not in existing:
                route = portable_route(path, folder=path.parent if post_only else self.output_root)
                self.rows.append(CaseRow(path, route, post_only=post_only))
                existing.add(key)
        if len(self.rows) > first_new:
            if self.running:
                for row in self.rows[first_new:]:
                    row.state = "draft"
                self.render(first_new)
                self.notice.set("已加入队尾。可双击调整，确认后点击「追加到本轮」。")
                return
            self.render(first_new)
            mode = "仅后处理" if post_only else "稳态求解"
            self.notice.set(f"已加入 {len(self.rows) - first_new} 个算例，运行方式为{mode}。")
        elif chosen and not post_only:
            selected = []
            for filename in chosen:
                matching = [r for r in self.rows if not r.post_only and path_key(r.case)==path_key(Path(filename))]
                if matching:
                    selected.append(str(self.rows.index(matching[-1])))
            self.tree.selection_set(*selected)
            self.notice.set("Case 已在队列中。要继续已完成的结果，请点「选中结果续算」。")
        elif chosen:
            self.notice.set("请选择尚未添加的已算 .cas.h5 文件。" if post_only else "所选 Case 已在队列中。")

    def choose_manifest(self) -> None:
        if self.running:
            return
        fname = filedialog.askopenfilename(parent=self.root,title="选算例结果目录中的 run.json",
                                           filetypes=[("Fluent 结果清单", "*.json")])
        if not fname:
            return
        try:
            try:
                case, data, pdf = read_run_manifest(Path(fname), include_pdf=True)
            except MissingRunInput as exc:
                if exc.key != "case":
                    raise
                selected = filedialog.askopenfilename(parent=self.root, title="原始 Case 已移动：请选择同一个文件",
                                                      filetypes=[("Fluent Case", "*.cas.h5 *.cas *.cas.gz")])
                if not selected:
                    return
                case, data, pdf = read_run_manifest(Path(fname), include_pdf=True, case_override=selected)
            if not case.name.lower().endswith(".cas.h5"):
                raise ValueError("桌面版仅后处理入口支持 CFF Case（.cas.h5）。")
        except (OSError, ValueError) as exc:
            messagebox.showerror("结果清单不可用", str(exc), parent=self.root)
            return
        for i,row in enumerate(self.rows):
            if row.post_only and row.case == case and row.data == data:
                self.render(i)
                return
        self.rows.append(CaseRow(case, portable_route(case,folder=data.parent), data=data,pdf_table=pdf,post_only=True))
        self.render(len(self.rows)-1)
        self.notice.set("已配对原 Case 与 Data。可点「选中结果续算」或选择后处理模块。")

    def can_remove(self, row: CaseRow) -> bool:
        if not self.running or id(row) not in self.locked_rows:
            return True
        return any(item.row is row and item.slot.status() == "waiting"
                   for item in (*self.ready, *self.next_wave))

    def remove_case(self) -> None:
        index = self.selected_index()
        if index is None:
            return
        row = self.rows[index]
        if self.running and id(row) in self.locked_rows:
            item = next((i for i in (*self.ready, *self.next_wave) if i.row is row), None)
            # Never shorten self.ready. Queued worker events still use its original indices.
            if item is None or not item.slot.remove():
                self.notice.set("该项已启动或已完成，无法移出。")
                self.selection_changed()
                return
            self.next_wave = [i for i in self.next_wave if i is not item]
            self.locked_rows.discard(id(row))
        self.rows.pop(index)
        self.render(min(index, len(self.rows) - 1))
        self.notice.set(f"已移出 {row.case.name}，未删除任何文件。")

    def move_case(self, direction: int) -> None:
        index = self.selected_index()
        if self.running or index is None:
            return
        new_index = index + direction
        if 0 <= new_index < len(self.rows):
            self.rows[index], self.rows[new_index] = self.rows[new_index], self.rows[index]
            self.render(new_index)

    def report_options(self, row: CaseRow) -> RunOutputs:
        if row.report_beside is None:
            return self.output_options
        return replace(self.output_options, reports_beside_case=row.report_beside,
                       monitors=True if row.report_beside else self.output_options.monitors,
                       monitor_names=() if row.report_beside else self.output_options.monitor_names)

    def editable_solve_rows(self):
        return [r for r in self.rows if not r.post_only and id(r) not in self.locked_rows
                and not r.saved_data and self.inspect_row(r)[1] != "已保存"]

    def assign_tables(self):
        rows = self.editable_solve_rows()
        if not rows:
            messagebox.showinfo("匹配 PDF","请先添加待跑或待追加的 Case。",parent=self.root)
            return
        root = filedialog.askdirectory(parent=self.root,title="选择 Fluent PDF 表根目录（含子目录）")
        if not root:
            return
        try:
            tables = index_tables(table_files(root))
        except OSError as exc:
            messagebox.showerror("无法读取", str(exc),parent=self.root)
            return
        plan, skipped = [], []
        for row in rows:
            if row.pdf_table:
                skipped.append(row.case.name+"  已指定，保留")
                continue
            try:
                plan.append((row, match_table(row.case,tables)))
            except ValueError as exc:
                skipped.append(f"{row.case.name}  {exc}")
        preview = [f"{r.case.name}   {inspect_case(r.case).label}  →  {path}" for r,path in plan]
        dialog = tk.Toplevel(self.root)
        dialog.title(f"核对原配表 · 匹配 {len(plan)}，跳过 {len(skipped)}")
        dialog.transient(self.root)
        dialog.grab_set()
        from tkinter.scrolledtext import ScrolledText
        box = ScrolledText(dialog,width=94,height=20,wrap="word")
        box.pack(fill="both",expand=True,padx=10,pady=8)
        box.insert("end","同压不保证燃料、机理或热值相同。请核对原配表。\n\n"+"\n".join(preview+["","以下未改"]+skipped))
        box.configure(state="disabled")
        def apply():
            for row,path in plan:
                if id(row) not in self.locked_rows:
                    row.pdf_table = path
            dialog.destroy()
            self.render()
            self.notice.set(f"已匹配 {len(plan)} 项，跳过 {len(skipped)} 项。")
        ttk.Button(dialog,text="确认原配表并应用",command=apply,state="normal" if plan else "disabled").pack(side="right",padx=10,pady=8)
        ttk.Button(dialog,text="取消",command=dialog.destroy).pack(side="right")

    def select_watch(self):
        keys = [str(i) for i,r in enumerate(self.rows) if (r.quality or {}).get("label")=="需观察"]
        self.tree.selection_set(*keys)
        if keys:
            self.tree.see(keys[0])
        self.notice.set(f"已选 {len(keys)} 项需观察案例。异常项请单独复核。")

    def check_quality(self):
        items = []
        for key in self.tree.selection() or self.tree.get_children():
            row = self.rows[int(key)]
            if id(row) in self.locked_rows:
                continue
            data = row.saved_data or row.data or row.case.with_name(row.case.name[:-7]+".dat.h5")
            if data.is_file():
                items.append((row, row.case, data))
        if not items:
            self.notice.set("请导入已算 Case 或读取结果清单。")
            return
        def work():
            for row,case,data in items:
                self.events.put((-1,"checked",(row,data,inspect_saved(case,data,**run_policy.limits(self.policy)))))
        self.notice.set(f"正在核验 {len(items)} 组文件，历史工况会校验文件哈希。")
        threading.Thread(target=work, daemon=True).start()

    def resume_selection(self):
        selected = [self.rows[int(i)] for i in self.tree.selection()]
        if not selected:
            self.notice.set("先选择要继续迭代的已保存行。")
            return
        try:
            plan = self.resume_sources(selected)
            choice = ask_resume(self.root, len(plan))
            if choice:
                self.add_resumes(plan, *choice)
        except (ValueError,OSError) as exc:
            messagebox.showwarning("无法续算",str(exc),parent=self.root)

    def resume_sources(self, rows):
        sources = []
        keys = set()
        for row in rows:
            key = path_key(row.case)
            if key in keys:
                raise ValueError("同一 Case 只选一条已保存结果。")
            keys.add(key)
            ready,state,_ = self.inspect_row(row)
            data = row.saved_data
            if not data and ready and (state=="已保存" or ready.post_only):
                data = ready.data_out
            if not data:
                base = re.sub(r"\.cas(?:\.h5|\.gz)?$", "", row.case.name, flags=re.I)
                data = row.data or row.case.with_name(base + ".dat.h5")
            if (id(row) in self.active_cases or row.state in {"running","paused","queued","post_running"}
                    or (id(row) in self.locked_rows and not row.saved_data and row.state not in {"post_saved","post_warning"})):
                raise ValueError(f"{row.case.name} 正在排队、计算或后处理，请等本项结束。")
            if row.state in {"error","stopped","partial_saved","unstarted"} or not data.is_file():
                raise ValueError(f"{row.case.name} 未找到已完成的结果。可双击该行选择配套 Data，或读取 run.json。")
            stamp = [file_stamp(row.case),file_stamp(data)]
            if row.saved_stamp and stamp!=row.saved_stamp:
                raise ValueError(f"保存后文件发生变化，请重新核对 {data}")
            if not row.saved_data and row.resume_stamp and stamp != row.resume_stamp:
                raise ValueError(f"续算起始文件已变化，请重新选取 {data}")
            for other in self.rows:
                if other is row or other.post_only or path_key(other.case)!=key:
                    continue
                if other.saved_data or self.inspect_row(other)[1]=="已保存":
                    continue
                if other.state in {"running","paused","queued","draft",""}:
                    raise ValueError(f"{row.case.name} 已有待跑或正在计算的版本。")
            sources.append((row,data,stamp))
        return sources

    def add_resumes(self, plan, steps, overwrite=False):
        new = []
        replacements = {}
        for row,data,stamp in plan:
            clone = replace(row, post_only=False, data=data, iterations=steps, saved_data=None,
                            saved_stamp=None, quality=None, checkpoint=None, resume_stamp=stamp, overwrite_data=overwrite,
                            state="draft" if self.running else "",
                            message=f"续算起点 {data.name}，新增 {steps} 步")
            clone.refresh_route(self.output_root)
            item,state,reason = self.inspect_row(clone)
            if not item or state=="已保存" or item.post_only:
                raise ValueError(reason or "这份解已有相同续算，请选择下一版 Data。")
            if overwrite or not row.saved_data:
                replacements[id(row)] = clone
            else:
                new.append(clone)
        # Keep worker event indices stable. Imported rows must not also run as post-only jobs.
        first = len(self.rows)
        for i, row in enumerate(self.rows):
            if id(row) in replacements:
                self.rows[i] = replacements[id(row)]
                self.locked_rows.discard(id(row))
                first = min(first, i)
        self.rows.extend(new)
        self.render(first)
        mode = "覆盖原 Data" if overwrite else "另存新 Data"
        self.notice.set(f"已加入 {len(plan)} 个续算任务，每项新增 {steps} 步，{mode}。"+("请点「追加到本轮」。" if self.running else "请点「开始批跑」。"))

    def edit_batch(self) -> None:
        rows = self.editable_solve_rows()
        if not rows:
            messagebox.showinfo("批量设置", "请先添加待求解 Case。", parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title(f"批量设置：{len(rows)} 个待求解 Case")
        window.transient(self.root)
        window.grab_set()
        panel = ttk.Frame(window, padding=16)
        panel.pack(fill="both", expand=True)
        iterations = tk.StringVar()
        ttk.Label(panel, text="统一迭代数（留空不改）").grid(row=0, column=0, sticky="w")
        ttk.Entry(panel, textvariable=iterations, width=14).grid(row=0, column=1, padx=8)
        report_mode = tk.StringVar(value="保持现有")
        ttk.Label(panel, text="监控文件").grid(row=1, column=0, sticky="w", pady=8)
        ttk.Combobox(panel, textvariable=report_mode, state="readonly", width=25,
                     values=("保持现有", "自动保存全部到各自 Case 同级", "保存到本次结果归档", "使用全局默认")).grid(row=1,column=1)
        tags = {id(row): inspect_case(row.case).label or row.route.pressure for row in rows}
        all_rows = "全部"
        pressure = tk.StringVar(value=all_rows)
        pressures = sorted({tag for tag in tags.values() if tag}, key=lambda tag: name_pressure(tag) or 0)
        ttk.Label(panel, text="应用范围（优先 Case 压力）").grid(row=2,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=pressure,values=(all_rows,*pressures),state="readonly").grid(row=2,column=1,sticky="ew")
        table_path = tk.StringVar()
        def choose_table():
            selected = filedialog.askopenfilename(parent=window,title="选择所选压力的原配 Fluent PDF 表",
                                                   filetypes=[("Fluent PDF table","*.pdf *.pdf.gz")])
            if selected:
                table_path.set(selected)
        ttk.Label(panel, text="同压力 FGM PDF（留空不改）").grid(row=3,column=0,sticky="w",pady=8)
        ttk.Entry(panel,textvariable=table_path,width=30).grid(row=3,column=1,sticky="ew")
        ttk.Button(panel,text="选择…",command=choose_table).grid(row=3,column=2,padx=5)
        def apply():
            try:
                count = positive_integer(iterations.get().strip()) if iterations.get().strip() else None
            except ValueError as exc:
                messagebox.showerror("批量设置", str(exc), parent=window)
                return
            group = [row for row in rows if pressure.get() == all_rows or tags[id(row)] == pressure.get()]
            pdf = Path(table_path.get().strip()).expanduser() if table_path.get().strip() else None
            if pdf is not None:
                if pressure.get() == all_rows or not pdf.is_file() or not pdf.name.casefold().endswith((".pdf",".pdf.gz")):
                    messagebox.showerror("FGM PDF", "请限定一个绝压分组，并选择该绝压的原配 Fluent PDF 表。", parent=window)
                    return
                try:
                    verify_table(pdf,name_pressure(pressure.get()),strict=True)
                    if any(inspect_case(r.case).uses_pdf is False for r in group):
                        raise ValueError("含不使用 PDF 的 Case，请改用按压力匹配。")
                except (OSError,ValueError) as exc:
                    messagebox.showerror("核对 FGM 表",str(exc),parent=window)
                    return
                if not messagebox.askyesno("核对 FGM 表", f"把以下表应用到 {len(group)} 个标记为 {pressure.get()} 的 Case？\n{pdf.name}\n请确认它确实是这些 Case 的原配表；名称不会验证建表压力。", parent=window):
                    return
            modes = {"自动保存全部到各自 Case 同级": True, "保存到本次结果归档": False, "使用全局默认": None}
            for row in group:
                if pdf is not None:
                    row.pdf_table = pdf
                if count is not None:
                    row.iterations = count
                if report_mode.get() in modes:
                    row.report_beside = modes[report_mode.get()]
                row.state = "draft" if self.running else ""
                row.message = ""
            window.destroy()
            self.render()
            self.notice.set(f"已对 {len(group)} 个待求解 Case 应用设置，未修改 Case。")
        ttk.Button(panel, text="应用到所选范围", command=apply).grid(row=4,column=1,sticky="e")
        ttk.Button(panel, text="取消", command=window.destroy).grid(row=4,column=0,sticky="e")

    def edit_case(self) -> None:
        index = self.selected_index()
        if index is None:
            return
        row = self.rows[index]
        if self.running and id(row) in self.locked_rows:
            return
        window = tk.Toplevel(self.root)
        window.title("单项设置")
        window.transient(self.root)
        window.configure(background=BG)
        window.resizable(False, False)
        window.grab_set()
        panel = ttk.Frame(window, padding=18)
        panel.grid()
        panel.columnconfigure(1, weight=1)
        ttk.Label(panel, text=row.case.name, style="Muted.TLabel", wraplength=550).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))
        values: dict[str, tk.StringVar] = {}
        mode = tk.StringVar(value="仅后处理" if row.post_only else "稳态求解")
        ttk.Label(panel, text="运行方式").grid(row=11, column=0, sticky="w", pady=4)
        ttk.Combobox(panel, textvariable=mode, values=("稳态求解", "仅后处理"), state="readonly").grid(
            row=11, column=1, sticky="ew", pady=4)
        initial_values: dict[str, str] = {}
        conflicted_grid = any("不一致" in issue and "网格" in issue for issue in row.route.issues)
        conflicted_pressure = any("不一致" in issue and "压力" in issue for issue in row.route.issues)
        conflicted_secondary = any("不一致" in issue and "二次风进口" in issue for issue in row.route.issues)
        for position, field, label, value in (
            (1, "iterations", "迭代数（空白沿用统一值）", row.iterations or ""),
            (2, "data", "配套 Data（可选）", row.data or ""),
            (3, "grid", "网格标签", row.grid or ("" if conflicted_grid else row.route.grid)),
            (4, "model", "燃烧模型", row.model or row.route.model),
            (5, "pressure", "环境压力标签", row.pressure or ("" if conflicted_pressure else row.route.pressure)),
            (6, "secondary", "二次风进口（无则填「无」）", row.secondary or ("" if conflicted_secondary else row.route.secondary)),
            (7, "variant", "二次风工况分支", row.variant or row.route.variant),
            (8, "extra", "结果名附加标签", row.extra),
            (9, "folder", "指定保存目录（空白用默认）", row.folder or ""),
            (10, "pdf_table", "配套 FGM/PDF 表（可选）", row.pdf_table or ""),
        ):
            initial_values[field] = str(value)
            values[field] = tk.StringVar(value=initial_values[field])
            ttk.Label(panel, text=label).grid(row=position, column=0, sticky="w", padx=(0, 12), pady=4)
            if field == "folder" and row.route.candidates:
                editor = ttk.Combobox(panel, textvariable=values[field], width=40,
                                      values=tuple(map(str, row.route.candidates)))
            else:
                editor = ttk.Entry(panel, textvariable=values[field], width=42)
            editor.grid(row=position, column=1, sticky="ew", pady=4)

        def choose_data() -> None:
            selected = filedialog.askopenfilename(parent=window, title="选择配套 Data 文件",
                                                   filetypes=[("Fluent Data", "*.dat.h5 *.dat *.dat.gz")])
            if selected:
                values["data"].set(selected)

        def choose_folder() -> None:
            selected = filedialog.askdirectory(parent=window, title="选择已有结果目录",
                                                initialdir=row.route.folder or row.case.parent)
            if selected:
                values["folder"].set(selected)

        ttk.Button(panel, text="选择…", command=choose_data).grid(row=2, column=2, padx=(6, 0))
        ttk.Button(panel, text="选择…", command=choose_folder).grid(row=9, column=2, padx=(6, 0))
        def choose_pdf() -> None:
            selected = filedialog.askopenfilename(parent=window, title="选择 Fluent 燃烧 PDF 查表文件",
                                                   filetypes=[("Fluent PDF table","*.pdf *.pdf.gz")])
            if selected:
                values["pdf_table"].set(selected)
        ttk.Button(panel,text="选择…",command=choose_pdf).grid(row=10,column=2,padx=(6,0))

        report_modes = {"使用全局默认": None, "自动保存全部到 Case 同级": True, "保存到本次结果归档": False}
        report_mode = tk.StringVar(value=next(label for label, val in report_modes.items() if val is row.report_beside))
        ttk.Label(panel, text="监控文件").grid(row=12,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=report_mode,values=tuple(report_modes),state="readonly").grid(row=12,column=1,sticky="ew")
        save_mode = tk.StringVar(value="覆盖原 Data" if row.overwrite_data else "另存新 Data")
        ttk.Label(panel, text="续算保存方式").grid(row=13, column=0, sticky="w", pady=4)
        save_choice = ttk.Combobox(panel, textvariable=save_mode, values=("另存新 Data", "覆盖原 Data"))
        save_choice.grid(row=13, column=1, sticky="ew", pady=4)

        def update_save_mode(*_):
            available = mode.get() == "稳态求解" and bool(values["data"].get().strip())
            save_choice.configure(state="readonly" if available else "disabled")
            if not available:
                save_mode.set("另存新 Data")

        mode.trace_add("write", update_save_mode)
        values["data"].trace_add("write", update_save_mode)
        update_save_mode()

        def save() -> None:
            cleaned = {field: value.get().strip() for field, value in values.items()}
            try:
                iterations = positive_integer(cleaned["iterations"]) if cleaned["iterations"] else None
            except ValueError as error:
                messagebox.showerror("迭代数有误", str(error), parent=window)
                return
            if row.resume_stamp and (not cleaned["data"] or path_key(Path(cleaned["data"]))!=row.resume_stamp[1][0]):
                messagebox.showwarning("续算","续算行已绑定起始 Data。如需更换，请重新添加。",parent=window)
                return
            data = Path(cleaned["data"]).expanduser().absolute() if cleaned["data"] else None
            overwrite = save_mode.get() == "覆盖原 Data" and mode.get() == "稳态求解"
            stamp = row.resume_stamp
            if overwrite:
                try:
                    if not data or not data.name.lower().endswith(".dat.h5") or not data.is_file():
                        raise ValueError("覆盖需要选择已有的 .dat.h5 文件。旧格式请另存新 Data。")
                    stamp = stamp or [file_stamp(row.case), file_stamp(data)]
                except (OSError, ValueError) as error:
                    messagebox.showwarning("无法覆盖", str(error), parent=window)
                    return
            row.saved_data = row.saved_stamp = row.quality = row.checkpoint = None
            row.iterations = iterations
            row.report_beside = report_modes[report_mode.get()]
            row.post_only = mode.get() == "仅后处理"
            row.data = data
            row.overwrite_data = overwrite
            row.resume_stamp = stamp if not row.post_only else None
            row.folder = Path(cleaned["folder"]) if cleaned["folder"] else None
            row.pdf_table = Path(cleaned["pdf_table"]) if cleaned["pdf_table"] else None
            for field in SETTINGS:
                if cleaned[field] != initial_values[field]:
                    setattr(row, field, cleaned[field])
            row.state = row.message = ""
            row.refresh_route(self.output_root)
            window.destroy()
            self.render(index)

        buttons = ttk.Frame(panel)
        ttk.Label(panel, text="求解时选择配套 Data 即可续算。覆盖仅限 .dat.h5，忽略保存目录和附加标签。", style="Muted.TLabel").grid(
            row=14, column=0, columnspan=3, sticky="w", pady=(4, 0))
        buttons.grid(row=15, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="取消", command=window.destroy).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="应用", style="Primary.TButton", command=save).pack(side="left")
        window.bind("<Escape>", lambda _event: window.destroy())

    def open_post_options(self) -> None:
        if self.running:
            return
        from postprocess_dialog import choose_post_options

        choices = choose_post_options(self.root, self.post_options)
        if choices is not None:
            self.post_options = choices
            self.post_summary.set(f"已选 {len(choices.selected)} 项输出" if choices.selected else "未勾选输出模块")
            for row in self.rows:
                if not row.saved_data:
                    row.state = row.message = ""
            self.render()

    def open_result_folder(self) -> None:
        index = self.selected_index()
        if index is None:
            return
        row = self.rows[index]
        ready, _, _ = self.inspect_row(row)
        base = row.saved_data.parent if row.saved_data else ready.data_out.parent if ready else row.route.folder
        if ready and result_directory(ready.case_out, ready.data_out).is_dir():
            base = result_directory(ready.case_out, ready.data_out)
        if base is not None and base.is_dir():
            try:
                open_folder(base)
            except OSError as error:
                messagebox.showerror("打不开结果目录", str(error), parent=self.root)

    def default_changed(self, *_args) -> None:
        if not self.running:
            for row in self.rows:
                if not row.saved_data:
                    row.state = row.message = ""
        if self.refresh_id is not None:
            self.root.after_cancel(self.refresh_id)
        self.refresh_id = self.root.after(140, self.refresh_after_edit)

    def refresh_after_edit(self) -> None:
        self.refresh_id = None
        self.render()

    def inspect_row(self, row: CaseRow) -> tuple[ReadyRow | None, str, str]:
        if row.saved_data:
            if not row.saved_data.is_file():
                return None, "结果已移动", "找不到上次保存的 Data。"
            saved = ReadyRow(row, row.iterations or 0, row.saved_data.name[:-7], row.case, row.saved_data, [])
            return saved, "已保存", "可选中该行继续迭代。"
        if row.post_only:
            if not self.post_options.selected:
                return None, "待确认", "仅后处理需要先勾选输出模块。"
            if not row.case.is_file() or not row.case.name.lower().endswith(".cas.h5"):
                return None, "待确认", "仅后处理需要 Fluent CFF Case（.cas.h5）。"
            stem = row.case.name[:-7]
            data = row.data or row.case.with_name(f"{stem}.dat.h5")
            if not data.is_file() or not data.name.lower().endswith(".dat.h5"):
                return None, "待确认", "找不到配套的 .dat.h5，请在单项设置中选择。"
            ready = ReadyRow(row, 0, stem, row.case, data, [], post_only=True)
            if post_completed(row.case, data, self.post_options):
                return ready, "已保存", "已生成当前勾选的后处理输出。"
            return ready, "待后处理", "使用已保存的 Case/Data。"
        if row.route.issues:
            return None, "待确认", "；".join(row.route.issues)
        try:
            iterations = row.iterations or positive_integer(self.default_iterations.get().strip())
            folder = row.data.parent if row.overwrite_data and row.data else row.route.folder
            if folder is None or (folder.exists() and not folder.is_dir()):
                return None, "待确认", "保存目录不可用。不存在的输出目录会在运行时创建。"
            if not row.case.is_file() or not row.case.name.lower().endswith((".cas", ".cas.h5", ".cas.gz")):
                return None, "待处理", "输入 Case 文件不存在或格式有误。"
            if row.data and (not row.data.is_file() or not row.data.name.lower().endswith((".dat", ".dat.h5", ".dat.gz"))):
                return None, "待处理", "起始 Data 文件不存在或格式有误。"
            if row.resume_stamp and (not row.data or [file_stamp(row.case),file_stamp(row.data)]!=row.resume_stamp):
                return None,"待核对","续算起始文件已变化，请重新选取结果。"
            if row.overwrite_data and (not row.resume_stamp or not row.data.name.lower().endswith(".dat.h5")
                                       or row.data.is_symlink() or row.data.stat().st_nlink != 1):
                return None, "待核对", "仅可覆盖已选择的原始 .dat.h5 文件。旧格式或链接文件请另存新 Data。"
            if row.pdf_table:
                verify_table(row.pdf_table,inspect_case(row.case).pressure)
            meta=inspect_case(row.case)
            if meta.fgm is not None and row.model and (row.model.casefold()=="fgm") != meta.fgm:
                return None,"待核对","燃烧模型与 Case 内部 FGM 开关不一致。"
            if row.pressure and meta.pressure and name_pressure(row.pressure)!=meta.pressure:
                return None,"待核对","压力标签与 Case 工作压力不一致，请检查。"
            case_out = row.case
            report_options = self.report_options(row)
            signature = [file_stamp(row.case), file_stamp(row.data) if row.data else None,
                         iterations, report_options.monitors, list(report_options.monitor_names),
                         self.output_options.animations, list(self.output_options.animation_names),
                         self.output_options.animation_every, self.output_options.transcript,
                         self.output_options.video, self.output_options.fps,
                         file_stamp(row.pdf_table) if row.pdf_table else None]
            if report_options.monitors and report_options.reports_beside_case:
                signature.append("reports-beside-case-v3")
            if row.overwrite_data:
                signature.append("overwrite")
                ready = ReadyRow(row, iterations, row.data.name[:-7], case_out, row.data, signature)
                return ready, "待跑", "完整续算后覆盖原 Data，原 Case 保留。"
            if self.policy["auto"]:
                signature.extend(["auto",self.policy])
            stem = plan_stem(folder, row.route.stem, iterations,
                             completed=None if row.resume_stamp else lambda p: self.completion_log.matches(case_out, p, signature))
            data_out = folder / f"{stem}.dat.h5"
            ready = ReadyRow(row, iterations, stem, case_out, data_out, signature)
            if not row.resume_stamp and self.completion_log.matches(case_out, data_out, signature):
                if not post_completed(case_out, data_out, self.post_options):
                    ready.post_only = True
                    return ready, "待后处理", "Data 已保存，可配原 Case 直接生成所选输出。"
                return ready, "已保存", "当前设置的输出已保存。"
            if data_out.exists() or data_out.is_symlink() or (folder / f"{stem}-run").exists():
                return None, "结果重名", "目标已有文件，请在单项设置中加一个附加标签或另选保存目录。"
            note = ""
            if stem != row.route.stem:
                note = "已有同名结果，另存新版本。请用本次 run.json 或单独读取新 Data。"
            return ready, "待跑", note
        except (ValueError, OSError) as error:
            return None, "待处理", str(error)

    @staticmethod
    def progress_text(message):
        match = re.match(r"已完成 (\d+) / (\d+) 步", message)
        return f"{match[1]} / {match[2]}" if match else "运行中"

    def render(self, select: int | None = None) -> None:
        workbench.snapshot(self)
        if select is None:
            select = self.selected_index()
        keep = self.tree.selection() if len(self.tree.selection())>1 and str(select) in self.tree.selection() else ()
        self.tree.delete(*self.tree.get_children())
        for index, row in enumerate(self.rows):
            ready, state, _message = self.inspect_row(row)
            current_state = row.state if row.state and (self.running or row.state in {"error", "post_warning", "unstarted", "partial_saved", "stopped"}) else state
            if row.saved_data and not self.running and current_state not in {"post_warning","error"}:
                current_state = "已保存" if row.saved_data.exists() else "结果已移动"
            if current_state in {"saved", "post_saved", "已保存"}:
                current_state, tags = "已保存", ("saved",)
            elif current_state == "post_running":
                current_state, tags = "后处理中", ()
            elif current_state == "post_warning":
                current_state, tags = "后处理待检查", ("problem",)
            elif current_state == "draft":
                current_state, tags = "待追加", ()
            elif current_state == "queued":
                current_state, tags = "已排入队尾", ()
            elif current_state == "unstarted":
                current_state, tags = "未开始", ("problem",)
            elif current_state == "paused":
                current_state, tags = "已暂停", ()
            elif current_state == "partial_saved":
                current_state, tags = "已停并保存", ("saved",)
            elif current_state == "stopped":
                current_state, tags = "已停止", ()
            elif current_state == "running":
                current_state, tags = self.progress_text(row.message), ()
            elif current_state == "error":
                current_state, tags = "失败", ("problem",)
            else:
                tags = ("problem",) if state not in {"待跑", "待后处理"} else ()
            post_source = row.case if row.post_only else ready.case_out if ready and ready.post_only else None
            post_folder = result_directory(post_source, ready.data_out if ready else None) if post_source else None
            stem = row.saved_data.name[:-7] if row.saved_data else ready.stem if ready else row.route.stem
            if row.post_only and not ready:
                stem = post_folder.name.removesuffix("-post")
            if row.overwrite_data and not row.saved_data:
                stem = "【覆盖】" + stem
            folder = row.saved_data.parent if row.saved_data else post_folder or row.route.folder
            shown_folder = str(folder) if folder else "待确认"
            if row.quality and current_state not in {"失败","已停止"}:
                label = row.quality["label"]
                if row.saved_data or not self.running:
                    current_state = label if not row.saved_data else "已存·" + label
                if label in {"异常复核","配对待核","需观察"}:
                    tags = ("problem",)
            self.tree.insert("", "end", iid=str(index), tags=tags, values=(
                index + 1, row.case.name, row.route.model or "自动", row.route.pressure or "待核", "—" if row.post_only else row.iterations or self.default_iterations.get().strip(),
                stem or "待确认", shown_folder, current_state,
            ))
        if select is not None and 0 <= select < len(self.rows):
            item = str(select)
            self.tree.selection_set(*(keep if keep and all(self.tree.exists(k) for k in keep) else (item,)))
            self.tree.focus(item)
            self.tree.see(item)
        self.selection_changed()

    def selection_changed(self) -> None:
        index = self.selected_index()
        has_selection = index is not None
        enabled = (True, has_selection, has_selection and index > 0,
                   has_selection and index < len(self.rows) - 1, has_selection)
        selected_editable = has_selection and id(self.rows[index]) not in self.locked_rows
        for n, (button, available) in enumerate(zip(self.edit_controls, enabled)):
            during_run = (n == 0 or (n == 4 and selected_editable)
                          or (n == 1 and has_selection and self.can_remove(self.rows[index])))
            button.state(["!disabled"] if available and (not self.running or during_run) else ["disabled"])
        self.add_existing_button.state(["!disabled"])
        post_only_queue = self.rows and all(row.post_only for row in self.rows)
        pending = sum(id(row) not in self.locked_rows for row in self.rows)
        self.start_button.configure(text=f"追加到本轮（{pending}）" if self.running else
                                    ("开始后处理…" if post_only_queue else "开始批跑…"))
        enabled_run = (pending > 0) if self.running else bool(self.rows)
        self.start_button.state(["!disabled"] if enabled_run else ["disabled"])
        self.iteration_entry.state(["disabled"] if self.running else ["!disabled"])
        self.post_button.state(["disabled"] if self.running else ["!disabled"])
        self.paper_button.state(["disabled"] if self.running or self.tracing else ["!disabled"])
        self.trace_button.state(["disabled"] if self.running or self.tracing else ["!disabled"])
        if self.tracing:
            self.start_button.state(["disabled"])
        self.update_run_label()
        self.update_iteration_buttons()
        self.run_settings_button.state(["disabled"] if self.running else ["!disabled"])
        self.manifest_button.state(["disabled"] if self.running else ["!disabled"])
        self.import_folder_button.state(["!disabled"])
        self.result_button.state(["disabled"])
        if index is None or index >= len(self.rows):
            self.details.set("选中一行可查看完整保存路径。")
            return
        row = self.rows[index]
        ready, _state, message = self.inspect_row(row)
        folder = row.saved_data.parent if row.saved_data else ready.data_out.parent if ready else row.route.folder
        if folder is not None and folder.is_dir():
            self.result_button.state(["!disabled"])
        init = "从配套 Data 续算" if row.data else "从头初始化"
        if not row.data and row.route.model.casefold() == "fgm":
            init += "，全部流体区 Patch Progress Variable = 1"
        if row.post_only or (ready and ready.post_only):
            source = ready.case_out if ready else row.case
            details = f"仅读取原 Case 和已有 Data\n读取  {source}\n导出至  {result_directory(source, ready.data_out if ready else None)}"
        else:
            destination = str(row.saved_data or (ready.data_out if ready else folder or "待确认"))
            action = "覆盖原 Data" if row.overwrite_data else "另存新 Data" if row.data and not row.saved_data else "保存至"
            details = f"{init}\n{action}  {destination}"
            if row.data:
                details += f"\n起始 Data  {row.data}"
            if ready and self.post_options.selected:
                details += f"\n后处理  {result_directory(ready.case_out, ready.data_out)}"
        info = inspect_case(row.case)
        details += f"\n模型 {row.route.model or '自动'}  {row.route.pressure}  {info.warning}  PDF {row.pdf_table or info.reference or '—'}"
        if row.checkpoint:
            details += f"\n检查点 {row.checkpoint['path']} · 剩余 {row.checkpoint['left']} 步"
        if row.quality:
            details += "\n" + quality_summary(row.quality)
        self.details.set(details + (f"\n{row.message or message}" if row.message or message else ""))

    def confirm_overwrites(self, rows, active=()) -> bool:
        targets = [item.data_out for item in rows if item.row.overwrite_data]
        writers = {path_key(p) for p in targets}
        readers = set()
        for item in (*active, *rows):
            if item.row.overwrite_data:
                writers.add(path_key(item.data_out))
            elif item.post_only or item.row.data:
                readers.add(path_key(item.data_out if item.post_only else item.row.data))
        if writers & readers:
            messagebox.showwarning("续算冲突", "其他任务也要读取这个 Data，请分批执行：\n" +
                                   next(iter(writers & readers)), parent=self.root)
            return False
        if not targets:
            return True
        preview = "\n".join(map(str, targets[:8]))
        if len(targets) > 8:
            preview += f"\n……其余 {len(targets)-8} 个路径见队列。"
        return messagebox.askyesno(
            "确认覆盖原 Data",
            f"以下 {len(targets)} 个原 Data 将在各自完成续算后被替换，旧解不再保留。\n\n{preview}\n\n"
            "中途停止的部分结果会另存。确认覆盖吗？", parent=self.root, icon="warning", default="no")

    def append_to_active_batch(self) -> None:
        if self.independent and self.parallel_errors:
            self.notice.set("已有案例失败，请等当前案例结束后再开始新一轮。")
            return
        # The serial worker holds a fixed list. Parallel workers only own their assigned row.
        active = [item for item in (*self.ready, *self.next_wave)
                  if item.slot.status() != "removed" and
                  (id(item.row) in self.active_cases or item.row.state not in {"saved", "post_saved", "post_warning"})]
        seen = {path_key(item.data_out) for item in active}
        new = []
        for index, row in enumerate(self.rows):
            if id(row) in self.locked_rows or row.saved_data:
                continue
            item, state, message = self.inspect_row(row)
            if state == "已保存":
                continue
            if item is None or path_key(item.data_out) in seen:
                self.render(index)
                messagebox.showwarning("未追加", message if item is None else "目标与当前队列重复，请改结果名称或目录。", parent=self.root)
                return
            new.append(item)
            seen.add(path_key(item.data_out))
        if not self.confirm_overwrites(new, active):
            return
        if not self.running:
            self.notice.set("上一轮已结束。续算任务已保留，请点「开始批跑」。")
            return
        for item in new:
            self.locked_rows.add(id(item.row))
            item.row.state = "queued"
            item.row.message = f"已排队，沿用本轮每例 {self.processors} 核。"
        if self.independent:
            self.ready.extend(new)
            self.fill_sessions()
        else:
            self.next_wave.extend(new)
            self.render()
        self.notice.set(f"已确认追加 {len(new)} 项。当前任务不受影响。")

    def start_batch(self) -> None:
        if self.tracing:
            return
        if self.running:
            self.append_to_active_batch()
            return
        if not self.rows:
            return
        for row in self.rows:
            if row.saved_data:
                continue
            if not row.post_only:
                row.refresh_route(self.output_root)
            row.state = row.message = ""

        ready_rows = []
        seen: set[str] = set()
        for index, row in enumerate(self.rows):
            if row.saved_data:
                continue
            ready, state, message = self.inspect_row(row)
            if ready is None:
                self.render(index)
                messagebox.showwarning(f"第 {index + 1} 项需要确认", message, parent=self.root)
                return
            if state == "已保存":
                continue
            key = path_key(ready.data_out)
            if key in seen:
                self.render(index)
                messagebox.showwarning("队列内结果重名", "请为这一项添加不同的结果名标签或选择不同的目录。", parent=self.root)
                return
            seen.add(key)
            ready_rows.append(ready)
        if not ready_rows:
            self.render()
            self.notice.set("队列里的结果都已保存。")
            return
        if not self.confirm_overwrites(ready_rows) or not self.confirm_run(ready_rows):
            return
        self.locked_rows = {id(row) for row in self.rows}
        self.next_wave = []
        self.ready = ready_rows
        self.iteration_control = IterationControl()
        self.running = True
        self.notice.set(f"正在准备 Fluent，待处理 {len(ready_rows)} 个算例。")
        self.render()
        if not self.independent:
            threading.Thread(target=self.run_worker, args=(ready_rows,), name="fluent-batch").start()
        else:
            self.parallel_errors.clear()
            self.fill_sessions()

    def confirm_run(self, rows: list[ReadyRow]) -> bool:
        dialog = tk.Toplevel(self.root)
        dialog.title("确认后处理" if all(item.post_only for item in rows) else "确认批跑")
        dialog.transient(self.root)
        dialog.geometry("840x470")
        dialog.configure(background=BG)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=f"待处理 {len(rows)} 项，勾选 {len(self.post_options.selected)} 个后处理输出。将启动独立 Fluent 会话并占用许可证，不重写原 Case。",
                  wraplength=750).pack(anchor="w", pady=(0, 10))
        solve = any(not item.post_only for item in rows)
        show_gui = tk.BooleanVar(value=solve and self.show_fluent_gui)
        msw = tk.BooleanVar(value=self.gui_driver=="msw")
        if solve:
            ttk.Checkbutton(frame,variable=show_gui,command=lambda:msw.set(False) if not show_gui.get() else None,text="本轮使用 Fluent 原生窗口（等待主窗口显示，不自动切换至后台）").pack(anchor="w")
            ttk.Checkbutton(frame,variable=msw,command=lambda:show_gui.set(True) if msw.get() else None,text="使用 MSW 软件绘图（远程桌面兼容，仍显示原生窗口）").pack(anchor="w",pady=(3,8))
        ttk.Label(frame, text=run_policy.describe(self.policy),foreground=ACCENT).pack(anchor="w")
        preview = tk.Text(frame, wrap="word", height=9, font=(FONT, 10), foreground=INK, padx=10, pady=8)
        preview.pack(fill="both", expand=True)
        for number, item in enumerate(rows, start=1):
            if item.post_only:
                preview.insert("end", f"{number}. {item.case_out.name}　仅后处理\n    {result_directory(item.case_out, item.data_out)}\n\n")
                continue
            start = f"续算 {item.row.data.name}" if item.row.data else "初始化"
            if not item.row.data and item.row.route.model.casefold() == "fgm":
                start += "、FGM Patch"
            if item.row.overwrite_data:
                start += "（覆盖原 Data）"
            elif item.row.data:
                start += "（另存新 Data）"
            elif item.stem != item.row.route.stem:
                start += "（另存版本，请单独读取新 Data）"
            preview.insert("end", f"{number}. {item.row.case.name}　{item.iterations} 步　{start}\n    Data：{item.data_out}\n\n")
        preview.configure(state="disabled")
        accepted = False
        core_count = tk.StringVar(value=str(self.default_processors))
        session_count = tk.StringVar(value=str(self.max_sessions))
        cpu_limit = available_cpus()

        def start() -> None:
            nonlocal accepted
            try:
                processors, count = parallel_limits(core_count.get(), session_count.get(), cpu_limit)
            except ValueError as exc:
                messagebox.showerror("并行设置有误", str(exc), parent=dialog)
                return
            self.processors = processors
            if (processors, count) != (self.default_processors, self.max_sessions):
                self.default_processors, self.max_sessions = processors, count
                if not self.save_preferences():
                    messagebox.showwarning("设置仅本次生效", self.notice.get(), parent=dialog)
            self.batch_show_fluent_gui = show_gui.get() or msw.get()
            self.gui_driver = "msw" if solve and msw.get() else None
            accepted = True
            dialog.destroy()

        ttk.Label(frame, text="启动后记住这两项设置。并行时每例独占一个 Fluent 会话，请确认许可证和内存充足。").pack(anchor="w", pady=(10, 0))
        controls = ttk.Frame(frame)
        controls.pack(fill="x", pady=(8, 0))
        ttk.Label(controls, text="同时运行案例数").pack(side="left")
        ttk.Spinbox(controls, from_=1, to=cpu_limit, textvariable=session_count, width=5).pack(side="left", padx=8)
        ttk.Label(controls, text="每例核数").pack(side="left")
        ttk.Entry(controls, textvariable=core_count, width=6, justify="center").pack(side="left", padx=(8, 0))
        budget_label(controls, core_count, session_count, cpu_limit).pack(side="left", padx=10)
        ttk.Button(controls, text="启动 Fluent 并运行", command=start, style="Primary.TButton").pack(side="right")
        ttk.Button(controls, text="取消", command=dialog.destroy).pack(side="right", padx=(0, 6))
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        self.root.wait_window(dialog)
        return accepted

    def make_job(self, item: ReadyRow, *, parallel=False) -> BatchJob:
        row = item.row
        if row.resume_stamp and (not row.data or [file_stamp(row.case), file_stamp(row.data)] != row.resume_stamp):
            raise ValueError(f"续算前文件有变动，请重新核对 {row.case.name}")
        slot = None if parallel else item.slot
        if item.post_only:
            return BatchJob(item.case_out, item.data_out, 0, item.data_out.parent, item.stem,
                            "", post_only=True, pdf_table=row.pdf_table, slot=slot)
        return BatchJob(row.case, row.data, item.iterations, item.data_out.parent, item.stem,
                        row.model, pdf_table=row.pdf_table, outputs=self.report_options(row), slot=slot,
                        checkpoint_every=self.checkpoint_every, policy=dict(self.policy),
                        overwrite_stamp=row.resume_stamp if row.overwrite_data else None)

    def verify_native(self, cortex_pid, host_pid, report):
        window = WindowsFluentWindow(cortex_pid, host_pid)
        waiting = NativeWait(window, preferences_dir(), self.gui_driver)
        waiting.run(lambda text: report(-1, "info", text),
                    lambda req: self.events.put((-1, "native_wait", req)))
        return window

    def fill_sessions(self):
        """Only Tk admits queued jobs. Keep ready indices stable across removals."""
        for index, item in enumerate(self.ready):
            if len(self.active_cases) >= self.max_sessions or self.parallel_errors or any(
                    active.row.state == "error" for active in self.active_cases.values()):
                break
            if not item.slot.claim():
                continue
            self.active_cases[id(item.row)] = item
            item.row.state = "post_running" if item.post_only else "running"
            item.row.message = f"正在启动独立 Fluent，每例 {self.processors} 核。"
            try:
                item.control = IterationControl(get_context("spawn"))
                threading.Thread(target=self.monitor_case, args=(index, item),
                                 name=f"fluent-monitor-{index + 1}").start()
            except Exception as exc:
                self.events.put((index, "error", str(exc)))
                self.events.put((index, "case_exit", "error"))
                break
        self.render()

    def monitor_case(self, index, item):
        def report(i, status, message):
            self.events.put((i, status, message))

        def verify(cortex_pid, host_pid):
            window = self.verify_native(cortex_pid, host_pid, report)
            report(index, "case_window", window)

        result = "error"
        try:
            from parallel_batch import ParallelJob, run_gui_case
            job = ParallelJob(self.make_job(item, parallel=True), self.processors, self.post_options)
            mode = "gui" if self.batch_show_fluent_gui and not item.post_only else None
            result = run_gui_case(index, job, report, control=item.control, ui_mode=mode,
                                  fluent_path=self.fluent_path, gui_driver=self.gui_driver, verify_window=verify)
        except Exception as exc:
            report(index, "error", str(exc) or type(exc).__name__)
        finally:
            report(index, "case_exit", result)

    def case_exited(self, item, result):
        self.active_cases.pop(id(item.row))
        item.control = item.window = None
        if result == "error" and not run_policy.isolated(self.policy,item.row.message):
            self.parallel_errors.append(f"{item.row.case.name}：{item.row.message}")
        self.fill_sessions()
        if self.active_cases:
            if self.parallel_errors:
                self.notice.set("有案例失败，已停止启动新任务。其余已启动的案例继续运行。")
            return
        if self.parallel_errors:
            self.events.put((-1, "batch_error", "\n".join(self.parallel_errors)))
        else:
            failed = sum(x.row.state=="error" for x in self.ready)
            self.events.put((-1, "batch_done", f"独立会话批次结束，失败 {failed} 项，请查看各行状态与保存路径。"))

    def run_worker(self, rows: list[ReadyRow]) -> None:
        artifacts = set()
        self.native_window = None

        def on_solver_started(solver, mode):
            self.native_window = None
            if os.name != "nt" or mode != "gui":
                return
            props = solver.connection_properties
            self.native_window = self.verify_native(props.cortex_pid, getattr(props, "fluent_host_pid", None), report)
            report(-1, "info", "已检测到 Fluent 原生窗口。可点「显示 Fluent 窗口」查看。")
        def report(index: int, status: str, message: str) -> None:
            if status=="artifact_warning":
                artifacts.add(index)
            self.events.put((index, status, message))

        try:
            from solver_batch import run_batch

            jobs = [self.make_job(item) for item in rows]
            mode = "gui" if self.batch_show_fluent_gui and any(not job.post_only for job in jobs) else None
            if self.post_options.selected:
                warned = set()
                completed = 0

                def post_report(index, status, message):
                    if status == "post_warning":
                        warned.add(index)
                    report(index, status, message)

                def after_save(index, solver, case, data, transcript):
                    nonlocal completed
                    post_report(index, "post_running", f"后处理 {case.name}")

                    def module_report(_key, _status, message):
                        post_report(index, "post_running", message)

                    folder, succeeded, failed = process_saved_case(
                        solver, case, data, self.post_options, transcript, module_report)
                    message = f"生成 {succeeded} 项，待检查 {failed} 项\n{folder}"
                    post_report(index, "post_warning" if failed else "post_saved", message)
                    completed += not failed

                stopped = run_batch(jobs, post_report, processors=self.processors, fluent_path=self.fluent_path,
                                    ui_mode=mode, gui_driver=self.gui_driver, after_save=after_save, control=self.iteration_control,
                                    on_solver_started=on_solver_started)
                suffix = f"后处理成功 {completed} 项，待检查 {len(warned)} 项。"
            else:
                stopped = run_batch(jobs, report, processors=self.processors, fluent_path=self.fluent_path,
                                    ui_mode=mode, gui_driver=self.gui_driver, control=self.iteration_control, on_solver_started=on_solver_started)
                suffix = ""
        except Exception as error:
            self.native_window = None
            report(-1, "batch_error", str(error) or type(error).__name__)
        else:
            self.native_window = None
            if stopped:
                report(-1, "batch_stopped", "已停止本轮，后续和追加的 Case 均未启动。选中已停止行可查看保存路径。")
                return
            report(-1, "batch_done", f"批次结束。{suffix or '未重写原 Case。'}" +
                   (f" {len(artifacts)} 项有附加输出警告，请查看结果清单。" if artifacts else ""))

    def handle_events(self) -> None:
        try:
            while True:
                index, status, message = self.events.get_nowait()
                if status == "checked":
                    row, data, result = message
                    if id(row) not in self.locked_rows and data == (row.saved_data or row.data or row.case.with_name(row.case.name[:-7]+".dat.h5")):
                        row.quality = result
                        self.notice.set(row.case.name + " · " + quality_summary(result))
                        self.render()
                    continue
                if status == "checkpoint":
                    self.ready[index].row.checkpoint = json.loads(message)
                    workbench.snapshot(self)
                    continue
                if status == "quality":
                    message = json.loads(message)
                    row = self.ready[index].row
                    if row.quality and "residual" in row.quality and "residual" not in message:
                        message["residual"] = row.quality["residual"]
                    row.quality = message
                    self.render()
                    continue
                if status=="native_wait":
                    try:
                        message.dialog(self.root)
                    except Exception as exc:
                        message.log("等待对话框异常 "+str(exc))
                        message.cancel.set()
                    continue
                if index >= 0:
                    item = self.ready[index]
                    if status == "case_window":
                        item.window = message
                        self.update_iteration_buttons()
                        continue
                    if status == "case_exit":
                        self.case_exited(item, message)
                        continue
                    item.row.message = message
                    if status == "progress":
                        if item.row.state == "running":
                            position = next(i for i, row in enumerate(self.rows) if row is item.row)
                            self.tree.set(str(position), "state", self.progress_text(message))
                            if not self.independent or self.selected_index() == position:
                                self.notice.set(f"{item.row.case.name} · {message}")
                            self.update_iteration_buttons()
                            continue
                        status = "running"
                    if status in {"running", "paused", "stopped", "partial_saved", "saved", "error", "post_running", "post_saved", "post_warning"}:
                        item.row.state = status
                    if status == "artifact_warning":
                        item.row.state = "post_warning"
                    if status == "saved":
                        item.row.checkpoint = None
                        item.row.saved_data = item.data_out
                        item.row.overwrite_data = False
                        item.row.resume_stamp = None
                        try:
                            item.row.saved_stamp = [file_stamp(item.case_out),file_stamp(item.data_out)]
                            self.completion_log.record(item.case_out, item.data_out, item.signature)
                        except OSError as error:
                            item.row.message += f"（结果已落盘，批跑记录写入失败：{error}）"
                if status == "batch_done" and self.next_wave:
                    ready, self.next_wave = self.next_wave, []
                    self.ready = ready
                    self.notice.set(f"{message} 开始处理已确认追加的 {len(ready)} 项。")
                    self.render()
                    threading.Thread(target=self.run_worker, args=(ready,), name="fluent-batch").start()
                    continue
                if status in {"batch_done", "batch_error", "batch_stopped"}:
                    if status != "batch_done":
                        reason = "用户已停止，本项还未启动。" if status == "batch_stopped" else "前一项失败，本项还未启动。"
                        for item in self.next_wave:
                            item.row.state = "unstarted"
                            item.row.message = reason
                        for item in self.ready:
                            if item.row.state in {"", "queued"}:
                                item.row.state = "unstarted"
                                item.row.message = reason
                    self.next_wave = []
                    self.locked_rows.clear()
                    self.running = False
                if index >= 0 and self.independent:
                    message = f"{self.ready[index].row.case.name} · {message}"
                self.notice.set(message)
                self.render()
                if status == "batch_error":
                    messagebox.showerror("批跑已停止", message, parent=self.root)
        except queue.Empty:
            pass
        self.root.after(120, self.handle_events)

    def close(self) -> None:
        if self.running or self.tracing:
            messagebox.showinfo("批跑中", "请等当前批次结束后再关闭窗口。", parent=self.root)
            return
        workbench.snapshot(self)
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    BatchWindow(root, CompletionLog(preferences_dir() / "completed"))
    root.mainloop()


if __name__ == "__main__":
    main()
