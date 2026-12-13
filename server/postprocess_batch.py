"""Run selected postprocessing modules against a published Case/Data pair."""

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


def result_directory(case: Path) -> Path:
    for suffix in (".cas.h5", ".cas"):
        if case.name.lower().endswith(suffix):
            return case.with_name(f"{case.name[:-len(suffix)]}-post")
    raise ValueError(f"无法识别 Case 文件名：{case.name}")


def _stamp(path: Path | None) -> list | None:
    if path is None:
        return None
    stat = path.stat()
    return [str(path.resolve()), stat.st_size, stat.st_mtime_ns]


def _prior_runs(case: Path):
    root = result_directory(case)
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
        for folder, summary in _prior_runs(case):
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
    root = result_directory(case)
    pending = _pending_modules(case, data, options)
    if not pending:
        return root, 0, 0
    root.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    destination = Path(mkdtemp(prefix=f"run-{stamp}-", dir=root))
    if pending & LOG_MODULES:
        raw_output = destination / "_monitor_inputs"
        if transcript is None:
            transcript = next((folder / "_monitor_inputs" / "solve.trn" for folder, old in _prior_runs(case)
                               if old.get("inputs") == inputs and (folder / "_monitor_inputs" / "solve.trn").is_file()), None)
        if transcript is not None and transcript.is_file():
            raw_output.mkdir()
            copy2(transcript, raw_output / "solve.trn")
            for path in transcript.parent.glob("report-*.out"):
                copy2(path, raw_output / path.name)
            transcript = raw_output / "solve.trn"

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
