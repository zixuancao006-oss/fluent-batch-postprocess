"""Postprocess the original Case together with its associated Data."""

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
from shutil import copy2
from tempfile import mkdtemp

from postprocess_extra import LOG_MODULES


MODULE_REVISIONS = {
    "wall_csv": 2, "wall_plot": 2, "outlet_csv": 2, "outlet_plot": 2,
    "comparison_plot": 2, "centerline_plot": 2,
}


@dataclass(frozen=True)
class PostOptions:
    selected: frozenset[str] = frozenset()
    wall_reference: Path | None = None
    outlet_reference: Path | None = None
    wall_name: str = "wall_glass"
    wall_zone: int | None = 1
    outlet_name: str = "outlet"

    def geometry(self) -> dict:
        return {"wall_name": self.wall_name, "wall_zone": self.wall_zone, "outlet_name": self.outlet_name}


def result_directory(case: Path, data: Path | None = None) -> Path:
    source = data if data is not None else case
    for suffix in (".dat.h5",".dat.gz",".dat") if data is not None else (".cas.h5",".cas.gz",".cas"):
        if source.name.lower().endswith(suffix):
            return source.with_name(f"{source.name[:-len(suffix)]}-post")
    raise ValueError(f"无法识别 Fluent 文件名：{source.name}")


def _stamp(path: Path | None) -> list | None:
    if path is None:
        return None
    stat = path.stat()
    return [str(path.resolve()), stat.st_size, stat.st_mtime_ns]


def _prior_runs(case: Path, data: Path):
    root = result_directory(case, data)
    if root.is_dir():
        for folder in sorted(root.glob("run-*"), reverse=True):
            if folder.is_dir():
                try:
                    status = json.loads((folder / "batch-status.json").read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    continue
                if isinstance(status, dict):
                    yield folder, status


def _pending_modules(case: Path, data: Path, options: PostOptions) -> set[str]:
    remaining = set(options.selected)
    if not remaining:
        return remaining
    try:
        inputs = [_stamp(case), _stamp(data)]
        references = [_stamp(options.wall_reference), _stamp(options.outlet_reference)]
        for folder, summary in _prior_runs(case,data):
            if (summary.get("inputs") != inputs or summary.get("references") != references
                    or summary.get("geometry") != options.geometry()):
                continue
            modules = summary.get("modules", {})
            for key in tuple(remaining):
                entry = modules.get(key, {})
                if entry.get("status") != "saved" or entry.get("revision", 1) != MODULE_REVISIONS.get(key, 1):
                    continue
                files = entry.get("files", [])
                if files and all(
                    (folder / filename).is_file() and (folder / filename).stat().st_size for filename in files
                ):
                    remaining.remove(key)
            if not remaining:
                break
    except OSError:
        return remaining
    return remaining


def post_completed(case: Path, data: Path, options: PostOptions) -> bool:
    return not _pending_modules(case, data, options)


def process_saved_case(solver, case: Path, data: Path, options: PostOptions,
                       transcript: Path | None, report) -> tuple[Path, int, int]:
    from postprocess_engine import run_postprocess

    inputs = [_stamp(case), _stamp(data)]
    references = [_stamp(options.wall_reference), _stamp(options.outlet_reference)]
    root = result_directory(case,data)
    pending = _pending_modules(case, data, options)
    if not pending:
        return root, 0, 0
    root.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    destination = Path(mkdtemp(prefix=f"run-{stamp}-", dir=root))
    if pending & LOG_MODULES:
        raw_output = destination / "_monitor_inputs"
        report_files = []
        if transcript is not None:
            report_files = list(transcript.parent.glob("report-*.out"))
        else:
            native = data.with_name(result_directory(case,data).name.removesuffix("-post")+"-run")
            native_logs = native/"solve.trn"
            if native_logs.is_file():
                transcript = native_logs
            report_files = list((native/"monitors").glob("report-*.out"))
            for old_folder, old in _prior_runs(case,data):
                if old.get("inputs") != inputs:
                    continue
                previous = old_folder/"_monitor_inputs"
                if transcript is None and (previous/"solve.trn").is_file():
                    transcript = previous/"solve.trn"
                if not report_files:
                    report_files.extend(previous.glob("report-*.out"))
                if transcript is not None and report_files:
                    break
        if report_files or (transcript is not None and transcript.is_file()):
            raw_output.mkdir()
            if transcript is not None and transcript.is_file():
                copy2(transcript, raw_output/"solve.trn")
            for path in report_files:
                copy2(path, raw_output/path.name)
            # A monitor module only needs the parent directory; residual
            # modules still require a real solve.trn.
            transcript = raw_output/"solve.trn"


    options_for_run = dict(case_path=case, data_path=data, output_folder=destination,
                           selected=pending, report=report, transcript=transcript,
                           wall_reference=options.wall_reference, outlet_reference=options.outlet_reference,
                           source=case.name, **options.geometry())
    summary = {"inputs": inputs, "references": references, "geometry": options.geometry(), "modules": {}}
    try:
        results = run_postprocess(solver, **options_for_run)
        summary["modules"] = {
            key: {"status": result.status, "message": result.message, "revision": MODULE_REVISIONS.get(key, 1),
                  "files": [Path(file).relative_to(destination).as_posix() for file in result.files]}
            for key, result in results.items()
        }
    finally:
        (destination / "batch-status.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    saved = sum(result.status == "saved" for result in results.values())
    return destination, saved, len(pending) - saved
