"""Selection dialog for batch postprocessing outputs."""

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from postprocess_batch import PostOptions
from postprocess_engine import MODULES


FGM_PRESET = {"wall_csv", "wall_plot", "outlet_csv", "outlet_plot", "centerline_csv", "centerline_plot"}
REFERENCES = Path(__file__).resolve().parent / "references"


def _checkbox_image(parent: tk.Tk, *, selected: bool, disabled: bool) -> tk.PhotoImage:
    size = max(16, round(parent.winfo_fpixels("13p")))
    image = tk.PhotoImage(master=parent, width=size + 5, height=size)
    accent = "#8399aa" if disabled else "#087c73"
    outline = accent if selected else ("#a4b2be" if disabled else "#667f93")
    fill = accent if selected else "#ffffff"
    image.put(outline, to=(1, 1, size - 1, size - 1))
    image.put(fill, to=(2, 2, size - 2, size - 2))
    if selected:
        points = [(round(x * size), round(y * size)) for x, y in ((0.27, 0.51), (0.43, 0.69), (0.73, 0.32))]
        stroke = max(2, round(size / 8))
        for (start_x, start_y), (end_x, end_y) in zip(points, points[1:]):
            steps = max(abs(end_x - start_x), abs(end_y - start_y))
            for step in range(steps + 1):
                ratio = step / steps
                x = round(start_x + (end_x - start_x) * ratio) - stroke // 2
                y = round(start_y + (end_y - start_y) * ratio) - stroke // 2
                image.put("#ffffff", to=(x, y, x + stroke, y + stroke))
    return image


def configure_checkboxes(parent: tk.Tk) -> None:
    """Use the same tick for all checkbuttons instead of clam's selected X."""
    style = ttk.Style(parent)
    element = "BatchTick.indicator"
    if element in style.element_names():
        return

    empty = _checkbox_image(parent, selected=False, disabled=False)
    ticked = _checkbox_image(parent, selected=True, disabled=False)
    empty_disabled = _checkbox_image(parent, selected=False, disabled=True)
    ticked_disabled = _checkbox_image(parent, selected=True, disabled=True)
    # Tk style elements refer to image names, so keep the images for the main window's lifetime.
    parent._batch_checkbox_images = (empty, ticked, empty_disabled, ticked_disabled)
    style.element_create(element, "image", empty, ("disabled", "selected", ticked_disabled),
                         ("disabled", empty_disabled), ("selected", ticked))
    style.layout("TCheckbutton", [
        ("Checkbutton.padding", {"sticky": "nswe", "children": [
            (element, {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ])


def choose_post_options(parent: tk.Tk, current: PostOptions) -> PostOptions | None:
    configure_checkboxes(parent)
    dialog = tk.Toplevel(parent)
    dialog.title("后处理模块")
    dialog.transient(parent)
    width = min(910, parent.winfo_screenwidth() - 40)
    height = min(665, parent.winfo_screenheight() - 75)
    dialog.geometry(f"{width}x{height}")
    dialog.grab_set()
    body = ttk.Frame(dialog, padding=(20, 16))
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="每个算例保存后生成", style="DialogTitle.TLabel").pack(anchor="w")

    selected = {module.key: tk.BooleanVar(dialog, value=module.key in current.selected) for module in MODULES}
    toolbar = ttk.Frame(body)
    toolbar.pack(fill="x", pady=(9, 9))

    def select(keys) -> None:
        for key, variable in selected.items():
            variable.set(key in keys)

    ttk.Button(toolbar, text="FGM 常用", command=lambda: select(FGM_PRESET)).pack(side="left")
    ttk.Button(toolbar, text="清空选择", command=lambda: select(())).pack(side="left", padx=8)
    ttk.Label(toolbar, text="可单独勾选数据或图片", style="Muted.TLabel").pack(side="right")

    notebook = ttk.Notebook(body)
    notebook.pack(fill="both", expand=True)
    tab_frames = {}
    for category, title in (("data", "数据表"), ("figure", "图片")):
        tab = ttk.Frame(notebook, padding=(12, 6), style="Card.TFrame")
        notebook.add(tab, text=title)
        tab_frames[category] = tab
    for module in MODULES:
        tab = tab_frames[module.category]
        line = ttk.Frame(tab, style="Card.TFrame")
        line.pack(fill="x", pady=(1, 1))
        ttk.Checkbutton(line, text=module.title, variable=selected[module.key], width=27,
                        style="Module.TCheckbutton").pack(side="left", anchor="n")
        ttk.Label(line, text=module.description, wraplength=max(355, width - 310),
                  justify="left", style="CardMuted.TLabel").pack(side="left", anchor="w", pady=2)

    geometry = ttk.Frame(notebook, padding=(14, 12), style="Card.TFrame")
    geometry.columnconfigure(1, weight=1)
    notebook.add(geometry, text="取数位置")
    wall_name = tk.StringVar(dialog, current.wall_name)
    wall_zone = tk.StringVar(dialog, "" if current.wall_zone is None else str(current.wall_zone))
    outlet_name = tk.StringVar(dialog, current.outlet_name)
    for i, (label, variable) in enumerate((
        ("外壁面名称", wall_name), ("外壁 Zone ID（可留空）", wall_zone), ("出口面名称", outlet_name),
    )):
        ttk.Label(geometry, text=label, style="Card.TLabel").grid(row=i, column=0, sticky="w", padx=(0, 12), pady=5)
        ttk.Entry(geometry, textvariable=variable).grid(row=i, column=1, sticky="ew", pady=5)
    ttk.Label(geometry, text="仅在换区域命名时填写。外壁取 x=0 截面，中轴取 x=y=0 的 z=35–270 mm。",
              wraplength=max(350, width - 110), style="CardMuted.TLabel").grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))

    refs = ttk.LabelFrame(body, text="实验参考（适用同一工况时选择）", padding=(10, 5))
    refs.pack(fill="x", pady=(10, 0))
    refs.columnconfigure(1, weight=1)
    wall = tk.StringVar(dialog, value=str(current.wall_reference or ""))
    outlet = tk.StringVar(dialog, value=str(current.outlet_reference or ""))

    def browse(variable: tk.StringVar, filetype: tuple[str, str]) -> None:
        name = filedialog.askopenfilename(parent=dialog, filetypes=[filetype])
        if name:
            variable.set(name)

    for i, (label, variable, filetype) in enumerate((
        ("外壁温度", wall, ("外壁实验 CSV", "*.csv")),
        ("出口区间", outlet, ("出口参考 JSON", "*.json")),
    )):
        ttk.Label(refs, text=label).grid(row=i, column=0, sticky="w", padx=(0, 8), pady=2)
        ttk.Entry(refs, textvariable=variable).grid(row=i, column=1, sticky="ew", pady=2)
        ttk.Button(refs, text="选择…", command=lambda v=variable, t=filetype: browse(v, t)).grid(row=i, column=2, padx=(6, 0))

    def use_included() -> None:
        paths = (REFERENCES / "experiment_wall.csv", REFERENCES / "experiment_outlet.json")
        if not all(path.is_file() for path in paths):
            messagebox.showwarning("未附实验参考", "源码存档不含实验数据，请分别选择自己的 CSV 和 JSON。", parent=dialog)
            return
        wall.set(str(paths[0]))
        outlet.set(str(paths[1]))

    ttk.Button(refs, text="载入原后处理的实验参考", command=use_included).grid(row=0, column=3, rowspan=2, padx=(8, 0))
    result = None

    def apply() -> None:
        nonlocal result
        keys = frozenset(key for key, choice in selected.items() if choice.get())
        wall_path, outlet_path = (Path(v.get().strip()) if v.get().strip() else None for v in (wall, outlet))
        if "comparison_plot" in keys and (wall_path is None or outlet_path is None):
            messagebox.showwarning("请选择实验参考", "实验对比总图需要外壁温度 CSV 和出口区间 JSON。", parent=dialog)
            return
        for path in (wall_path, outlet_path):
            if path is not None and not path.is_file():
                messagebox.showwarning("找不到实验参考", str(path), parent=dialog)
                return
        zone = wall_zone.get().strip()
        if not wall_name.get().strip() or not outlet_name.get().strip() or (zone and not zone.isdecimal()):
            messagebox.showwarning("取数位置有误", "请填写外壁面、出口面名称。Zone ID 可留空或填写整数。", parent=dialog)
            return
        result = PostOptions(keys, wall_path, outlet_path, wall_name.get().strip(),
                             int(zone) if zone else None, outlet_name.get().strip())
        dialog.destroy()

    commands = ttk.Frame(body)
    commands.pack(fill="x", pady=(12, 0))
    ttk.Button(commands, text="应用", command=apply, style="Primary.TButton").pack(side="right")
    ttk.Button(commands, text="取消", command=dialog.destroy).pack(side="right", padx=(0, 8))
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    parent.wait_window(dialog)
    return result
