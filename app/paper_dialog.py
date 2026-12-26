"""Paper analysis window. No calls to a solver or changes to the batch settings."""

from pathlib import Path
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox


def open_paper(app):
    if app.running:
        return
    try:
        from paper_batch import batch, discover, DEFAULTS, PROJECT
    except Exception as e:
        messagebox.showerror("论文后处理", str(e), parent=app.root)
        return
    win = tk.Toplevel(app.root)
    win.title("论文后处理  ·  柴油暖风机 FGM")
    win.transient(app.root)
    win.grab_set()
    win.geometry(f"860x{min(770, win.winfo_screenheight() - 80)}")
    win.minsize(760, 590)
    area = ttk.Frame(win, padding=16)
    area.pack(fill="both", expand=True)
    area.columnconfigure(0, weight=1)
    area.rowconfigure(5, weight=1)
    use_queue = tk.BooleanVar(win, value=bool(app.rows))
    src = tk.StringVar(win, value=str(PROJECT) if PROJECT.is_dir() else "")
    dest = tk.StringVar(win, value=str(Path.home() / "Documents" / "Fluent论文后处理"))
    exe = tk.StringVar(win, value=DEFAULTS["exe"])
    mode = tk.StringVar(win, value=DEFAULTS["mode"])
    levels = tk.StringVar(win, value=", ".join(map(str, DEFAULTS["levels"])))
    window = tk.StringVar(win, value="200")
    toggles = {k: tk.BooleanVar(win, value=DEFAULTS[k]) for k in ("sections", "axis", "experiment")}
    fields = {k: tk.BooleanVar(win, value=k in DEFAULTS["fields"]) for k in ("T", "W", "Z", "C", "Source")}
    running = False
    cancel = threading.Event()
    events = queue.Queue()
    last = None
    options = ttk.LabelFrame(area, text=" 已保存的 Case / Data　 ·　 只读，不启动 Fluent ", padding=10)
    options.grid(row=0, column=0, sticky="ew")
    options.columnconfigure(1, weight=1)
    radio = ttk.Frame(options)
    radio.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
    ttk.Radiobutton(
        radio,
        text=f"当前队列（{len(app.rows)} 项）",
        value=True,
        variable=use_queue,
        state="normal" if app.rows else "disabled",
    ).pack(side="left")
    ttk.Radiobutton(radio, text="扫描目录及子目录", value=False, variable=use_queue).pack(
        side="left", padx=16
    )

    def browse(var):
        initial = Path(var.get())
        if initial.is_file() or not initial.exists():
            initial = initial.parent
        if var is exe:
            path = filedialog.askopenfilename(
                parent=win, initialdir=initial, filetypes=[("Tecplot 360", "tec360*")]
            )
        else:
            path = filedialog.askdirectory(parent=win, initialdir=initial)
        if path:
            var.set(path)
            if var is src:
                use_queue.set(False)

    def location(frame, i, label, var):
        ttk.Label(frame, text=label, width=13).grid(row=i, column=0, sticky="w")
        ttk.Entry(frame, textvariable=var).grid(row=i, column=1, sticky="ew", pady=3)
        ttk.Button(frame, text="浏览…", command=lambda: browse(var)).grid(row=i, column=2, padx=(8, 0))

    location(options, 1, "扫描目录", src)
    location(options, 2, "结果保存到", dest)
    calc = ttk.LabelFrame(
        area, text=" 论文指标　 ·　 默认提取守恒、监测、出口、玻璃外壁、分孔数据 ", padding=10
    )
    calc.grid(row=1, column=0, sticky="ew", pady=8)
    calc.columnconfigure(3, weight=1)
    ttk.Label(calc, text="统计窗口 / 步").grid(row=0, column=0)
    ttk.Entry(calc, width=7, textvariable=window).grid(row=0, column=1, padx=8)
    ttk.Label(calc, text="截面 z / mm").grid(row=0, column=2)
    ttk.Entry(calc, textvariable=levels).grid(row=0, column=3, sticky="ew", padx=(8, 0))
    check = ttk.Frame(calc)
    check.grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))
    for k, label in [
        ("axis", "中心轴温度"),
        ("sections", "截面、周向与孔排附近加密采样"),
        ("experiment", "常压历史实验对照"),
    ]:
        ttk.Checkbutton(check, text=label, variable=toggles[k]).pack(side="left", padx=(0, 16))
    tp = ttk.LabelFrame(area, text=" 云图与示踪数据 ", padding=10)
    tp.grid(row=2, column=0, sticky="ew")
    tp.columnconfigure(1, weight=1)
    actions = ttk.Frame(tp)
    actions.grid(row=0, column=0, columnspan=3, sticky="w")
    for k, label in [
        ("native", "直接出图（免 Tecplot）"),
        ("render", "Tecplot 出图 + 宏"),
        ("prepare", "只生成数据与宏"),
        ("none", "只算指标"),
    ]:
        ttk.Radiobutton(actions, text=label, variable=mode, value=k).pack(side="left", padx=(0, 14))
    location(tp, 1, "tec360.exe", exe)
    trace=tk.StringVar(win)
    location(tp, 3, "示踪目录（可选）", trace)
    layers = ttk.Frame(tp)
    layers.grid(row=2, column=0, columnspan=3, sticky="w")
    for k, label in zip(fields, ["静温", "轴向速度", "混合分数", "进展变量", "进展源项"]):
        ttk.Checkbutton(layers, text=label, variable=fields[k]).pack(side="left", padx=(0, 14))
    ttk.Label(
        area,
        text="每批导出 Excel 和交互对比页。直接出图无需 Tecplot，缺少配套报告时留空。",
        style="Muted.TLabel",
    ).grid(row=3, column=0, sticky="w", pady=7)
    bar = ttk.Progressbar(area, mode="indeterminate")
    bar.grid(row=4, column=0, sticky="ew")
    logs = tk.Text(
        area,
        height=5,
        wrap="word",
        font=("Microsoft YaHei UI", 9),
        background="#f8fafb",
        relief="flat",
        state="disabled",
    )
    logs.grid(row=5, column=0, sticky="nsew", pady=6)

    def write(text):
        logs.configure(state="normal")
        logs.insert("end", text + "\n")
        logs.see("end")
        logs.configure(state="disabled")

    def queued():
        result = []
        for row in app.rows:
            if row.saved_data:
                result.append((row.case, row.saved_data))
                continue
            ready, _, _ = app.inspect_row(row)
            if not row.post_only and ready and ready.data_out.exists() and ready.case_out.exists():
                result.append((ready.case_out, ready.data_out))
            elif (
                not row.post_only
                and row.route.folder
                and (row.iterations or app.default_iterations.get().strip())
            ):
                count = row.iterations or app.default_iterations.get().strip()
                target = row.route.folder / f"{row.route.stem}-iter{count}.dat.h5"
                target_case = target.with_name(target.name[:-7] + ".cas.h5")
                result.append(
                    (target_case if target_case.exists() else row.case, target if target.exists() else None)
                )
            else:
                result.append((row.case, row.data if row.post_only else None))
        return result

    def poll():
        nonlocal running, last
        while not events.empty():
            k, value = events.get_nowait()
            if k == "log":
                write(value)
            else:
                running = False
                bar.stop()
                go.configure(state="normal")
                stop.configure(state="disabled")
                if k == "done":
                    last = value
                    view.configure(state="normal")
                    show.configure(state="normal")
                    write("批次已结束。请查看报告和逐组提示。")
                else:
                    write("错误　" + value)
                    messagebox.showerror("论文后处理", value, parent=win)
        if running:
            win.after(160, poll)

    def start():
        nonlocal running
        if running:
            return
        try:
            conf = dict(
                DEFAULTS,
                mode=mode.get(),trace_root=trace.get().strip(),
                exe=exe.get().strip().strip('"'),
                window=int(window.get()),
                levels=[float(v) for v in levels.get().replace("，", ",").split(",") if v.strip()],
                fields=[k for k, v in fields.items() if v.get()],
                **{k: v.get() for k, v in toggles.items()},
            )
            root = Path(src.get().strip().strip('"'))
            folder = Path(dest.get().strip().strip('"'))
            if not folder.is_absolute() or (
                not use_queue.get() and (not root.is_absolute() or not root.is_dir())
            ):
                raise ValueError("请检查扫描目录和输出目录")
            items = queued() if use_queue.get() else None
        except Exception as exc:
            messagebox.showerror("参数检查", str(exc), parent=win)
            return

        def work():
            try:
                out = batch(
                    items if items is not None else discover(root),
                    folder,
                    conf,
                    lambda s: events.put(("log", s)),
                    cancel.is_set,
                )
                events.put(("done", out))
            except Exception as e:
                events.put(("err", str(e)))

        running = True
        go.configure(state="disabled")
        stop.configure(state="normal")
        view.configure(state="disabled")
        show.configure(state="disabled")
        cancel.clear()
        bar.start()
        threading.Thread(target=work, daemon=False).start()
        poll()

    def close():
        if running:
            write("请等本工况完成，或点击“本组后停止”。")
            return
        win.destroy()

    bottom = ttk.Frame(area)
    bottom.grid(row=6, column=0, sticky="ew")
    ttk.Button(
        bottom, text="方法说明", command=lambda: messagebox.showinfo("论文后处理", "选中主队列或扫描目录，指定保存路径后开始。每次生成独立报告。\n直接出图无需 Tecplot。可选示踪目录应包含配套的 source.json 和 sections.csv。\n打开 compare.html 选择基准和指标，study.xlsx 汇总各表。",parent=win)
    ).pack(side="left")
    show = ttk.Button(bottom, text="结果目录", command=lambda: os.startfile(last), state="disabled")
    show.pack(side="left", padx=8)
    view = ttk.Button(
        bottom, text="查看报告", command=lambda: os.startfile(last / "index.html"), state="disabled"
    )
    view.pack(side="left")
    go = ttk.Button(bottom, text="开始论文后处理", style="Primary.TButton", command=start)
    go.pack(side="right")
    stop = ttk.Button(bottom, text="本组后停止", command=cancel.set, state="disabled")
    stop.pack(side="right", padx=8)
    win.protocol("WM_DELETE_WINDOW", close)
    write("队列优先读取已完成的输出。目录扫描按 Data 内部步数选取最新解，同步数不同文件会提示检查。")
    return win
