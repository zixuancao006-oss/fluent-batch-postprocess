"""Read Fluent CFF face results using the original FGM validation method."""

from dataclasses import dataclass

import numpy as np


GASES = {
    "CO": ("co", 1e6, "ppm"),
    "O2": ("o2", 100, "%"),
    "CO2": ("co2", 100, "%"),
    "NO": ("no", 1e6, "ppm"),
    "NO2": ("no2", 1e6, "ppm"),
}


@dataclass(frozen=True)
class OutletResults:
    values: dict
    flow: dict
    notes: tuple[str, ...]


@dataclass(frozen=True)
class WallResults:
    profile: np.ndarray
    gaps: dict[str, tuple[tuple[float, float], ...]]


def _wall_side(grid, rows, side):
    if not rows:
        raise ValueError(f"外壁 y{side} 侧没有与 x=0 相交的网格面")
    spans = np.asarray(sorted(rows))
    low, high = spans[:, 0], spans[:, 1]
    if low[0] > 48.5 or high.max() < 128.5:
        raise ValueError(f"玻璃外壁 y{side} 侧的轴向测点范围不符合原验证几何")

    # Join the native face cuts by their edges, not by distance between face midpoints.
    # The tolerance only absorbs floating-point differences at a shared mesh edge.
    edge_tolerance_mm = 1e-6
    covered_to = np.maximum.accumulate(high)
    openings = np.flatnonzero(low[1:] > covered_to[:-1] + edge_tolerance_mm)
    gaps = tuple((float(covered_to[i]), float(low[i + 1])) for i in openings)
    interpolated = np.full(grid.shape, np.nan)
    for group in np.split(spans, openings + 1):
        start, end, temperature = group.T
        midpoint = (start + end) / 2
        z, inverse = np.unique(np.round(midpoint, 8), return_inverse=True)
        values = np.bincount(inverse, weights=temperature) / np.bincount(inverse)
        use = (grid >= start[0] - edge_tolerance_mm) & (grid <= end.max() + edge_tolerance_mm)
        interpolated[use] = np.interp(grid[use], z, values)
    return interpolated, gaps


def wall_profiles(vertices, offsets, temperature):
    """Intersect the *external* wall mesh with x = 0 on both sides."""
    cuts = {"+": [], "-": []}
    for points, kelvin in zip(np.split(vertices, offsets[1:-1]), temperature, strict=True):
        x = points[:, 0]
        if x.min() > 1e-10 or x.max() < -1e-10:
            continue
        other = np.roll(points, -1, axis=0)
        cross = list(points[np.abs(x) <= 1e-10])
        for a, b in zip(points[x * other[:, 0] < -1e-20],
                        other[x * other[:, 0] < -1e-20], strict=True):
            cross.append(a - a[0] * (b - a) / (b[0] - a[0]))
        if len(cross) < 2:
            continue
        intersections = np.asarray(cross)
        low, high = intersections[:, 2].min() * 1000, intersections[:, 2].max() * 1000
        if high - low > 1e-6:
            side = "+" if intersections[:, 1].mean() > 0 else "-"
            cuts[side].append((low, high, kelvin - 273.15))

    grid = np.arange(47.5, 129.501, 0.25)
    columns = [grid]
    gaps = {}
    for side, rows in cuts.items():
        interpolated, intervals = _wall_side(grid, rows, side)
        gaps[f"y{side}"] = intervals
        columns.append(interpolated)
    return WallResults(np.column_stack([*columns, (columns[1] + columns[2]) / 2]), gaps)


def h5_faces(case, name, zone_id=None):
    faces = case["meshes/1/faces"]
    topology = faces["zoneTopology"]
    names = topology["name"][0].decode().split(";")
    matches = [i for i, zone in enumerate(names)
               if zone == name and (zone_id is None or int(topology["id"][i]) == zone_id)]
    if len(matches) != 1:
        raise ValueError(f"Saved Fluent boundary {name!r}, zone ID {zone_id}, is missing or ambiguous")
    idx = matches[0]
    lo, hi = int(topology["minId"][idx]), int(topology["maxId"][idx])
    connectivity = faces["nodes/1"]
    sizes = connectivity["nnodes"][:hi]
    start = int(sizes[:lo-1].sum(dtype=np.int64))
    offsets = np.r_[0, np.cumsum(sizes[lo-1:], dtype=np.int64)]
    ids = connectivity["nodes"][start:start+offsets[-1]].astype(np.int64)
    blocks = list(case["meshes/1/nodes/coords"].values())
    if len(blocks) != 1:
        raise ValueError("Expected the FGM mesh to have one Fluent coordinate block")
    base = int(np.asarray(blocks[0].attrs.get("minId", 1)).flat[0])
    return lo, hi, blocks[0][:][ids - base], offsets


def face_values(data, field, low, high):
    result = np.full(high - low + 1, np.nan)
    for block in data[f"results/1/phase-1/faces/{field}"].values():
        start = int(np.asarray(block.attrs["minId"]).flat[0])
        stop = int(np.asarray(block.attrs["maxId"]).flat[0])
        left, right = max(start, low), min(stop, high)
        if left <= right:
            result[left-low:right-low+1] = block[left-start:right-start+1]
    if not np.isfinite(result).all():
        raise ValueError(f"Saved {field} does not cover face IDs {low}–{high}")
    return result


def read_wall(case_path, data_path, name="wall_glass", zone_id=1):
    import h5py

    with h5py.File(case_path, "r") as case, h5py.File(data_path, "r") as data:
        low, high, vertices, offsets = h5_faces(case, name, zone_id)
        temperature = face_values(data, "SV_T", low, high)
    return wall_profiles(vertices, offsets, temperature)


def read_outlet(solver, case_path, data_path, name="outlet"):
    import h5py

    notes = []
    saved_no = None
    with h5py.File(case_path, "r") as case, h5py.File(data_path, "r") as data:
        low, high, vertices, offsets = h5_faces(case, name)
        mass_flux = face_values(data, "SV_FLUX", low, high)
        temperature = face_values(data, "SV_T", low, high)
        if "results/1/phase-1/faces/SV_POLLUT0" in data:
            try:
                # Fluent 2024 R2 UDF Guide, table 3.18, pollutant index 0 is Y_NO.
                saved_no = face_values(data, "SV_POLLUT0", low, high)
            except ValueError as exc:
                notes.append(f"已保存的污染物 NO 面场未覆盖该出口。{exc}")

    outward = mass_flux > 0
    weights = mass_flux[outward]
    if not len(weights) or weights.sum() <= 0:
        raise ValueError(f"出口 {name} 没有有效的外流质量通量")
    flow = {
        "outward_mass_flow_kg_s": float(weights.sum()),
        "net_mass_flow_kg_s": float(mass_flux.sum()),
        "backflow_faces": int((mass_flux < 0).sum()),
    }
    if saved_no is not None:
        outward_no = saved_no[outward]
        if _valid_fraction(outward_no):
            no_mass_flow = float(np.dot(weights, outward_no))
            flow["outward_pollutant_no_mass_flow_kg_s"] = no_mass_flow
            flow["outward_pollutant_no_mass_fraction_kg_kg"] = no_mass_flow / flow["outward_mass_flow_kg_s"]
        else:
            notes.append("已保存的污染物 NO 面质量分数超出有效范围")
            saved_no = None
    values = {"Temperature": {"unit": "°C", "value": float(np.average(temperature[outward], weights=weights) - 273.15)}}
    values.update({key: {"unit": unit, "wet": None, "dry": None} for key, (_, _, unit) in GASES.items()})
    values["NOx"] = {"unit": "ppm", "wet": None, "dry": None}

    try:
        fields, order, unread = _native_outlet_fields(solver, name, vertices, offsets)
        notes.extend(unread)
        mask = mass_flux[order] > 0
        gas = {field: vector[mask] for field, vector in fields.items() if vector.shape == mask.shape}
        wet_w = mass_flux[order][mask]
        oxygen_mass = gas.get("o2")
        oxygen_mole = gas.get("molef-o2")
        if any(v is None or not np.isfinite(v).all() or np.any(v <= 0) for v in (oxygen_mass, oxygen_mole)):
            raise ValueError("缺少有效的 O2 质量分数或摩尔分数，无法换算出口摩尔流量")

        # The original script derives each face's mixture molecular weight
        # from its O2 mass and mole fractions. Keep its outward-only weighting.
        mixture_mw = oxygen_mole * 31.9988 / oxygen_mass
        molar_flux = wet_w / mixture_mw
        total_wet = molar_flux.sum()
        water = gas.get("molef-h2o")
        total_dry = np.dot(molar_flux, 1 - water) if water is not None else np.nan
        has_dry = 0 < total_dry <= total_wet
        if not has_dry:
            notes.append("缺少有效的 H2O 摩尔分数，干基留空")
        for key, (field, multiplier, _) in GASES.items():
            vector = gas.get(f"molef-{field}")
            if key == "NO" and not _valid_fraction(vector):
                vector, no_source = _pollutant_no_mole_fraction(gas, mixture_mw, saved_no, order, mask)
                if no_source:
                    notes.append(f"NO 由{no_source}取得，并按出口外流摩尔流量混合")
            if vector is not None and np.isfinite(vector).all():
                flow_of_species = np.dot(molar_flux, vector)
                if key == "CO" and _valid_fraction(vector):
                    flow["CO_mg_s"] = float(flow_of_species * 28.01 * 1e6)
                values[key]["wet"] = float(flow_of_species / total_wet * multiplier)
                if has_dry:
                    values[key]["dry"] = float(flow_of_species / total_dry * multiplier)
        for basis in ("wet", "dry"):
            no = values["NO"][basis]
            no2 = values["NO2"][basis]
            if no is not None and no2 is not None:
                values["NOx"][basis] = no + no2
    except Exception as exc:
        notes.append(f"出口气体摩尔浓度不可用，已保留烟温、通量和可读取的 NO 质量数据。{exc}")

    missing = [name for name in GASES if values[name]["wet"] is None]
    if missing:
        notes.append(f"缺少或无效的湿基项目：{', '.join(missing)}")
    if values["NO2"]["wet"] is None and (saved_no is not None or values["NO"]["wet"] is not None):
        notes.append("缺少独立 NO₂ 摩尔分数，NO₂ 与总 NOₓ 留空")
    return OutletResults(values, flow, tuple(notes))


def _valid_fraction(vector):
    return vector is not None and np.isfinite(vector).all() and np.all((vector >= 0) & (vector <= 1))


def _pollutant_no_mole_fraction(gas, mixture_mw, saved_no, order, mask):
    vector = gas.get("pollutant-no-mole")
    if _valid_fraction(vector):
        return vector, "Fluent 污染物 NO 摩尔分数"
    mass_fraction = gas.get("pollutant-no-mass")
    if _valid_fraction(mass_fraction):
        return mass_fraction * mixture_mw / 30.0061, "Fluent 污染物 NO 质量分数换算"
    if saved_no is not None:
        return saved_no[order][mask] * mixture_mw / 30.0061, "已保存的污染物 NO 面质量分数（SV_POLLUT0）换算"
    return None, None


def _no_field(available, kind):
    prefix = "molef" if kind == "mole" else "mf"
    for key in (f"{prefix}-pollut-no", f"{prefix}-pollut-pollutant-0"):
        if key in available:
            return key
    for key, metadata in available.items():
        if isinstance(metadata, dict) and str(metadata.get("display_name", "")).strip().casefold() == f"{kind} fraction of pollutant no":
            return key
    return None


def _native_outlet_fields(solver, surface, vertices, offsets):
    from ansys.fluent.core.fields.field_data_interfaces import (
        ScalarFieldDataRequest,
        SurfaceDataType,
        SurfaceFieldDataRequest,
    )
    from scipy.spatial import cKDTree

    if solver is None:
        raise ValueError("出口摩尔分数字段需要当前配套的 Fluent 求解会话")
    fields = solver.fields
    surface_info = fields._field_info._get_surfaces_info()
    if surface not in surface_info:
        raise ValueError(f"Fluent 当前会话中缺少出口面 {surface!r}")
    available = fields._field_info._get_scalar_fields_info()
    geometry = fields.field_data.get_field_data(SurfaceFieldDataRequest(
        surfaces=[surface], data_types=[SurfaceDataType.FacesCentroid],
    ))[surface]
    native_centroids = np.asarray(geometry.face_centroids).reshape(-1, 3)
    saved_centroids = np.add.reduceat(vertices, offsets[:-1], axis=0) / np.diff(offsets)[:, None]
    if len(native_centroids) != len(saved_centroids) or not len(native_centroids):
        raise ValueError("Fluent 当前出口和已保存结果的面数不一致")
    distance, order = cKDTree(saved_centroids).query(native_centroids)
    if len(np.unique(order)) != len(order) or np.max(distance) > 1e-6:
        raise ValueError("Fluent 当前出口面与已保存 Case/Data 的几何通量无法配对")

    keys = {"o2", "molef-h2o", *(f"molef-{field}" for field, _, _ in GASES.values())}
    requested = {key: key for key in keys & available.keys()}
    for suffix in ("mole", "mass"):
        field = _no_field(available, suffix)
        if field is not None:
            requested[f"pollutant-no-{suffix}"] = field
    values = {}
    failures = []
    for key, field in sorted(requested.items()):
        try:
            request = ScalarFieldDataRequest(
                surfaces=[surface], field_name=field, node_value=False, boundary_value=True,
            )
            values[key] = np.asarray(fields.field_data.get_field_data(request)[surface], dtype=float).reshape(-1)
        except Exception as exc:
            failures.append(f"字段 {field} 读取失败。{exc}")
    return values, order, failures
