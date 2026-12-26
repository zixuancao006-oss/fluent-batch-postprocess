"""Mesh-based, mass-flux weighted tracer cuts. No cell IDs from a reference mesh."""

import html
from pathlib import Path

import h5py
import numpy as np
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.collections import PolyCollection
from matplotlib.patches import Circle

from paper_archive import save
from paper_engine import area_center
from paper_sections import cut_mesh
from postprocess_fields import h5_faces

DEFAULT_OFFSETS = (3, 7, 10, 20, 32, 42)


def geometry(c):
    _, _, vertices, offsets = h5_faces(c, "inlet_air2")
    a, xyz = area_center(vertices, offsets)
    z = xyz[:, 2] * 1000
    if not a.sum() > 0 or np.ptp(z) > 15:
        raise ValueError("无法确定单排孔心，请核实入口及孔排")
    return round(float(np.average(z, weights=a)), 1)


def section(poly, fields, phi, source, z, distance, radius, core, gas):
    ids, xy, area, vertices, counts = poly
    r = np.linalg.norm(xy, axis=1)
    keep = r <= radius + 1e-5
    i = ids[keep] - 1
    center = r[keep] < core
    m = fields["W"][i] * fields["DENSITY"][i] * area[keep] * 1.0e-6
    u = phi[i]
    forward = np.maximum(m, 0)
    tagged = forward * u
    if not forward.sum() > 0 or not forward[center].sum() > 0:
        raise ValueError(f"z={z:g} 缺少正向通量或中心区")

    def share(values):
        return 100 * values[center].sum() / values.sum() if values.sum() > 1e-17 else None

    mean = tagged.sum() / forward.sum()
    dev = np.sqrt(np.average((u - mean) ** 2, weights=forward))
    row = dict(
        case=Path(source["case"]).name,
        step=source["step"],
        pressure_Pa=source["P"],
        beta_pct=source["beta"],
        z_hole_mm=round(z - distance, 5),
        dz_mm=distance,
        z_mm=z,
        radius_mm=radius,
        core_mm=core,
        phi_reference=source["target"],
        phi_mean=mean,
        phi_core=tagged[center].sum() / forward[center].sum(),
        core_share_pct=share(tagged),
        gas_share_pct=share(forward),
        core_tracer_mg_s=tagged[center].sum() * 1e6,
        forward_tracer_mg_s=tagged.sum() * 1e6,
        net_tracer_mg_s=m @ u * 1e6,
        cv=dev / mean if mean > 1e-12 else None,
        core_T_K=np.average(fields["T"][i][center], weights=forward[center]),
        phi_min=u.min(),
        phi_max=u.max(),
        outside=int(((u < 0) | (u > 1)).sum()),
    )
    if gas:
        co, ox = gas(fields, i)
        co_pos = forward * co
        row.update(
            net_CO_mg_s=m @ co * 1e6,
            tracer_low_O2_high_CO_pct=(100*tagged[(ox < np.average(ox,weights=forward)) &
                (co > np.average(co,weights=forward))].sum()/tagged.sum()
                if tagged.sum()>0 and u.min()>=0 else None),
            core_wet_O2_mol_pct=100 * np.average(ox[center], weights=forward[center]),
            overlap_CO_pct=100 * np.minimum(tagged / tagged.sum(), co_pos / co_pos.sum()).sum()
            if co_pos.sum() > 0 and tagged.sum() > 0 and u.min() >= 0
            else None,
        )
    edge = np.cumsum(counts)
    polygons = [vertices[last - n : last] for last, n in zip(edge[keep], counts[keep])]
    return row, polygons, u


def plot(cuts, folder, radius, core, ref, relative):
    cols = min(3, len(cuts))
    rows = (len(cuts) + cols - 1) // cols
    fig = Figure(figsize=(3.25 * cols + 1.25, 3.4 * rows + 0.55), layout="constrained")
    FigureCanvasAgg(fig)
    axes = fig.subplots(rows, cols, squeeze=False).ravel()
    for ax, (rec, polygons, u) in zip(axes, cuts):
        pc = PolyCollection(
            polygons,
            array=u / ref if relative else u,
            edgecolors="none",
            antialiased=False,
            cmap="viridis",
            rasterized=True,
        )
        pc.set_clim(0, 2.5 if relative else 1)
        ax.add_collection(pc)
        ax.add_patch(Circle((0, 0), core, fill=False, edgecolor="white", linestyle="--", linewidth=1))
        ax.set(
            xlim=(-radius, radius),
            ylim=(-radius, radius),
            aspect="equal",
            xlabel="x (mm)",
            ylabel="y (mm)",
            title=f"z = {rec['z_mm']:g} mm    +{rec['dz_mm']:g} mm",
        )
    for ax in axes[len(cuts) :]:
        ax.set_visible(False)
    label = "Tracer / inlet mixed fraction" if relative else "Secondary-air mass fraction"
    fig.colorbar(pc, ax=list(axes), shrink=0.82, extend="both", label=label)
    r = cuts[0][0]
    fig.suptitle(
        f"{r['pressure_Pa'] / 1000:g} kPa    |    {r['beta_pct']:g}% secondary air    |    step {r['step']}"
    )
    for ext in (".png", ".pdf"):
        fig.savefig(folder / (("normalized" if relative else "absolute") + ext), dpi=190)
    fig.clear()


def analyze(case, base, traced, source, folder, offsets=DEFAULT_OFFSETS, radius=24, core=12, hole=None):
    from tracer_species import load_species

    folder.mkdir(exist_ok=True, parents=True)
    warnings = []
    with h5py.File(case) as c, h5py.File(base) as d, h5py.File(traced) as t:
        cells = d["results/1/phase-1/cells"]
        phi = t["results/1/phase-1/cells/SV_UDS_0/1"][:]
        n = source["cells"]
        if len(phi) != n or not np.isfinite(phi).all():
            raise ValueError("示踪数据不匹配")
        loc = geometry(c) if hole is None else hole
        levels = {f"Z{x:g}": round(loc + x, 5) for x in offsets}
        if len(levels) != len(offsets) or not 0 < core < radius:
            raise ValueError("重复截面或半径参数有误")
        fields = {key: cells[f"SV_{key}/1"][:n] for key in ("DENSITY", "W", "T")}
        try:
            gas, fingerprint = load_species(c, source)
            fields.update(
                {key: cells[f"SV_{key}/1"][:n] for key in ("PREMIXC", "FMEAN", "GVAR", "FVAR", "PDF_MW")}
            )
        except (OSError, ValueError, KeyError, IndexError, AttributeError) as exc:
            gas = None
            warnings.append(f"未重构 CO 与 O₂，表格缺失或超出已验证格式。{exc}")
        cuts = []
        for key, poly in cut_mesh(c["meshes/1"], n, levels, skip_empty=True):
            z = levels[key]
            try:
                cuts.append(section(poly, fields, phi, source, z, round(z - loc, 5), radius, core, gas))
            except ValueError as exc:
                warnings.append(str(exc))
                if gas:
                    try:
                        cuts.append(
                            section(poly, fields, phi, source, z, round(z - loc, 5), radius, core, None)
                        )
                    except ValueError:
                        pass
    if not cuts:
        raise ValueError("有效流体截面为空，请检查孔位、轴向和截面距离")
    missing = set(levels.values()) - {r["z_mm"] for r, _, _ in cuts}
    if missing:
        warnings.append(f"以下截面无可用流体数据，已跳过 z/mm {sorted(missing)}")
    rows = [r for r, _, _ in cuts]
    if gas:
        for row in rows:
            row["flamelet_sha256"] = fingerprint
    save(folder / "sections.csv", rows)
    for relative in (False, True):
        plot(cuts, folder, radius, core, source["target"], relative)
    return rows, warnings


def report_html(folder, groups):
    columns = [
        ("dz_mm", "孔后距离 mm"),
        ("z_mm", "轴向位置 mm"),
        ("core_tracer_mg_s", "中心示踪 mg/s"),
        ("core_share_pct", "中心份额 %"),
        ("phi_core", "中心来源分数"),
        ("cv", "截面 CV"),
        ("core_T_K", "中心温度 K"),
        ("net_CO_mg_s", "净 CO mg/s"),
        ("overlap_CO_pct", "CO 重叠 %"),
        ("tracer_low_O2_high_CO_pct", "低氧高 CO 区二次风 %"),
    ]
    out = [
        """<!doctype html><meta charset="utf-8"><title>二次风示踪</title>
<style>body{font:16px/1.6 system-ui;color:#16324b;max-width:1150px;margin:auto;padding:3%}h2,a{color:#006964}
table{font-variant-numeric:tabular-nums;width:100%;border-collapse:collapse}td,th{padding:7px;border-bottom:1px solid #ccc;text-align:right}
th{background:#edf6f5}img{width:100%}summary{cursor:pointer}strong{color:#a34911}</style>
<h1>二次风示踪与截面输运</h1><a href="comparison.csv">下载全部截面 CSV</a>
<p>标量表示二次风来源质量分数。正向质量流率按密度、正轴向速度和切片面积计算。中心份额的分母为全截面正向示踪通量。
CV 为正向质量流率加权标准差除以均值。回流可导致重复穿越。归一图以包含燃油的入口完全混合值为 1。三角标记表示色标外仍可能有数据。</p>
<p>仅在支持的 FGM 表和火焰面文件可用时重构 CO 与湿基氧。重叠度为正向示踪和 CO 通量各自归一化后逐单元取小求和。净对流量不能直接代表化学消耗。
tracer_low_O2_high_CO_pct 为低于截面正向质量流量加权平均氧摩尔分数且超过平均 CO 质量分数区域的二次风正向通量占比。默认 Sc 和湍流 Sc 均为 0.70。燃烧基场需独立判断稳定性。</p>"""
    ]

    def show(v):
        return f"{v:.5g}" if v is not None else "—"

    if len(groups)>1 or (groups and len(groups[0][1])>1):
        out.append(
            "<h2>沿程比较</h2><p>以孔心为距离起点。不同孔位的同一相对距离具有不同的轴向坐标。图例编号对应下方的工况目录。</p>"
        )
        for k in range(0, len(groups), 8):
            name = f"transport_{k // 8 + 1}"
            compare(folder / name, groups[k : k + 8])
            compare(folder / (name+"_z"), groups[k : k + 8], "z_mm")
            out.append(f'<h3>全局轴向坐标</h3><img src="{name}_z.png" alt="轴向比较"><a href="{name}_z.pdf">下载轴向曲线 PDF</a><h3>孔后距离</h3>')
            out.append(f'<img src="{name}.png" alt="沿程比较"><a href="{name}.pdf">下载曲线 PDF</a>')
    for sub, rows, info, notes in groups:
        r = rows[0]
        out.append(f"<h2>{html.escape(r['case'])} · {r['step']} 步</h2>")
        out.append(
            f"<p>孔心 {r['z_hole_mm']:g} mm，中心半径 {r['core_mm']:g} mm，截面半径 {r['radius_mm']:g} mm。"
            f"示踪残差 {info['uds_scaled_residual']:.3g}，通量偏差 {info['tracer_imbalance_pct']:.4f}%，"
            f"全域范围 {info['min_phi']:.5g} 至 {info['max_phi']:.5g}。"
            f'<a href="{sub}/check.json">检查记录</a> · <a href="{sub}/sections.csv">截面数据</a></p>'
        )
        if info["min_phi"] < 0 or info["max_phi"] > 1:
            out.append("<p><strong>全域存在越界值，需复核局部场。CSV 保留截面原始极值。</strong></p>")
        if not info["uds_goal_met"]:
            out.append("<strong>未达 1e-10 残差目标，需复核监测与局部指标。</strong>")
        if any(r["outside"] for r in rows):
            out.append("<strong>截面有超出 0–1 的单元，见 CSV 原值。</strong>")
        out.extend("<p><strong>" + html.escape(n) + "</strong></p>" for n in notes)
        out.append(
            '<div style="overflow:auto"><table><tr>'
            + "".join(f"<th>{label}</th>" for _, label in columns)
            + "</tr>"
        )
        for row in rows:
            out.append("<tr>" + "".join(f"<td>{show(row.get(k))}</td>" for k, _ in columns) + "</tr>")
        out.append("</table></div>")
        for key, label in [("normalized", "归一分布"), ("absolute", "二次风来源质量分数")]:
            out.append(
                f'<details {"open" if key == "normalized" else ""}><summary>{label}</summary><img loading="lazy" alt="{label}" src="{sub}/{key}.png"><a href="{sub}/{key}.pdf">下载 PDF</a></details>'
            )
    save(folder / "comparison.csv", [row for _, rows, _, _ in groups for row in rows])
    (folder / "index.html").write_text("\n".join(out), "utf8")


def compare(path, groups, coordinate="dz_mm"):
    keys = [
        ("core_tracer_mg_s", "Core tracer (mg/s)"),
        ("core_share_pct", "Core share (%)"),
        ("cv", "Cross-section CV"),
        ("core_T_K", "Core temperature (K)"),
    ]
    if any(row.get("net_CO_mg_s") is not None for _, rows, _, _ in groups for row in rows):
        keys += [("net_CO_mg_s", "Net CO convection (mg/s)"), ("overlap_CO_pct", "CO overlap (%)")]
        if any(row.get("tracer_low_O2_high_CO_pct") is not None for _, rows, _, _ in groups for row in rows):
            keys += [("tracer_low_O2_high_CO_pct","Tracer in low-O2 / high-CO region (%)"),
                     ("core_wet_O2_mol_pct","Core wet O2 (mol %)")]
    fig = Figure(figsize=(11, 3.4 * len(keys) // 2 + 1.2))
    FigureCanvasAgg(fig)
    axs = fig.subplots(len(keys) // 2, 2).ravel()
    for n, (sub, rows, _, _) in enumerate(groups):
        values = sorted(rows, key=lambda r: r[coordinate])
        first = values[0]
        label = (
            f"{sub}   {first['pressure_Pa'] / 1000:g} kPa  Z{first['z_hole_mm']:g}  {first['beta_pct']:g}%"
        )
        for ax, (key, _) in zip(axs, keys):
            ax.plot(
                [r[coordinate] for r in values],
                [r.get(key) for r in values],
                label=label,
                marker="os^DvPhX"[n],
                ms=4,
                lw=1.5,
            )
    for ax, (_, ylabel) in zip(axs, keys):
        ax.set(xlabel="Distance from jet plane (mm)" if coordinate=="dz_mm" else "Axial position z (mm)", ylabel=ylabel)
        ax.grid(axis="y", alpha=0.24)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
    fig.legend(*axs[0].get_legend_handles_labels(), loc="upper center", ncol=3, fontsize=8, frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.88))
    for ext in [".png", ".pdf"]:
        fig.savefig(path.with_suffix(ext), dpi=175)
    fig.clear()
