"""Plane cuts of the archived 3-D, single-fluid-zone heater mesh. Coordinates in mm."""

import numpy as np
from centerline_profile import _indexed, _node_coordinates, _face_blocks

FIELDS = ("T", "W", "FMEAN", "PREMIXC", "PREMIXC_RATE", "U", "V", "DENSITY")
LABELS = ("T (K)", "w (m/s)", "Z", "c", "Progress source", "u (m/s)", "v (m/s)", "Density (kg/m3)")


def polygons(parts):
    # Native face-edge crossings, grouped by adjacent fluid cell. No interpolation across walls.
    pts = np.unique(np.vstack(parts).round(7), axis=0)
    ids, start, n = np.unique(pts[:, 0].astype(int), return_index=True, return_counts=True)
    center = np.add.reduceat(pts[:, 1:], start, axis=0) / n[:, None]
    xy = pts[:, 1:] - np.repeat(center, n, axis=0)
    order = np.lexsort((np.arctan2(xy[:, 1], xy[:, 0]), pts[:, 0]))
    vert = pts[order, 1:]
    nxt = np.arange(1, len(vert) + 1)
    nxt[start + n - 1] = start
    p, q = vert.T
    area = 0.5 * np.add.reduceat(p * q[nxt] - q * p[nxt], start)
    keep = (n >= 3) & (area > 1.0e-9)
    return ids[keep], center[keep], area[keep], vert[np.repeat(keep, n)], n[keep]


def cut_mesh(mesh, ncells, planes, *, skip_empty=False):
    faces = mesh["faces"]
    xyz = _node_coordinates(mesh["nodes/coords"]) * 1000
    nf = int(max(faces["zoneTopology/maxId"][:]))
    adj = [_indexed(faces[s], nf, dtype=np.int32, missing=0) for s in ("c0", "c1")]
    parts = {key: [] for key in planes}
    for first, off, nodes in _face_blocks(faces):
        for i in range(0, len(off) - 1, 85000):
            a = off[i : i + 85001] - off[i]
            v = xyz[nodes[off[i] : off[i] + a[-1]]]
            nxt = np.arange(1, len(v) + 1)
            nxt[a[1:] - 1] = a[:-1]
            for k, level in planes.items():
                dim = {"X": 0, "Y": 1, "Z": 2}[k[0]]
                above = v[:, dim] > level
                e = np.flatnonzero(above != above[nxt])
                if not len(e):
                    continue
                dv = v[nxt[e]] - v[e]
                hit = v[e] + dv * ((level - v[e, dim]) / dv[:, dim])[:, None]
                hit = hit[:, ((2, 1), (2, 0), (0, 1))[dim]]
                fi = np.searchsorted(a, e, side="right") - 1 + first + i
                for arr in adj:
                    cid = arr[fi]
                    use = (cid > 0) & (cid <= ncells)
                    if np.any(use):
                        parts[k].append(np.c_[cid[use], hit[use]])
    for key, items in parts.items():
        if not items:
            if skip_empty:
                continue
            raise ValueError("没有相交流体单元 " + key)
        yield key, polygons(items)


def export_dat(path, key, poly, f):
    ids, xy, area, vert, n = poly
    # Triangle fans share vertices within each cell. Cell data stay cell centered.
    start = np.cumsum(n) - n
    j = np.repeat(start, n - 2)
    b = np.arange(len(j)) + 1 + np.repeat(2 * np.arange(len(n)), n - 2)
    tri = np.c_[j, b, b + 1] + 1
    uv = {"X": ("z (mm)", "y (mm)"), "Y": ("z (mm)", "x (mm)"), "Z": ("x (mm)", "y (mm)")}[key[0]]
    with path.open("w", encoding="ascii") as out:
        out.write("VARIABLES = " + " ".join('"' + x + '"' for x in (*uv, *LABELS)) + "\n")
        out.write(
            f'ZONE T="{key}", N={len(vert)}, E={len(tri)}, DATAPACKING=BLOCK, ZONETYPE=FETRIANGLE, VARLOCATION=([3-10]=CELLCENTERED)\n'
        )
        for col in (*vert.T, *np.repeat(f, n - 2, axis=0).T):
            np.savetxt(out, col, fmt="%.8g")
        np.savetxt(out, tri, fmt="%d")


def cv(x, w):
    mean = np.average(x, weights=w)
    return np.sqrt(np.average((x - mean) ** 2, weights=w)) / abs(mean) if abs(mean) > 1e-14 else np.nan


def metrics(poly, f, z, zjet, angles):
    ids, xy, a, _, _ = poly
    x, y = xy.T
    r = np.hypot(x, y)
    mask = r <= 24
    a, x, y, r = (v[mask] for v in (a, x, y, r))
    t, w, mix, c, rate, u, v, rho = f[mask].T
    theta = np.arctan2(y, x)
    rad_in = -(x * u + y * v) / np.maximum(r, 1e-9)
    g = rho * np.maximum(w, 0)
    flow = g * a
    if not flow.sum() > 0:
        raise ValueError("截面无正向通量")
    sectors = []
    for j in range(12):
        q = ((theta + np.pi / 12) % (2 * np.pi) // (np.pi / 6)) == j
        if not q.any():
            raise ValueError("角向分区缺失")
        sectors.append(
            dict(
                z_mm=z,
                angle_deg=30 * j,
                area_mm2=a[q].sum(),
                T_K=np.average(t[q], weights=a[q]),
                Z=np.average(mix[q], weights=a[q]),
                positive_g=np.average(g[q], weights=a[q]),
                reverse_area_pct=100 * a[q & (w < 0)].sum() / a[q].sum(),
            )
        )
    res = dict(
        z_mm=z,
        delta_z_D=(z - zjet) / 48 if zjet else None,
        area_mm2=a.sum(),
        reverse_area_pct=100 * a[w < 0].sum() / a.sum(),
        positive_g_CV=cv(g, a),
        positive_kg_s=flow.sum() / 1e6,
        net_kg_s=(w * rho) @ a / 1e6,
        T_area_K=np.average(t, weights=a),
        T_peak_K=t.max(),
        T_positive_K=np.average(t, weights=flow),
        Z_positive=np.average(mix, weights=flow),
        Z_CV_positive=cv(mix, flow),
        source_area=np.average(rate, weights=a),
        c_area=np.average(c, weights=a),
    )
    for field in ("T_K", "Z", "positive_g"):
        res["sector_CV_" + field] = cv(np.array([s[field] for s in sectors]), np.ones(12))
    strips = []
    for angle in angles:
        delta = np.angle(np.exp(1j * (theta - angle)))
        for lo in range(0, 24, 2):
            q = (abs(delta) <= np.pi / 24) & (r >= lo) & (r < lo + 2)
            if q.any():
                strips.append(
                    dict(
                        z_mm=z,
                        hole_deg=np.degrees(angle) % 360,
                        r_mid_mm=lo + 1,
                        inward_m_s=np.average(rad_in[q], weights=a[q]),
                        T_K=np.average(t[q], weights=a[q]),
                        Z=np.average(mix[q], weights=a[q]),
                        area_mm2=a[q].sum(),
                    )
                )
    return res, sectors, strips


def extract(mesh, cells, n, levels, zjet, angles, folder, make_dat, save):
    planes = {"X0": 0, "Y0": 0} if make_dat else {}
    planes.update({f"Z{z:g}": z for z in levels})
    fields = np.column_stack([_indexed(cells["SV_" + k], n) for k in FIELDS])
    if not np.isfinite(fields[1:]).all():
        raise ValueError("流体场变量缺失")
    sections, sector, radial, ranges = [], [], [], []
    for key, poly in cut_mesh(mesh, n, planes):
        f = fields[poly[0]]
        if make_dat:
            if isinstance(make_dat, list):
                from research import draw_plane
                draw_plane(folder, key, poly, f, make_dat)
            else:
                export_dat(folder / (key + ".dat"), key, poly, f)
            ranges.append(
                dict(
                    plane=key,
                    **{
                        field + s: op(col)
                        for field, col in zip(FIELDS, f.T)
                        for s, op in [("_min", np.min), ("_max", np.max)]
                    },
                )
            )
        if key.startswith("Z"):
            res, sec, strip = metrics(poly, f, planes[key], zjet, angles)
            sections.append(res)
            sector.extend(sec)
            radial.extend(strip)
    for name, rows in [
        ("sections", sections),
        ("sectors", sector),
        ("jet_radial", radial),
        ("field_range", ranges),
    ]:
        if rows:
            save(folder / (name + ".csv"), rows)
    return sections
