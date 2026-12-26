"""Offline figures and comparison exports for the FGM heater study."""
import csv
import json
from pathlib import Path
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.collections import PolyCollection
from paper_archive import save, digest
from paper_tecplot import SCALES


def figure(width=7, height=4):
    fig=Figure(figsize=(width,height),layout="constrained")
    FigureCanvasAgg(fig)
    return fig,fig.subplots()


def draw_plane(folder, key, poly, values, fields):
    _,_,_,vertices,counts=poly
    edges=np.cumsum(counts)
    cells=[vertices[end-n:end] for end,n in zip(edges,counts)]
    cross=key.startswith("Z")
    for name in fields:
        column,low,high,_=SCALES[name]
        fig,ax=figure(6 if cross else 10,5 if cross else 4.5)
        pc=PolyCollection(cells,array=values[:,column-3],edgecolors="none",antialiased=False,cmap="inferno" if name=="T" else "viridis")
        pc.set_clim(low,high)
        ax.add_collection(pc)
        ax.set(aspect="equal", xlim=(-28,28) if cross else (0,280),
               ylim=(-28,28) if cross else (-60,60), xlabel="x (mm)" if cross else "z (mm)",
               ylabel="x (mm)" if key=="Y0" else "y (mm)",title=key+"   /   "+name)
        fig.colorbar(pc,ax=ax,extend="both",label={"T":"K","W":"m/s"}.get(name,name))
        fig.savefig(folder/f"{key}_{name}.png",dpi=170)
        fig.clear()


def wall_map(folder, xyz, temp):
    angle=np.degrees(np.arctan2(xyz[:,1],xyz[:,0]))
    z=xyz[:,2]*1000
    fig,ax=figure(9,3.6)
    m=ax.scatter(z,angle,c=temp,s=5,marker="s",linewidths=0,vmin=275,vmax=1200,cmap="inferno")
    ax.set(xlabel="z (mm)",ylabel="Angle (deg)",ylim=(-180,180),title="Outer glass wall | face centres")
    fig.colorbar(m,ax=ax,extend="both",label="K")
    fig.savefig(folder/"glass.png",dpi=170)
    fig.clear()


def read_csv(p):
    with p.open(encoding="utf-8-sig",newline="") as f:
        return list(csv.DictReader(f))


def legacy_trace(root, out, rows, log):
    """Re-analyze only verified MAIN snapshots, never the trial or intermediate solutions."""
    from tracer import pair, report, dump
    from tracer_analysis import analyze, report_html
    from case_info import table_files, index_tables, match_table
    groups=[]
    dest=out/"trace-review"
    by_name={r["case"]:r for r in rows}
    for case in sorted(root.glob("*_UDS_MAIN/*_UDS_MAIN.cas.h5")):
        name=case.name.removesuffix("_UDS_MAIN.cas.h5")
        if name not in by_name:
            continue
        try:
            r=by_name[name]
            src=read_csv(out/r["folder"]/"sources.csv")[0]
            c,d=Path(src["case"]),Path(src["data"])
            traced,=case.parent.glob("*_UDS_MAIN_I*.dat.h5")
            meta=pair(c,d)
            details=report(case,traced,d,meta)
            if (details["changed_solved_fields"]
                    or abs(details["tracer_imbalance_pct"])>=.5 or details["uds_scaled_residual"]>=1.e-8
                    or details["outlet_backflow_kg_s"]>0):
                raise ValueError("旧示踪与当前冻结基场或守恒检查不符")
            pdf=match_table(c,index_tables(table_files(root.parent)))
            sub=dest/r["folder"]
            sub.mkdir(parents=True)
            meta.update(case_sha256=digest(c),data_sha256=digest(d),pdf=str(pdf or ""),
                        archived_tracer=str(traced))
            values,notes=analyze(c,d,traced,meta,sub)
            notes.append(f"历史示踪，未验证出口监控末窗。温度取原燃烧场，示踪存档与基场的最大温差 {details['max_abs_dT']:.3g} K。")
            meta["review_notes"]=" / ".join(notes)
            dump(sub/"source.json",meta)
            dump(sub/"check.json",details)
            groups.append((r["folder"],values,details,notes))
        except Exception as exc:
            log(f"旧示踪待核 {case.name}：{exc}")
    if groups:
        report_html(dest,groups)
    return dest


def attach_trace(root, out, rows, log):
    if Path(root).name=="91_UDS":
        root=legacy_trace(Path(root),out,rows,log)
    sources={}
    for r in rows:
        info=read_csv(out/r["folder"]/"sources.csv")[0]
        sources[(info["case_sha256"],info["data_sha256"])]=r
    result=[]
    for path in sorted(Path(root).rglob("source.json")):
        try:
            folder=path.parent
            if not (folder/"sections.csv").is_file():
                continue
            s=json.loads(path.read_text(encoding="utf-8-sig"))
            keys=tuple(s.get(key+"_sha256") or digest(folder/("base."+ext+".h5"))
                       for key,ext in (("case","cas"),("data","dat")))
            r=sources.get(keys)
            if not r or s["step"]!=r["step"]:
                log("未匹配本批基场，跳过示踪 "+str(folder))
                continue
            for v in read_csv(folder/"sections.csv"):
                if int(v["step"])!=r["step"]:
                    continue
                result.append(dict(v,case=r["case"],trace=str(folder),review=s.get("review_notes",""),glass_P95_K=r.get("glass_P95_K"),
                                   outlet_CO_dry_ppmv=r.get("CO_dry_ppmv"),quality=r["quality"]))
        except (OSError,KeyError,ValueError,TypeError) as exc:
            log(f"示踪记录未关联 {path}：{exc}")
    save(out/"trace.csv",result)
    return result


def workbook(path, sheets):
    import xlsxwriter
    with xlsxwriter.Workbook(str(path),{"strings_to_formulas":False,"strings_to_urls":False}) as book:
        header=book.add_format(dict(bold=True,bg_color="#16354B",font_color="white",valign="vcenter"))
        number=book.add_format({"num_format":"0.0000##"})
        alert=book.add_format({"font_color":"#A83218","bg_color":"#FFF0E8"})
        for title,rows in sheets:
            if not rows:
                continue
            ws=book.add_worksheet(title)
            cols=list(dict.fromkeys(k for r in rows for k in r))
            ws.freeze_panes(1,1)
            ws.set_row(0,27)
            ws.write_row(0,0,cols,header)
            ws.autofilter(0,0,len(rows),len(cols)-1)
            for j,k in enumerate(cols):
                ws.set_column(j,j,40 if k in ("case","notes","trace") else max(14,len(k)+3))
                for i,r in enumerate(rows,1):
                    value=r.get(k)
                    if isinstance(value,(float,np.floating)):
                        if np.isfinite(value):
                            ws.write_number(i,j,float(value),number)
                    elif value is not None:
                        ws.write(i,j,value,alert if str(value) in ("异常复核","需观察","失败") else None)


def export(out, rows, sections, states, options, log):
    trace=attach_trace(options["trace_root"],out,rows,log) if options.get("trace_root") else []
    try:
        workbook(out/"study.xlsx",[("工况汇总",rows),("截面",sections),("二次风示踪",trace),("运行记录",states)])
    except (ImportError,OSError,ValueError) as exc:
        log(f"Excel 未生成，请检查 XlsxWriter 依赖或磁盘：{exc}")
    sanitized=[{k:(None if isinstance(v,float) and not np.isfinite(v) else v) for k,v in r.items()} for r in rows]
    payload=json.dumps(sanitized,ensure_ascii=False,default=lambda x:x.item(),allow_nan=False).replace("</","<\\/")
    page=Path(__file__).with_name("comparison.html").read_text("utf8")
    (out/"compare.html").write_text(page.replace("/*CASES*/",payload),encoding="utf8")
