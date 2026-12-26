"""Run a queue in a dedicated local Fluent solver."""

from contextlib import ExitStack, contextmanager
from shutil import rmtree
from dataclasses import dataclass, replace
import json
import run_policy
from math import isclose
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory, mkdtemp
from threading import Condition, Lock
from time import sleep, monotonic
from typing import Callable

from portable import available_cpus, find_fluent
from run_outputs import (RunOutputs, file_stamp, fingerprint, place_no_replace, prepare_animations,
                         prepare_report_files, publish_run, verify_data)


class QueueSlot:
    """The worker and UI compete for one transition from waiting."""
    def __init__(self):
        self._lock = Lock()
        self._state = "waiting"

    def status(self):
        with self._lock:
            return self._state

    def _take(self, state):
        with self._lock:
            if self._state != "waiting":
                return False
            self._state = state
            return True

    def claim(self):
        return self._take("started")

    def remove(self):
        return self._take("removed")


@dataclass(frozen=True)
class BatchJob:
    case: Path
    data: Path | None
    iterations: int
    folder: Path
    stem: str
    model: str
    post_only: bool = False
    pdf_table: Path | None = None
    outputs: RunOutputs = RunOutputs()
    slot: QueueSlot | None = None
    overwrite_stamp: list | None = None
    checkpoint_every: int = 0
    policy: dict | None = None


@dataclass(frozen=True)
class CaseSetup:
    dimension: int
    precision: str
    fgm: bool
    pdf: Path | None


Report = Callable[[int, str, str], None]


class IterationControl:
    """Worker-owned solver; the Tk thread only signals at verified chunk boundaries."""
    _states = ("running", "pause", "paused", "stop")

    def __init__(self, context=None):
        # Keep the same boundary protocol for local threads and spawned solvers.
        self._cv = context.Condition() if context else Condition()
        self._flags = context.RawArray("b", 2) if context else [0, 0]

    @property
    def _state(self):
        return self._states[self._flags[0]]

    @_state.setter
    def _state(self, value):
        self._flags[0] = self._states.index(value)

    @property
    def _active(self):
        return bool(self._flags[1])

    @_active.setter
    def _active(self, value):
        self._flags[1] = value

    def status(self) -> tuple[bool, str]:
        with self._cv:
            return self._active, self._state

    def start(self) -> None:
        with self._cv:
            if self._state != "stop":
                self._state = "running"
            self._active = True

    def finish(self) -> None:
        with self._cv:
            self._active = False
            if self._state != "stop":
                self._state = "running"

    def toggle_pause(self) -> None:
        with self._cv:
            if self._active and self._state != "stop":
                self._state = "pause" if self._state == "running" else "running"
                self._cv.notify_all()

    def stop(self) -> None:
        with self._cv:
            if self._active:
                self._state = "stop"
                self._cv.notify_all()

    def boundary(self, announce_paused) -> bool:
        with self._cv:
            if self._state == "pause":
                self._state = "paused"
                announce_paused()
            self._cv.wait_for(lambda: self._state != "paused")
            return self._state != "stop"


class _StoppedRun(Exception):
    def __init__(self, data: Path | None, actual: int = 0, warnings=()):
        self.data, self.actual, self.warnings = data, actual, warnings


def _controlled_iterations(solver, requested: int, control: IterationControl, report, index: int,
                           *, read_iteration, suffix: str = "", observe=None) -> int:
    base = read_iteration()
    actual = 0
    control.start()
    try:
        report(index, "running", f"已完成 0 / {requested} 步{suffix}")
        while actual < requested:
            if not control.boundary(lambda: report(index, "paused", f"已暂停：{actual} / {requested} 步。继续时不重新初始化。")):
                break
            steps = min(5, requested - actual)
            solver.settings.solution.run_calculation.iterate(iter_count=steps)
            verified = read_iteration() - base
            if verified != actual + steps:
                # Don't mistake a manual interruption or solver failure for an approved stop.
                raise RuntimeError(f"Fluent 迭代计数异常：实测 {verified}，本阶段应为 {actual + steps}。"
                                   "为避免发布未经确认的结果，队列已停止。")
            actual = verified
            if observe:
                requested += observe(actual, base) or 0
            report(index, "progress", f"已完成 {actual} / {requested} 步{suffix}")
        return actual
    finally:
        control.finish()


def _iteration_reader(solver):
    # The first expression is Ansys's documented solver counter. For older
    # releases probe the legacy read-only RP counter before the first step.
    last_error = None
    for expression in ("(get-current-iteration)", "(rpgetvar 'iteration)"):
        def read(expr=expression):
            value = solver.scheme.eval(expr)
            if type(value) is not int or value < 0:
                raise ValueError(f"非有效迭代计数：{value!r}")
            return value
        try:
            read()
            return read
        except Exception as exc:
            last_error = exc
    raise RuntimeError("无法读取 Fluent 原生迭代计数，未开始迭代。") from last_error


def _case_setup(job: BatchJob) -> CaseSetup:
    from ansys.fluent.core.filereader.case_file import CaseFile

    case = CaseFile(job.case)
    variables = case.rp_vars()
    if not job.post_only and variables.get("rp-unsteady?") is True:
        raise ValueError("这是瞬态 Case。此版的定步数批跑只运行稳态固定网格，瞬态已有解可仅后处理。")
    if not job.post_only:
        if any(variables.get(k) is True for k in ("adapt/dynamic?", "dynamic-mesh?", "dynamesh?", "rp-dynamic-mesh?")):
            raise ValueError("Case 启用了动态网格或自动自适应。原网格不能保证与最终 Data 配对，暂不运行。")
        commands = variables.get("monitor/commands") or ()
        if any(not isinstance(c, (tuple, list)) or len(c) < 4
               or str(c[3]).strip(' "').strip() not in {"", "(cx-next-event)"} for c in commands):
            raise ValueError("Case 含自定义 Execute Commands。请先核对其中的保存或网格操作；Data-only 模式不会自动运行这些命令。")
    # Confirmed against local 24.2 FGM, NPC and PPC cases. A named FGM
    # case with inconsistent saved physics is an error, not a guess.
    fgm = (
        variables.get("prepdf/prmx-flamelet?") is True
        and variables.get("prepdf/prmx-flamelet-type") == 2
        and variables.get("premixed/solve?") is True
    )
    labelled_fgm = job.model.strip().casefold() == "fgm"
    if not job.post_only and job.model.strip() and labelled_fgm != fgm:
        raise ValueError(f"Case 的 FGM 设置与归档模型标签“{job.model}”不一致。请核对输入。")

    # The case can store its combustion PDF table as a separate, relative file.
    # An exact same-named file next to a moved case is also a valid candidate.
    reference = str(variables.get("pdf/filename", "")).strip('"')
    needs_table = fgm or variables.get("pdf/solve?") is True
    pdf = job.pdf_table.resolve() if job.pdf_table is not None else None
    if pdf is not None:
        if not needs_table:
            raise ValueError(f"此 Case 未使用燃烧 PDF 表：{job.case.name}")
        if not pdf.is_file():
            raise FileNotFoundError(f"找不到指定的 Fluent PDF 表：{pdf}")
    elif reference and needs_table:
        named = Path(reference.replace("\\", "/"))
        pdf = next(
            (p.resolve() for p in (job.case.parent / named, job.case.parent / named.name) if p.is_file()),
            None,
        )
        if pdf is None:
            raise FileNotFoundError(f"找不到 Case 引用的 Fluent PDF 表：{reference}")

    from case_info import verify_table, verify_pair
    if job.data is not None:
        verify_pair(job.case,job.data)
    if pdf is not None:
        verify_table(pdf, variables.get("operating-pressure") or None)
    dimension = case.num_dimensions()
    precision = case.precision()
    if dimension not in (2, 3) or precision not in (1, 2):
        raise ValueError("无法从 Case 确定 Fluent 的维度或精度。")
    return CaseSetup(dimension, "double" if precision == 2 else "single", fgm, pdf)


def plan_stem(folder: Path, base: str, iterations: int, *, completed=None) -> str:
    """Freeze the previewed target. A later race must fail, never silently redirect."""
    version = f"{base}-iter{iterations}"
    for number in range(10001):
        stem = base if number == 0 else version if number == 1 else f"{version}-v{number}"
        data = folder / f"{stem}.dat.h5"
        if completed is not None and completed(data):
            return stem
        # Don't pair a versioned Data with a different, similarly named Case.
        suffixes = (".dat.h5", ".dat", ".dat.gz", "-run", "-post")
        if number:
            suffixes += (".cas.h5", ".cas", ".cas.gz")
        if not any(p.exists() or p.is_symlink() for p in
                   (folder / f"{stem}{suffix}" for suffix in suffixes)):
            return stem
    raise FileExistsError(f"没有可用结果名，请指定其他名称或目录：{base}")


def _result_paths(job: BatchJob) -> tuple[Path, Path]:
    target = job.folder / f"{job.stem}.dat.h5"
    if job.overwrite_stamp is not None:
        if (job.post_only or not job.data or not job.data.name.lower().endswith(".dat.h5")
                or job.data.name[:-7] != job.stem or job.data.parent != job.folder):
            raise ValueError("覆盖仅限续算时选定的原始 .dat.h5 文件。")
        target = job.data
    return target, job.folder / f"{job.stem}-run"


def _check_overwrite(job: BatchJob):
    """Check the exact input pair and identify any archive we are allowed to retire."""
    target, archive = _result_paths(job)
    if target.is_symlink() or not target.is_file() or target.stat().st_nlink != 1:
        raise ValueError(f"无法覆盖链接或非普通文件：{target}")
    if [file_stamp(job.case), file_stamp(target)] != job.overwrite_stamp:
        raise ValueError(f"续算起始文件已变化，未覆盖：{target}")
    manifest = archive / "run.json"
    if not archive.exists() and not archive.is_symlink():
        return None
    if (archive.is_symlink() or getattr(archive, "is_junction", lambda: False)()
            or not manifest.is_file() or manifest.is_symlink() or manifest.stat().st_size > 4 * 1024 * 1024
            or (archive / "run.previous.json").exists()):
        raise FileExistsError(f"无法安全替换原归档，请另存新 Data：{archive}")
    record = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if (not isinstance(record, dict) or record.get("schema") != "fluent-batch-data-only-v1"
            or not isinstance(record.get("data"), dict)
            or record["data"].get("name") != target.name
            or (archive / (record["data"].get("relative_path") or "")).resolve() != target.resolve()):
        raise ValueError(f"归档与原 Data 不匹配，请另存新 Data：{archive}")
    return file_stamp(manifest)


def _replace_result(job, staged_data, staged_run, original_data, previous_run):
    """Commit Data last. Failed swaps restore the original canonical archive."""
    target, archive = _result_paths(job)
    if (fingerprint(target, hash_file=True) != original_data
            or _check_overwrite(job) != previous_run):
        raise RuntimeError(f"计算期间起始 Data 或归档已变化，未覆盖：{target}")
    backup = archive.with_name(f"{job.stem}-before-{staged_data.parent.name.rsplit('-', 1)[-1]}-run")
    moved_old = retired = moved_new = False
    try:
        if previous_run is not None:
            if backup.exists() or backup.is_symlink():
                raise FileExistsError(f"旧归档保留目录已存在：{backup}")
            archive.rename(backup)
            moved_old = True
            (backup / "run.json").rename(backup / "run.previous.json")
            retired = True
        staged_run.rename(archive)
        moved_new = True
        if [file_stamp(job.case), file_stamp(target)] != job.overwrite_stamp:
            raise RuntimeError("替换前起始文件已变化，已取消覆盖。")
        os.replace(staged_data, target)
    except BaseException:
        if moved_new:
            archive.rename(staged_run)
        if retired:
            (backup / "run.previous.json").rename(backup / "run.json")
        if moved_old:
            backup.rename(archive)
        raise


def _check_inputs(jobs: list[BatchJob]) -> None:
    if not jobs:
        raise ValueError("队列中没有算例。")
    seen = set()
    readers = set()
    for job in jobs:
        if job.slot and job.slot.status() == "removed":
            continue
        if not job.case.is_file():
            raise FileNotFoundError(f"找不到 Case：{job.case}")
        if job.pdf_table is not None and not job.pdf_table.is_file():
            raise FileNotFoundError(f"找不到指定的 Fluent PDF 表：{job.pdf_table}")
        if job.data is not None and not job.data.is_file():
            raise FileNotFoundError(f"找不到续算 Data：{job.data}")
        if job.overwrite_stamp is not None:
            _check_overwrite(job)
        elif job.data is not None:
            readers.add(job.data.resolve())
        if job.post_only:
            if job.data is None:
                raise ValueError(f"仅后处理需要配套 Data：{job.case}")
            continue
        if type(job.iterations) is not int or job.iterations < 1:
            raise ValueError(f"{job.case.name} 的迭代数必须是正整数。")
        if (not job.stem or Path(job.stem).name != job.stem or job.stem.endswith((".", " "))
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', job.stem)
                or re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", job.stem, re.I)):
            raise ValueError(f"结果名不能包含目录：{job.stem}")
        for target in _result_paths(job):
            key = target.resolve()
            if key in seen or (job.overwrite_stamp is None and (target.exists() or target.is_symlink())):
                raise FileExistsError(f"结果已存在或与队列中另一项重名：{target}")
            seen.add(key)
    if readers & seen:
        raise ValueError(f"同一批次不能覆盖其他任务正在读取的文件：{next(iter(readers & seen))}")


def _patch_fgm(solver, stage: Path) -> tuple[list[str], float, float]:
    zones = list(solver.settings.setup.cell_zone_conditions.fluid.get_object_names())
    if not zones:
        raise RuntimeError("FGM 初始化后未找到流体 Cell Zone。")
    patch = solver.settings.solution.initialization.patch.calculate_patch
    values = patch.variable.allowed_values() or []
    if isinstance(values, str):
        values = [values]
    indexed = {value.strip().casefold().replace('_', '-').replace(' ', '-'): value for value in values}
    variable = indexed.get("premixc") or indexed.get("progress-variable")
    if variable is None and not values:
        # Fluent 24.2 can omit this command's enum metadata. Check the loaded
        # case's scalar catalog before using the native Progress Variable token.
        fields = solver.fields._field_info._get_scalar_fields_info()
        display_name = fields.get("premixc", {}).get("display_name", "")
        if display_name.strip().casefold() == "progress variable":
            variable = "premixc"
    if variable is None:
        raise RuntimeError(f"当前 Case 未能确认 Progress Variable 的 Patch 变量。可用项：{values}")

    patch(cell_zones=zones, variable=variable, value=1.0)
    volume = solver.settings.results.report.volume_integrals
    extrema = []
    for name in ("minimum", "maximum"):
        output = stage / f"normalized-progress-initial-{name}.txt"
        getattr(volume, name)(cell_zones=zones, cell_function="premixc", write_to_file=True,
                              file_name=output.as_posix(), append_data=False)
        match = re.search(r"^\s*Net\s+([-+\d.eE]+)\s*$", output.read_text(encoding="utf-8"), re.MULTILINE)
        if match is None:
            raise RuntimeError(f"Patch 后无法从 Fluent 体积分报告读回 Progress Variable：{output.name}")
        extrema.append(float(match[1]))
    low, high = extrema
    if not (-1e-6 <= low <= high and isclose(high, 1.0, rel_tol=0.0, abs_tol=1e-6)):
        raise RuntimeError(f"Patch 后 Progress Variable 回读范围异常：{low:g}～{high:g}。")
    return zones, low, high


def _change_for_run(stack: ExitStack, setting, value) -> None:
    if setting.is_active():
        old = setting.get_state()
        if old != value:
            setting.set_state(value)
            stack.callback(setting.set_state, old)


def _prepare_fixed_iterations(solver, stack: ExitStack, work: Path) -> None:
    settings = solver.settings
    monitor = settings.solution.monitor
    _change_for_run(stack, monitor.residual.options.print, True)
    _change_for_run(stack, settings.solution.run_calculation.reporting_interval, 1)
    for name in monitor.residual.equations.get_object_names():
        _change_for_run(stack, monitor.residual.equations[name].check_convergence, False)
    conditions = monitor.convergence_conditions
    if conditions.is_active():
        for name in conditions.convergence_reports.get_object_names():
            _change_for_run(stack, conditions.convergence_reports[name].active, False)
    # Fluent writes automatic Case files on data autosaves. Disable that
    # trigger inside the new session; never modify the Case on disk.
    save = settings.file.auto_save
    if save.data_frequency.is_active():
        _change_for_run(stack, save.data_frequency, 0)
    activity = settings.solution.calculation_activity
    modification = activity.case_modification
    if modification.is_active() and modification.enabled.is_active() and modification.enabled.get_state():
        raise RuntimeError("Case 启用了自动修改/初始化策略，无法保证保存的 Data 对应原 Case。")
    commands = activity.execute_commands
    if callable(getattr(commands, "get_object_names", None)):
        for name in commands.get_object_names():
            entry = commands[name]
            if entry.enable.is_active() and entry.enable.get_state():
                raise RuntimeError(f"已启用 Execute Command：{name}。请先检查设置；程序不会自动修改其行为。")


def _completed_iterations(transcript: Path, requested: int) -> int:
    # Fluent repeats the starting iteration on restarts. A transcript opened
    # solely for `iterate` lets us count consecutive newly printed iterations.
    header = re.compile(r"^\s*iter\s+.*(?:time/iter|continuity)", re.IGNORECASE)
    row = re.compile(
        r"^\s*(\d+)\s+[-+]?(?:\d*\.\d+|\d+\.?)e[-+]\d+\s+.*\s\d+:\d+:\d+\s+(\d+)\s*$",
        re.IGNORECASE,
    )
    numbers: list[int] = []
    in_table = False
    with transcript.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if header.search(line):
                in_table = True
            elif in_table and (match := row.match(line)):
                number, remaining = map(int, match.groups())
                if remaining == requested:
                    continue  # Fluent prints the old residuals on continuation.
                if not numbers or number > numbers[-1]:
                    numbers.append(number)
    if numbers and numbers[-1] - numbers[0] + 1 == len(numbers):
        return len(numbers)
    return 0


def _read_case(solver, job: BatchJob, setup: CaseSetup) -> None:
    settings = solver.settings
    solver.chdir(job.case.parent.as_posix())
    read_args = {"file_name": job.case.as_posix()}
    if setup.pdf is not None:
        read_args["pdf_file_name"] = setup.pdf.as_posix()
    settings.file.read_case(**read_args)


def _write_cff(settings, path):
    settings.file.cff_files.set_state(True)
    if settings.file.async_optimize.is_active():
        settings.file.async_optimize.set_state(False)
    settings.file.write_data(file_name=path.as_posix())
    verify_data(path)


def _checkpoint(job, settings, stage, count, base, points):
    folder = job.folder / ".fluent-checkpoints" / stage.name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{job.stem}-{base+count}.dat.h5"
    tmp = stage / ("checkpoint-" + str(count) + ".dat.h5")
    _write_cff(settings, tmp)
    place_no_replace(tmp, path)
    points.append(path)
    if len(points)>2:
        points.pop(0).unlink(missing_ok=True)
    return dict(path=str(path),stamp=[file_stamp(job.case),file_stamp(path)],
                step=base+count,left=job.iterations-count)


def _run_one(solver, job: BatchJob, setup: CaseSetup, stage: Path, report, index: int,
             release: str | None = None, *, visible_gui: bool = False,
             control: IterationControl | None = None) -> list[str]:
    settings = solver.settings
    original = fingerprint(job.case, hash_file=True)
    overwrite = job.overwrite_stamp is not None
    previous_run = _check_overwrite(job) if overwrite else None
    initial_data = fingerprint(job.data, hash_file=overwrite) if job.data is not None else None
    _read_case(solver, job, setup)
    solver.chdir(stage.as_posix())

    solver_mode = settings.setup.general.solver.time.get_state()
    if solver_mode != "steady":
        raise RuntimeError(f"读入的求解器并非稳态：{solver_mode}")

    goal = job.iterations
    with ExitStack() as changes:
        _prepare_fixed_iterations(solver, changes, stage)
        monitors, monitor_warnings = prepare_report_files(settings, stage, job.outputs)
        animations, animation_warnings = prepare_animations(settings, stage, job.outputs)
        if job.data is not None:
            settings.file.read_data(file_name=job.data.as_posix())
            report(index, "running", f"续算 {job.data.name}")
        else:
            settings.solution.initialization.hybrid_initialize()

        if not solver.application_runtime.is_solution_data_available():
            raise RuntimeError("Fluent 未确认已初始化或读入解数据。")
        if job.data is None and setup.fgm:
            zones, low, high = _patch_fgm(solver, stage)
            report(index, "running", f"已对 {len(zones)} 个流体 Cell Zone Patch Progress Variable = 1，回读 {low:g}～{high:g}。")
        if visible_gui:
            try:
                _change_for_run(changes, settings.solution.monitor.residual.options.plot, True)
            except Exception as exc:
                report(-1, "info", f"无法自动打开残差曲线，将保留 Case 的绘图设置：{exc}")
        suffix = "；在 Fluent 窗口查看控制台、Residuals 和已启用的 Report Plots" if visible_gui else ""
        report(index, "running", f"运行 {job.iterations} 步{suffix}")
        transcript = stage / "solve.trn"
        settings.file.start_transcript(file_name=transcript.as_posix())
        try:
            if control is None:
                settings.solution.run_calculation.iterate(iter_count=job.iterations)
            else:
                from quality import screen
                from postprocess_extra import residual_rows
                started = monotonic()
                points = []
                def observe(count, base):
                    nonlocal goal
                    if job.checkpoint_every and count < goal and count % job.checkpoint_every == 0:
                        cp = _checkpoint(replace(job, iterations=goal), settings, stage, count, base, points)
                        report(index, "checkpoint", json.dumps(cp))
                    if count % 50 and count != goal:
                        return
                    result = screen(stage, **run_policy.limits(job.policy))
                    extra = run_policy.extension(job.policy, result, base+count, overwrite) if count==goal else 0
                    if extra:
                        goal += extra
                        report(index, "running", f"监测窗仍有波动，自动追加 {extra} 步，目标累计 {base+goal} 步。")
                    rate = count / max(.001,monotonic()-started)
                    result["speed"] = f"累计 {base+count} 步 · {rate:.2f} 步/秒 · 预计剩余 {(goal-count)/rate/60:.1f} 分钟"
                    try:
                        columns, rows = residual_rows(transcript)
                        result["residual"] = {"残差 "+name:[(r[0],r[i]) for r in rows[-1000:]]
                                              for i,name in enumerate(columns) if i}
                    except (ValueError, OSError):
                        pass
                    result.update(start=base, current=base+count)
                    report(index, "quality", json.dumps(result))
                    return extra
                actual = _controlled_iterations(solver, job.iterations, control, report, index,
                                                read_iteration=_iteration_reader(solver), suffix=suffix, observe=observe)
        finally:
            settings.file.stop_transcript()
        if control is None:
            actual = _completed_iterations(transcript, job.iterations)
            if actual != job.iterations:
                raise RuntimeError(f"实际推进 {actual} 步，计划 {job.iterations} 步。")

    partial = actual < goal
    if partial and actual == 0:
        raise _StoppedRun(None)
    requested = goal
    if partial:
        token = stage.name.rsplit("-", 1)[-1]
        job = replace(job, stem=f"{job.stem}-stopped{actual}-{token}", overwrite_stamp=None)
        overwrite = False
        report(index, "running", f"停止迭代，正在保存 {actual} / {requested} 步的 Data 与选定输出。")
    target, _run_folder = _result_paths(job)
    if fingerprint(job.case) != {k:v for k,v in original.items() if k!="sha256"}:
        raise RuntimeError("原 Case 在计算期间被改动；为避免错配，结果未发布。")
    staged_data = stage / target.name
    _write_cff(settings, staged_data)
    if not overwrite:
        if _run_folder.exists() or _run_folder.is_symlink():
            raise FileExistsError(f"运行期间归档目标被占用：{_run_folder}")
        place_no_replace(staged_data, target)
    warnings = [*monitor_warnings, *animation_warnings]
    try:
        archive = publish_run(
            job, target, stage, monitors, animations, warnings, input_case=original,
            input_data=initial_data, pdf=setup.pdf, iteration_count=actual,
            staged_data=staged_data if overwrite else None,
            solver_info={"release":release,"dimension":setup.dimension,"precision":setup.precision,"mesh":"fixed",
                         "requested_iterations": job.iterations, "additional_iterations": requested-job.iterations,
                         "overwrote_data": overwrite,
                         "termination": "user_stopped" if partial else "completed"})
        if overwrite:
            _replace_result(job, staged_data, archive, initial_data, previous_run)
    except (OSError, RuntimeError, ValueError) as exc:
        if overwrite:
            raise
        warnings.append(f"Data 已写出，但附加输出未完整归档：{exc}；临时目录：{stage}")
    if partial:
        stopped = _StoppedRun(target, actual, warnings)
        stopped.requested = requested
        raise stopped
    return warnings


AfterSave = Callable[[int, object, Path, Path, Path | None], None]


@contextmanager
def _startup_workspace(report: Report):
    temporary = TemporaryDirectory(prefix="fluent-batch-start-")
    try:
        yield temporary.name
    finally:
        # Fluent can retain its startup transcript briefly after the exit RPC on Windows.
        for delay in (0, 0.1, 0.25, 0.5, 1):
            if delay:
                sleep(delay)
            try:
                temporary.cleanup()
            except OSError as error:
                if getattr(error, "winerror", None) in {5, 32, 33} and delay < 1:
                    continue
                report(-1, "info", f"启动临时目录暂未清理：{temporary.name}（{error}）")
            break


def run_batch(jobs: list[BatchJob], report: Report, *, processors: int = 1,
              after_save: AfterSave | None = None, ui_mode: str | None = None,
              fluent_path: Path | str | None = None,
              control: IterationControl | None = None,
              gui_driver: str | None = None,
              on_solver_started: Callable[[object, str], None] | None = None) -> bool:
    """Validate then run each steady case. Return true if the user stopped the queue."""
    import ansys.fluent.core as pyfluent

    _check_inputs(jobs)
    if after_save is None and any(job.post_only for job in jobs):
        raise ValueError("仅后处理任务需要选择至少一个输出模块。")
    if type(processors) is not int or processors < 1:
        raise ValueError("求解核心数必须是正整数。")
    limit = available_cpus()
    if processors > limit:
        raise ValueError(f"配置了 {processors} 核，但本进程最多可用 {limit} 核。")
    install = find_fluent(fluent_path)
    report(-1, "info", f"Fluent：{install.executable}（{install.source}）")
    report(-1, "info", f"检查 {len(jobs)} 个 Case 的稳态设置与外部文件")
    prepared = []
    for index, job in enumerate(jobs):
        if job.slot and job.slot.status() == "removed":
            continue
        try:
            prepared.append((index, job, _case_setup(job)))
        except Exception as exc:
            if job.slot and not job.slot.claim():
                continue
            report(index, "error", str(exc))
            raise

    with _startup_workspace(report) as startup:
        with ExitStack() as session:
            solver = None
            previous = None
            for index, job, setup in prepared:
                if control and control.status()[1] == "stop":
                    return True
                if job.slot:
                    if not job.slot.claim():
                        continue
                    report(index, "post_running" if job.post_only else "running", f"正在准备 {job.case.name}")
                stage = None
                issues = []
                try:
                    # -g disables graphics. Animation needs a graphics-capable
                    # session; in Linux use -gu, or configure a suitable display.
                    emit_animation = bool(job.outputs.animations and not job.post_only)
                    launch_ui = ui_mode or ("hidden_gui" if os.name == "nt" else "no_gui_or_graphics")
                    if emit_animation and launch_ui in {"no_gui_or_graphics", "no_graphics"}:
                        launch_ui = "hidden_gui" if os.name == "nt" else "no_gui"
                    kind = (setup.dimension, setup.precision, launch_ui)
                    if solver is None or previous != kind:
                        solver = None
                        previous = None
                        session.close()
                        report(-1, "info", f"启动独立 Fluent {install.release or '（自选路径）'}（{setup.dimension}D / {setup.precision}，{processors} 核，{launch_ui}）")
                        solver = run_policy.launch(pyfluent.launch_fluent, job.policy, report,
                            fluent_path=install.executable,
                            mode="solver",
                            dimension=setup.dimension,
                            precision=setup.precision,
                            processor_count=processors,
                            ui_mode=launch_ui,
                            **({"graphics_driver": gui_driver} if launch_ui=="gui" and gui_driver else {}),
                            py=False,
                            cwd=Path(startup).as_posix(),
                            cleanup_on_exit=True,
                            start_timeout=150,
                            start_transcript=False,
                        )
                        session.callback(solver.exit)
                        if on_solver_started is not None:
                            on_solver_started(solver, launch_ui)
                        previous = kind

                    if job.post_only:
                        report(index, "post_running", f"读取已保存的 {job.case.name}")
                        _read_case(solver, job, setup)
                        solver.settings.file.read_data(file_name=job.data.as_posix())
                        case_out, data_out = job.case, job.data
                    else:
                        job.folder.mkdir(parents=True, exist_ok=True)
                        if job.overwrite_stamp is None and any(path.exists() or path.is_symlink() for path in _result_paths(job)):
                            raise FileExistsError(f"结果已存在：{job.folder / job.stem}")
                        stage = Path(mkdtemp(prefix=".fluent-batch-", dir=job.folder))
                        report(index, "running", f"读取 {job.case.name}")
                        issues = _run_one(solver, job, setup, stage, report, index, install.release,
                                          visible_gui=launch_ui == "gui", control=control)
                        case_out, data_out = job.case, _result_paths(job)[0]
                        if control is not None:
                            from quality import screen
                            report(index, "quality", json.dumps(screen(stage, job.case, data_out, **run_policy.limits(job.policy))))
                        report(index, "saved", str(data_out))
                        if issues:
                            report(index, "artifact_warning", "；".join(issues))
                except _StoppedRun as stopped:
                    if stopped.data is None:
                        report(index, "stopped", "尚未完成迭代，没有保存新的 Data。")
                    else:
                        requested = getattr(stopped, "requested", job.iterations)
                        message = f"已停止并保存 {stopped.actual} / {requested} 步：{stopped.data}"
                        if stopped.warnings:
                            message += "；" + "；".join(stopped.warnings)
                        if control is not None:
                            report(index, "checkpoint", json.dumps(dict(path=str(stopped.data),
                                stamp=[file_stamp(job.case),file_stamp(stopped.data)],
                                left=requested-stopped.actual)))
                        report(index, "partial_saved", message)
                    if stage is not None:
                        try:
                            solver.chdir(Path(startup).as_posix())
                            if stopped.data is None or stopped.data.with_name(stopped.data.name.removesuffix(".dat.h5") + "-run").joinpath("run.json").is_file():
                                rmtree(stage)
                        except Exception as exc:
                            report(-1, "info", f"临时目录暂未清理：{stage}（{exc}）")
                    return True
                except Exception as exc:
                    if job.post_only:
                        report(index, "post_warning", f"已保存的解读入失败：{exc}")
                        continue
                    location = f"\n临时结果目录：{stage}" if stage else ""
                    report(index, "error", f"{exc}{location}")
                    raise
                if after_save is not None and not (control and control.status()[1] == "stop"):
                    try:
                        after_save(index, solver, case_out, data_out, stage / "solve.trn" if stage else None)
                    except Exception as exc:
                        report(index, "post_warning", f"Data 已保存，后处理未完成：{exc}")
                try:
                    solver.chdir(Path(startup).as_posix())
                    if stage is None:
                        continue
                    if issues and not _result_paths(job)[1].joinpath("run.json").is_file():
                        # Preserve diagnostics for partial output publication.
                        continue
                    rmtree(stage)
                except Exception as exc:
                    report(-1, "info", f"结果已保存，临时目录清理未完成：{exc}")
    return bool(control and control.status()[1] == "stop")
