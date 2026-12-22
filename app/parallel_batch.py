"""Admit Fluent jobs to independent worker processes."""

from collections import deque
from dataclasses import dataclass
from multiprocessing import get_context
from multiprocessing.connection import Connection, wait
import os
from time import sleep

from postprocess_batch import PostOptions, process_saved_case
from solver_batch import BatchJob, Report, _check_inputs, _result_paths, run_batch


@dataclass(frozen=True)
class ParallelJob:
    job: BatchJob
    processors: int
    post: PostOptions = PostOptions()


_TERMINAL_STATES = {"saved", "post_saved", "post_warning", "error", "stopped", "partial_saved"}


@dataclass
class _RunningJob:
    item: ParallelJob
    process: object
    receiver: Connection
    state: str | None = None


def _worker(item: ParallelJob, sender: Connection, ui_mode: str | None, fluent_path,
            control=None, gui_driver=None) -> None:
    """Run one independent solver and any requested postprocessing in its owner process."""
    state = None

    def report(index: int, status: str, message: str) -> None:
        nonlocal state
        if index >= 0 and status in _TERMINAL_STATES:
            state = status
        try:
            sender.send((index, status, message))
        except (OSError, EOFError):
            # Loss of the progress pipe does not invalidate a running solve.
            pass

    def after_save(index, solver, case, data, transcript) -> None:
        report(index, "post_running", f"后处理 {case.name}")

        def module_report(_key, _status, message):
            report(index, "post_running", message)

        folder, saved, failed = process_saved_case(solver, case, data, item.post, transcript, module_report)
        report(index, "post_warning" if failed else "post_saved",
               f"生成 {saved} 项，待检查 {failed} 项\n{folder}")

    def on_started(solver, mode):
        if os.name == "nt" and mode == "gui":
            props = solver.connection_properties
            sender.send((0, "native_pids", (props.cortex_pid, getattr(props, "fluent_host_pid", None))))
            # The desktop must verify this instance before the child reads its Case.
            error = sender.recv()
            if error:
                raise RuntimeError(error)

    options = {"processors": item.processors, "fluent_path": fluent_path}
    if control is not None:
        options.update(control=control, gui_driver=gui_driver, on_solver_started=on_started)
    if ui_mode is not None:
        options["ui_mode"] = ui_mode
    try:
        run_batch([item.job], report, after_save=after_save if item.post.selected else None, **options)
    except Exception as error:
        message = str(error) or type(error).__name__
        if state == "saved" and item.post.selected:
            report(0, "post_warning", f"Data 已保存，后处理未完成。{message}")
        elif state in {"saved", "post_saved", "post_warning"}:
            report(-1, "info", f"结果已保留，关闭批跑会话时发生错误。{message}")
        elif state != "error":
            report(0, "error", message)
    finally:
        sender.close()


def _validate_jobs(jobs: list[ParallelJob], core_budget: int, report: Report,
                   results: dict[int, str]) -> deque[tuple[int, ParallelJob]]:
    pending = deque()
    outputs = set()
    for index, item in enumerate(jobs):
        try:
            if type(item.processors) is not int or not 1 <= item.processors <= core_budget:
                raise ValueError(f"算例核数必须在 1 至 {core_budget} 之间。")
            if item.job.post_only and not item.post.selected:
                raise ValueError("仅后处理任务需要选择输出模块。")
            _check_inputs([item.job])
            targets = set()
            if not item.job.post_only:
                targets = {os.path.normcase(str(path.resolve())) for path in _result_paths(item.job)}
            if targets & outputs:
                raise FileExistsError(f"归档目标与前面的算例重名。{item.job.folder / item.job.stem}")
        except (OSError, ValueError) as error:
            report(index, "error", str(error))
            results[index] = "error"
        else:
            outputs.update(targets)
            pending.append((index, item))
    return pending


def _start(context, index: int, item: ParallelJob, ui_mode: str | None, fluent_path,
           control=None, gui_driver=None) -> _RunningJob:
    receiver, sender = context.Pipe(duplex=control is not None)
    process = context.Process(target=_worker, args=(item, sender, ui_mode, fluent_path, control, gui_driver),
                              name=f"fluent-case-{index + 1}")
    try:
        process.start()
    except BaseException:
        receiver.close()
        process.close()
        raise
    finally:
        # Only the child should own a write endpoint once spawning finishes.
        sender.close()
    return _RunningJob(item, process, receiver)


def _drain(index: int, running: _RunningJob, report: Report) -> None:
    receiver = running.receiver
    while not receiver.closed:
        try:
            if not receiver.poll():
                return
            local_index, status, message = receiver.recv()
        except (EOFError, OSError):
            receiver.close()
            return
        if local_index >= 0:
            if status in _TERMINAL_STATES:
                running.state = status
            report(index, status, message)
        else:
            report(-1, status, f"第 {index + 1} 项 · {message}")


def _finish(index: int, running: _RunningJob, report: Report) -> str:
    _drain(index, running, report)
    running.process.join()
    exitcode = running.process.exitcode
    state = running.state
    if state == "saved" and running.item.post.selected:
        state = "post_warning"
        report(index, state, "Data 已保存，工作进程结束前未确认后处理完成。")
    elif state is None:
        state = "error"
        report(index, state, f"工作进程结束前未确认完成（退出码 {exitcode}）。")
    elif exitcode:
        report(-1, "info", f"第 {index + 1} 项已记录结果，工作进程退出码 {exitcode}。")
    running.receiver.close()
    running.process.close()
    return state


def run_gui_case(index, item, report, *, control, ui_mode, fluent_path, gui_driver, verify_window):
    """One desktop monitor thread per child. Never send Tk objects or QueueSlot locks."""
    running = _start(get_context("spawn"), index, item, ui_mode, fluent_path, control, gui_driver)

    def relay(i, status, message):
        if status != "native_pids":
            report(i, status, message)
            return
        try:
            verify_window(*message)
        except Exception as exc:
            running.receiver.send(str(exc) or type(exc).__name__)
        else:
            running.receiver.send(None)

    try:
        while not running.receiver.closed and running.receiver.poll(None):
            _drain(index, running, relay)
    except BaseException:
        running.receiver.close()
        running.process.join()
        running.process.close()
        raise
    return _finish(index, running, relay)


def _wait_for_workers(handles):
    if os.name != "nt" or len(handles) <= 60:
        return wait(handles)
    # Windows limits each kernel wait to a fixed number of handles.
    while True:
        ready = [handle for start in range(0, len(handles), 60)
                 for handle in wait(handles[start:start + 60], timeout=0)]
        if ready:
            return ready
        sleep(0.1)


def run_parallel(jobs: list[ParallelJob], report: Report, *, max_sessions: int,
                 core_budget: int, ui_mode: str | None = None,
                 stop_on_error: bool = False, fluent_path=None) -> dict[int, str]:
    """Start jobs in list order within the configured session and core limits."""
    if not jobs:
        raise ValueError("队列中没有算例。")
    if type(max_sessions) is not int or max_sessions < 1:
        raise ValueError("并行会话上限必须为正整数。")
    if type(core_budget) is not int or core_budget < 1:
        raise ValueError("总核数上限必须为正整数。")
    results: dict[int, str] = {}
    pending = _validate_jobs(jobs, core_budget, report, results)
    context = get_context("spawn")
    active: dict[int, _RunningJob] = {}
    assigned_cores = 0
    try:
        while pending or active:
            if stop_on_error and "error" in results.values():
                while pending:
                    index, _item = pending.popleft()
                    results[index] = "skipped"
                    report(index, "skipped", "有算例求解失败，此项尚未启动。")
            while pending and len(active) < max_sessions:
                index, item = pending[0]
                if assigned_cores + item.processors > core_budget:
                    break
                pending.popleft()
                try:
                    active[index] = _start(context, index, item, ui_mode, fluent_path)
                except Exception as error:
                    report(index, "error", f"启动工作进程失败。{error}")
                    results[index] = "error"
                    if stop_on_error:
                        break
                else:
                    assigned_cores += item.processors
                    status = "post_running" if item.job.post_only else "running"
                    report(index, status, f"已分配 {item.processors} 核，正在启动独立 Fluent。")
            if not active:
                continue
            handles = [job.process.sentinel for job in active.values()]
            handles.extend(job.receiver for job in active.values() if not job.receiver.closed)
            ready = _wait_for_workers(handles)
            for index, running in tuple(active.items()):
                if running.process.sentinel in ready:
                    results[index] = _finish(index, running, report)
                    assigned_cores -= running.item.processors
                    del active[index]
                elif not running.receiver.closed and running.receiver in ready:
                    _drain(index, running, report)
    finally:
        # If the controller has a problem, let its own workers finish safely.
        for running in active.values():
            running.receiver.close()
        for running in active.values():
            running.process.join()
            running.process.close()
    return dict(sorted(results.items()))
