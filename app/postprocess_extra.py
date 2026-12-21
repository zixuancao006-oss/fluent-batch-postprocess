"""Optional diagnostics from archived Fluent results and native solve logs."""

import csv
from pathlib import Path
import re


SPECS = (
    ("centerline_csv", "中心轴温度数据", "x=y=0，z=35–270 mm，按 FGM 模拟分析的网格口径采样。", "data"),
    ("history_csv", "残差历史数据", "导出本次 Fluent 实际打印的残差随迭代变化。", "data"),
    ("monitor_csv", "出口监测历史数据", "导出本次启用的 Report File 原生监控，连续末 100 步可计算均值和范围。", "data"),
    ("centerline_plot", "中心轴温度曲线", "静温沿中心轴变化，输出 PNG 和 PDF。", "figure"),
    ("history_plot", "残差收敛曲线", "使用对数纵轴绘制本次原生残差历史。", "figure"),
    ("monitor_plot", "出口监测历史图", "逐项绘制温度、O₂、CO、流量等已启用的原生报告。", "figure"),
)

LOG_MODULES = frozenset({"history_csv", "history_plot", "monitor_csv", "monitor_plot"})
FLOAT = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[ed][-+]?\d+)?", re.I)


def residual_rows(transcript: Path | None) -> tuple[list[str], list[tuple]]:
    if transcript is None or not transcript.is_file():
        raise ValueError("没有本次迭代的 Fluent transcript。")
    rows: dict[int, tuple] = {}
    columns = []
    active = []
    with transcript.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            head = re.match(r"^\s*iter\s+(.+?)\s+time/iter\b", line, re.I)
            if head:
                active = head[1].split()
                if not columns:
                    columns = active
                continue
            if active != columns or not active:
                continue
            parts = line.split()
            if (len(parts) == len(active) + 3 and parts[0].isdecimal()
                    and all(FLOAT.fullmatch(token) for token in parts[1:-2])
                    and re.fullmatch(r"\d+:\d+:\d+", parts[-2]) and parts[-1].isdecimal()):
                number = int(parts[0])
                rows[number] = (number, *(float(re.sub("[dD]","e",token)) for token in parts[1:-2]))
    if not rows:
        raise ValueError("Fluent transcript 中没有可识别的残差行。")
    return ["iteration", *columns], [rows[index] for index in sorted(rows)]


def outlet_monitor_series(transcript: Path | None) -> dict[str, dict[int, float]]:
    if transcript is None:
        raise ValueError("没有本次批跑保留的出口报告文件。")
    history: dict[str, dict[int, float]] = {}
    raw = []
    for file in sorted(transcript.parent.glob("report-*.out")):
        with file.open(encoding="utf-8-sig", errors="replace") as stream:
            header = None
            local = {}
            for line in stream:
                quoted = re.findall(r'"([^"\n]+)"',line)
                if quoted and quoted[0].strip().lower()=="iteration" and len(quoted)>1:
                    # Fluent emits both a plain and a parenthesized heading.
                    header = [name.strip() for name in quoted]
                    continue
                parts = line.split()
                if not header or len(parts)!=len(header) or not parts[0].isdecimal():
                    continue
                for slot,name in enumerate(header[1:],1):
                    if FLOAT.fullmatch(parts[slot]):
                        local.setdefault((slot,name),{})[int(parts[0])] = float(re.sub("[dD]","e",parts[slot]))
            raw.extend((file.name,slot,name,values) for (slot,name),values in local.items())
    counts = {}
    for _,_,name,_ in raw:
        counts[name] = counts.get(name,0)+1
    for file,slot,name,values in raw:
        label = name if counts[name]==1 else f"{name} [{file}:{slot}]"
        history[label] = values
    if not history:
        raise ValueError("本次 Fluent 没有写出可用的出口监测报告。请在 Case 内启用相应 Report File。")
    return history


def write_csv(path: Path, header, rows) -> Path:
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _plots():
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    def create(size):
        fig = Figure(figsize=size, layout="constrained", facecolor="white")
        FigureCanvasAgg(fig)
        return fig

    return create


def _style(ax) -> None:
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", color="#dae5ed", linewidth=.75)
    ax.set_axisbelow(True)


def _save_plot(fig, directory: Path, stem: str) -> tuple[Path, ...]:
    files = (directory / f"{stem}.png", directory / f"{stem}.pdf")
    fig.savefig(files[0], dpi=220)
    fig.savefig(files[1])
    return files


def run_module(key, *, solver, case_path, data_path, output_folder, source, transcript=None,
               cache=None) -> tuple[Path, ...]:
    import numpy as np

    directory = Path(output_folder)
    if cache is None:
        cache = {}
    if key.startswith("centerline_"):
        if "centerline" not in cache:
            from centerline_profile import read_centerline

            cache["centerline"] = read_centerline(case_path, data_path)
        profile = cache["centerline"]
        if key == "centerline_csv":
            return (write_csv(directory / "centerline_temperature.csv", ["z_mm", "temperature_K"],
                              ((f"{z:g}", f"{t:.8g}" if np.isfinite(t) else "") for z, t in profile)),)
        fig = _plots()((7.3, 4.15))
        ax = fig.subplots()
        ax.plot(*profile.T, color="#167580", linewidth=1.7)
        ax.set(xlabel="Axial position z (mm)", ylabel="Static temperature (K)",
               title="Centerline temperature | x = y = 0", xlim=(30, 270),
               xticks=range(30, 271, 30))
        _style(ax)
        return _save_plot(fig, directory, "centerline_temperature")

    if key.startswith("history_"):
        if "residual" not in cache:
            cache["residual"] = residual_rows(transcript)
        header, rows = cache["residual"]
        if key == "history_csv":
            return (write_csv(directory / "residual_history.csv", header, rows),)
        data = np.asarray(rows)
        fig = _plots()((8.3, 4.7))
        ax = fig.subplots()
        for name, values in zip(header[1:], data[:, 1:].T, strict=True):
            valid = np.isfinite(values) & (values > 0)
            if valid.any():
                ax.semilogy(data[valid, 0], values[valid], label=name, linewidth=1.05)
        if not ax.lines:
            raise ValueError("残差历史没有可用于对数图的正值。")
        ax.set(xlabel="Iteration", ylabel="Residual (Fluent console)", title="Residual history")
        _style(ax)
        ax.legend(fontsize=7, loc="upper left", bbox_to_anchor=(1.01, 1), frameon=False)
        return _save_plot(fig, directory, "residual_history")

    if key.startswith("monitor_"):
        if "outlet-monitor" not in cache:
            cache["outlet-monitor"] = outlet_monitor_series(transcript)
        series = cache["outlet-monitor"]
        if key == "monitor_csv":
            paths = [write_csv(directory / "outlet_monitor_history.csv", ["report", "iteration", "native_value"],
                               ((name, i, v) for name, values in series.items() for i, v in sorted(values.items())))]
            try:
                final_step = residual_rows(transcript)[1][-1][0]
            except ValueError:
                final_step = None
            stats = []
            if final_step is not None:
                steps = range(final_step - 99, final_step + 1)
                for name, values in series.items():
                    if all(i in values for i in steps):
                        sample = [values[i] for i in steps]
                        stats.append((name, steps.start, final_step, np.mean(sample), min(sample), max(sample)))
            if stats:
                paths.append(write_csv(directory / "outlet_monitor_tail100.csv",
                                       ["report", "first_iteration", "last_iteration", "mean", "min", "max"], stats))
            return tuple(paths)
        fig = _plots()((8.2, 2.2 * ((len(series) + 1) // 2) + .65))
        axes = fig.subplots((len(series) + 1) // 2, 2, squeeze=False).flat
        for ax, (name, values) in zip(axes, series.items()):
            x, y = zip(*sorted(values.items()))
            ax.plot(x, y, color="#17617d", linewidth=1.2)
            ax.set(xlabel="Iteration", ylabel="Native report value", title=name)
            _style(ax)
        for ax in axes:
            ax.set_visible(False)
        fig.suptitle("Outlet monitor history")
        return _save_plot(fig, directory, "outlet_monitor_history")

    raise KeyError(key)
