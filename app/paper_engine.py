"""Read-only analysis for the M0–M6 diffusion FGM heater study."""

from pathlib import Path
import csv
import h5py
import numpy as np
from paper_archive import save, pair, monitor, tables, gas
from centerline_profile import _fluid_cell_range, _indexed, read_centerline
from postprocess_fields import face_values, h5_faces, wall_profiles
from paper_sections import extract, cv


def area_center(v, o):
    nxt = np.arange(1, len(v) + 1)
    nxt[o[1:] - 1] = o[:-1]
    area = np.linalg.norm(np.add.reduceat(np.cross(v, v[nxt]), o[:-1], axis=0), axis=1) * 0.5
    return area, np.add.reduceat(v, o[:-1], axis=0) / np.diff(o)[:, None]


def holes(c, face, folder, s):
    lo, hi, v, o = h5_faces(c, "inlet_air2")
    area, xyz = area_center(v, o)
    phi = np.arctan2(xyz[:, 1], xyz[:, 0]) % (2 * np.pi)
    order = np.argsort(phi)
    gaps = np.diff(np.r_[phi[order], phi[order[0]] + 2 * np.pi])
    breaks = np.flatnonzero(gaps > 0.20)
    if len(breaks) < 2:
        raise ValueError("二次风入口分孔失败")
    groups = np.split(order, breaks + 1)
    groups = [np.r_[groups[-1], groups[0]], *groups[1:-1]]
    flux, rho = -face("inlet_air2", "FLUX"), face("inlet_air2", "DENSITY")
    records = []
    for g in groups:
        x, y, z = np.average(xyz[g], axis=0, weights=area[g])
        phi0 = np.degrees(np.arctan2(y, x)) % 360
        if phi0 > 359.9:
            phi0 -= 360
        records.append(
            dict(
                angle_deg=phi0,
                z_mm=z * 1000,
                area_mm2=area[g].sum() * 1e6,
                air_g_s=flux[g].sum() * 1e3,
                normal_m_s=(flux[g] / rho[g]).sum() / area[g].sum(),
                momentum_N=np.sum(flux[g] ** 2 / rho[g] / area[g]),
            )
        )
    records.sort(key=lambda r: r["angle_deg"])
    s.update(
        N=len(groups),
        z_jet_mm=round(float(np.mean([r["z_mm"] for r in records])), 1),
        hole_area_mm2=1e6 * area.sum(),
        hole_CV=cv(np.array([r["air_g_s"] for r in records]), np.ones(len(groups))),
    )
    save(folder / "holes.csv", records)
    return np.radians([r["angle_deg"] for r in records])


def wall(c, face, s, folder, experiment):
    _, _, v, o = h5_faces(c, "wall_glass", 1)
    a, xyz = area_center(v, o)
    t = face("wall_glass", "T", 1)
    i = np.argsort(t)
    s.update(
        glass_K=np.average(t, weights=a),
        glass_P95_K=np.interp(0.95, np.cumsum(a[i]) / a.sum(), t[i]),
        glass_max_K=t.max(),
        glass_peak_z_mm=xyz[t.argmax(), 2] * 1000,
    )
    from research import wall_map
    wall_map(folder, xyz, t)
    px = wall_profiles(v[:, [1, 0, 2]], o, t).profile
    py = wall_profiles(v, o, t).profile
    z = py[:, 0]
    vals = np.c_[px[:, 1:3], py[:, 1:3]] + 273.15
    mean = vals.mean(axis=1)
    spread = np.ptp(vals, axis=1)
    s["max_4line_spread_K"] = np.nanmax(spread)
    data = np.c_[z, z - 47, vals, mean, spread]
    keys = "z_mm from_front_mm xpos_K xneg_K ypos_K yneg_K mean_K spread_K".split()
    save(folder / "glass.csv", [dict(zip(keys, row)) for row in data])
    if experiment and abs(s["pressure_Pa"] - 101325) < 100:
        path = Path(__file__).parent / "references/experiment_wall.csv"
        with path.open(encoding="utf-8-sig") as f:
            ref = list(csv.DictReader(f))
        dist, exp = np.array([(float(r["x_from_inlet_mm"]), float(r["T_mean_C"]) + 273.15) for r in ref]).T
        sim = np.interp(dist, z - 47, mean, left=np.nan, right=np.nan)
        diff = sim - exp
        valid = np.isfinite(diff)
        if not valid.any():
            raise ValueError("无实验共同点")
        s.update(
            wall_ref_n=int(valid.sum()),
            MAE_K=np.nanmean(abs(diff)),
            RMSE_K=np.sqrt(np.nanmean(diff**2)),
            MAPE_pct=100 * np.nanmean(abs(diff) / exp),
        )
        save(
            folder / "wall_reference.csv",
            [
                dict(zip(["from_front_mm", "Exp_K", "Sim_K", "delta_K"], r))
                for r in np.c_[dist, exp, sim, diff]
            ],
        )
        import json

        source = path.with_name("outlet.json")
        refs = json.loads(source.read_text("utf-8-sig")) if source.exists() else {}
        for key, refval in refs.items():
            if key in s:
                s["minus_reference_" + key] = s[key] - refval


def analyze(case, data, folder, options, log):
    warn = []
    hist = None
    sections = []

    def optional(name, fn, *args):
        try:
            return fn(*args)
        except Exception as ex:
            warn.append(name + " " + str(ex))

    with h5py.File(case, "r") as c, h5py.File(data, "r") as d:
        info, job, archive = pair(case, data, c, d)
        if not job:
            warn.append("缺少 run.json，未核验批次指纹")
        mesh = c["meshes/1"]
        first, n = _fluid_cell_range(c, mesh)
        phase = d["results/1/phase-1"]
        cells = phase["cells"]
        if (
            first != 1
            or len(cells["SV_PREMIXC/1"]) != n
            or len(cells["SV_T/1"]) != max(mesh["cells/zoneTopology/maxId"][:])
        ):
            raise ValueError("流体单元、总单元数或 CFF 分块布局不匹配")
        top = mesh["faces/zoneTopology"]
        names = top["name"][0].decode().split(";")
        zones = {
            (k, int(i)): (int(a), int(b), int(z))
            for k, i, a, b, z in zip(names, top["id"][:], top["minId"][:], top["maxId"][:], top["c0"][:])
        }
        fluid = int(mesh["cells/zoneTopology/id"][0])
        if zones["wall_glass", 1][2] == fluid:
            raise ValueError("玻璃外壁分区异常")

        def limits(key, num=None):
            match = [v[:2] for (k, i), v in zones.items() if k == key and (num is None or i == num)]
            if len(match) != 1:
                raise ValueError("分区不唯一 " + key)
            return match[0]

        def face(key, field, num=None):
            return face_values(d, "SV_" + field, *limits(key, num))

        tag = case.name[:-7]
        s = dict(
            case=tag,
            step=info["step"],
            fluid_cells=n,
            supply_tag=next((v for v in tag.split("_") if v in ("CM", "CV")), ""),
        )
        rp = tables(case, c, job, s, info, warn)
        angles = []
        airnames = ["inlet_air"]
        import re
        thread = c["settings/Thread Variables"][0].decode(errors="ignore")
        cap = bool(re.search(r"\(39 \(\d+ wall inlet_air2 ", thread))
        s["geometry"] = "封口" if cap else "分流" if "inlet_air2" in names else "无孔"
        if "inlet_air2" in names and not cap:
            airnames.append("inlet_air2")
            angles = holes(c, face, folder, s)
        else:
            s.update(N=0, hole_area_mm2=0)
        s["diameter_mm"] = (4*s["hole_area_mm2"]/(np.pi*s["N"]))**.5 if s["N"] else None
        air = [-face(k, "FLUX").sum() for k in airnames]
        fuel = -face("inlet_fuel", "FLUX").sum()
        if min(*air, fuel) <= 0:
            raise ValueError("入口流向异常")
        s.update(
            primary_g_s=air[0] * 1000,
            secondary_g_s=sum(air[1:]) * 1000,
            beta_pct=100 * sum(air[1:]) / sum(air),
            air_g_s=sum(air) * 1000,
            fuel_g_s=fuel * 1000,
            air_L_s=sum((-face(k, "FLUX") / face(k, "DENSITY")).sum() * 1000 for k in airnames),
        )
        boundaries = [
            (k, i)
            for (k, i), (_, _, z) in zones.items()
            if z == fluid and (k.startswith(("inlet_", "wall_")) or k == "outlet")
        ]
        heat = [dict(zone=k, id=i, out_W=-face(k, "HEAT_FLUX", i).sum()) for k, i in boundaries]
        save(folder / "heat.csv", heat)
        s.update(
            wall_out_W=sum(r["out_W"] for r in heat if r["zone"].startswith("wall_") or (cap and r["zone"]=="inlet_air2")),
            net_W=sum(r["out_W"] for r in heat),
        )
        s["net_pct_LHV"] = 100 * abs(s["net_W"]) / (fuel * 42.69e6)
        flux, t, z = (face("outlet", k) for k in ("FLUX", "T", "FMEAN"))
        w = np.maximum(flux, 0)
        if not w.sum() > 0:
            raise ValueError("无有效外流")
        temp = np.average(t, weights=w)
        s.update(
            Tout_K=temp,
            net_out_kg_s=flux.sum(),
            back_faces=int((flux < 0).sum()),
            back_pct=100 * (w.sum() - flux.sum()) / w.sum(),
            mass_err_pct=100 * abs(flux.sum() / (sum(air) + fuel) - 1),
            Zout=np.average(z, weights=w),
            Zout_CV=cv(z, w),
            Tout_sd_K=np.sqrt(np.average((t - temp) ** 2, weights=w)),
        )
        if "Zst" in s:
            s["rich_flux_pct"] = 100 * w[z > s["Zst"]].sum() / w.sum()
        lo, hi = limits("outlet")
        save(
            folder / "outlet_faces.csv",
            [dict(face=i, kg_s=a, T_K=b, Z=g) for i, a, b, g in zip(range(lo, hi + 1), flux, t, z)],
        )
        hist = optional("监测", monitor, archive, rp, s, info, folder, options["window"])
        optional("组分", gas, case, data, s, info)
        if "CO_wet_ppmv" in s and "SV_PDF_MW" in cells:
            adj = _indexed(mesh["faces/c0"], hi, dtype=int, missing=0)[lo : hi + 1]
            mw = _indexed(cells["SV_PDF_MW"], n)[adj]
            if np.all(mw > 0):
                s["EI_CO_est_g_kg"] = s["CO_wet_ppmv"] * 1e-6 * 28.01 * np.sum(w / mw) / fuel * 1000
        if "CO_drift_pct" not in s:
            warn.append("缺少相邻完整窗口")
        elif abs(s["CO_drift_pct"]) > 1:
            warn.append("CO 窗均漂移超过 1%")
        if s.get("CO_wet_ppmv_pp", 0) > 0.1 * s.get("CO_wet_ppmv_mean", 0):
            warn.append("CO 峰峰值超过均值 10%")
        if s["mass_err_pct"] > 0.1 or s["net_pct_LHV"] > 1 or s["back_faces"]:
            warn.append("复核守恒或出口回流")
        if s["Tout_K"] < 350:
            warn.append("出口低温复核")
        if s["mass_err_pct"] > .1 or s["net_pct_LHV"] > 1 or s["back_faces"] or s["Tout_K"] < 350:
            s["quality"] = "异常复核"
        elif "CO_drift_pct" not in s:
            s["quality"] = "监控不足"
        elif (abs(s["CO_drift_pct"]) > 1 or s["CO_wet_ppmv_pp"] > .1*s["CO_wet_ppmv_mean"]
              or abs(s.get("T_K_delta",0))>1):
            s["quality"] = "需观察"
        else:
            s["quality"] = "初筛通过"
        residuals = []
        for k, g in d.get("results/residuals/phase-1", {}).items():
            vals = g["data"][:]
            if vals.ndim == 2 and vals.shape[1] >= 2 and vals[-1, 1]:
                residuals.append(dict(name=k, step=int(g["iterations"][-1]), ratio=vals[-1, 0] / vals[-1, 1]))
        save(folder / "residuals.csv", residuals)
        optional("外壁", wall, c, face, s, folder, options.get("experiment"))
        if options["sections"]:
            levels = set(options["levels"])
            if s["N"]:
                levels.update(
                    s["z_jet_mm"] + dz for dz in (-6, 0, 6, 12, 24) if 48 <= s["z_jet_mm"] + dz <= 129
                )
            log("提取原生网格截面与周向分布")
            sections = (
                optional(
                    "截面",
                    extract,
                    mesh,
                    cells,
                    n,
                    sorted(levels),
                    s.get("z_jet_mm"),
                    angles,
                    folder,
                    options["fields"] if options["mode"]=="native" else options["mode"] != "none",
                    save,
                )
                or []
            )
            if sections:
                for row in sections:
                    if abs(row["area_mm2"] / (np.pi * 24**2) - 1) > 0.02:
                        warn.append(f"截面面积偏离圆筒 2% 以上 z={row['z_mm']}")
                for z0 in (90, 125):
                    for row in sections:
                        if row["z_mm"] == z0:
                            for key in ("sector_CV_Z", "reverse_area_pct", "positive_g_CV"):
                                s[f"{key}_{z0}"] = row[key]
    if options["axis"]:
        line = optional("轴线", read_centerline, case, data)
        if line is not None:
            s.update(axis_peak_K=np.nanmax(line[:, 1]), axis_peak_z_mm=line[np.nanargmax(line[:, 1]), 0])
            save(folder / "axis.csv", [dict(z_mm=z, T_K=t) for z, t in line])
    save(folder / "sources.csv", [info])
    return s, warn, sections, hist
