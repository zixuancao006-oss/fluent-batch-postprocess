"""Local queue snapshots, heater inventory and live charts."""
import csv
from dataclasses import asdict, replace
from datetime import datetime
import json
from pathlib import Path
import re
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from uuid import uuid4

from run_outputs import file_stamp
from quality import summary


def configure(app):
    app.snapshots = app.preferences.parent / "queues"
    app.snapshot = app.snapshots / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:6]+".json")
    app.previous_snapshot = None
    entries = [("工况库…", inventory), ("实时监控…", trends), ("检查点间隔…", interval),
               ("从检查点补算剩余步", resume_points), ("恢复队列…", restore)]
    for name, fn in entries:
        app.more.add_command(label=name, command=lambda f=fn:f(app))
    if app.snapshots.is_dir() and any(app.snapshots.glob("*.json")):
        app.notice.set("上次的任务已保存在本机。可从「更多功能 → 恢复队列」选择。")


def interval(app):
    n = simpledialog.askinteger("检查点","每隔多少步另存一次？输入 5 的倍数，0 关闭。\n每个任务保留最近两份，需预留相应磁盘空间。",
                                initialvalue=app.checkpoint_every, minvalue=0, parent=app.root)
    if n is not None:
        if n % 5:
            return messagebox.showwarning("检查点","请输入 5 的倍数。",parent=app.root)
        app.checkpoint_every=n
        if app.save_preferences():
            app.notice.set("已保存，将用于后续启动的任务。")


def snapshot(app):
    if not app.rows:
        return
    try:
        records=[]
        for row in app.rows:
            values={k:v for k,v in vars(row).items() if k not in ("route","quality","message")}
            values["stamps"]={k:file_stamp(p) for k in ("case","data","pdf_table","saved_data")
                              if (p:=values.get(k)) and p.is_file()}
            records.append(values)
        obj=dict(version=1, rows=records, iterations=app.default_iterations.get(),
                 output_root=app.output_root, post=asdict(app.post_options), outputs=asdict(app.output_options))
        encoded=json.dumps(obj, ensure_ascii=False, default=lambda v:sorted(v) if isinstance(v,frozenset) else str(v))
        if encoded==app.previous_snapshot:
            return
        app.snapshots.mkdir(parents=True,exist_ok=True)
        tmp=app.snapshot.with_suffix(".tmp")
        tmp.write_text(encoded,encoding="utf8")
        tmp.replace(app.snapshot)
        app.previous_snapshot=encoded
    except OSError as exc:
        app.notice.set(f"队列快照未保存：{exc}")


def from_point(row):
    from run_outputs import verify_data
    cp=row.checkpoint
    data=Path(cp["path"])
    if cp["stamp"]!=[file_stamp(row.case),file_stamp(data)] or cp["left"]<=0:
        raise ValueError(f"检查点已改变或无需补算：{data}")
    verify_data(data)
    return replace(row, data=data, iterations=cp["left"], resume_stamp=cp["stamp"],
                   saved_data=None, saved_stamp=None, state="", overwrite_data=False, checkpoint=None,
                   message=f"从累计 {cp.get('step','—')} 步检查点继续，另存新 Data", quality=None)


def resume_points(app):
    if app.running:
        return app.notice.set("本轮结束后再恢复检查点。")
    try:
        updates={int(i):from_point(app.rows[int(i)]) for i in app.tree.selection()
                 if app.rows[int(i)].checkpoint and not app.rows[int(i)].saved_data}
        for i,r in updates.items():
            r.refresh_route(app.output_root)
            app.rows[i]=r
        app.render()
        app.notice.set(f"已恢复 {len(updates)} 项。请核对剩余步数和新路径。")
    except (OSError, ValueError, RuntimeError) as exc:
        messagebox.showwarning("检查点不可用",str(exc),parent=app.root)


def restore(app):
    from fluent_batch import CaseRow, portable_route, PostOptions, RunOutputs, positive_integer
    if app.running or app.tracing:
        return
    paths=sorted(app.snapshots.glob("*.json"),key=lambda p:p.stat().st_mtime,reverse=True)
    if not paths:
        return app.notice.set("暂无已保存队列。")
    name=filedialog.askopenfilename(parent=app.root,initialdir=app.snapshots,initialfile=paths[0].name,
                                    title="选择队列快照",filetypes=[("队列","*.json")])
    if not name:
        return
    if app.rows and not messagebox.askyesno("恢复队列","当前列表将替换为所选队列，原文件保留。",parent=app.root):
        return
    try:
        obj=json.loads(Path(name).read_text(encoding="utf8"))
        if obj["version"]!=1:
            raise ValueError("不支持的版本")
        positive_integer(obj["iterations"].strip())
        out=Path(obj["output_root"]) if obj["output_root"] else None
        post=obj["post"]
        post["selected"]=frozenset(post["selected"])
        for k in ("wall_reference","outlet_reference"):
            if post[k]:
                post[k]=Path(post[k])
        opts=obj["outputs"]
        for k in ("monitor_names","animation_names"):
            opts[k]=tuple(opts[k])
        post,opts=PostOptions(**post),RunOutputs(**opts)
        rows=[]
        skipped=[]
        for rec in obj["rows"]:
            stamps=rec.pop("stamps")
            for key in ("case","data","pdf_table","folder","saved_data"):
                if rec[key]:
                    rec[key]=Path(rec[key])
            try:
                for key in ("case","data","pdf_table","saved_data"):
                    if rec[key] and stamps.get(key)!=file_stamp(rec[key]):
                        raise ValueError(f"{key} 文件有变化")
                row=CaseRow(route=portable_route(rec["case"]),**rec)
                if not row.saved_data and row.checkpoint:
                    row=from_point(row)
                if not row.saved_data:
                    row.state=""
                row.refresh_route(out)
                rows.append(row)
            except (OSError,ValueError,RuntimeError) as exc:
                skipped.append(f"{rec['case'].name}  {exc}")
        if skipped:
            messagebox.showwarning("已跳过待核对项","\n".join(skipped[:10]),parent=app.root)
        if not rows:
            return
        app.post_options,app.output_options,app.output_root=post,opts,out
        app.post_summary.set(f"已选 {len(post.selected)} 项输出")
        app.rows=rows
        app.default_iterations.set(obj["iterations"])
        app.render(0)
        app.notice.set(f"已恢复 {len(rows)} 项，跳过 {len(skipped)} 项。已保存行不再求解，启动前请核对设置。")
    except (TypeError,KeyError,ValueError,OSError,AttributeError) as exc:
        messagebox.showwarning("快照无法恢复",str(exc),parent=app.root)


def parse_name(name):
    m=re.fullmatch(r"P([\dp]+)_M(\d+)_(NH|Z(\d+)_(\d+)D([\dp]+))_B([\dp]+)(_CAP|_ALT)?",name,re.I)
    if not m:
        return {}
    p,mass,shape,z,count,diam,b,tag=m.groups()
    number=lambda v:float(v.lower().replace("p","."))
    return dict(p=number(p),air=int(mass)/100,z=int(z) if z else None,n=int(count or 0),
                diameter=number(diam) if diam else None,beta=number(b),
                mode="无孔" if not z else "封口" if tag=="_CAP" else "分流")


def index_project(root):
    from case_info import inspect_case
    from portable import discover_cases
    from paper_archive import choose, saved_step
    import h5py
    ledger={}
    if (root/"命名对照.csv").is_file():
        with (root/"命名对照.csv").open(encoding="utf-8-sig") as f:
            ledger={r["统一名称"]:r for r in csv.DictReader(f)}
    items=[]
    for case in discover_cases(root):
        if any(p.startswith(("90_","91_")) for p in case.relative_to(root).parts):
            continue
        name=case.name[:-7] if case.name.lower().endswith(".cas.h5") else case.stem
        rec=ledger.pop(name,{})
        step=data=air=beta=None
        flags=[]
        meta=inspect_case(case)
        try:
            tags=parse_name(name)
            if tags:
                with h5py.File(case) as h:
                    text=h["settings/Thread Variables"][0].decode(errors="ignore")
                    flows={}
                    for x in text.split("(39 ("):
                        m=re.match(r"\d+ mass-flow-inlet (\S+) ",x)
                        if m:
                            flows[m[1]]=float(re.search(r"\(mass-flow \(constant \. ([^ )]+)",x)[1])
                    sec=flows.get("inlet_air2",0.)
                    air=round(1000*(flows["inlet_air"]+sec),6)
                    beta=round(100000*sec/air,4)
                if (abs(tags["air"]-air)>.01 or abs(tags["beta"]-beta)>.3
                        or abs(tags["p"]*1000-(meta.pressure or 0))>=1):
                    flags.append("标签与边界待核")
            data=choose(case)
            if data:
                with h5py.File(data) as h:
                    step=saved_step(h)
                    ref=Path(h["settings/Case File"][0].decode().replace("\\","/")).name
                    if ref.casefold()!=case.name.casefold():
                        flags.append("旧名待验")
                if rec.get("累计步") and str(step)!=rec["累计步"]:
                    flags.append("登记步不同")
        except Exception as exc:
            flags.append("待核 "+str(exc))
        if ledger is not None and not rec and (root/"命名对照.csv").exists():
            flags.append("表外")
        state="已有解" if data else "待核" if flags and "待核" in str(flags) else "未算"
        items.append((case,data,(name,state,step,rec.get("累计步"),air,beta,
                                tags.get("mode") if tags else "",tags.get("z") if tags else "",
                                tags.get("n") if tags else "",tags.get("diameter") if tags else "",
                                " / ".join(flags))))
    for name,rec in ledger.items():
        items.append((None,None,(name,"缺 Case","",rec.get("累计步"))))
    return items


def inventory(app):
    if app.running:
        return app.notice.set("请在本轮结束后导入工况库。")
    directory=filedialog.askdirectory(parent=app.root,title="选取项目根目录（可含命名对照.csv）")
    if not directory:
        return
    try:
        rows=index_project(Path(directory))
    except Exception as exc:
        return messagebox.showwarning("读取工况库失败",str(exc),parent=app.root)
    w=tk.Toplevel(app.root)
    w.title("工况库 · 实际供气与登记核对")
    w.geometry("1120x550")
    w.transient(app.root)
    w.grab_set()
    top=ttk.Frame(w,padding=10)
    top.pack(fill="x")
    query=tk.StringVar(w)
    ttk.Label(top,text="名称 / 状态 / 注记").pack(side="left")
    ttk.Entry(top,textvariable=query,width=25).pack(side="left",padx=8)
    count=ttk.Label(top)
    count.pack(side="left")
    cols=("工况","状态","保存步","登记步","空气 g/s","分流 %","类型","Z mm","孔数","D mm","注记")
    t=ttk.Treeview(w,columns=cols,show="headings")
    for key,width in zip(cols,(265,65,62,62,94,80,54,58,45,62,175)):
        t.heading(key,text=key)
        t.column(key,width=width,minwidth=40)
    def refresh(*_):
        t.delete(*t.get_children())
        for i,(_,_,values) in enumerate(rows):
            if query.get().casefold() in str(values).casefold():
                t.insert("","end",iid=str(i),values=["—" if v is None else v for v in values])
        count.config(text=f"{len(t.get_children())} 项 · Ctrl / Shift 多选")
    def add():
        from fluent_batch import CaseRow,portable_route
        added=0
        for i in t.selection():
            c,d,v=rows[int(i)]
            if not c or v[1]=="待核" or any(r.case==c for r in app.rows):
                continue
            app.rows.append(CaseRow(c,portable_route(c,folder=app.output_root),data=d,post_only=bool(d)))
            added+=1
        app.render()
        app.notice.set(f"加入 {added} 项。已有解以已算 Case 导入，选中后可续算。跳过缺文件、待核和重复项。")
        w.destroy()
    ttk.Button(top,text="导入选中项",command=add).pack(side="right")
    query.trace_add("write",refresh)
    refresh()
    bar=ttk.Scrollbar(w,command=t.yview)
    bar.pack(side="right",fill="y")
    t.configure(yscrollcommand=bar.set)
    t.pack(fill="both",expand=True)


def trends(app):
    w=tk.Toplevel(app.root)
    w.title("实时监控 · 在主窗口选取案例")
    w.geometry("860x500")
    import run_policy
    machine=ttk.Label(w,foreground="#087c73")
    machine.pack(pady=6)
    text=ttk.Label(w,wraplength=800,padding=10)
    text.pack(fill="x")
    field=tk.StringVar(w,value="湿 CO / ppm")
    names=["出口温度 / K","净流量 / g/s","湿 CO / ppm","O₂ / %"]
    combo=ttk.Combobox(w,textvariable=field,values=names,state="readonly")
    combo.pack()
    canvas=tk.Canvas(w,bg="white",highlightthickness=0)
    canvas.pack(fill="both",expand=True,padx=14,pady=12)
    def refresh():
        i=app.selected_index()
        folder=(app.rows[i].route.folder if i is not None else None) or app.output_root or Path.cwd()
        machine.configure(text=run_policy.resources(folder))
        canvas.delete("all")
        if i is not None:
            r=app.rows[i]
            q=r.quality or {}
            text.config(text=r.case.name+" · "+summary(q)+"\n"+q.get("speed","每 50 步刷新，历史结果可先点质量筛查"))
            residual=q.get("residual",{})
            choices=names+list(residual)
            combo.configure(values=choices)
            key=field.get()
            if key not in choices:
                key=names[2]
                field.set(key)
            pts=residual.get(key,[]) if key in residual else [(v[0],v[1+names.index(key)]) for v in q.get("series",[])]
            if len(pts)>1:
                low,high=min(y for x,y in pts),max(y for x,y in pts)
                left,right=pts[0][0],pts[-1][0]
                width,height=max(20,canvas.winfo_width()-110),max(10,canvas.winfo_height()-55)
                for j in range(5):
                    y=15+j*height/4
                    canvas.create_line(80,y,width+80,y,fill="#e1ebee")
                    canvas.create_text(74,y,text=f"{high-j*(high-low)/4:.5g}",anchor="e")
                for j in range(6):
                    canvas.create_text(80+j*width/5,height+34,text=str(round(left+j*(right-left)/5)))
                canvas.create_line(*[(80+width*(x-left)/max(right-left,1),15+height*(high-y)/max(high-low,1e-20))
                                     for x,y in pts],fill="#087c73",width=2)
            else:
                canvas.create_text(25,30,text="等待监控记录，需启用四量报告或残差打印。",anchor="w")
        w.after(1200,refresh)
    refresh()
