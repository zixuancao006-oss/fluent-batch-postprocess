"""Run the headless Fluent batch tool on a Windows or Linux compute node."""

import argparse
from datetime import datetime, timezone
from importlib import import_module
from importlib.metadata import version
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sys
from tempfile import mkdtemp
from threading import Lock
import tomllib


DEPENDENCIES = ("ansys.fluent.core", "h5py", "numpy", "scipy", "matplotlib")
RUN_FIELDS = {"max_sessions", "core_budget", "log_dir"}
JOB_FIELDS = {
    "case", "data", "pdf_table", "output_folder", "output_name", "model", "iterations", "processors",
    "modules", "post_only", "wall_name", "wall_zone", "outlet_name", "wall_reference", "outlet_reference",
}
SUCCESS = {"saved", "post_saved"}
CASE_SUFFIXES = (".cas.h5", ".cas", ".cas.gz")
DATA_SUFFIXES = (".dat.h5", ".dat", ".dat.gz")


def _check_keys(table, known):
    if not isinstance(table, dict):
        raise ValueError("配置段应为 TOML 表")
    unknown = table.keys() - known
    if unknown:
        raise ValueError(f"未知配置项：{', '.join(sorted(unknown))}")


def _integer(value, key, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{key} 必须为大于等于 {minimum} 的整数")
    return value


def _text(value, key):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须填写非空字符串")
    return value.strip()


def _path(value, base, key):
    expanded = os.path.expandvars(_text(value, key))
    if os.name != "nt" and PureWindowsPath(expanded).drive:
        raise ValueError(f"Linux 上的 {key} 请填写服务器路径：{expanded}")
    return (base / Path(expanded).expanduser()).resolve()


def _input_path(value, base, key, suffixes):
    path = _path(value, base, key)
    if not path.name.lower().endswith(suffixes):
        raise ValueError(f"{key} 的文件类型应为 {' / '.join(suffixes)}：{path}")
    if not path.is_file() or not os.access(path, os.R_OK):
        raise FileNotFoundError(f"{key} 不存在或不可读：{path}")
    return path


def _writable_directory(path):
    existing = path
    while not existing.exists() and existing.parent != existing:
        existing = existing.parent
    if not existing.is_dir() or not os.access(existing, os.W_OK | os.X_OK):
        raise OSError(f"目录不可创建或不可写：{path}")


def _result_name(value):
    name = _text(value, "output_name")
    if (re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.endswith(".")
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", name, re.I)
            or name.casefold().endswith((*CASE_SUFFIXES, *DATA_SUFFIXES))):
        raise ValueError(f"output_name 应填写可用的文件基本名，省略 Case/Data 后缀：{name}")
    return name


def _available_cpus():
    for key in ("SLURM_JOB_NUM_NODES", "SLURM_NNODES"):
        nodes = os.environ.get(key, "")
        if nodes.isdecimal() and int(nodes) > 1:
            raise ValueError(f"{key}={nodes} 表示多节点分配，请在单节点分配内运行此批处理")
    limits = [os.cpu_count() or 1]
    process_count = getattr(os, "process_cpu_count", None)
    if process_count is not None:
        limits.append(process_count() or 1)
    if hasattr(os, "sched_getaffinity"):
        limits.append(len(os.sched_getaffinity(0)))
    slurm_cpus = os.environ.get("SLURM_CPUS_PER_TASK", "")
    if slurm_cpus.isdecimal() and int(slurm_cpus) > 0:
        limits.append(int(slurm_cpus))
    return min(limits)


def _load_job(spec, base, available_modules):
    from parallel_batch import ParallelJob
    from postprocess_batch import PostOptions, result_directory
    from solver_batch import BatchJob

    _check_keys(spec, JOB_FIELDS)
    case = _input_path(spec.get("case"), base, "case", CASE_SUFFIXES)
    data = _input_path(spec["data"], base, "data", DATA_SUFFIXES) if "data" in spec else None
    pdf = _input_path(spec["pdf_table"], base, "pdf_table", (".pdf", ".pdf.gz")) if "pdf_table" in spec else None
    post_only = spec.get("post_only", False)
    if type(post_only) is not bool:
        raise ValueError("post_only 应为 true 或 false")
    modules = spec.get("modules", [])
    if not isinstance(modules, list) or any(not isinstance(name, str) for name in modules):
        raise ValueError("modules 应为模块名字符串列表")
    selected = frozenset(modules)
    unknown = selected - available_modules
    if unknown:
        raise ValueError(f"未知后处理模块：{', '.join(sorted(unknown))}。可用 --list-modules 查看")
    processors = _integer(spec.get("processors", 1), "processors")
    model = _text(spec["model"], "model") if "model" in spec else ""
    if post_only:
        if data is None or not selected:
            raise ValueError("仅后处理需同时指定 data 和至少一个 modules 模块")
        if {"output_folder", "output_name", "iterations"} & spec.keys():
            raise ValueError("仅后处理结果写到 Case 旁，请省略 output_folder、output_name 和 iterations")
        folder = case.parent
        _writable_directory(result_directory(case))
        iterations = 0
        stem = case.name
    else:
        folder = _path(spec.get("output_folder"), base, "output_folder")
        _writable_directory(folder)
        stem = _result_name(spec.get("output_name"))
        iterations = _integer(spec.get("iterations"), "iterations")

    wall_zone = spec.get("wall_zone", 1)
    wall_zone = _integer(wall_zone, "wall_zone", minimum=0) or None
    wall_reference = (_input_path(spec["wall_reference"], base, "wall_reference", (".csv",))
                      if "wall_reference" in spec else None)
    outlet_reference = (_input_path(spec["outlet_reference"], base, "outlet_reference", (".json",))
                        if "outlet_reference" in spec else None)
    post = PostOptions(
        selected=selected, wall_reference=wall_reference, outlet_reference=outlet_reference,
        wall_name=_text(spec.get("wall_name", "wall_glass"), "wall_name"), wall_zone=wall_zone,
        outlet_name=_text(spec.get("outlet_name", "outlet"), "outlet_name"),
    )
    job = BatchJob(case=case, data=data, iterations=iterations, folder=folder, stem=stem,
                   model=model, post_only=post_only, pdf_table=pdf)
    return ParallelJob(job=job, processors=processors, post=post)


def _preflight(config):
    from postprocess_engine import MODULES
    from solver_batch import _case_setup, _check_inputs

    with config.open("rb") as handle:
        tables = tomllib.load(handle)
    _check_keys(tables, {"batch", "jobs"})
    batch = tables.get("batch", {})
    _check_keys(batch, RUN_FIELDS)
    max_sessions = _integer(batch.get("max_sessions"), "batch.max_sessions")
    budget = _integer(batch.get("core_budget"), "batch.core_budget")
    available = _available_cpus()
    if budget > available:
        raise ValueError(f"core_budget={budget} 超出当前进程可用的 {available} 个逻辑 CPU")
    log_dir = _path(batch.get("log_dir", "logs"), config.parent, "batch.log_dir")
    _writable_directory(log_dir)
    specs = tables.get("jobs", [])
    if not isinstance(specs, list) or not specs:
        raise ValueError("需要至少一个 [[jobs]] 算例段")

    for dependency in DEPENDENCIES:
        try:
            import_module(dependency)
        except ImportError as exc:
            raise RuntimeError(f"无法导入 {dependency}。请按服务器版 requirements.txt 安装：{exc}") from exc
    import ansys.fluent.core as pyfluent

    fluent = pyfluent.FluentVersion.get_latest_installed()
    executable = fluent.get_fluent_exe_path()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise OSError(f"Fluent 启动文件不可执行：{executable}")

    available_modules = {item.key for item in MODULES}
    jobs = []
    for index, spec in enumerate(specs, 1):
        try:
            queued = _load_job(spec, config.parent, available_modules)
            if queued.processors > budget:
                raise ValueError(f"processors={queued.processors} 超出批次核心预算 {budget}")
            _case_setup(queued.job)
        except Exception as exc:
            raise ValueError(f"第 {index} 个算例检查失败：{exc}") from exc
        jobs.append(queued)
    _check_inputs([item.job for item in jobs])
    print(f"Python {sys.version.split()[0]} · PyFluent {version('ansys-fluent-core')} · Fluent {fluent.value}")
    print(f"可用 CPU {available} · 批次预算 {budget} · 同时运行上限 {max_sessions} · {len(jobs)} 个算例")
    print(f"Fluent 路径：{executable}")
    for index, item in enumerate(jobs, 1):
        job = item.job
        target = f"{job.case.parent}（Case 旁的后处理目录）" if job.post_only else str(job.folder / job.stem)
        print(f"  [{index}] {item.processors} 核 · {job.case.name} → {target}")
    return jobs, max_sessions, budget, log_dir


def _timestamp():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _run(config, jobs, max_sessions, budget, log_dir):
    from parallel_batch import run_parallel

    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-")
    run_dir = Path(mkdtemp(prefix=stamp, dir=log_dir))
    mutex = Lock()
    records = [dict(case=str(item.job.case), processors=item.processors, status="queued", message="")
               for item in jobs]
    summary = dict(config=str(config), max_sessions=max_sessions, core_budget=budget,
                   started_at=_timestamp(), jobs=records, status="running")
    print(f"批次日志：{run_dir}", flush=True)
    exit_code = 1
    with (run_dir / "events.jsonl").open("w", encoding="utf-8", buffering=1) as journal:
        def report(index, status, message):
            message = str(message)
            number = index + 1 if 0 <= index < len(records) else None
            event = dict(time=_timestamp(), job=number, status=status, message=message)
            with mutex:
                journal.write(json.dumps(event, ensure_ascii=False) + "\n")
                if number is not None:
                    records[index].update(status=status, message=message)
                label = f"任务 {number}" if number is not None else "批次"
                print(f"{event['time']} [{label}] {status} {message}", flush=True)

        try:
            result = run_parallel(jobs, report, max_sessions=max_sessions, core_budget=budget,
                                  ui_mode="no_gui_or_graphics")
            for index, status in result.items():
                records[index]["status"] = status
            if all(record["status"] in SUCCESS for record in records):
                exit_code = 0
        except KeyboardInterrupt:
            report(-1, "interrupted", "收到中断请求")
            exit_code = 130
        except Exception as exc:
            report(-1, "error", str(exc))
        finally:
            summary.update(status={0: "complete", 1: "failed", 130: "interrupted"}[exit_code],
                           finished_at=_timestamp())
            (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                                  encoding="utf-8")
    return exit_code


def main(argv=None):
    parser = argparse.ArgumentParser(description="在 Windows/Linux 服务器上运行 Fluent 批次")
    parser.add_argument("config", nargs="?", type=Path, help="批次 TOML 配置文件")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="检查配置、输入、环境和资源预算，跳过启动")
    action.add_argument("--list-modules", action="store_true", help="查看可选后处理模块")
    args = parser.parse_args(argv)
    if args.list_modules:
        from postprocess_engine import MODULES

        for module in MODULES:
            print(f"{module.key:<17} {module.title}　{module.description}")
        return 0
    if args.config is None:
        parser.error("请提供配置文件，例如 config.toml")
    os.environ["MPLBACKEND"] = "Agg"
    config = args.config.expanduser().resolve()
    try:
        jobs, max_sessions, budget, log_dir = _preflight(config)
    except Exception as exc:
        print(f"预检失败：{exc}", file=sys.stderr)
        return 2
    if args.check:
        print("预检通过。许可证并发和实际 MPI 启动需在运行时确认。")
        return 0
    try:
        return _run(config, jobs, max_sessions, budget, log_dir)
    except OSError as exc:
        print(f"批次日志目录不可写：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
