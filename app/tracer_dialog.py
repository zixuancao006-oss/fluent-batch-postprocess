"""Choose existing solutions explicitly. The worker never calls Tk."""

from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from portable import open_folder


def open_tracer(app):
    if app.running or app.tracing:
        return
    from tracer import batch, prepare, scan, validate, index_tables, table_files

    win = tk.Toplevel(app.root)
    win.title("二次风示踪 · 已算燃烧场")
    win.transient(app.root)
    win.grab_set()
    win.geometry(f"{min(1100, win.winfo_screenwidth() - 60)}x{min(730, win.winfo_screenheight() - 100)}")
    base = ttk.Frame(win, padding=14)
    base.pack(fill="both", expand=True)
    base.columnconfigure(1, weight=1)
    base.rowconfigure(6, weight=1)
    ttk.Label(
        base, text="选择已稳定的燃烧结果。Ctrl / Shift 多选，同一 Case 只选一版。独立计算 UDS 后自动出图。"
    ).grid(row=0, columnspan=4, sticky="w", pady=(0, 10))
    roots = [r.case.parent for r in app.rows]
    start = roots[0] if roots else Path.home()
    src = tk.StringVar(value=str(start) if roots else "")
    tables = tk.StringVar()
    dest = tk.StringVar(value=str((app.output_root or start) / "Tracer_Results"))

    def browse(var):
        path = filedialog.askdirectory(parent=win, initialdir=var.get() or None)
        if path:
            var.set(path)
            if var is src:
                dest.set(str(Path(path) / "Tracer_Results"))

    for k, (text, var) in enumerate(
        [("案例根目录", src), ("PDF 表目录（可选）", tables), ("输出目录", dest)], 1
    ):
        ttk.Label(base, text=text).grid(row=k, column=0, sticky="w")
        ttk.Entry(base, textvariable=var).grid(row=k, column=1, sticky="ew", padx=8, pady=3)
        ttk.Button(base, text="选择…", command=lambda v=var: browse(v)).grid(row=k, column=2)
    bar = ttk.Frame(base)
    bar.grid(row=4, columnspan=3, sticky="ew", pady=5)
    fields = []
    for label, value, width in [
        ("核数", app.default_processors, 4),
        ("中心半径", 12, 4),
        ("截面半径", 24, 4),
        ("孔心 z（空为自动）", "", 5),
        ("孔后距离 mm", "3 7 10 20 32 42", 20),
    ]:
        ttk.Label(bar, text=label).pack(side="left")
        var = tk.StringVar(value=value)
        fields.append(var)
        ttk.Entry(bar, width=width, textvariable=var).pack(side="left", padx=(4, 10))
    tools = ttk.Frame(base)
    tools.grid(row=5, columnspan=3, sticky="ew", pady=5)
    tree = ttk.Treeview(
        base, columns=("state", "step", "p", "beta", "name", "info"), show="headings", height=8
    )
    for key, title, width in zip(
        tree["columns"],
        ("状态", "燃烧步", "压力 Pa", "分流 %", "Data", "路径或原因"),
        (75, 70, 76, 65, 280, 330),
    ):
        tree.heading(key, text=title)
        tree.column(key, width=width, minwidth=50)
    tree.grid(row=6, column=0, columnspan=3, sticky="nsew")
    sc = ttk.Scrollbar(base, command=tree.yview)
    sc.grid(row=6, column=3, sticky="ns")
    tree.configure(yscrollcommand=sc.set)
    detail = tk.StringVar()
    ttk.Label(base, textvariable=detail, wraplength=820).grid(row=7, columnspan=3, sticky="w")
    log = tk.Text(base, height=6, wrap="word", state="disabled")
    log.grid(row=8, columnspan=3, sticky="ew", pady=5)
    actions = ttk.Frame(base)
    actions.grid(row=9, columnspan=3, sticky="ew")
    rows = []
    events = queue.Queue()
    stop = threading.Event()
    results = []
    buttons = []

    def clear_scan(*args):
        if not app.tracing and rows:
            rows.clear()
            tree.delete(*tree.get_children())
            detail.set("路径已修改，请重新扫描")

    src.trace_add("write", clear_scan)
    tables.trace_add("write", clear_scan)

    def note(text):
        log.configure(state="normal")
        log.insert("end", str(text) + "\n")
        log.see("end")
        log.configure(state="disabled")

    def selected(event=None):
        ids = tree.selection()
        if ids:
            row = rows[int(ids[0])]
            detail.set(f"选中 {len(ids)} 项   {row.get('note') or row['data']}")

    tree.bind("<<TreeviewSelect>>", selected)

    def refresh(mode):
        if app.tracing:
            return
        try:
            idx = index_tables(table_files(tables.get())) if tables.get().strip() else None
            if mode == "scan":
                if not src.get().strip():
                    raise ValueError("请先选择案例根目录")
                result = scan(src.get(), idx)
            else:
                result = []
                for row in app.rows:
                    item, state, _ = app.inspect_row(row)
                    data = row.saved_data or (
                        item.data_out if item and state == "已保存" else row.data if row.post_only else None
                    )
                    if data is None and row.post_only:
                        data = row.case.with_name(row.case.name[:-7] + ".dat.h5")
                    if data is None:
                        continue
                    try:
                        result.append(prepare(row.case, data, pdf=row.pdf_table, tables=idx))
                    except Exception as exc:
                        result.append(
                            dict(status="待核对", case=str(row.case), data=str(data), note=str(exc))
                        )
            tree.delete(*tree.get_children())
            rows[:] = result
            for k, r in enumerate(rows):
                tree.insert(
                    "",
                    "end",
                    iid=str(k),
                    values=(
                        r["status"],
                        r.get("step", "—"),
                        r.get("P", "—"),
                        r.get("beta", "—"),
                        Path(r["data"]).name,
                        r.get("note") or r["data"],
                    ),
                )
            note(f"已列出 {len(rows)} 项，请核对路径与保存步。修改表目录后重新扫描。")
        except Exception as exc:
            messagebox.showerror("筛选失败", str(exc), parent=win)

    def poll():
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == "log":
                    note(value)
                else:
                    app.tracing = False
                    app.selection_changed()
                    for button in buttons:
                        button.state(["!disabled"])
                    halt.state(["disabled"])
                    if kind == "error":
                        note(value)
                        messagebox.showerror("示踪停止", value, parent=win)
                    else:
                        results.append(value)
                        note("已结束，打开结果目录查看 index.html 和 comparison.csv")
                    return
        except queue.Empty:
            win.after(150, poll)

    def start_batch():
        if app.running or app.tracing:
            return
        try:
            plan = [rows[int(i)] for i in tree.selection()]
            cpu, core, radius, hole, offsets = [v.get().strip() for v in fields]
            params = dict(
                core=float(core),
                radius=float(radius),
                hole=float(hole) if hole else None,
                offsets=[float(x) for x in offsets.replace(",", " ").replace("，", " ").split()],
            )
            validate(plan, int(cpu), **params)
            if not dest.get().strip():
                raise ValueError("请指定输出目录")
            folder = Path(dest.get())
        except (OSError, ValueError) as exc:
            messagebox.showwarning("请检查", str(exc), parent=win)
            return
        if not messagebox.askyesno(
            "启动独立 Fluent",
            f"共 {len(plan)} 组，依次使用 {cpu} 核和 Fluent 许可。请确认基场稳定、配表正确。保留原始解。",
            parent=win,
        ):
            return
        stop.clear()
        app.tracing = True
        app.selection_changed()
        for button in buttons:
            button.state(["disabled"])
        halt.state(["!disabled"])

        def run():
            try:
                saved = batch(
                    plan,
                    folder,
                    int(cpu),
                    app.fluent_path,
                    **params,
                    log=lambda text: events.put(("log", text)),
                    stop=stop.is_set,
                )
                events.put(("done", saved))
            except Exception as exc:
                events.put(("error", str(exc) or type(exc).__name__))

        threading.Thread(target=run, name="tracer").start()
        poll()

    for mode, label in [("scan", "扫描目录"), ("queue", "读取主队列结果")]:
        b = ttk.Button(tools, text=label, command=lambda m=mode: refresh(m))
        b.pack(side="left", padx=4)
        buttons.append(b)
    ttk.Label(tools, text="仅支持 2024 R2 单流体区 3D 双精度稳态 FGM，沿 +z 轴").pack(side="left", padx=8)
    launch = ttk.Button(actions, text="开始示踪与出图", style="Primary.TButton", command=start_batch)
    launch.pack(side="right")
    buttons.append(launch)
    halt = ttk.Button(
        actions,
        text="本项结束后停止",
        state="disabled",
        command=lambda: (stop.set(), note("将在本项完成后停止")),
    )
    halt.pack(side="right", padx=6)

    def open_results():
        folder = results[-1] if results else Path(dest.get())
        if folder.is_dir():
            open_folder(folder)

    ttk.Button(actions, text="打开结果目录", command=open_results).pack(side="left")
    win.protocol("WM_DELETE_WINDOW", lambda: note("计算中，请等本项结束") if app.tracing else win.destroy())
    if app.rows:
        refresh("queue")
