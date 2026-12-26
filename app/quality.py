"""Screen heater monitors independently of successful file publication."""
import re

import numpy as np

COLUMNS = ("Iteration", "mass-t-out", "mdot-out", "mole-co-out", "mole-o2-out")


def history(folder):
    candidates = []
    for path in ([folder] if folder.is_file() else folder.glob("*.out")):
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            header = [stream.readline() for _ in range(3)]
            names = re.findall('"([^"]+)"', header[-1])
            if not set(COLUMNS) <= set(names):
                continue
            indexes = [names.index(k) for k in COLUMNS]
            rows = [[float(cols[i]) for i in indexes] for line in stream
                    if line.endswith("\n") and (cols := line.split())]
            if rows:
                candidates.append(np.array(rows))
    if len(candidates) != 1:
        raise ValueError("需要唯一的出口四量监控文件")
    a = candidates[0]
    if not np.isfinite(a).all() or not (np.diff(a[:, 0]) == 1).all():
        raise ValueError("监控非有限或步号不连续")
    a[:, 2:] *= [-1000, 1e6, 100]
    return a


def metrics(a, window=200, drift=1., swing=10., temp=1.):
    if len(a) < 2 * window:
        raise ValueError(f"监控不足 {2*window} 步")
    old, recent = a[-2*window:-window], a[-window:]
    prev, last = old.mean(axis=0), recent.mean(axis=0)
    if min(prev[3], last[3]) <= 0:
        raise ValueError("CO 均值非正")
    delta = 100 * (last[3] / prev[3] - 1)
    amplitude = 100 * np.ptp(recent[:, 3]) / last[3]
    flags = []
    for bad, name in ((abs(delta) > drift, "CO 漂移"), (amplitude > swing, "CO 波动"),
                      (abs(last[1]-prev[1]) > temp, "温度漂移"), (last[1] < 350, "低温复核"),
                      (np.min(recent[:, 2]) <= 0, "流向异常")):
        if bad:
            flags.append(name)
    return dict(step=int(a[-1, 0]), co=float(last[3]), oxygen=float(last[4]), temperature=float(last[1]),
                drift=float(delta), swing=float(amplitude), flags=flags)


def balance(case, data):
    import h5py
    from postprocess_fields import face_values
    with h5py.File(case) as c, h5py.File(data) as d:
        top = c["meshes/1/faces/zoneTopology"]
        names = top["name"][0].decode().split(";")
        def read(k, var):
            i = names.index(k)
            return face_values(d, var, int(top["minId"][i]), int(top["maxId"][i]))
        supply = -sum(read(k, "SV_FLUX").sum() for k in dict.fromkeys(names) if k.startswith("inlet_"))
        out = read("outlet", "SV_FLUX")
        if supply <= 0 or out.sum() <= 0:
            raise ValueError("流向异常")
        t = np.average(read("outlet", "SV_T"), weights=out.clip(min=0))
        return float(100*abs(out.sum()/supply-1)), bool((out < 0).any()), float(t)


def screen(folder, case=None, data=None, **limits):
    result = {"flags": [], "label": "监控不足", "series": []}
    try:
        if data:
            import h5py
            from paper_archive import saved_step
            with h5py.File(data) as f:
                result["saved"] = saved_step(f)
        if data and not folder.is_dir() and folder.name=="monitors" and not folder.parent.exists():
            folder = data.with_name(f"{data.name[:-7]}_I{result['saved']:05d}.out")
        a = history(folder)
        result["series"] = a[-1000:].tolist()
        if data and result["saved"] != a[-1, 0]:
            raise ValueError("监控末步与保存步不符")
        result.update(metrics(a, **limits))
        if data:
            err, back, t = balance(case, data)
            result["mass"] = err
            if err > 0.1:
                result["flags"].append("质量不平衡")
            if back:
                result["flags"].append("出口回流")
            if abs(t-a[-1, 1]) > .01:
                result["flags"].append("出口温度不符")
        if any(k in result["flags"] for k in ("低温复核", "流向异常", "质量不平衡", "出口回流", "出口温度不符")):
            result["label"] = "异常复核"
        else:
            result["label"] = "需观察" if result["flags"] else "初筛通过"
    except Exception as exc:
        result["reason"] = str(exc)
        if result["flags"]:
            result["label"] = "需观察"
    return result


def summary(q):
    if not q:
        return ""
    parts = [q["label"], "、".join(q["flags"])]
    if q.get("saved"):
        parts.append(f"累计 {q['saved']} 步")
    if "co" in q:
        parts.extend([f"湿 CO {q['co']:.1f} ppm（漂移 {q['drift']:+.2f}% / 峰峰 {q['swing']:.2f}%）",
                      f"O₂ {q['oxygen']:.2f}%  T {q['temperature']:.1f} K"])
    if "mass" in q:
        parts.append(f"质量偏差 {q['mass']:.3f}%")
    return " · ".join(filter(None, [*parts, q.get("reason")]))


def inspect_saved(case, data, **limits):
    from case_info import verify_pair
    try:
        verify_pair(case, data)
        return screen(data.with_name(data.name[:-7]+"-run")/"monitors", case, data, **limits)
    except Exception as exc:
        return {"label":"配对待核", "flags":[], "reason":str(exc)}
