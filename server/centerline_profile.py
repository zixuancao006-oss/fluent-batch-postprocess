"""Reconstruct the combustor's axial static-temperature profile from Case/Data."""

from pathlib import Path
import re

import h5py
import numpy as np


GEOMETRY_TOLERANCE_M = 2e-11
AXIS_TOLERANCE_MM = 1e-6
FIRST_FLUID_MM = 36
LAST_FLUID_MM = 270
FLUID_ZONE = "zone-----"


def _fluid_cell_range(case, mesh):
    topology = mesh["cells/zoneTopology"]
    names = topology["name"][0].decode().split(";")
    matches = [index for index, name in enumerate(names) if name == FLUID_ZONE]
    if len(matches) != 1 or len(names) != len(topology["id"]):
        raise ValueError(f"未找到唯一的燃烧室流体单元区 {FLUID_ZONE}")
    index = matches[0]
    zone_id = int(topology["id"][index])
    thread_settings = case["settings/Thread Variables"][0].decode(errors="replace")
    if not re.search(rf"\({zone_id}\s+fluid\s+{re.escape(FLUID_ZONE)}\s", thread_settings):
        raise ValueError(f"无法确认 {FLUID_ZONE} 是流体单元区")
    return tuple(int(topology[key][index]) for key in ("minId", "maxId"))


def _indexed(group, count, *, dtype=float, missing=np.nan):
    """Expand chunks using the one-based IDs stored by Fluent."""
    values = np.full(count + 1, missing, dtype=dtype)
    for chunk in group.values():
        first = int(chunk.attrs["minId"][0])
        last = int(chunk.attrs["maxId"][0])
        if last <= count:
            values[first:last + 1] = chunk[...].reshape(-1)
        elif first <= count:
            values[first:] = chunk[:count - first + 1].reshape(-1)
    return values


def _node_coordinates(group):
    count = max(int(chunk.attrs["maxId"][0]) for chunk in group.values())
    xyz = np.full((count + 1, 3), np.nan)
    for chunk in group.values():
        first, last = (int(chunk.attrs[key][0]) for key in ("minId", "maxId"))
        xyz[first:last + 1] = chunk[...]
    return xyz


def _face_blocks(mesh_faces):
    blocks = []
    for group in mesh_faces["nodes"].values():
        first = int(np.asarray(group.attrs["minId"]).item())
        last = int(np.asarray(group.attrs["maxId"]).item())
        counts = group["nnodes"][:].reshape(-1)
        offsets = np.r_[0, np.cumsum(counts, dtype=np.int64)]
        nodes = group["nodes"][:].reshape(-1)
        if last - first + 1 != len(counts) or len(nodes) != offsets[-1] or np.any(counts < 3):
            raise ValueError("中轴温度提取需要三维多边形网格")
        blocks.append((first, offsets, nodes))
    return blocks


def _intersect_axis(vertices):
    """Intersect x=y=0 with one native mesh polygon, including its edges."""
    tolerance = GEOMETRY_TOLERANCE_M
    xy = vertices[:, :2]
    following = np.roll(xy, -1, axis=0)
    edge = following - xy
    length = np.linalg.norm(edge, axis=1)
    area = xy[:, 0] * edge[:, 1] - xy[:, 1] * edge[:, 0]
    along = -np.einsum("ij,ij->i", xy, edge)
    on_edge = ((length > tolerance) & (np.abs(area) <= tolerance * length)
               & (along >= -tolerance * length) & (along <= length * (length + tolerance)))
    spans = (xy[:, 1] > 0) != (following[:, 1] > 0)
    crossings = xy[spans, 0] - edge[spans, 0] * xy[spans, 1] / edge[spans, 1]
    if not np.any(on_edge) and np.count_nonzero(crossings > 0) % 2 == 0:
        return None

    center = vertices.mean(axis=0)
    centered = vertices - center
    normal = np.cross(centered, np.roll(centered, -1, axis=0)).sum(axis=0)
    length = np.linalg.norm(normal)
    if length <= tolerance ** 2 or abs(normal[2]) <= length * 1e-9:
        return None
    z = center[2] + np.dot(normal[:2], center[:2]) / normal[2]
    if np.max(np.abs(centered @ normal)) <= length * tolerance:
        return float(z)

    # Represent a warped face by triangles meeting at its centroid.
    first = centered[:, :2]
    second = np.roll(first, -1, axis=0)
    u, v, inside = _axis_triangle_weights(-center[:2], first, second, tolerance ** 2)
    if not np.any(inside):
        return float(z)
    z_fan = center[2] + u * centered[:, 2] + v * np.roll(centered[:, 2], -1)
    return float(np.median(z_fan[inside]))


def _axis_triangle_weights(target, first, second, tolerance):
    determinant = first[:, 0] * second[:, 1] - first[:, 1] * second[:, 0]
    valid = np.abs(determinant) > tolerance
    u = np.divide(target[0] * second[:, 1] - target[1] * second[:, 0], determinant,
                  out=np.full_like(determinant, np.nan), where=valid)
    v = np.divide(first[:, 0] * target[1] - first[:, 1] * target[0], determinant,
                  out=np.full_like(determinant, np.nan), where=valid)
    inside = (u >= -1e-8) & (v >= -1e-8) & (u + v <= 1 + 1e-8)
    return u, v, inside


def _axis_face_events(blocks, xyz, c0, c1):
    tolerance = GEOMETRY_TOLERANCE_M
    hits = []
    for first_id, offsets, nodes in blocks:
        face_count = len(offsets) - 1
        for first in range(0, face_count, 250_000):
            last = min(first + 250_000, face_count)
            node_start = offsets[first]
            chunk = nodes[node_start:offsets[last]]
            starts = offsets[first:last] - node_start
            x, y = xyz[chunk, 0], xyz[chunk, 1]
            possible = ((np.minimum.reduceat(x, starts) <= tolerance)
                        & (np.maximum.reduceat(x, starts) >= -tolerance)
                        & (np.minimum.reduceat(y, starts) <= tolerance)
                        & (np.maximum.reduceat(y, starts) >= -tolerance))
            for index in first + np.flatnonzero(possible):
                face = first_id + index
                vertices = nodes[offsets[index]:offsets[index + 1]]
                z = _intersect_axis(xyz[vertices])
                if z is not None:
                    hits.append((z, face, vertices))

    groups = []
    for hit in sorted(hits, key=lambda hit: hit[:2]):
        if not groups or hit[0] - groups[-1][0][0] > tolerance:
            groups.append([])
        groups[-1].append(hit)
    events = []
    face_nodes = {}
    for group in groups:
        z_mm = float(np.mean([z for z, _, _ in group]) * 1000)
        faces = [face for _, face, _ in group]
        cells = frozenset(int(cell) for face in faces for cell in (c0[face], c1[face]))
        events.append((z_mm, faces, cells))
        face_nodes.update((face, nodes) for _, face, nodes in group)
    return events, face_nodes


def _combustor_crossings(events, first_cell, last_cell):
    positions = np.asarray([event[0] for event in events])
    start = np.flatnonzero(np.abs(positions - FIRST_FLUID_MM) <= AXIS_TOLERANCE_MM)
    end = np.flatnonzero(np.abs(positions - LAST_FLUID_MM) <= AXIS_TOLERANCE_MM)
    if len(start) != 1 or len(end) != 1:
        raise ValueError("中轴缺少已验证的燃烧室起点 36 mm 或出口 270 mm")
    combustor = events[int(start[0]):int(end[0]) + 1]
    # The upstream portions of this fluid zone can intersect the axis too.
    # Validate the selected chamber interval independently of those portions.
    fluid_counts = [sum(first_cell <= cell <= last_cell for cell in left[2] & right[2])
                    for left, right in zip(combustor, combustor[1:])]
    if not fluid_counts or any(count != 1 for count in fluid_counts):
        raise ValueError("中轴流体区与已验证的 36–270 mm 连续燃烧室几何不一致")
    before = int(np.searchsorted(positions, FIRST_FLUID_MM - 1, side="right")) - 1
    if 0 <= before < len(events) - 1:
        shared = events[before][2] & events[before + 1][2]
        if any(first_cell <= cell <= last_cell for cell in shared):
            raise ValueError("35 mm 处与已验证的燃烧室几何不一致")
    return combustor


def _vertex_temperature(blocks, face_nodes, xyz, c0, c1, first_cell, last_cell, cell_t, face_t):
    picked = np.zeros(len(xyz), dtype=bool)
    picked[np.unique(np.concatenate(list(face_nodes.values())))] = True
    pairs = []
    for first_id, offsets, nodes in blocks:
        occurrences = np.flatnonzero(picked[nodes])
        containing = np.searchsorted(offsets, occurrences, side="right") - 1 + first_id
        node_ids = nodes[occurrences].astype(np.int64)
        for cells in (c0, c1):
            touching = cells[containing]
            fluid = (touching >= first_cell) & (touching <= last_cell)
            pairs.append(node_ids[fluid] * (last_cell + 1) + touching[fluid])
    nodes, cells = np.divmod(np.unique(np.concatenate(pairs)), last_cell + 1)
    relevant = np.zeros(last_cell + 1, dtype=bool)
    relevant[np.unique(cells)] = True
    volume = np.zeros(last_cell + 1)
    boundary_sum = np.zeros(len(xyz))
    boundary_count = np.zeros(len(xyz))
    for first_id, offsets, nodes_in_block in blocks:
        indices = np.arange(first_id, first_id + len(offsets) - 1)
        side_a, side_b = c0[indices], c1[indices]
        selected = (side_a <= last_cell) & relevant[side_a.clip(0, last_cell)]
        selected |= (side_b <= last_cell) & relevant[side_b.clip(0, last_cell)]
        for index in np.flatnonzero(selected):
            face = first_id + index
            ids = nodes_in_block[offsets[index]:offsets[index + 1]]
            polygon = xyz[ids]
            center = polygon.mean(axis=0)
            relative = polygon - center
            oriented_area_twice = np.cross(relative, np.roll(relative, -1, axis=0)).sum(axis=0)
            contribution = np.dot(center, oriented_area_twice) / 6
            a, b = c0[face], c1[face]
            if 0 < a <= last_cell and relevant[a]:
                volume[a] += contribution
            if 0 < b <= last_cell and relevant[b]:
                volume[b] -= contribution
            a_fluid = first_cell <= a <= last_cell
            b_fluid = first_cell <= b <= last_cell
            if a_fluid != b_fluid and np.isfinite(face_t[face]):
                boundary_sum[ids] += face_t[face]
                boundary_count[ids] += 1
    volume = np.abs(volume)
    if np.any(volume[cells] <= 0) or not np.isfinite(cell_t[cells]).all():
        raise ValueError("中轴附近存在无效的网格体积或静温")
    weights = 1.0 / volume[cells]
    count = np.bincount(nodes, weights=weights, minlength=len(xyz))
    total = np.bincount(nodes, weights=weights * cell_t[cells], minlength=len(xyz))
    boundary = boundary_count > 0
    total[boundary] = boundary_sum[boundary]
    count[boundary] = boundary_count[boundary]
    return np.divide(total, count, out=np.full(len(xyz), np.nan), where=count > 0)


def _face_temperature_at_axis(xy, values):
    center = xy.mean(axis=0)
    radial = xy - center
    u, v, inside = _axis_triangle_weights(-center, radial, np.roll(radial, -1, axis=0), 1e-17)
    if not np.any(inside):
        return np.nan
    interpolation = (1 - u - v) * values.mean() + u * values + v * np.roll(values, -1)
    return float(interpolation[inside].mean())


def read_centerline(case_path: Path, data_path: Path) -> np.ndarray:
    """Return columns z (mm) and static temperature (K), with NaN at 35 mm."""
    case_path = Path(case_path)
    with h5py.File(case_path, "r") as case, h5py.File(data_path, "r") as data:
        case_ref = data["settings/Case File"][0].decode().replace("\\", "/").rsplit("/", 1)[-1]
        if case_ref != case_path.name:
            raise ValueError(f"Data 引用的 Case 是 {case_ref}，当前选择的是 {case_path.name}")
        mesh = case["meshes/1"]
        phase = data["results/1/phase-1"]
        first_cell, last_cell = _fluid_cell_range(case, mesh)
        mesh_faces = mesh["faces"]
        last_face = int(mesh_faces["zoneTopology/maxId"][:].max())
        xyz = _node_coordinates(mesh["nodes/coords"])
        blocks = _face_blocks(mesh_faces)
        c0 = _indexed(mesh_faces["c0"], last_face, dtype=np.int64, missing=0)
        c1 = _indexed(mesh_faces["c1"], last_face, dtype=np.int64, missing=0)
        cell_t = _indexed(phase["cells/SV_T"], last_cell)
        face_t = _indexed(phase["faces/SV_T"], last_face)

    events, face_nodes = _axis_face_events(blocks, xyz, c0, c1)
    combustor = _combustor_crossings(events, first_cell, last_cell)
    vertex_t = _vertex_temperature(blocks, face_nodes, xyz, c0, c1, first_cell, last_cell, cell_t, face_t)
    profile = []
    for index, (z, faces, _) in enumerate(combustor):
        if index in (0, len(combustor) - 1):
            values = face_t[faces]
        else:
            values = np.asarray([_face_temperature_at_axis(xyz[face_nodes[face], :2], vertex_t[face_nodes[face]])
                                 for face in faces])
        values = values[np.isfinite(values)]
        if values.size:
            profile.append((z, values.mean()))
    ground = np.asarray(profile)
    if (not len(ground) or abs(ground[0, 0] - FIRST_FLUID_MM) > AXIS_TOLERANCE_MM
            or abs(ground[-1, 0] - LAST_FLUID_MM) > AXIS_TOLERANCE_MM):
        raise ValueError("保存解缺少中轴起点或出口面的静温")
    samples = np.arange(FIRST_FLUID_MM - 1, LAST_FLUID_MM + 1, dtype=float)
    temperature = np.r_[np.nan, np.interp(samples[1:], ground[:, 0], ground[:, 1])]
    return np.column_stack((samples, temperature))
