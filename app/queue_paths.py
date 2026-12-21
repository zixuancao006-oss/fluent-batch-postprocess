"""Recognize existing archive labels and preview paths without opening Fluent."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import os
import re


CASE_DATA_ROOT = Path(os.environ.get("FLUENT_CASE_DATA_ROOT") or (Path(__file__).resolve().parent / "case_data")).expanduser()
ORDINARY_ROOT = CASE_DATA_ROOT / "py" / "fj"
SECONDARY_ROOT = CASE_DATA_ROOT / "zhidingfenliu"

GRID = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)w(?![a-z0-9])", re.I)
PRESSURE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(MPa|kPa|Pa|atm|bar)(?![a-z0-9])", re.I)
GEOMETRY = re.compile(r"(?<![a-z0-9])(?:zd[-_ ]*)?(\d+)[x×](\d+)(?![a-z0-9])", re.I)
GEOMETRY_CODE = re.compile(r"(?<![a-z0-9])(SA_N\d+_D\d+_Z\d+|N\d+_A\d+)(?![a-z0-9])", re.I)
VARIANT = re.compile(r"(?:\d+(?:\.\d+)?|[AB]\d+)", re.I)
EXTRA = re.compile(
    r"(?<![a-z0-9.])(?:L\d+(?:\.\d+)?|p[vp]v\d+(?:\.\d+)?|nox|soot|h\d+|do)(?![a-z0-9.])",
    re.I,
)
UNITS = {"mpa": "MPa", "kpa": "kPa", "pa": "Pa", "atm": "atm", "bar": "bar"}
PRESSURE_FACTOR = {"mpa": 1_000_000, "kpa": 1_000, "pa": 1, "atm": 101_325, "bar": 100_000}
MODEL_NAMES = ("burn_simple", "Flamelet", "FGM", "NPC", "PPC", "EDC", "O2", "burn")
MODEL_TAG = re.compile(
    rf"(?<![a-z0-9])({'|'.join(MODEL_NAMES)})(?![a-z0-9])",
    re.I,
)
CANONICAL_MODEL = {name.casefold(): name for name in MODEL_NAMES}
SECONDARY_MARKER = re.compile(r"(?:^|[-_ ])(?:zd|zhidingfenliu|secondary[-_ ]?air|second[-_ ]?air)(?=$|[-_ ]|\d)", re.I)


@dataclass(frozen=True)
class ArchiveRoots:
    ordinary: Path
    secondary: Path


def default_archive_roots() -> ArchiveRoots:
    return ArchiveRoots(ORDINARY_ROOT, SECONDARY_ROOT)


@dataclass(frozen=True)
class Route:
    grid: str
    model: str
    pressure: str
    secondary: str
    variant: str
    extra: str
    folder: Path | None
    stem: str
    issues: tuple[str, ...]
    candidates: tuple[Path, ...] = ()


def _number(text: str) -> str:
    return format(Decimal(text).normalize(), "f")


def _grid(text: str) -> str:
    match = GRID.search(text)
    return _number(match[1]) + "w" if match else ""


def _pressure(text: str) -> str:
    match = PRESSURE.search(text)
    return _number(match[1]) + UNITS[match[2].casefold()] if match else ""


def _pascals(text: str) -> Decimal | None:
    match = PRESSURE.search(text)
    return Decimal(match[1]) * PRESSURE_FACTOR[match[2].casefold()] if match else None


def _model(text: str) -> str:
    match = MODEL_TAG.search(text)
    return CANONICAL_MODEL[match[1].casefold()] if match else ""


def _geometry(text: str) -> str:
    match = GEOMETRY.search(text)
    if match:
        return f"{int(match[1])}x{int(match[2])}"
    match = GEOMETRY_CODE.search(text)
    return match[1].upper() if match else ""


def _case_stem(case: Path) -> str:
    return re.sub(r"\.cas(?:\.h5|\.gz)?$", "", case.name, flags=re.I)


def _relative_parts(path: Path, root: Path) -> tuple[str, ...]:
    try:
        return path.relative_to(root).parts
    except ValueError:
        return ()


def _directories(root: Path):
    return sorted((path for path in root.iterdir() if path.is_dir()), key=lambda path: path.name.casefold())


def _descendants(root: Path, depth: int):
    if depth > 0:
        for child in _directories(root):
            yield child
            yield from _descendants(child, depth - 1)


def _variant(path_parts: tuple[str, ...], case_name: str) -> str:
    for part in reversed(path_parts):
        if VARIANT.fullmatch(part):
            return part.upper()
        tagged = re.search(r"(?:^|[-_])([AB]\d+)(?=$|[-_])", part, re.I)
        if tagged:
            return tagged[1].upper()
    tagged = re.search(r"(?:^|[-_])([AB]\d+)(?=$|[-_])", case_name, re.I)
    return tagged[1].upper() if tagged else ""


def _closest_compatible(candidates: list[Path], source: Path) -> list[Path]:
    ancestors = [path for path in candidates if source == path or path in source.parents]
    if ancestors:
        return [max(ancestors, key=lambda path: len(path.parts))]
    return candidates


def _model_folder(path: Path, model: str) -> bool:
    return path.name.casefold() == model.casefold() or _model(path.name) == model


def _pressure_ok(path: Path, branch: Path, pressure: str) -> bool:
    values = [_pascals(part) for part in _relative_parts(path, branch)]
    labels = [value for value in values if value is not None]
    return bool(not labels or labels[-1] == _pascals(pressure))


def _ordinary_folders(root: Path, grid: str, model: str, pressure: str, source: Path) -> list[Path]:
    candidates = [
        folder
        for branch in _directories(root)
        if _grid(branch.name) == grid
        for folder in _descendants(branch, 3)
        if _model_folder(folder, model) and _pressure_ok(folder, branch, pressure)
    ]
    selected = _closest_compatible(candidates, source)
    exact = [path for path in selected if path.name.casefold() == model.casefold()]
    return exact or selected


def _secondary_roots(root: Path, grid: str, geometry: str, depth: int, parent_label: str = ""):
    for child in _directories(root):
        label = f"{parent_label}/{child.name}"
        candidate_grid = _grid(label)
        candidate_geometry = _geometry(label)
        if candidate_grid and candidate_grid != grid:
            continue
        if candidate_geometry and candidate_geometry.casefold() != geometry.casefold():
            continue
        if candidate_grid and candidate_geometry:
            yield child
        elif depth > 1:
            yield from _secondary_roots(child, grid, geometry, depth - 1, label)


def _secondary_folders(
    root: Path, grid: str, model: str, pressure: str, secondary: str, variant: str, source: Path
) -> list[Path]:
    candidates = []
    geometry = _geometry(secondary) or secondary
    for branch in _secondary_roots(root, grid, geometry, 3):
        descendants = list(_descendants(branch, 3))
        compatible = [
            folder
            for folder in descendants
            if _pressure_ok(folder, branch, pressure)
            and (not variant or _variant(_relative_parts(folder, branch), "") in {"", variant.upper()})
        ]
        models = [folder for folder in compatible if _model_folder(folder, model)]
        if models:
            candidates.extend(models)
            continue

        variant_folders = [
            folder
            for folder in compatible
            if variant and folder.name.casefold() == variant.casefold()
        ]
        pressure_folders = [folder for folder in compatible if _pascals(folder.name) is not None]
        if variant_folders or pressure_folders:
            candidates.extend(variant_folders or pressure_folders)
        elif not any(_pascals(folder.name) is not None for folder in descendants):
            candidates.append(branch)

    return _closest_compatible(candidates, source)


def resolve(
    case: Path,
    *,
    grid: str = "",
    model: str = "",
    pressure: str = "",
    secondary: str = "",
    variant: str = "",
    extra: str = "",
    folder: Path | None = None,
    roots: ArchiveRoots | None = None,
) -> Route:
    """Infer labels, using explicit values whenever the user has supplied them."""
    roots = roots or default_archive_roots()
    case = Path(case)
    name = _case_stem(case)
    parents = case.parent.parts[-5:]
    archived_secondary = bool(_relative_parts(case, roots.secondary))
    if folder is not None:
        folder = Path(folder)
    target_secondary = bool(folder and (folder == roots.secondary or _relative_parts(folder, roots.secondary)))
    parts = parents + (name,)
    target_parts = folder.parts[-5:] if folder else ()
    issues = []
    candidate_folders = ()

    filename_grid = _grid(name)
    directory_grid = next((known for part in reversed(parents) if (known := _grid(part))), "")
    if not grid and filename_grid and directory_grid and filename_grid != directory_grid:
        issues.append(f"文件名网格 {filename_grid} 与所在目录 {directory_grid} 不一致，请指定网格。")
    grid = grid.strip() or filename_grid or directory_grid or _grid("/".join(target_parts))
    if GRID.fullmatch(grid):
        grid = _grid(grid)
    else:
        issues.append("网格需要填写现有目录的网格标签，例如 186.6w。")

    model = model.strip() or next((item for part in reversed(parts) if (item := _model(part))), "")
    if not model:
        model = next((item for part in reversed(target_parts) if (item := _model(part))), "")
    model = CANONICAL_MODEL.get(model.casefold(), model)
    if not model:
        issues.append("请填写燃烧模型标签，例如 FGM、NPC 或 EDC。")

    pressure = pressure.strip()
    filename_pressure = _pressure(name)
    directory_pressure = next(
        (_pressure(part) for part in reversed(parents) if PRESSURE.fullmatch(part)),
        "",
    )
    if (not pressure and filename_pressure and directory_pressure
            and _pascals(filename_pressure) != _pascals(directory_pressure)):
        issues.append(f"文件名环境压力 {filename_pressure} 与所在目录 {directory_pressure} 不一致，请指定环境压力。")
    if not pressure:
        pressure = next((item for part in reversed(parts) if (item := _pressure(part))), "")
    if not pressure:
        pressure = next((item for part in reversed(target_parts) if (item := _pressure(part))), "")
    if PRESSURE.fullmatch(pressure) and _pascals(pressure) > 0:
        pressure = _pressure(pressure)
    else:
        issues.append("环境压力需要带单位，例如 1atm 或 60kPa。")

    secondary = secondary.strip()
    if not secondary:
        filename_geometry = _geometry(name)
        directory_geometry = next((item for part in reversed(parents) if (item := _geometry(part))), "")
        if filename_geometry and directory_geometry and filename_geometry != directory_geometry:
            issues.append(f"文件名二次风进口 {filename_geometry} 与所在目录 {directory_geometry} 不一致，请指定二次风进口。")
        secondary = filename_geometry or directory_geometry or _geometry("/".join(target_parts))
        detected_secondary = any(SECONDARY_MARKER.search(part) for part in parts + target_parts)
        if not secondary and (archived_secondary or target_secondary or detected_secondary):
            issues.append("请填写二次风进口类型，例如 4x6。")
        elif not secondary:
            secondary = "无"
    elif secondary != "无":
        secondary = _geometry(secondary) or secondary

    variant = variant.strip()
    if not variant and secondary and secondary != "无":
        variant = _variant(parents, name) or _variant(target_parts, "")
    extra = extra.strip() or "-".join(dict.fromkeys(match[0] for match in EXTRA.finditer(name)))

    if folder is not None:
        if not folder.is_dir():
            issues.append(f"指定的归档目录不存在：{folder}")
    elif GRID.fullmatch(grid) and model and PRESSURE.fullmatch(pressure) and secondary:
        try:
            candidates = (
                _ordinary_folders(roots.ordinary, grid, model, pressure, case.parent)
                if secondary == "无"
                else _secondary_folders(roots.secondary, grid, model, pressure, secondary, variant, case.parent)
            )
        except OSError as error:
            issues.append(f"无法读取归档目录：{error.filename or error}。请检查「归档目录」设置。")
        else:
            if len(candidates) == 1:
                folder = candidates[0]
            elif candidates:
                candidate_folders = tuple(candidates)
                folders = "、".join(str(path) for path in candidates[:3])
                issues.append(f"匹配到多个归档目录，请在单项设置指定：{folders}")
            else:
                root = roots.ordinary if secondary == "无" else roots.secondary
                issues.append(f"在 {root} 找不到匹配目录，请在单项设置指定。")

    tags = [grid, model, pressure]
    if secondary and secondary != "无":
        if not variant and folder:
            variant = _variant(folder.parts[-5:], "")
        tags.extend((f"zd{secondary}" if GEOMETRY.fullmatch(secondary) else secondary, variant))
    tags.append(extra)
    stem = "-".join(tag for tag in tags if tag)
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', stem) or stem.endswith((".", " ")):
        issues.append("结果名含有 Windows 文件名不允许的字符，请修改标签。")
    return Route(grid, model, pressure, secondary, variant, extra, folder, stem, tuple(issues), candidate_folders)


PAPER = re.compile(r"([A-D]\d{2})_(M[0-6])_P(\d+)Pa_(CM|CV)_B(\d{1,3})", re.I)


def paper_case_labels(case: Path) -> dict[str, str]:
    """Recognize the paper's exact folder/file convention as labels, not solver settings."""
    file_tag = PAPER.fullmatch(_case_stem(case))
    folder_tag = PAPER.fullmatch(case.parent.name)
    if file_tag and folder_tag and file_tag[0].casefold() != folder_tag[0].casefold():
        return {}
    found = file_tag or folder_tag
    if not found:
        return {}
    case_id, model, pressure, mode, split = found.groups()
    if int(pressure) <= 0 or not 0 <= int(split) <= 100:
        return {}
    return dict(pressure=f"{pressure}Pa", secondary="无" if model.upper() == "M0" else model.upper(),
                variant=f"{case_id.upper()} / {mode.upper()} / B{split}")


def portable_route(case: Path, *, folder: Path | None = None, **labels) -> Route:
    """Use a per-Case folder by default. Naming labels never block a solve."""
    case = Path(case)
    inferred = paper_case_labels(case)
    from case_info import inspect_case
    info = inspect_case(case)
    if info.label:
        inferred["pressure"] = info.label
    if info.fgm:
        inferred["model"] = "FGM"
    merged = {**inferred, **{key: val for key, val in labels.items() if val}}
    base = resolve(case, folder=case.parent, **merged)
    destination = Path(folder).expanduser() if folder else case.parent
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", _case_stem(case)).strip(" .")
    if not cleaned or re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", cleaned, re.I):
        cleaned = "case-" + cleaned
    extra = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(labels.get("extra") or "")).strip(" .")
    if extra and extra.casefold() not in cleaned.casefold():
        cleaned += "-" + extra
    # The only inferred physics label retained is informational; solver setup
    # verifies the actual Case and doesn't rely on a name on disk.
    return Route(base.grid, base.model, base.pressure, base.secondary, base.variant, base.extra,
                 destination, cleaned, ())
