"""Choose and store the source and archive locations of one GUI installation."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from queue_paths import ArchiveRoots, default_archive_roots


@dataclass(frozen=True)
class ArchiveSettings:
    roots: ArchiveRoots
    case_input: Path | None = None


def config_path(package: Path, state_directory: Path) -> Path:
    package_id = hashlib.sha256(os.path.normcase(str(package.resolve())).encode("utf-8")).hexdigest()[:16]
    return state_directory / "installs" / package_id / "directories.json"


def _absolute_path(value, label: str, *, optional: bool = False) -> Path | None:
    if not isinstance(value, str):
        raise ValueError(f"{label}需要填写目录路径。")
    text = value.strip().strip('"').strip()
    if not text and optional:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{label}需要填写绝对路径，例如 D:\\Fluent\\cases。")
    return path


def _settings(values: dict) -> ArchiveSettings:
    ordinary = _absolute_path(values.get("ordinary"), "普通算例归档目录")
    secondary = _absolute_path(values.get("secondary"), "二次风算例归档目录")
    case_input = _absolute_path(values.get("case_input", ""), "默认 Case 输入目录", optional=True)
    return ArchiveSettings(ArchiveRoots(ordinary, secondary), case_input)


def load_settings(path: Path) -> ArchiveSettings:
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ArchiveSettings(default_archive_roots())
    if not isinstance(values, dict):
        raise ValueError("目录配置格式有误。")
    return _settings(values)


def save_settings(path: Path, settings: ArchiveSettings) -> None:
    values = {"ordinary": str(settings.roots.ordinary), "secondary": str(settings.roots.secondary),
              "case_input": str(settings.case_input) if settings.case_input else ""}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(values, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def initial_directory(value: Path | str | None) -> dict[str, str]:
    if value:
        try:
            if Path(value).is_dir():
                return {"initialdir": str(value)}
        except OSError:
            return {}
    return {}


def choose_archive_settings(parent: tk.Tk, current: ArchiveSettings) -> ArchiveSettings | None:
    dialog = tk.Toplevel(parent)
    dialog.title("输入与归档目录")
    dialog.transient(parent)
    dialog.geometry(f"{min(850, parent.winfo_screenwidth() - 32)}x330")
    dialog.minsize(610, 310)
    dialog.grab_set()
    panel = ttk.Frame(dialog, padding=(18, 15))
    panel.pack(fill="both", expand=True)
    panel.columnconfigure(1, weight=1)
    ttk.Label(panel, text="输入与归档目录", style="DialogTitle.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")

    values = {
        "case_input": tk.StringVar(dialog, value=str(current.case_input or "")),
        "ordinary": tk.StringVar(dialog, value=str(current.roots.ordinary)),
        "secondary": tk.StringVar(dialog, value=str(current.roots.secondary)),
    }

    def choose_folder(title: str, initial: str = "") -> str:
        return filedialog.askdirectory(parent=dialog, title=title, **initial_directory(initial))

    def choose_project() -> None:
        selected = choose_folder("选择含 py 和 zhidingfenliu 的项目目录")
        if selected:
            base = Path(selected)
            values["ordinary"].set(str(base / "py" / "fj"))
            values["secondary"].set(str(base / "zhidingfenliu"))

    ttk.Button(panel, text="从项目目录填充…", command=choose_project).grid(row=0, column=2, sticky="e")

    def browse(field: str, title: str) -> None:
        selected = choose_folder(title, values[field].get())
        if selected:
            values[field].set(selected)

    for row, (field, title) in enumerate((
        ("case_input", "默认 Case 输入目录（可选）"),
        ("ordinary", "普通算例归档目录"),
        ("secondary", "二次风算例归档目录"),
    ), start=1):
        ttk.Label(panel, text=title).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=(10, 0))
        ttk.Entry(panel, textvariable=values[field]).grid(row=row, column=1, sticky="ew", pady=(10, 0))
        ttk.Button(panel, text="选择…", command=lambda key=field, label=title: browse(key, label)).grid(
            row=row, column=2, sticky="ew", padx=(8, 0), pady=(10, 0))

    ttk.Label(panel, text="选项目目录会填入 py\\fj 和 zhidingfenliu 两个子目录。"
                          "个别算例可在「单项设置」直接选保存目录。",
              wraplength=570, style="Muted.TLabel").grid(row=4, column=0, columnspan=3, sticky="w", pady=(12, 0))
    chosen = None

    def apply() -> None:
        nonlocal chosen
        try:
            chosen = _settings({field: variable.get() for field, variable in values.items()})
        except (ValueError, RuntimeError) as error:
            messagebox.showwarning("目录路径有误", str(error), parent=dialog)
            return
        dialog.destroy()

    controls = ttk.Frame(panel)
    controls.grid(row=5, column=0, columnspan=3, sticky="e", pady=(12, 0))
    ttk.Button(controls, text="取消", command=dialog.destroy).pack(side="left", padx=(0, 8))
    ttk.Button(controls, text="保存目录", style="Primary.TButton", command=apply).pack(side="left")
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    parent.wait_window(dialog)
    return chosen
