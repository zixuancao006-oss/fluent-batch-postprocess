"""Selectable post-processing modules for a saved Fluent Case/Data pair."""

from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable
import csv
import json
import os


@dataclass(frozen=True)
class ModuleSpec:
    key: str
    title: str
    description: str
    category: str


@dataclass(frozen=True)
class ModuleResult:
    status: str
    files: tuple[Path, ...]
    message: str


try:
    import postprocess_extra as _extra
except ModuleNotFoundError as exc:
    if exc.name != "postprocess_extra":
        raise
    _extra = None


MODULES = (
    ModuleSpec("wall_csv", "玻璃外壁温度表", "x=0 两侧轴向外壁温度和等权平均，支持红外实验数据", "data"),
    ModuleSpec("outlet_csv", "出口烟温和气体表", "外流加权烟温、质量流量和 CO、O₂、CO₂、NO、NO₂、NOₓ 干湿基", "data"),
    ModuleSpec("wall_plot", "玻璃外壁温度图", "x=0 轴向外壁温度曲线，支持叠加红外实验", "figure"),
    ModuleSpec("outlet_plot", "出口烟温和气体图", "出口烟温与排放干湿基小图，支持叠加仪器读数范围", "figure"),
    ModuleSpec("comparison_plot", "壁温与出口总图", "同图汇总外壁温度、出口烟温和气体组分，输出 PNG、PDF", "figure"),
    *(ModuleSpec(*spec) for spec in (_extra.SPECS if _extra else ())),
)

REFERENCES_DIR = Path(__file__).resolve().parent / "references"


@dataclass
class _Inputs:
    solver: object
    case_path: Path
    data_path: Path
    wall_reference: Path | None
    outlet_reference: Path | None
    source: str
    wall_name: str
    wall_zone: int | None
    outlet_name: str

    @property
    def historical_wall(self):
        return self.wall_reference is not None and Path(self.wall_reference).resolve() == REFERENCES_DIR / "experiment_wall.csv"

    @property
    def historical_outlet(self):
        return self.outlet_reference is not None and Path(self.outlet_reference).resolve() == REFERENCES_DIR / "experiment_outlet.json"

    @cached_property
    def wall_result(self):
        import numpy as np
        from postprocess_fields import read_wall

        result = read_wall(self.case_path, self.data_path, self.wall_name, self.wall_zone)
        if not np.isfinite(result.profile[:, 3]).any():
            raise ValueError("两侧壁温曲线没有共同的有效轴向采样点")
        return result

    @property
    def wall(self):
        return self.wall_result.profile

    @cached_property
    def outlet(self):
        from postprocess_fields import read_outlet

        return read_outlet(self.solver, self.case_path, self.data_path, self.outlet_name)

    @cached_property
    def wall_points(self):
        if self.wall_reference is None:
            return None
        import numpy as np

        with Path(self.wall_reference).open(encoding="utf-8-sig", newline="") as file:
            pairs = [(float(row["z_mm"]), float(row["T_mean_C"])) for row in csv.DictReader(file)]
        z, temperature = np.asarray(pairs, dtype=float).reshape(-1, 2).T
        if len(z) < 2 or not np.isfinite(z).all() or not np.isfinite(temperature).all() or not np.all(np.diff(z) > 0):
            raise ValueError("壁温实验 CSV 需含 z_mm、T_mean_C，并按 z_mm 严格递增")
        return z, temperature

    @cached_property
    def outlet_ranges(self):
        if self.outlet_reference is None:
            return {}
        import math

        ref = json.loads(Path(self.outlet_reference).read_text(encoding="utf-8-sig"))
        ranges = {}
        for quantity, endpoints in ref["ranges"].items():
            low, high = map(float, endpoints)
            if not math.isfinite(low) or not math.isfinite(high) or low > high:
                raise ValueError(f"无效的出口实验读数范围 {quantity}")
            ranges[quantity] = (low, high)
        return ranges


def _wall_csv(inputs: _Inputs, folder: Path) -> tuple[Path, ...]:
    import numpy as np

    profile = inputs.wall
    header = "z_mm,T_y_positive_C,T_y_negative_C,T_two_side_mean_C"
    if inputs.wall_points is not None:
        z, temperature = inputs.wall_points
        experiment = np.interp(profile[:, 0], z, temperature, left=np.nan, right=np.nan)
        profile = np.column_stack([profile, experiment])
        header += ",T_experiment_C"
    target = folder / "wall_x0.csv"
    with target.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(header.split(","))
        writer.writerows(tuple(f"{value:.8g}" if np.isfinite(value) else "" for value in row) for row in profile)
    return (target,)


def _outlet_csv(inputs: _Inputs, folder: Path) -> tuple[Path, ...]:
    outlet = inputs.outlet
    ranges = inputs.outlet_ranges
    table = folder / ("outlet_comparison.csv" if ranges else "outlet_values.csv")
    with table.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        header = ["quantity", "unit", "fluent_temperature", "fluent_wet", "fluent_dry"]
        if ranges:
            prefix = "testo_range" if inputs.historical_outlet else "experiment_range"
            header.extend([f"{prefix}_min", f"{prefix}_max"])
        writer.writerow(header)
        for key, value in outlet.values.items():
            row = [key, value["unit"], value.get("value"), value.get("wet"), value.get("dry")]
            if ranges:
                row.extend(ranges.get(key, (None, None)))
            writer.writerow(row)

    details = folder / "outlet_details.json"
    details.write_text(json.dumps({
        "source": inputs.source,
        "surface": inputs.outlet_name,
        "flow": outlet.flow,
        "temperature_basis": "outgoing native mass flux",
        "species_basis": "outgoing molar flow; dry basis removes H2O; NOx = NO + NO2 when both are available",
        "notes": outlet.notes,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    flow_table = folder / "outlet_flow.csv"
    with flow_table.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(outlet.flow)
        writer.writerow(outlet.flow.values())
    return table, flow_table, details


def _wall_plot(inputs: _Inputs, folder: Path) -> tuple[Path, ...]:
    from postprocess_plots import wall_plot

    target = folder / "wall_temperature.png"
    wall_plot(inputs.wall, inputs.wall_points, inputs.source, target,
              historical=inputs.historical_wall, gaps=inputs.wall_result.gaps)
    return (target,)


def _outlet_plot(inputs: _Inputs, folder: Path) -> tuple[Path, ...]:
    from postprocess_plots import outlet_plot

    target = folder / "outlet_summary.png"
    outlet_plot(inputs.outlet.values, inputs.outlet_ranges, inputs.source, target, historical=inputs.historical_outlet)
    return (target,)


def _comparison_plot(inputs: _Inputs, folder: Path) -> tuple[Path, ...]:
    from postprocess_plots import comparison_plot

    targets = folder / "fgm_comparison.png", folder / "fgm_comparison.pdf"
    comparison_plot(inputs.wall, inputs.wall_points, inputs.outlet.values, inputs.outlet_ranges,
                    inputs.source, targets, historical_wall=inputs.historical_wall,
                    historical_outlet=inputs.historical_outlet, wall_gaps=inputs.wall_result.gaps)
    return targets


_BASE = {
    "wall_csv": _wall_csv,
    "outlet_csv": _outlet_csv,
    "wall_plot": _wall_plot,
    "outlet_plot": _outlet_plot,
    "comparison_plot": _comparison_plot,
}


def _publish(files: tuple[Path, ...], stage: Path, output: Path) -> tuple[Path, ...]:
    if not files or len({path.name for path in files}) != len(files):
        raise ValueError("模块未生成可以归档的完整文件")
    for path in files:
        if path.resolve().parent != stage.resolve() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"模块输出文件缺失或为空 {path.name}")

    targets = tuple(output / path.name for path in files)
    published = []
    try:
        for staged, result in zip(files, targets, strict=True):
            if os.name == "nt":
                staged.rename(result)  # fails if an existing Windows target would be overwritten
            else:
                os.link(staged, result)
            published.append(result)
    except BaseException:
        for result in published:
            result.unlink()
        raise
    return targets


def run_postprocess(
    solver, *, case_path: Path, data_path: Path, output_folder: Path,
    selected: set[str], report: Callable[[str, str, str], None] | None = None,
    wall_reference: Path | None = None, outlet_reference: Path | None = None,
    source: str | None = None, transcript: Path | None = None,
    wall_name: str = "wall_glass", wall_zone: int | None = 1, outlet_name: str = "outlet",
) -> dict[str, ModuleResult]:
    """Run only selected modules. A module failure does not block the other modules."""
    if not selected:
        return {}
    case_path, data_path, output_folder = map(Path, (case_path, data_path, output_folder))
    if not case_path.is_file() or not data_path.is_file():
        raise FileNotFoundError("已保存的 Fluent Case/Data 文件不完整")
    known = {spec.key for spec in MODULES}
    if unknown := selected - known:
        raise ValueError(f"未知的后处理模块 {', '.join(sorted(unknown))}")
    output_folder.mkdir(parents=True, exist_ok=True)
    if (output_folder / "postprocess.json").exists():
        raise FileExistsError(f"此目录已有后处理记录 {output_folder}")
    source = source or case_path.name
    inputs = _Inputs(solver, case_path, data_path, wall_reference, outlet_reference, source,
                     wall_name, wall_zone, outlet_name)
    results = {}
    extra_cache = {}
    for spec in MODULES:
        if spec.key not in selected:
            continue
        key = spec.key
        if report:
            report(key, "running", spec.title)
        try:
            with TemporaryDirectory(prefix=f".{key}-", dir=output_folder) as scratch:
                stage = Path(scratch)
                if key in _BASE:
                    files = _BASE[key](inputs, stage)
                else:
                    files = tuple(_extra.run_module(
                        key, solver=solver, case_path=case_path, data_path=data_path,
                        output_folder=stage, source=source, transcript=transcript, cache=extra_cache,
                    ))
                published = _publish(files, stage, output_folder)
            message = "、".join(path.name for path in published)
            if key in {"wall_csv", "wall_plot", "comparison_plot"}:
                count = sum(len(intervals) for intervals in inputs.wall_result.gaps.values())
                if count:
                    message += f"。截面与外壁网格的交线存在 {count} 处缺口，保留空白"
            if key in {"outlet_csv", "outlet_plot", "comparison_plot"} and inputs.outlet.notes:
                message += "。" + "；".join(inputs.outlet.notes)
            results[key] = ModuleResult("saved", published, message)
        except Exception as exc:
            results[key] = ModuleResult("error", (), str(exc) or type(exc).__name__)
        if report:
            report(key, results[key].status, results[key].message)

    wall_result = inputs.__dict__.get("wall_result")
    manifest = {
        "source": source, "case": str(case_path), "data": str(data_path),
        "wall": {"name": wall_name, "zone_id": wall_zone, "x_m": 0,
                 "axial_z_mm": [47.5, 129.5, 0.25], "averaging": "equal average of y+ and y-",
                 "gap_detection": "disconnected native wall-face intersections",
                 "native_wall_gaps_mm": wall_result.gaps if wall_result else None},
        "outlet": {"name": outlet_name},
        "references": {"wall": str(wall_reference) if wall_reference else None,
                       "outlet": str(outlet_reference) if outlet_reference else None},
        "modules": {key: {"status": result.status, "files": [path.name for path in result.files],
                           "message": result.message} for key, result in results.items()},
    }
    with (output_folder / "postprocess.json").open("x", encoding="utf-8") as file:
        json.dump(manifest, file, ensure_ascii=False, indent=2, allow_nan=False)
    return results
