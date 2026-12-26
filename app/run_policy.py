"""Optional iteration extension, isolated failures, local machine status."""
import ctypes
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import time


DEFAULTS = dict(auto=False, extra=500, cap=6000, window=200, drift=1., swing=10., temp=1.,
                isolate=False, retries=0, wait=60)


def validate(obj):
    values = {**DEFAULTS, **obj}
    for k in ("extra","cap","window","retries","wait"):
        v=int(values[k])
        if not (int(k!="retries") <= v <= (5 if k=="retries" else 3600 if k=="wait" else 2147483647)):
            raise ValueError("请检查正整数参数，许可重试 0–5 次，等待 1–3600 秒。")
        values[k]=v
    if values["window"] < 10 or values["window"] > 50000:
        raise ValueError("统计窗为 10–50000 步。")
    for k in ("drift","swing","temp"):
        v=float(values[k])
        if not isfinite(v) or v<=0:
            raise ValueError("变化阈值必须为有限正数。")
        values[k]=v
    if any(type(values[k]) is not bool for k in ("auto","isolate")):
        raise ValueError("开关类型无效")
    return values


def limits(policy):
    return {k:policy[k] for k in ("window","drift","swing","temp") if policy and k in policy}


def extension(policy, q, current, overwrite):
    if (not policy or not policy["auto"] or overwrite or q.get("step")!=current or q.get("reason")
            or q.get("label")!="需观察" or not set(q["flags"]) <= {"温度漂移","CO 波动","CO 漂移"}):
        return 0
    return max(0,min(policy["extra"],policy["cap"]-current))


def isolated(policy, reason):
    if not policy["isolate"] or re.search("mpi|license|licence|许可|启动失败|空间不足|disk full",reason,re.I):
        return False
    return bool(re.search("配套|找不到.*(?:Data|Case|PDF)|文件已变化|起始 Data|燃烧模型|网格|瞬态|结果已存在|"
                          "归档与原|文件有变动|启用了自动|Execute Commands|file signature not found|"
                          "not a valid|不匹配|truncated file|floating point exception|divergence|发散",reason,re.I))


def launch(func, policy, report, **kwargs):
    opts=policy or DEFAULTS
    for attempt in range(opts["retries"]+1):
        try:
            return func(**kwargs)
        except Exception as exc:
            if attempt>=opts["retries"] or not re.search(
                r"license.*(?:not available|unavailable|checkout failed|denied|limit|already reached)|"
                r"licensed number of users|no licenses? available|许可.*(?:不足|占用|不可用)",str(exc),re.I):
                raise
            report(-1,"info",f"许可证暂不可用，等待 {opts['wait']} 秒后重试 {attempt+1}/{opts['retries']}")
            time.sleep(opts["wait"])


def describe(p):
    auto=f"自动续算 +{p['extra']}，累计上限 {p['cap']}（仅另存）" if p["auto"] else "固定步数"
    mode="单例错误隔离" if p["isolate"] else "失败停止补位"
    return f"{auto} · {mode} · 许可重试 {p['retries']} 次"


def configure(app):
    import tkinter as tk
    from tkinter import ttk, messagebox
    if app.running:
        return app.notice.set("运行期间不修改调度策略。")
    w=tk.Toplevel(app.root)
    w.title("自动续算与容错")
    w.transient(app.root)
    w.grab_set()
    f=ttk.Frame(w,padding=16)
    f.pack(fill="both")
    fields={}
    labels=["启用自动续算（仅另存任务）","每轮追加步数","自动追加的累计步数上限",
            "相邻窗长度 / 步","CO 漂移阈值 / %","CO 峰峰比阈值 / %","温差阈值 / K",
            "隔离单例错误，继续其他任务（每例独立会话）","许可不足重试次数（0–5）","每次重试前等待 / 秒"]
    for i,(k,label) in enumerate(zip(DEFAULTS,labels)):
        if type(DEFAULTS[k]) is bool:
            v=tk.BooleanVar(w,value=app.policy[k])
            ttk.Checkbutton(f,text=label,variable=v).grid(row=i,columnspan=2,sticky="w",pady=5)
        else:
            v=tk.StringVar(w,value=str(app.policy[k]))
            ttk.Label(f,text=label).grid(row=i,column=0,sticky="w",pady=4)
            ttk.Entry(f,textvariable=v,width=12).grid(row=i,column=1,sticky="e")
        fields[k]=v
    ttk.Label(f,wraplength=460,text="完成指定步数后，仅当最新完整监测窗提示漂移或波动才自动追加。低温、流向异常、监控不足及覆盖任务均不追加。质量平衡在最终保存后核验。上限不削减手动指定的步数。").grid(row=10,columnspan=2,pady=10)
    def apply():
        try:
            app.policy=validate({k:v.get() for k,v in fields.items()})
        except ValueError as exc:
            return messagebox.showwarning("设置无效",str(exc),parent=w)
        if app.save_preferences():
            app.notice.set(describe(app.policy))
        w.destroy()
    ttk.Button(f,text="应用并记住",command=apply).grid(row=11,column=1)


def resources(folder):
    path=Path(folder)
    while not path.exists() and path!=path.parent:
        path=path.parent
    parts=[]
    try:
        parts.append(f"{path.anchor} 可用 {shutil.disk_usage(path).free/2**30:.1f} GB")
        if os.name=="nt":
            kernel=ctypes.windll.kernel32
            mem=(ctypes.c_ulonglong*8)()
            mem[0]=64
            if kernel.GlobalMemoryStatusEx(ctypes.byref(mem)):
                parts.append(f"内存可用 {mem[2]/2**30:.1f} / {mem[1]/2**30:.1f} GB")
            a,b,c=ctypes.c_ulonglong(),ctypes.c_ulonglong(),ctypes.c_ulonglong()
            if kernel.GetSystemTimes(ctypes.byref(a),ctypes.byref(b),ctypes.byref(c)):
                total=b.value+c.value
                prev=getattr(resources,"prev",None)
                if prev and total>prev[0]:
                    parts.append(f"CPU {100*(1-(a.value-prev[1])/(total-prev[0])):.0f}%")
                resources.prev=(total,a.value)
        else:
            parts.append(f"1 分钟负载 {os.getloadavg()[0]:.1f}")
            if Path("/proc/meminfo").exists():
                available=re.search(r"MemAvailable:\s*(\d+)",Path("/proc/meminfo").read_text())
                if available:
                    parts.append(f"内存可用 {int(available[1])/2**20:.1f} GB")
    except (OSError,AttributeError):
        pass
    return "   ·   ".join(parts)
