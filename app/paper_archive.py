"""Pairing, monitor integrity and traceable recovery of native Fluent outlet reports."""

from pathlib import Path
import csv, hashlib, json, re
import numpy as np
import h5py


def read_json(p):
    return p.read_text(encoding="utf-8-sig")


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save(path, rows):
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        w.writeheader()
        w.writerows(
            {k: ("" if isinstance(v, float) and not np.isfinite(v) else v) for k, v in row.items()}
            for row in rows
        )


def saved_step(d):
    t = d["settings/Data Variables"][0].decode(errors="ignore")
    points = next((line for line in t.splitlines() if "(autosave/solution-points " in line), "")
    steps = [int(x) for x in re.findall(r"\((\d+)\s+\(unsteady\?", points)]
    step = re.search(r"\(autosave/solution-points \(\((\d+) ", t)
    r = d.get("results/residuals/phase-1")
    ends = {int(g["iterations"][-1]) for g in r.values() if len(g["iterations"])} if r else set()
    if len(steps) > 1:
        # A resumed Data also lists imported solutions. Require independent agreement.
        if len(ends) != 1 or steps[-1] not in ends:
            raise ValueError("历史保存步与残差末步冲突")
    elif step:
        ends.add(int(step[1]))
    if len(ends) != 1 or min(ends) <= 0:
        raise ValueError("保存步缺失或与残差末步冲突 " + str(ends))
    return ends.pop()


def choose(case, explicit=None):
    stem = case.name[:-7]
    original = case.with_name(stem + ".dat.h5")
    if explicit and Path(explicit) != original:
        return Path(explicit)
    candidates = [
        p
        for folder in [case.parent / "Fluent_Results", case.parent]
        for p in folder.glob("*.dat.h5")
        if re.fullmatch(re.escape(stem) + r"-iter\d+(?:-v\d+)?\.dat\.h5", p.name, re.I)
    ]
    if explicit and not original.is_file():
        raise FileNotFoundError(str(original))
    if explicit:
        # Reattach an identical published copy to its original run and monitor archive.
        for p in candidates:
            if p.stat().st_size == original.stat().st_size and digest(p) == digest(original):
                return p
        return original
    if original.exists():
        candidates.append(original)
    if not candidates:
        return None

    def step(p):
        with h5py.File(p, "r") as d:
            return saved_step(d)

    pairs = [(step(p), p) for p in candidates]
    latest = [p for n, p in pairs if n == max(x[0] for x in pairs)]
    if len(latest) > 1 and len({digest(p) for p in latest}) > 1:
        raise ValueError("相同步数存在不同 Data，请在原队列单项设置中指定")
    return latest[0]


def pair(case, data, c, d):
    ref = Path(d["settings/Case File"][0].decode().replace("\\", "/")).name
    from case_info import verify_reference
    verify_reference(case, data, ref)
    step = saved_step(d)
    prefix = data.name[:-7]
    archive = data.with_name(prefix + "-run")
    jobfile = archive / "run.json"
    info = dict(
        case=str(case),
        data=str(data),
        internal_ref=ref,
        step=step,
        case_sha256=digest(case),
        data_sha256=digest(data),
    )
    job = {}
    if jobfile.exists():
        job = json.loads(read_json(jobfile))
        if (
            job["case"]["sha256"] != info["case_sha256"]
            or job["data"]["bytes"] != data.stat().st_size
            or data.name != job["data"]["name"]
            or case.name != job["case"]["name"]
            or (job["data"].get("sha256") and job["data"]["sha256"] != info["data_sha256"])
        ):
            raise ValueError("run.json 与 Case/Data 校验不符")
        info.update(run=str(jobfile), release=job.get("solver", {}).get("release"))
    return info, job, archive


def tables(case, c, job, s, info, warn):
    rp = c["settings/Rampant Variables"][0].decode(errors="ignore")
    s["pressure_Pa"] = float(re.search(r"\(operating-pressure ([\d.eE+-]+)\)", rp)[1])
    for kind in ("pdf", "flamelet"):
        match = re.search(r"\(" + kind + r'/filename "([^"]+)"', rp)
        if not match:
            warn.append(kind + " 文件未记录")
            continue
        source = Path(match[1].replace("\\", "/"))
        candidates = [
            source,
            case.parent / source.name,
            *(folder / "flamelet-pdf" / source.name for folder in case.parents[:4]),
            *(folder / source.name for folder in case.parents[1:3]),
            case.parent.parent.parent.parent / "py/fj/flamelet-pdf" / source.name,
        ]
        pdf_record = job.get("pdf_table") or {}
        rel = pdf_record.get("relative_path")
        if rel and info.get("run"):
            pdf_file = (Path(info["run"]).parent / rel).resolve()
            candidates.insert(0, pdf_file if kind == "pdf" else pdf_file.with_name(source.name))
        table = next((t for t in candidates if t.is_file()), None)
        info[kind + "_name"] = source.name
        if not table:
            warn.append(kind + " 表未找到")
            continue
        info[kind + "_path"] = str(table)
        with table.open("rb") as f:
            header = f.read(16000)
        if kind == "pdf":
            info["pdf_sha256"] = digest(table)
            ref = job.get("pdf_table") or {}
            if ref and (ref.get("sha256") != info["pdf_sha256"] or ref.get("name") != table.name):
                warn.append("PDF 与清单不符")
            p = re.search(rb"pdf/initpressure\s+([\d.+Ee-]+)", header)
        else:
            p = re.search(rb"PRESSURE\s+([\d.+Ee-]+)", header)
            zst = re.search(rb"STOICH_Z\s+([\d.+Ee-]+)", header)
            if zst and p and abs(float(p[1]) - s["pressure_Pa"]) < 1:
                s["Zst"] = float(zst[1])
        if not p or abs(float(p[1]) - s["pressure_Pa"]) >= 1:
            warn.append(kind + " 表头压力缺失或不符")
        if p:
            info[kind + "_Pa"] = float(p[1])
    for name in (
        "prepdf/expert-real-params",
        "pseudo-auto-time-step-scale-factor",
        "premixc/pseudo-time-scale-factor",
        "premix-g-var/pseudo-time-scale-factor",
        "dtrm/n-iter",
        "prepdf/default-thermo-db-fname",
    ):
        entry = re.search(r"^\(" + re.escape(name) + r" (.*)\)$", rp, re.M)
        if entry:
            info[name] = entry[1]
    return rp


def monitor(archive, rp, s, info, folder, win):
    names = ["Iteration", "mass-t-out", "mdot-out", "mole-co-out", "mole-o2-out"]
    for k, var in zip([names[1], *names[3:]], ["temperature", "molef-co", "molef-o2"]):
        part = rp.partition('(name . "' + k + '")')[2].split("((name .")[0]
        if (
            'surface-massavg (field . "' + var + '")' not in part
            or "(surface-names outlet)" not in part
            or "(average-over . 1)" not in part
        ):
            raise ValueError("监测定义待核 " + k)
    hits = {}
    paths = (archive / "monitors").glob("*.out")
    if not archive.exists():
        stem = archive.name.removesuffix("-run")
        legacy = archive.with_name(f"{stem}_I{s['step']:05d}.out")
        if legacy.is_file():
            paths = [legacy]
    for path in paths:
        with path.open(encoding="utf-8-sig", errors="replace") as f:
            cols = re.findall('"([^"]+)"', f.readlines(4096)[2])
        if set(names) <= set(cols):
            hits[digest(path)] = (path, cols)
    if len(hits) != 1:
        raise ValueError("缺少唯一配套的四量监测")
    sha, (path, cols) = hits.popitem()
    y = np.loadtxt(path, skiprows=3, ndmin=2)[:, [cols.index(k) for k in names]]
    if (
        not np.isfinite(y).all()
        or not np.all(np.diff(y[:, 0]) == 1)
        or y[-1, 0] != s["step"]
        or abs(y[-1, 1] - s["Tout_K"]) > 1e-3
        or abs(y[-1, 2] + s["net_out_kg_s"]) > 1e-8
    ):
        raise ValueError("监测不连续、末步或出口温度/流量不一致")
    y[:, 3] *= 1e6
    y[:, 4] *= 100
    info.update(monitor=str(path), monitor_sha256=sha)
    labels = ["step", "T_K", "mdot_signed_kg_s", "CO_wet_ppmv", "O2_wet_pct"]
    save(folder / "history.csv", [dict(zip(labels, row)) for row in y])
    if len(y) < win:
        raise ValueError("记录不足完整统计窗")
    s.update(window=win, first_step=int(y[-win, 0]))
    b = y[-win:]
    for j, key in enumerate(labels[1:], 1):
        s[key + "_mean"] = b[:, j].mean()
        s[key + "_pp"] = np.ptp(b[:, j])
        s[key + "_sd"] = b[:, j].std()
        if len(y) >= 2 * win:
            s[key + "_delta"] = b[:, j].mean() - y[-2 * win : -win, j].mean()
    s["odd_minus_even_ppmv"] = b[b[:, 0] % 2 == 1, 3].mean() - b[b[:, 0] % 2 == 0, 3].mean()
    if len(y) >= 2 * win and y[-2 * win : -win, 3].mean() > 0:
        s["CO_drift_pct"] = 100 * s["CO_wet_ppmv_delta"] / y[-2 * win : -win, 3].mean()
    stats = []
    for end in reversed(range(len(y), win - 1, -win)):
        part = y[end - win : end]
        co = part[:, 3]
        power = np.abs(np.fft.rfft(co - co.mean())) ** 2
        peak = np.argmax(power[1:]) + 1
        stats.append(
            dict(
                start=int(part[0, 0]),
                end=int(part[-1, 0]),
                T_K=part[:, 1].mean(),
                CO_wet_ppmv=co.mean(),
                pp_ppmv=np.ptp(co),
                O2_wet_pct=part[:, 4].mean(),
                peak_period_iter=win / peak if power[1:].sum() > 0 else None,
                peak_power_share=power[peak] / power[1:].sum() if power[1:].sum() > 0 else None,
            )
        )
    save(folder / "windows.csv", stats)
    s["CO_peak_period_iter"] = stats[-1]["peak_period_iter"]
    s["CO_peak_power_share"] = stats[-1]["peak_power_share"]
    return y


def gas(case, data, s, info):
    roots = {data.with_name(data.name[:-7] + "-post"), case.with_name(case.name[:-7] + "-post")}
    for f in sorted((p for root in roots for pattern in ("run-*/outlet_values.csv","run-*/outlet_comparison.csv") for p in root.glob(pattern)), reverse=True):
        status = f.with_name("batch-status.json")
        details = f.with_name("outlet_details.json")
        if not status.exists() or not details.exists():
            continue
        sig = json.loads(read_json(status))
        meta = json.loads(read_json(details))
        if (
            meta["source"] != case.name
            or meta["surface"] != "outlet"
            or not meta.get("species_basis", "").startswith("outgoing molar flow")
            or abs(meta["flow"]["net_mass_flow_kg_s"] - s["net_out_kg_s"]) > 1e-10
            or any(
                Path(st[0].replace("\\", "/")).name != p.name or st[1:] != [p.stat().st_size, p.stat().st_mtime_ns]
                for st, p in zip(sig["inputs"], (case, data), strict=True)
            )
        ):
            continue
        with f.open(encoding="utf-8-sig") as h:
            rows = {r["quantity"]: r for r in csv.DictReader(h)}
        if abs(float(rows["Temperature"]["fluent_temperature"]) + 273.15 - s["Tout_K"]) > 1e-4:
            continue
        if "CO_mg_s" in meta["flow"]:
            s["CO_mg_s"] = float(meta["flow"]["CO_mg_s"])
            s["EI_CO_g_kg"] = s["CO_mg_s"] / s["fuel_g_s"]
        info["outlet_report"] = str(f)
        info["outlet_sha256"] = digest(f)
        for k in ("CO", "O2", "CO2", "NO", "NO2", "NOx"):
            for basis in ("wet", "dry"):
                val = rows.get(k, {}).get("fluent_" + basis)
                if val:
                    s[k + "_" + basis + ("_pct" if k in ("O2", "CO2") else "_ppmv")] = float(val)
        if s.get("CO_dry_ppmv") and "CO_wet_ppmv" in s:
            s["H2O_inferred_pct"] = 100 * (1 - s["CO_wet_ppmv"] / s["CO_dry_ppmv"])
        return
    raise ValueError("无匹配的 Fluent 出口摩尔流量报告，干基留空")
