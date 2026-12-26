"""Offline overview. All field images are the files exported by Tecplot 360."""

from html import escape
from pathlib import Path
from urllib.parse import quote
import shutil


def txt(value):
    if value is None or value == "":
        return "—"
    if isinstance(value, float):
        return f"{value:.5g}"
    return escape(str(value))


def table(rows, columns):
    return (
        '<div class="scroll"><table><tr>'
        + "".join("<th>" + escape(v) + "</th>" for v in columns.values())
        + "</tr>"
        + "".join("<tr>" + "".join("<td>" + txt(r.get(k)) + "</td>" for k in columns) + "</tr>" for r in rows)
        + "</table></div>"
    )


def report(out, rows, states, options):
    guide = Path(__file__).with_name("论文后处理说明.html")
    if guide.exists():
        shutil.copyfile(guide, out / guide.name)
    comparisons = compare(out, rows)
    html = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>柴油暖风机 • 论文后处理</title>
<style>
*{box-sizing:border-box}body{font:15px/1.65 "Microsoft YaHei",sans-serif;color:#19394a;background:#f4f7f8;margin:0}
main{max-width:1400px;margin:auto;padding:30px 3vw}header{background:#123647;color:white;padding:26px 32px}
h1{margin:4px 0;font-size:29px}header small{color:#91dacb;letter-spacing:2px}h2{margin:32px 0 8px;font-size:20px}
p{margin:5px 0 15px;color:#536b78}a{color:#006c68;text-decoration:underline;text-underline-offset:4px}
.scroll{overflow:auto;border:1px solid #dae4e7}table{width:100%;border-collapse:collapse;background:white;font-variant-numeric:tabular-nums}
td,th{padding:10px 12px;text-align:right;white-space:nowrap;font-size:14px;border-bottom:1px solid #e5ecee}th{background:#e2eeee}
td:first-child,th:first-child{text-align:left;position:sticky;left:0;background:#eaf3f3}tr:hover td{background:#e0f6f3}
nav,details,aside{padding:14px 18px;background:white;margin:12px 0}aside{border-left:4px solid #e29545}
summary{cursor:pointer;font-weight:bold}select{font:inherit;margin:4px 16px 4px 0;padding:5px 10px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,490px),1fr));gap:15px}
figure{margin:0;background:white;padding:14px}img{width:100%;display:block}figcaption{font-size:14px;font-weight:bold}
@media print{main{padding:0}header{color:#123647;background:white}.scroll{overflow:visible}td,th{padding:3px;font-size:9px}figure{break-inside:avoid}}
</style><main><header><small>柴油暖风机　 /　 指定分流　 /　 FGM</small><h1>压力、掺混与出口排放</h1>"""
    html += f"提取 {len(rows)} 组　·　跳过 {sum(r['status'] == '跳过' for r in states)} 组　·　失败 {sum(r['status'] == '失败' for r in states)} 组　·　云图 {sum(int(r.get('png_count', 0)) for r in rows)} 张</header>"
    html += (
        "<nav>"
        + "　 ".join(
            f'<a href="{quote(name)}">{txt(label)}</a>'
            for name, label in [
                ("五组数据解读.html", "五组数据解读"),
                ("verification.csv", "归档核对"),
                ("compare.html", "自由对比与自动绘图"),
                ("study.xlsx", "Excel 工作簿"),
                ("trace.csv", "二次风联表"),
                ("trace-review/index.html", "历史示踪复核"),
                ("summary.csv", "完整汇总"),
                ("pairs.csv", "成对对照"),
                ("sections.csv", "全部截面"),
                ("status.csv", "运行清单"),
                ("settings.json", "本批参数"),
                ("论文后处理说明.html", "方法与限制"),
            ]
            if (f := out / name).exists()
        )
        + "</nav>"
    )
    html += f"""<aside>本批采用末 {options["window"]} 步。窗口值来自出口质量流量加权监测，保存步浓度来自 Fluent 正向摩尔流率积分。两者分开比较。缺项用 — 表示。<br>所有工况均需复核正式求解时的热化学库和网格敏感性。提取成功不代表已收敛。</aside>"""
    if rows:
        html += "<h2>01　入口与数值检查</h2><p>体积流量按实际入口面密度积分。CM 和 CV 来自文件名，供气是否相同以积分值核对。</p>"
        html += table(
            rows,
            dict(
                case="算例",
                step="保存步",
                pressure_Pa="压力 / Pa",
                air_g_s="空气 / g·s⁻¹",
                air_L_s="空气 / L·s⁻¹",
                fuel_g_s="燃油 / g·s⁻¹",
                beta_pct="β / %",
                N="孔数",
                z_jet_mm="孔位 / mm",
                mass_err_pct="质量差 / %",
                net_W="净热流 / W",
            ),
        )
        html += "<h2>02　出口窗口统计</h2><p>漂移相对于前一个等长窗口。频谱周期单位为迭代步。峰值落在最低非零频点时可能仅反映漂移，不能解释为物理周期。</p>"
        html += table(
            rows,
            dict(
                case="算例",
                T_K_mean="温度 / K",
                CO_wet_ppmv_mean="湿 CO / ppmv",
                CO_wet_ppmv_pp="峰峰值 / ppmv",
                CO_drift_pct="漂移 / %",
                odd_minus_even_ppmv="奇−偶 / ppmv",
                CO_peak_period_iter="主周期 / 步",
                O2_wet_pct_mean="湿 O₂ / %",
            ),
        )
        html += "<h2>03　保存步出口与传热</h2><p>积分 EI 来自 CO 出口面通量。估计 EI 使用相邻单元混合物分子量。壁面热流取流体向外为正。玻璃统计取壳层外表面。</p>"
        html += table(
            rows,
            dict(
                case="算例",
                Tout_K="温度 / K",
                CO_wet_ppmv="湿 CO / ppmv",
                CO_dry_ppmv="干 CO / ppmv",
                O2_dry_pct="干 O₂ / %",
                CO2_dry_pct="干 CO₂ / %",
                CO_mg_s="CO / mg·s⁻¹",
                EI_CO_g_kg="积分 EI / g·kg⁻¹",
                quality="质量筛查",
                EI_CO_est_g_kg="估计 EI / g·kg⁻¹",
                wall_out_W="壁热流 / W",
                glass_K="玻璃均温 / K",
                glass_P95_K="玻璃 P95 / K",
            ),
        )
        html += "<h2>04　混合均匀性与高温区</h2><p>周向 CV 取 12 个等角扇区的面积平均混合分数。轴线峰温位置只描述热区，不等同于火焰前锋。</p>"
        html += table(
            rows,
            dict(
                case="算例",
                sector_CV_Z_90="周向 CV · 90 mm",
                sector_CV_Z_125="周向 CV · 125 mm",
                reverse_area_pct_90="90 mm 回流 / %",
                Zout_CV="出口 Z 的 CV",
                Tout_sd_K="出口温度 σ / K",
                axis_peak_K="轴线峰温 / K",
                axis_peak_z_mm="峰值 z / mm",
            ),
        )
        if comparisons:
            html += "<h2>成对对照</h2><p>变化量取后者减前者。按首批工况编号匹配，并核对流量、压力和几何。各项保留收敛与网格限制。</p>"
            html += table(
                comparisons,
                dict(
                    pair="对照",
                    factor="考察因素",
                    delta_T_K="Δ温度 / K",
                    CO_change_pct="湿 CO 均值变化 / %",
                    delta_sector_CV_Z_125="Δ周向 CV · 125 mm",
                    delta_glass_P95_K="Δ玻璃 P95 / K",
                    delta_wall_W="Δ壁热流 / W",
                ),
            )
        if any("wall_ref_n" in r for r in rows):
            html += "<h2>常压历史实验对照</h2><p>仅在主动勾选的常压组启用。红外与烟气分次测得，不能作为同批独立验证。</p>"
            html += table(
                rows,
                dict(
                    case="算例",
                    wall_ref_n="共同点",
                    MAE_K="MAE / K",
                    RMSE_K="RMSE / K",
                    MAPE_pct="MAPE / %",
                    minus_reference_Tout_K="出口 ΔT / K",
                    minus_reference_CO_dry_ppmv="干 CO 差 / ppmv",
                ),
            )
    walls = [(r, out / r["folder"] / "glass.png") for r in rows if (out / r["folder"] / "glass.png").exists()]
    if walls:
        html += "<h2>玻璃外壁展开 · 同色标</h2><div class='grid'>"
        for r, path in walls:
            html += f'<div>{txt(r["case"])}<img loading="lazy" src="{path.relative_to(out).as_posix()}"></div>'
        html += "</div>"
    images = [(r, p) for r in rows for p in sorted((out / r["folder"]).glob("*.png")) if "_" in p.stem]
    if images:
        html += "<h2>05　同色标对比</h2><p>选择截面与变量。点击图片打开原图。横截面显示筒芯区域，截面统计限定 r ≤ 24 mm。Z 色标上限为 0.10，超限值见 field_range.csv。</p>"
        labels = dict(T="静温 / K", W="轴向速度 / (m/s)", Z="混合分数", C="进展变量", Source="进展源项")
        for j, title in enumerate(("截面", "变量")):
            keys = dict.fromkeys(p.stem.split("_")[j] for _, p in images)
            html += title + f' <select id="s{j}" onchange="show()">'
            for k in keys:
                name = labels[k] if j else k[0].lower() + " = " + k[1:] + " mm"
                html += f'<option value="{k}">{name}</option>'
            html += "</select>"
        html += '<div class="grid">'
        for r, p in images:
            url = p.relative_to(out).as_posix()
            html += f'<figure data-view="{p.stem}" hidden><figcaption>{txt(r["case"])}　·　{r["step"]} 步</figcaption><a href="{url}"><img loading="lazy" alt="{p.stem}" data-src="{url}"></a></figure>'
        html += """</div><script>function show(){
        let view=document.querySelector('#s0').value+'_'+document.querySelector('#s1').value;
        document.querySelectorAll('figure').forEach(f=>{f.hidden=f.dataset.view!==view;
        if(!f.hidden){let im=f.querySelector('img');im.src=im.dataset.src;}})}show()</script>"""
    html += "<h2>逐组文件与提示</h2><p>点击工况展开数据文件。每组的 sources.csv 记录原件路径和指纹。各阈值只用于筛查。</p>"
    for state in states:
        html += f"<details><summary>{txt(Path(state['case']).name)}　·　{txt(state['status'])}　{txt(state['notes'])}</summary>"
        if state["folder"]:
            html += "　".join(
                f'<a href="{p.relative_to(out).as_posix()}">{p.name}</a>'
                for p in sorted((out / state["folder"]).iterdir())
                if p.suffix != ".png"
            )
        html += "</details>"
    (out / "index.html").write_text(html + "</main></html>", encoding="utf8")


def compare(out, rows):
    from paper_archive import save

    pairs = []
    by_id = {}
    for r in rows:
        by_id.setdefault(r["case"].split("_")[0], []).append(r)

    def near(a, b, tol=0.001):
        return abs(a - b) <= tol * max(abs(a), abs(b), 1e-8)

    for left, right, factor in [
        ("A02", "A03", "定质量降压"),
        ("A04", "A05", "近定体积降压"),
        ("A02", "A04", "80 kPa 供气"),
        ("A03", "A05", "60 kPa 供气"),
        ("A03", "B01", "开孔与分流"),
        ("A03", "B02", "开孔与分流"),
        ("A03", "B03", "开孔与分流"),
        ("B01", "B02", "分流比"),
        ("B02", "B03", "分流比"),
        ("B02", "C01", "轴向位置"),
        ("B02", "C02", "轴向位置"),
        ("B02", "D01", "等名义面积"),
        ("B02", "D02", "等名义孔径"),
        ("D02", "D03", "等名义面积"),
        ("B02", "D03", "同孔数变面积"),
    ]:
        if len(by_id.get(left, [])) != 1 or len(by_id.get(right, [])) != 1:
            continue
        a, b = by_id[left][0], by_id[right][0]
        if not near(a["fuel_g_s"], b["fuel_g_s"]) or a.get("window") != b.get("window"):
            continue
        if left[0] == "A" and a["N"] or right[0] == "A" and b["N"]:
            continue
        if "降压" in factor:
            if a["pressure_Pa"] <= b["pressure_Pa"]:
                continue
            key = "air_g_s" if left == "A02" else "air_L_s"
            if not near(a[key], b[key], 0.01):
                continue
        elif not near(a["pressure_Pa"], b["pressure_Pa"]):
            continue
        elif "供气" in factor:
            if not near(a["pressure_Pa"], 80000 if left == "A02" else 60000):
                continue
        else:
            if not near(a["air_g_s"], b["air_g_s"]) or not b["N"]:
                continue
            if left[0] != "A":
                if not a["N"] or (factor != "分流比" and not near(a["beta_pct"], b["beta_pct"])):
                    continue
                if factor != "轴向位置" and abs(a["z_jet_mm"] - b["z_jet_mm"]) > 0.3:
                    continue
                if factor in ("等名义面积", "分流比", "轴向位置") and not near(
                    a["hole_area_mm2"], b["hole_area_mm2"], 0.03
                ):
                    continue
                if factor == "等名义孔径" and not near(
                    a["hole_area_mm2"] / a["N"], b["hole_area_mm2"] / b["N"], 0.03
                ):
                    continue
                if factor in ("轴向位置", "分流比", "同孔数变面积") and a["N"] != b["N"]:
                    continue
        p = dict(pair=left + " → " + right, factor=factor)
        for src, dst in [
            ("T_K_mean", "delta_T_K"),
            ("sector_CV_Z_125", "delta_sector_CV_Z_125"),
            ("glass_P95_K", "delta_glass_P95_K"),
            ("wall_out_W", "delta_wall_W"),
        ]:
            if src in a and src in b:
                p[dst] = b[src] - a[src]
        if a.get("CO_wet_ppmv_mean") and "CO_wet_ppmv_mean" in b:
            p["CO_change_pct"] = 100 * (b["CO_wet_ppmv_mean"] / a["CO_wet_ppmv_mean"] - 1)
        pairs.append(p)
    save(out / "pairs.csv", pairs)
    return pairs
