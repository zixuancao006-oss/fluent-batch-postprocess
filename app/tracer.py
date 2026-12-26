"""Isolated Fluent 24.2 frozen-field UDS for the heater template."""

from pathlib import Path
from datetime import datetime
import argparse, hashlib, json, os, re, shutil, subprocess, tempfile
import h5py
import numpy as np
from case_info import inspect_case, match_table, index_tables, table_files
from portable import available_cpus, discover_cases, find_fluent
from solver_batch import BatchJob, _case_setup

GOOD = "可选"
INLETS = {"inlet_air", "inlet_air2", "inlet_fuel"}


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def get(h, key):
    return h["settings/" + key][0].decode(errors="replace")


def row(c):
    rec = dict(
        status="待核对",
        folder=c.parent.name,
        step="",
        beta="",
        target="",
        P="",
        cells="",
        zone="",
        case=str(c),
        data="",
        note="",
    )
    with h5py.File(c) as h:
        t = get(h, "Thread Variables")
        r = get(h, "Rampant Variables")
        zones = re.findall(r"\(39 \((\d+) ([^ )]+) ([^ )]+) ", t)
        by = lambda k: [v for i, typ, v in zones if typ == k]
        rec["P"] = float(re.search(r"\(operating-pressure ([^ )]+)", r)[1])
        if "inlet_air2" not in by("mass-flow-inlet"):
            no = bool(re.match(r"A0[2345]_|M0_|Q1_", c.name)) and set(by("mass-flow-inlet")) == {
                "inlet_air",
                "inlet_fuel",
            }
            rec.update(status="无孔基准" if no else "待核对", note="无独立 inlet_air2，不能按此法标记")
            return rec
        require(
            len(by("fluid")) == 1
            and set(by("mass-flow-inlet")) == INLETS
            and by("pressure-outlet") == ["outlet"],
            "分区或边界名称不匹配",
        )
        require(
            all(
                k in ("fluid", "interior", "mass-flow-inlet", "pressure-outlet", "wall") for _, k, _ in zones
            ),
            "存在额外边界类型",
        )
        require("(uds/n-uds 0)" in r and "(udf/compile/files ())" in r, "已有 UDS 或编译库，请保留原设置")
        require(
            "(rp-unsteady? #f)" in r and "(material . pdf-mixture)" in t and "24.2" in get(h, "Origin"),
            "仅支持当前 24.2 稳态 pdf-mixture 模板",
        )
        rec["zone"] = by("fluid")[0]
        z = h["meshes/1/cells/zoneTopology"]
        j = z["name"][0].decode().split(";").index(rec["zone"])
        require(z["minId"][j] == 1, "仅支持流体区编号从 1 开始的网格")
        rec["cells"] = int(z["maxId"][j]) - int(z["minId"][j]) + 1
        m = {}
        for x in t.split("(39 ("):
            match = re.match(r"\d+ mass-flow-inlet (\S+) ", x)
            if match:
                m[match[1]] = float(re.search(r"\(mass-flow \(constant \. ([^ )]+)", x)[1])
        require(set(m) == INLETS and min(m.values()) > 0, "需核对入口流量")
        rec["target"] = m["inlet_air2"] / sum(m.values())
        rec["beta"] = round(100 * m["inlet_air2"] / (m["inlet_air"] + m["inlet_air2"]), 4)
        rec["status"] = "缺 Data"
        return rec


def pair(c, d):
    r = row(c)
    if r["status"] != "缺 Data":
        return r
    with h5py.File(d) as h:
        ref = Path(get(h, "Case File").replace("\\", "/")).name
        from case_info import verify_reference
        verify_reference(c, d, ref)
        cells = h["results/1/phase-1/cells"]
        require("SV_UDS_0" not in cells, "Data 已有 UDS")
        for k in ["U", "V", "W", "FMEAN", "PREMIXC", "H", "MU_T"]:
            arr = cells["SV_" + k + "/1"]
            require(
                (len(arr) >= r["cells"] if k == "H" else len(arr) == r["cells"])
                and int(arr.attrs["minId"][0]) == 1,
                "Data 单元数或变量不一致",
            )
        n = int(h["results/residuals/phase-1/continuity/iterations"][-1])
        require(n > 0, "未迭代")
        r.update(data=str(d), step=n, status=GOOD)
        if "stopped" in d.name.lower():
            r.update(status="中断存档", note="不自动使用")
        return r


def digest(p):
    with open(p, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def uds_residual(v):
    # Fluent 24.2: scaled residual = raw / current scale, checked against transcript.
    hist = v["results/residuals/phase-1/uds-0/data"]
    raw, scale = hist[-1, :2]
    require(np.isfinite(raw) and np.isfinite(scale) and scale > 0, "无法读取 UDS 残差或缩放量")
    return float(abs(raw / scale))


def report(c, d, src, ref):
    with h5py.File(c) as h, h5py.File(d) as v, h5py.File(src) as orig:
        from case_info import verify_reference
        verify_reference(c, d, Path(get(v, "Case File").replace("\\", "/")).name)
        t = h["meshes/1/faces/zoneTopology"]
        ids = dict(zip(t["name"][0].decode().split(";"), zip(t["minId"][:], t["maxId"][:])))
        phase = "results/1/phase-1/"
        cells = v[phase + "cells"]
        faces = v[phase + "faces"]
        u = cells["SV_UDS_0/1"][:]
        require(len(u) == ref["cells"] and np.isfinite(u).all(), "标量数据异常")
        m = {}
        tr = {}
        back = {}
        for k in [*sorted(INLETS), "outlet"]:
            i, j = ids[k]
            sl = slice(int(i) - 1, int(j))
            flux = faces["SV_FLUX/1"][sl]
            phi = faces["SV_UDS_0/1"][sl]
            m[k] = float(flux.sum())
            tr[k] = float(flux @ phi)
            back[k] = float(-flux[flux < 0].sum())
        require(tr["inlet_air2"] < 0 and m["outlet"] > 0, "流向或标记不符")
        solved = [
            "cells/SV_" + k + "/1"
            for k in ["P", "U", "V", "W", "H", "K", "D", "FMEAN", "FVAR", "GVAR", "PREMIXC"]
        ] + ["faces/SV_FLUX/1"]
        changed = [k for k in solved if not np.array_equal(v[phase + k][:], orig[phase + k][:])]
        dt = abs(cells["SV_T/1"][: len(u)] - orig[phase + "cells/SV_T/1"][: len(u)])
        it = int(v["results/residuals/phase-1/uds-0/iterations"][-1])
        margin = 100 * sum(tr.values()) / (-tr["inlet_air2"])
        return dict(
            uds_scaled_residual=uds_residual(v),
            uds_goal_met=uds_residual(v) <= 1e-10,
            base_iteration=ref["step"],
            tracer_iteration=it - ref["step"],
            mass_flow_kg_s=m,
            tracer_flow_kg_s=tr,
            target=ref["target"],
            out_net_ratio=tr["outlet"] / m["outlet"],
            tracer_imbalance_pct=margin,
            total_imbalance_pct=100 * sum(m.values()) / m["outlet"],
            outlet_backflow_kg_s=back["outlet"],
            min_phi=float(u.min()),
            max_phi=float(u.max()),
            outside_by_0p001=int(((u < -0.001) | (u > 1.001)).sum()),
            changed_solved_fields=changed,
            mean_abs_dT=float(dt.mean()),
            max_abs_dT=float(dt.max()),
        )


def setup(s, work, r, install):
    a = s.settings
    b = a.setup.boundary_conditions
    sol = a.solution

    def rp(k):
        return s.scheme.eval("(rpgetvar '" + k + ")")

    require(rp("uds/n-uds") == 0 and not sol.calculation_activity.execute_commands(), "已有标量或执行命令")
    require(
        set(b.mass_flow_inlet.get_object_names()) == INLETS
        and b.pressure_outlet.get_object_names() == ["outlet"],
        "入口或出口不匹配",
    )
    z = a.setup.cell_zone_conditions.fluid[r["zone"]]
    require(
        z.general.material() == "pdf-mixture" and not z.sources.enable() and not z.fixed_values.enable(),
        "材料、源项或固定值区不匹配",
    )
    m = {n: float(v.momentum.mass_flow_rate()["value"]) for n, v in b.mass_flow_inlet.items()}
    require(
        min(m.values()) > 0 and abs(m["inlet_air2"] / sum(m.values()) - r["target"]) < 1e-7,
        "入口流量与初筛不符",
    )
    for f in sol.monitor.report_files.values():
        f.active = False
    a.file.auto_save.data_frequency = 0
    s.execute_tui("/mesh/check")
    s.execute_tui("/define/user-defined/user-defined-scalars 1")
    require(rp("uds/n-uds") == 1 and "mass flow rate" in str(rp("uds/variables")), "标量方程或对流设置有误")
    build(s, work, install)
    s.execute_tui("/define/user-defined/compiled-functions load libtr")
    require("libtr" in str(rp("udf/compile/files")), "检查 UDF 加载")
    mat = a.setup.materials.mixture["pdf-mixture"]
    before = mat()
    mat.uds_diffusivity.uds_diffusivities["uds-0"].option = "user-defined"
    s.execute_tui(
        "/define/materials/change-create pdf-mixture pdf-mixture "
        + "no " * 14
        + 'yes defined-per-uds 0 user-defined "secondary_gamma::libtr"'
    )
    after = mat()
    for x in (before, after):
        x.pop("uds_diffusivity", None)
    require(before == after, "材料属性存在意外变化，停止")
    key = "User Scalar 0"
    for bc in [*b.mass_flow_inlet.values(), b.pressure_outlet["outlet"]]:
        bc.uds.uds_bc[key] = "Specified Value"
        bc.uds.uds[key].value = float(bc.name() == "inlet_air2")
        require(
            bc.uds.uds_bc[key]() == "Specified Value"
            and bc.uds.uds[key].value() == float(bc.name() == "inlet_air2"),
            "入口或回流标量设置失败",
        )
    for w in b.wall.values():
        if w.uds.is_active():
            require(
                w.uds.uds_bc[key]() == "Specified Flux" and w.uds.uds[key].value() == 0, "壁面标量通量非零"
            )
    s.scheme.eval("(rpsetvar 'uds/inlet-diffusion? #f)")
    eq = sol.controls.equations
    eq.set_state({k: k == "uds-0" for k in eq()})
    sol.methods.pseudo_time_method.formulation.coupled_solver = "off"
    sol.monitor.residual.equations["uds-0"].absolute_criteria = 1e-10
    sol.methods.discretization_scheme["uds-0"] = "first-order-upwind"
    rd = sol.report_definitions
    names = ["sa-out", "sa-min", "sa-max", "gamma-min", "gamma-max"]
    require(
        not set(names).intersection(rd.surface.get_object_names() + rd.volume.get_object_names()),
        "报告名冲突",
    )
    rd.surface["sa-out"] = {
        "report_type": "surface-massavg",
        "field": "uds-0-scalar",
        "surface_names": ["outlet"],
    }
    for name in names[1:]:
        k, op = name.split("-")
        rd.volume[name] = {}
        o = rd.volume[name]
        o.report_type = "volume-" + op
        o.field = "uds-0-scalar" if k == "sa" else "uds-0-diff-scalar"
        o.cell_zones = [r["zone"]]
    require("sa-check" not in sol.monitor.report_files.get_object_names(), "监测文件名冲突")
    sol.monitor.report_files["sa-check"] = {
        "file_name": "sa-check.out",
        "report_defs": names,
        "frequency": 1,
        "active": True,
    }
    require(
        [k for k, v in eq().items() if v] == ["uds-0"] and not rp("uds/inlet-diffusion?"),
        "冻结或入口扩散检查失败",
    )
    a.file.write_case(file_name="precheck.cas.h5")
    with h5py.File(work / "precheck.cas.h5") as h:
        x = get(h, "Rampant Variables")
        require(
            '(uds-0 (user-defined "secondary_gamma::libtr")' in x and "(uds/inlet-diffusion? #f)" in x,
            "UDF 未挂接或入口扩散未关闭",
        )

    def check():
        state = {k: v[0] for item in rd.compute(report_defs=names) for k, v in item.items()}
        print(state, flush=True)
        require(
            all(np.isfinite(list(state.values()))) and 0 < state["gamma-min"] <= state["gamma-max"] < 1,
            "扩散系数异常",
        )
        require(state["sa-min"] > -0.05 and state["sa-max"] < 1.05, "严重越界，停止")
        require([k for k, v in eq().items() if v] == ["uds-0"], "方程状态变化")
        return state

    ini = check()
    require(ini["sa-min"] == ini["sa-max"] == 0, "初始值不是零")
    sol.run_calculation.iterate(iter_count=3)
    require(check()["sa-max"] > 0, "示踪未进入流场")
    sol.run_calculation.iterate(iter_count=15)
    check()
    sol.methods.discretization_scheme["uds-0"] = "second-order-upwind"
    require(sol.methods.discretization_scheme["uds-0"]() == "second-order-upwind", "二阶未启用")

    # Set a checkpoint if the initial block did not stop early.
    def iteration():
        return int(
            float((work / "sa-check.out").read_text(errors="ignore").strip().splitlines()[-1].split()[0])
        )

    first = iteration()
    sol.run_calculation.iterate(iter_count=80)
    state = check()
    if iteration() - first >= 80:
        a.file.write_case_data(file_name="checkpoint_UDS.cas.h5")
        with h5py.File(work / "checkpoint_UDS.dat.h5") as h:
            res = uds_residual(h)
        print("二阶 80 步检查点，缩放残差", res, flush=True)
        if res > 1e-10:
            sol.run_calculation.iterate(iter_count=50)
            state = check()
    return state


def build(solver, work, install):
    if os.name == "nt":
        solver.execute_tui("/define/user-defined/use-built-in-compiler yes")
    solver.execute_tui('/define/user-defined/compiled-functions compile libtr yes secondary.c "" ""')
    if os.name != "nt":
        require(any((work / "libtr").rglob("libudf.so")), "请检查本机 Fluent UDF 编译日志")
        return
    # Some 24.2 Windows sessions generate scons.bat but skip invoking it.
    root = next((p for p in install.executable.parents if p.name.lower() == "fluent"), None)
    for part in ("host", "node"):
        folder = work / "libtr" / "win64" / ("3ddp_" + part)
        if not (folder / "libudf.dll").is_file():
            require(root and (folder / "scons.bat").is_file(), "Fluent 未生成本机 UDF 工程")
            env = dict(os.environ, FLUENT_INC=str(root))
            env["PATH"] = str(install.executable.parent) + os.pathsep + env["PATH"]
            with (work / "compile.log").open("ab") as log:
                subprocess.run(
                    ["cmd.exe", "/d", "/c", "call", "scons.bat"],
                    cwd=folder,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=180,
                    check=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        require((folder / "libudf.dll").is_file(), "UDF 编译失败，请检查 compile.log")


def candidates(root):
    """Pair by the Data's internal Case name, including versioned Data."""
    cases = {os.path.normcase(str(p)): p for p in discover_cases(root) if p.name.lower().endswith(".cas.h5")}
    for folder in sorted({p.parent for p in cases.values()}):
        for data in sorted(folder.glob("*.dat.h5")):
            if "stopped" in data.name.lower() or data.name.lower().endswith("_uds.dat.h5"):
                continue
            try:
                with h5py.File(data) as h:
                    name = Path(get(h, "Case File").replace("\\", "/")).name
            except (ValueError, OSError, KeyError, IndexError):
                continue
            case = cases.get(os.path.normcase(str(folder / name)))
            if case is None:
                candidate = cases.get(os.path.normcase(str(folder / (data.name[:-7] + ".cas.h5"))))
                if candidate:
                    from case_info import verify_reference
                    try:
                        verify_reference(candidate, data, name)
                        case = candidate
                    except (OSError, ValueError):
                        continue
            if case:
                yield case, data


def prepare(case, data, pdf=None, tables=None):
    case, data = Path(case).resolve(), Path(data).resolve()
    r = pair(case, data)
    require(r["status"] == GOOD, r.get("note") or r["status"])
    meta = inspect_case(case)
    require(meta.fgm is True and meta.pressure, "仅支持已核实工作压力的 FGM 稳态算例")
    if not pdf and tables is not None:
        pdf = match_table(case, tables)
    if pdf:
        from case_info import verify_table

        verify_table(Path(pdf), meta.pressure, strict=True)
    r.update(pdf=str(pdf or ""), signature=stamp(case, data))
    return r


def stamp(*paths):
    return [[p.stat().st_size, p.stat().st_mtime_ns] for p in paths]


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8")


def preflight(r, fluent_path):
    case, data = Path(r["case"]), Path(r["data"])
    require(stamp(case, data) == r["signature"], "基场已变化，请重新选择")
    if not fluent_path and os.environ.get("AWP_ROOT242") and not os.environ.get("FLUENT_EXE"):
        fluent_path = os.environ["AWP_ROOT242"]
    install = find_fluent(fluent_path)
    require(install.release in (None, "242"), "示踪请指定 Fluent 2024 R2")
    job = BatchJob(
        case, data, 1, case.parent, "unused", "FGM", pdf_table=Path(r["pdf"]) if r["pdf"] else None
    )
    settings = _case_setup(job)
    require(
        settings.fgm and settings.dimension == 3 and settings.precision == "double" and settings.pdf,
        "需要 3D 双精度 FGM 和完整 PDF 表",
    )
    from case_info import verify_table

    verify_table(settings.pdf, r["P"], strict=True)
    manifest = data.with_name(data.name[:-7] + "-run") / "run.json"
    if manifest.is_file():
        table = json.loads(manifest.read_text("utf-8-sig")).get("pdf_table") or {}
        if table.get("sha256"):
            require(digest(settings.pdf) == table["sha256"], "原配 PDF 表与求解清单不符")
    return install, settings.pdf


def check_solution(work, r, base, target=None):
    info = report(work / "secondary_UDS.cas.h5", work / "secondary_UDS.dat.h5", base, r)
    curve = np.loadtxt(work / "sa-check.out", skiprows=3, ndmin=2)
    info["outlet_last10_ptp"] = float(np.ptp(curve[-10:, 1]))
    info["monitor_matches"] = bool(
        len(curve) >= 10
        and curve[-1, 0] == info["base_iteration"] + info["tracer_iteration"]
        and abs(curve[-1, 1] - info["out_net_ratio"]) < 1e-8
    )
    info["passed"] = bool(
        not info["changed_solved_fields"]
        and abs(info["tracer_imbalance_pct"]) < 0.5
        and info["outlet_backflow_kg_s"] == 0
        and info["monitor_matches"]
        and info["outlet_last10_ptp"] < 1e-6
        and info["uds_scaled_residual"] < 1e-8
    )
    dump((target or work) / "check.json", info)
    require(info["passed"], "示踪守恒、冻结场、出口回流或残差检查未通过，见 check.json")
    return info


def run_one(r, folder, processors, fluent_path, log):
    import ansys.fluent.core as af

    install, pdf = preflight(r, fluent_path)
    case, data = Path(r["case"]), Path(r["data"])
    # Keep the compiler working directory free of spaces and non-ASCII characters.
    folder.mkdir(parents=True)
    need = 4 * (case.stat().st_size + data.stat().st_size) + 512 * 1024**2
    require(shutil.disk_usage(folder).free > need, "示踪结果空间不足")
    work = folder
    if not re.fullmatch(r"[A-Za-z0-9_:/.\-]+", folder.as_posix()):
        scratch = Path(os.environ.get("FLUENT_TRACE_SCRATCH", tempfile.gettempdir())).resolve()
        require(
            re.fullmatch(r"[A-Za-z0-9_:/.\-]+", scratch.as_posix()),
            "请把 FLUENT_TRACE_SCRATCH 指向无空格的英文路径",
        )
        scratch.mkdir(parents=True, exist_ok=True)
        require(shutil.disk_usage(scratch).free > need, "UDF 临时工作区空间不足")
        work = Path(tempfile.mkdtemp(prefix="fluent-trace-", dir=scratch))
    log(f"工作目录 {work}")
    try:
        for src, name in [
            (case, "base.cas.h5"),
            (data, "base.dat.h5"),
            (Path(__file__).with_name("secondary.c"), "secondary.c"),
        ]:
            shutil.copyfile(src, work / name)
            require(digest(src) == digest(work / name), "输入副本校验失败")
        require(stamp(case, data) == r["signature"], "复制过程中基场有变化")
        r.update(pdf=str(pdf), pdf_sha256=digest(pdf), case_sha256=digest(case), data_sha256=digest(data))
        dump(work / "source.json", r)
        s = af.launch_fluent(
            fluent_path=install.executable,
            dimension=3,
            precision="double",
            mode="solver",
            processor_count=processors,
            py=False,
            ui_mode="no_gui_or_graphics",
            cwd=work.as_posix(),
            start_timeout=180,
            cleanup_on_exit=True,
            start_transcript=True,
        )
        try:
            require("2024 R2" in str(s.get_fluent_version()), "示踪仅适配 2024 R2")
            s.settings.file.read_case(file_name="base.cas.h5", pdf_file_name=pdf.as_posix())
            s.settings.file.read_data(file_name="base.dat.h5")
            setup(s, work, r, install)
            s.settings.file.write_case_data(file_name="secondary_UDS.cas.h5")
        finally:
            s.exit()
        info = check_solution(work, r, work / "base.dat.h5")
    finally:
        if work != folder:
            shutil.copytree(
                work, folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns("server*.txt", "*.lock")
            )
            shutil.rmtree(work, ignore_errors=True)
    return info


def scan(root, tables=None):
    rows = []
    for case, data in candidates(root):
        try:
            rows.append(prepare(case, data, tables=tables))
        except Exception as exc:
            rows.append(dict(status="待核对", case=str(case), data=str(data), note=str(exc)))
    return sorted(rows, key=lambda x: (x["case"], -x.get("step", 0), x["data"]))


def validate(rows, processors, radius, core, offsets, hole):
    require(rows and all(r["status"] == GOOD for r in rows), "请先选择通过检查的结果")
    require(len({r["case"] for r in rows}) == len(rows), "同一 Case 每次只选一个版本")
    require(1 <= processors <= available_cpus(), "请检查示踪核数")
    require(0 < core < radius and np.isfinite(radius), "需要 0 < 中心半径 < 截面半径")
    require(hole is None or np.isfinite(hole), "孔位无效")
    require(
        0 < len(offsets) <= 24
        and len(set(offsets)) == len(offsets)
        and all(x > 0 and np.isfinite(x) for x in offsets),
        "请填写 1 至 24 个不同的正数，单位 mm",
    )


def batch(
    rows,
    output,
    processors,
    fluent_path=None,
    *,
    offsets=(3, 7, 10, 20, 32, 42),
    radius=24,
    core=12,
    hole=None,
    log=print,
    stop=lambda: False,
):
    from tracer_analysis import analyze, report_html

    validate(rows, processors, radius, core, offsets, hole)
    root = Path(output).resolve() / ("Trace_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "-tracer")
    root.mkdir(parents=True)
    log("输出目录 " + str(root))
    groups = []
    config = dict(radius=radius, core=core, offsets=offsets, hole=hole)
    dump(root / "settings.json", config)
    for r in rows:
        log("预检 " + r["data"])
        preflight(r, fluent_path)
    for n, r in enumerate(rows, 1):
        if stop():
            log("已停止，未启动剩余任务")
            break
        name = f"case_{n:03}"
        work = root / name
        log(f"[{n}/{len(rows)}] {r['data']}  {r['step']} 步，启动独立 Fluent")
        try:
            info = run_one(r, work, processors, fluent_path, log)
            log("示踪已保存，正在生成云图和统计")
            if not info["uds_goal_met"]:
                log("注意：未达到 1e-10 残差目标，请复核")
            values, notes = analyze(
                work / "base.cas.h5", work / "base.dat.h5", work / "secondary_UDS.dat.h5", r, work, **config
            )
            groups.append((name, values, info, notes))
            report_html(root, groups)
            for note in notes:
                log(note)
            log(f"已完成 {name}，通量偏差 {info['tracer_imbalance_pct']:.5g}%")
        except Exception:
            import traceback

            (root / "error.log").write_text(traceback.format_exc(), "utf8")
            raise
    return root


def cli(args):
    parser = argparse.ArgumentParser(description="二次风示踪。默认只预检，--run 才会启动 Fluent。")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--reanalyze", type=Path, help="读取已生成的单工况示踪目录，重新切片，不启动 Fluent")
    src.add_argument("--root", type=Path, help="列出候选目录及保存步")
    src.add_argument("--pair", nargs=2, action="append", metavar=("CASE", "DATA"), help="精确选择，可重复")
    parser.add_argument("--pdf-dir", type=Path)
    parser.add_argument("--output", type=Path, default=Path("Tracer_Results"))
    parser.add_argument("--processors", type=int, default=min(4, available_cpus()))
    parser.add_argument("--fluent-path", type=Path)
    parser.add_argument("--radius", type=float, default=24)
    parser.add_argument("--core", type=float, default=12)
    parser.add_argument("--hole", type=float, help="指定孔心 z 坐标 mm，默认由 inlet_air2 测算")
    parser.add_argument("--offsets", nargs="+", type=float, default=[3, 7, 10, 20, 32, 42])
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args(args)
    if args.reanalyze:
        if args.run:
            parser.error("--reanalyze 不使用 --run")
        old = args.reanalyze.resolve()
        source = json.loads((old / "source.json").read_text("utf8"))
        params = dict(offsets=args.offsets, radius=args.radius, core=args.core, hole=args.hole)
        validate([source], 1, **params)
        from tracer_analysis import analyze, report_html

        new = args.output.resolve() / ("Review_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "-tracer")
        sub = new / "case_001"
        sub.mkdir(parents=True)
        info = check_solution(old, source, old / "base.dat.h5", target=sub)
        if args.pdf_dir:
            index = index_tables(table_files(args.pdf_dir))
            matches = [
                p
                for p, v in index
                if abs(v - source["P"]) < 1 and p.name == Path(source["pdf"].replace(chr(92), "/")).name
            ]
            require(len(matches) == 1, "需要唯一原配 PDF 表")
            source["pdf"] = str(matches[0])
        if source.get("pdf_sha256") and Path(source.get("pdf", "")).is_file():
            require(digest(Path(source["pdf"])) == source["pdf_sha256"], "原始燃烧表有变化")
        rows, notes = analyze(
            old / "base.cas.h5", old / "base.dat.h5", old / "secondary_UDS.dat.h5", source, sub, **params
        )
        source.update(case_sha256=digest(old / "base.cas.h5"), data_sha256=digest(old / "base.dat.h5"))
        dump(sub / "source.json",source)
        report_html(new, [("case_001", rows, info, notes)])
        print(new / "index.html")
        return
    tables = index_tables(table_files(args.pdf_dir)) if args.pdf_dir else None
    if args.root:
        if args.run:
            parser.error("请用 --pair 逐项指定 Case、Data 以免误选旧版本")
        for r in scan(args.root, tables):
            print(r["status"], r.get("step", "-"), r["case"], r["data"], r.get("note", ""))
        return
    rows = [prepare(c, d, tables=tables) for c, d in args.pair]
    config = dict(offsets=args.offsets, radius=args.radius, core=args.core, hole=args.hole)
    validate(rows, args.processors, args.radius, args.core, args.offsets, args.hole)
    if not args.run:
        for r in rows:
            print(r["case"], r["step"], r["P"], preflight(r, args.fluent_path)[1])
        print("仅预检，未启动 Fluent")
        return
    print(batch(rows, args.output, args.processors, args.fluent_path, **config))
