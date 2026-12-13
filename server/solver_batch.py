"""Run a queue in a dedicated local Fluent solver."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from math import isclose
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory, mkdtemp
from time import sleep
from typing import Callable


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


@dataclass(frozen=True)
class CaseSetup:
    dimension: int
    precision: str
    fgm: bool
    pdf: Path | None


Report = Callable[[int, str, str], None]


def _case_setup(job: BatchJob) -> CaseSetup:
    from ansys.fluent.core.filereader.case_file import CaseFile

    case = CaseFile(job.case)
    variables = case.rp_vars()
    if not job.post_only and variables.get("rp-unsteady?") is True:
        raise ValueError("这是瞬态 Case。批处理的固定迭代数用于稳态 Case。")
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

    dimension = case.num_dimensions()
    precision = case.precision()
    if dimension not in (2, 3) or precision not in (1, 2):
        raise ValueError("无法从 Case 确定 Fluent 的维度或精度。")
    return CaseSetup(dimension, "double" if precision == 2 else "single", fgm, pdf)


def _result_paths(job: BatchJob) -> tuple[Path, Path]:
    return job.folder / f"{job.stem}.cas.h5", job.folder / f"{job.stem}.dat.h5"


def _check_inputs(jobs: list[BatchJob]) -> None:
    if not jobs:
        raise ValueError("队列中没有算例。")
    seen = set()
    for job in jobs:
        if not job.case.is_file():
            raise FileNotFoundError(f"找不到 Case：{job.case}")
        if job.pdf_table is not None and not job.pdf_table.is_file():
            raise FileNotFoundError(f"找不到指定的 Fluent PDF 表：{job.pdf_table}")
        if job.data is not None and not job.data.is_file():
            raise FileNotFoundError(f"找不到续算 Data：{job.data}")
        if job.post_only:
            if job.data is None:
                raise ValueError(f"仅后处理需要配套 Data：{job.case}")
            continue
        if type(job.iterations) is not int or job.iterations < 1:
            raise ValueError(f"{job.case.name} 的迭代数必须是正整数。")
        if not job.stem or Path(job.stem).name != job.stem:
            raise ValueError(f"结果名不能包含目录：{job.stem}")
        for target in _result_paths(job):
            key = os.path.normcase(str(target.resolve()))
            if key in seen or target.exists():
                raise FileExistsError(f"结果已存在或与队列中另一项重名：{target}")
            seen.add(key)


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
    # Batch output paths are managed by the tool. Keep native report
    # monitoring but direct any generated files away from the original case.
    _change_for_run(stack, settings.file.auto_save.data_frequency, 0)
    for index, name in enumerate(monitor.report_files.get_object_names(), 1):
        report = monitor.report_files[name]
        if report.active.is_active() and report.active.get_state():
            _change_for_run(stack, report.file_name, (work / f"report-{index}.out").as_posix())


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


def _publish_pair(staged: tuple[Path, Path], targets: tuple[Path, Path]) -> None:
    import h5py

    for path, group in zip(staged, ("meshes", "results")):
        if not path.is_file() or not h5py.is_hdf5(path):
            raise RuntimeError(f"Fluent 未写出可读取的 HDF5 文件：{path.name}")
        with h5py.File(path, "r") as file:
            if group not in file or "settings" not in file:
                raise RuntimeError(f"HDF5 文件缺少必要数据：{path.name}")

    def move(source: Path, dest: Path) -> None:
        if os.name == "nt":
            # Windows rename fails atomically when dest exists.
            source.rename(dest)
        else:
            os.link(source, dest)
            source.unlink()

    staged_case, staged_data = staged
    final_case, final_data = targets
    move(staged_data, final_data)
    try:
        move(staged_case, final_case)
    except BaseException:
        move(final_data, staged_data)
        raise


def _verify_saved_pdf(staged_case: Path, result_folder: Path, expected: Path) -> None:
    from ansys.fluent.core.filereader.case_file import CaseFile

    reference = str(CaseFile(staged_case).rp_vars().get("pdf/filename", "")).strip('"')
    saved_table = result_folder / reference
    if not reference or not saved_table.is_file() or not saved_table.samefile(expected):
        raise RuntimeError(f"结果 Case 的 PDF 表引用无法回指原表：{reference!r}。已保留临时结果。")


def _read_case(solver, job: BatchJob, setup: CaseSetup) -> None:
    settings = solver.settings
    solver.chdir(job.case.parent.as_posix())
    read_args = {"file_name": job.case.as_posix()}
    if setup.pdf is not None:
        read_args["pdf_file_name"] = setup.pdf.as_posix()
    settings.file.read_case(**read_args)


def _run_one(solver, job: BatchJob, setup: CaseSetup, stage: Path, report, index: int) -> None:
    settings = solver.settings
    _read_case(solver, job, setup)
    solver.chdir(stage.as_posix())

    solver_mode = settings.setup.general.solver.time.get_state()
    if solver_mode != "steady":
        raise RuntimeError(f"读入的求解器并非稳态：{solver_mode}")

    with ExitStack() as changes:
        _prepare_fixed_iterations(solver, changes, stage)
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
        report(index, "running", f"运行 {job.iterations} 步")
        transcript = stage / "solve.trn"
        settings.file.start_transcript(file_name=transcript.as_posix())
        try:
            settings.solution.run_calculation.iterate(iter_count=job.iterations)
        finally:
            settings.file.stop_transcript()
        actual = _completed_iterations(transcript, job.iterations)
        if actual != job.iterations:
            raise RuntimeError(f"实际推进 {actual} 步，计划 {job.iterations} 步。")

    targets = _result_paths(job)
    staged = tuple(stage / target.name for target in targets)
    settings.file.cff_files.set_state(True)
    if settings.file.async_optimize.is_active():
        settings.file.async_optimize.set_state(False)
    if setup.pdf is not None:
        # Use the already loaded table. Save an absolute reference so the
        # result remains readable when archived in a different directory.
        solver.rp_vars("pdf/filename", setup.pdf.as_posix())
    settings.file.write_case_data(file_name=staged[0].as_posix())
    if setup.pdf is not None:
        _verify_saved_pdf(staged[0], job.folder, setup.pdf)
    _publish_pair(staged, targets)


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
              after_save: AfterSave | None = None, ui_mode: str | None = None) -> None:
    """Validate then run each steady case in queue order."""
    import ansys.fluent.core as pyfluent

    _check_inputs(jobs)
    if after_save is None and any(job.post_only for job in jobs):
        raise ValueError("仅后处理任务需要选择至少一个输出模块。")
    if type(processors) is not int or processors < 1:
        raise ValueError("求解核心数必须是正整数。")
    launch_ui = ui_mode or ("hidden_gui" if os.name == "nt" else "no_gui_or_graphics")
    version = pyfluent.FluentVersion.get_latest_installed()
    version.get_fluent_exe_path()
    report(-1, "info", f"检查 {len(jobs)} 个 Case 的稳态设置与外部文件")
    setups = []
    for index, job in enumerate(jobs):
        try:
            setups.append(_case_setup(job))
        except Exception as exc:
            report(index, "error", str(exc))
            raise

    with _startup_workspace(report) as startup:
        with ExitStack() as session:
            solver = None
            previous = None
            for index, (job, setup) in enumerate(zip(jobs, setups)):
                stage = None
                try:
                    kind = (setup.dimension, setup.precision)
                    if solver is None or previous != kind:
                        solver = None
                        previous = None
                        session.close()
                        report(-1, "info", f"启动独立 Fluent {version.value}（{setup.dimension}D / {setup.precision}，{processors} 核）")
                        solver = pyfluent.launch_fluent(
                            product_version=version,
                            mode="solver",
                            dimension=setup.dimension,
                            precision=setup.precision,
                            processor_count=processors,
                            ui_mode=launch_ui,
                            py=False,
                            cwd=Path(startup).as_posix(),
                            cleanup_on_exit=True,
                            start_timeout=150,
                            start_transcript=False,
                        )
                        session.callback(solver.exit)
                        previous = kind

                    if job.post_only:
                        report(index, "post_running", f"读取已保存的 {job.case.name}")
                        _read_case(solver, job, setup)
                        solver.settings.file.read_data(file_name=job.data.as_posix())
                        case_out, data_out = job.case, job.data
                    else:
                        job.folder.mkdir(parents=True, exist_ok=True)
                        if any(path.exists() for path in _result_paths(job)):
                            raise FileExistsError(f"结果已存在：{job.folder / job.stem}")
                        stage = Path(mkdtemp(prefix=".fluent-batch-", dir=job.folder))
                        report(index, "running", f"读取 {job.case.name}")
                        _run_one(solver, job, setup, stage, report, index)
                        case_out, data_out = _result_paths(job)
                        report(index, "saved", str(case_out))
                except Exception as exc:
                    if job.post_only:
                        report(index, "post_warning", f"已保存的解读入失败：{exc}")
                        continue
                    location = f"\n临时结果目录：{stage}" if stage else ""
                    report(index, "error", f"{exc}{location}")
                    raise
                if after_save is not None:
                    try:
                        after_save(index, solver, case_out, data_out, stage / "solve.trn" if stage else None)
                    except Exception as exc:
                        report(index, "post_warning", f"Case/Data 已保存，后处理未完成：{exc}")
                try:
                    solver.chdir(Path(startup).as_posix())
                    if stage is None:
                        continue
                    (stage / "solve.trn").unlink(missing_ok=True)
                    for path in stage.glob("normalized-progress-initial-*.txt"):
                        path.unlink()
                    for path in stage.glob("report-*.out"):
                        path.unlink()
                    if not any(stage.iterdir()):
                        stage.rmdir()
                except Exception as exc:
                    report(-1, "info", f"结果已保存，临时目录清理未完成：{exc}")
