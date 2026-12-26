"""Output selection, verified data-only archival and optional animation encoding."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import errno
import json
import os
from pathlib import Path
import re
from shutil import copy2, copyfileobj, which
from subprocess import run, TimeoutExpired
from uuid import uuid4


@dataclass(frozen=True)
class RunOutputs:
    monitors: bool = True
    monitor_names: tuple[str, ...] = ()
    animations: bool = False
    animation_names: tuple[str, ...] = ()
    animation_every: int = 0   # Preserve the definition's cadence by default.
    video: bool = True
    fps: int = 12
    transcript: bool = False
    reports_beside_case: bool = True

    def __post_init__(self):
        for f in ("monitors", "animations", "video", "transcript", "reports_beside_case"):
            if type(getattr(self, f)) is not bool:
                raise ValueError(f"{f} 必须是布尔值。")
        for f in ("monitor_names", "animation_names"):
            seq = getattr(self, f)
            if not isinstance(seq, tuple) or any(not isinstance(s, str) or not s.strip() for s in seq):
                raise ValueError(f"{f} 必须是名称列表。")
        if type(self.animation_every) is not int or self.animation_every < 0:
            raise ValueError("animation_every 必须是非负整数。")
        if type(self.fps) is not int or not 1 <= self.fps <= 60:
            raise ValueError("fps 必须是 1–60 的整数。")


def file_stamp(path: Path) -> list[str | int]:
    stat = path.stat()
    return [os.path.normcase(str(path.resolve())), stat.st_size, stat.st_mtime_ns]


def fingerprint(path: Path, *, hash_file=False) -> dict:
    stat = path.stat()
    result = {"name": path.name, "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    if hash_file:
        with path.open("rb") as stream:
            h = sha256()
            for data in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(data)
        result["sha256"] = h.hexdigest()
    return result


def rel(path: Path, base: Path) -> str | None:
    try:
        return Path(os.path.relpath(path.resolve(), base.resolve())).as_posix()
    except ValueError:  # Windows: on another drive.
        return None


def _setting(parent, name):
    try:
        return getattr(parent, name)
    except (AttributeError, ValueError):
        return None


def _state(obj, key):
    child = _setting(obj, key)
    return child.get_state() if child is not None and child.is_active() else None


def _protect(obj, key, value, *, required=False):
    child = _setting(obj, key)
    if child is None or not child.is_active():
        if required:
            raise RuntimeError(f"Fluent 未提供可用的 {key}，为避免写入原位置，本次不启动。")
        return False
    before = child.get_state()
    if before != value:
        child.set_state(value)
    return True


def prepare_report_files(settings, stage, options):
    """Route all active reports into staging; only requested reports are archived."""
    collection = settings.solution.monitor.report_files
    manifest = []
    wanted = {s.strip().casefold() for s in options.monitor_names}
    matched = set()
    for index, name in enumerate(collection.get_object_names(), 1):
        report = collection[name]
        if _state(report, "active") is not True:
            continue
        defs = _state(report, "report_defs") or []
        if isinstance(defs, str):
            defs = [defs]
        keys = {name.casefold(), *(v.casefold() for v in defs if isinstance(v, str))}
        chosen = options.monitors and (not wanted or bool(keys & wanted))
        if chosen:
            matched |= keys & wanted
        stem = f"report-{index:03d}"
        _protect(report, "file_name", (stage / f"{stem}.out").as_posix(), required=True)
        manifest.append(dict(name=name, stem=stem, report_definitions=defs, selected=chosen,
                             frequency_basis=_state(report, "frequency_of"),
                             frequency=_state(report, "frequency"), flow_frequency=_state(report, "flow_frequency"),
                             instantaneous=_state(report, "write_instantaneous_values")))
    warnings = []
    if options.monitors:
        if wanted - matched:
            warnings.append("未匹配到已启用的 Report File / Report Definition：" + "、".join(sorted(wanted-matched)))
        if not manifest:
            warnings.append("Case 中没有启用的 Report File；只有 Report Plot 不会产生历史文件。")
    return manifest, warnings


def prepare_animations(settings, stage, options):
    """Keep only wanted native animations in this independent solver session."""
    activity = _setting(settings.solution, "calculation_activity")
    collection = _setting(activity, "solution_animations") if activity is not None else None
    warnings, selected = [], []
    if collection is None or not collection.is_active():
        if options.animations:
            warnings.append("此 Fluent 会话无法读取 Solution Animations；仍会保存 Data。")
        return selected, warnings
    names = tuple(collection.get_object_names())
    wanted = {s.strip().casefold() for s in options.animation_names}
    missing = wanted - {n.casefold() for n in names}
    if options.animations and missing:
        warnings.append("未找到 Case 动画定义：" + "、".join(sorted(missing)))
    if options.animations and not names:
        warnings.append("Case 中未设置 Solution Animation，不能从最后一帧补造过程动画。")
    for index, name in enumerate(names, 1):
        if not options.animations or (wanted and name.casefold() not in wanted):
            # No Case is written. Only this private solve session is changed.
            del collection[name]
            continue
        animation = collection[name]
        folder = stage / "animations" / f"sequence-{index:03d}"
        folder.mkdir(parents=True)
        storage = _setting(animation, "storage_type")
        if storage is not None and storage.is_active():
            if callable(getattr(storage, "allowed_values", None)):
                values = storage.allowed_values() or []
                png = next((v for v in values if isinstance(v, str) and "png" in v.lower()), None)
                if png is not None:
                    storage.set_state(png)
            # Releases using integer enum keep the file format saved in the
            # case (do not guess the integer mapping). Clearly report no frames.
        try:
            _protect(animation, "storage_dir", folder.as_posix(), required=True)
        except (ValueError, RuntimeError, AttributeError):
            del collection[name]  # No saved Case is modified.
            warnings.append(f"{name} 的存储目录不可用（例如内存动画）。本次跳过该动画，Data 照常求解。")
            continue
        _protect(animation, "append_filename", True)
        if options.animation_every:
            frequency_of = _setting(animation, "frequency_of")
            if frequency_of is not None and frequency_of.is_active():
                allowed = frequency_of.allowed_values() or []
                iteration = next((v for v in allowed if v in ("iteration", "iterations")), None)
                if iteration:
                    frequency_of.set_state(iteration)
                elif _state(animation, "frequency_of") not in {"iteration", "iterations"}:
                    warnings.append(f"{name} 的保存基准并非迭代；保留原动画采样设置。")
                    selected.append({"name": name, "folder": folder.name})
                    continue
            _protect(animation, "frequency", options.animation_every, required=True)
        selected.append({"name": name, "folder": folder.name})
    return selected, warnings


def verify_data(staged: Path) -> None:
    import h5py
    if not staged.is_file() or not h5py.is_hdf5(staged):
        raise RuntimeError(f"Fluent 未写出可读取的 CFF Data：{staged.name}")
    with h5py.File(staged, "r") as f:
        if "results" not in f or not len(f["results"]):
            raise RuntimeError(f"Data 缺少 Fluent results 组或结果为空：{staged.name}")


def place_no_replace(staged: Path, target: Path) -> None:
    if os.name == "nt":
        staged.rename(target)   # Windows rename fails when the destination exists.
        return
    try:
        os.link(staged, target)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS,
                             getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)}:
            raise
        # FAT/network shares may not support hardlinks. Exclusive open still
        # guarantees no existing file is overwritten; manifest marks completion.
        with target.open("xb") as out:
            try:
                with staged.open("rb") as src:
                    copyfileobj(src, out, length=1024*1024)
                out.flush()
                os.fsync(out.fileno())
            except BaseException:
                out.close()
                target.unlink(missing_ok=True)
                raise
    staged.unlink()


def _sequence_key(path: Path):
    return tuple((1, int(piece)) if piece.isdecimal() else (0, piece.casefold())
                 for piece in re.split(r"(\d+)", path.name))


def _make_video(folder: Path, fps: int) -> str | None:
    ffmpeg = which("ffmpeg")
    frames = sorted([p for p in folder.iterdir()
                     if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".ppm", ".tif", ".tiff"} and p.is_file()],
                    key=_sequence_key)
    if len(frames) < 2:
        return "少于两张可编码帧；已保留原生动画文件。"
    if not ffmpeg:
        return "未找到 FFmpeg；已经保留原始帧，可之后转换 MP4。"
    manifest = folder / "frames.ffconcat"
    with manifest.open("x", encoding="utf-8", newline="\n") as out:
        out.write("ffconcat version 1.0\n")
        for p in frames:
            if "\n" in p.name or "\r" in p.name:
                return "帧文件名不适合 FFmpeg；已保留原始帧。"
            out.write("file '"+p.name.replace("'", "'\\''")+"'\n")
            out.write(f"duration {1/fps:.9f}\n")
        out.write("file '"+frames[-1].name.replace("'", "'\\''")+"'\n")
    target = folder / "preview.mp4"
    try:
        result = run([ffmpeg,"-nostdin","-n","-hide_banner","-loglevel","error","-safe","0",
                      "-f","concat","-i",manifest.name,"-vf","pad=ceil(iw/2)*2:ceil(ih/2)*2,format=yuv420p",
                      "-r",str(fps),"-c:v","libx264","-movflags","+faststart",target.name],
                     cwd=folder,capture_output=True,text=True,timeout=300,check=False)
        if result.returncode or not target.is_file() or not target.stat().st_size:
            (folder/"encoding-error.txt").write_text(result.stderr or "FFmpeg did not write a video.",encoding="utf-8")
            target.unlink(missing_ok=True)
            return "MP4 编码未完成；已保留原始帧和编码诊断。"
    except (OSError, TimeoutExpired):
        target.unlink(missing_ok=True)
        return "无法运行 FFmpeg 或编码超时；已保留原始帧。"
    return None


def _copy_report(src: Path, dst: Path) -> None:
    # Exclusive create, even across drives. Never truncate an earlier run.
    with dst.open("xb") as stream:
        try:
            with src.open("rb") as original:
                copyfileobj(original, stream, length=1024*1024)
        except BaseException:
            stream.close()
            dst.unlink(missing_ok=True)
            raise


def _report_label(value: str) -> str:
    return re.sub(r"[^\w.-]+", "-", value).strip(" ._-")[:48] or "report"


def publish_run(job, target: Path, stage: Path, report_map, sequence_map, warnings,
                *, input_case: dict, input_data, pdf: Path | None, iteration_count: int,
                solver_info: dict | None = None, staged_data: Path | None = None) -> Path:
    """For replacement, prepare the new archive before committing the Data."""
    final = target.with_name(job.stem + "-run")
    out = stage / final.name if staged_data is not None else final
    out.mkdir()  # Never overwrite a previous manifest or monitor folder.
    files, selected_reports = [], []
    if job.outputs.monitors:
        token = uuid4().hex[:12] if job.outputs.reports_beside_case else None
        for item in report_map:
            if not item["selected"]:
                continue
            picked = sorted(p for p in stage.glob(item["stem"]+"*.out") if p.is_file() and p.stat().st_size)
            plot = dict(item)
            plot["files"] = []
            plot["case_side_files"] = []
            if picked:
                for p in picked:
                    if token:
                        dest = job.case.parent / (
                            f"{_report_label(job.stem)}--{token}--{item['stem']}--"
                            f"{_report_label(item['name'])}{p.stem[len(item['stem']):]}.out")
                        try:
                            _copy_report(p, dest)
                        except OSError:
                            warnings.append(f"无法把 {item['name']} 保存到 Case 同级，已改存本次归档。")
                        else:
                            plot["case_side_files"].append(rel(dest, final) or str(dest.resolve()))
                    (out/"monitors").mkdir(exist_ok=True)
                    dest = out/"monitors"/p.name
                    copy2(p, dest)
                    plot["files"].append(dest.relative_to(out).as_posix())
                files.extend(plot["files"])
            else:
                warnings.append(f"未产生监控文件：{item['name']}（可能采样间隔超过本次步数）。")
            selected_reports.append(plot)
    animations = []
    for item in sequence_map:
        src = stage/"animations"/item["folder"]
        values = [p for p in src.iterdir() if p.is_file() and p.stat().st_size]
        images = [p for p in values if p.suffix.lower() in {".png",".jpg",".jpeg",".ppm",".tif",".tiff",".hsf"}]
        if not images:
            warnings.append(f"动画 {item['name']} 没有写出帧；请核对采样频率、图形会话或把原动画存储改为文件。")
            continue
        dest = out/"animations"/item["folder"]
        dest.parent.mkdir(exist_ok=True)
        src.rename(dest)
        if job.outputs.video:
            if warning := _make_video(dest, job.outputs.fps):
                warnings.append(f"{item['name']}：{warning}")
        tracked = [p.relative_to(out).as_posix() for p in sorted(dest.iterdir()) if p.is_file()]
        files.extend(tracked)
        animations.append({**item,"frame_count":len(images),"files":tracked,
                           "mp4":(dest/"preview.mp4").relative_to(out).as_posix() if (dest/"preview.mp4").is_file() else None})
    if job.outputs.transcript:
        copy2(stage/"solve.trn", out/"solve.trn")
        files.append("solve.trn")
    manifest = dict(schema="fluent-batch-data-only-v1",
                    written_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    case={"absolute_path":str(job.case.resolve()),"relative_path":rel(job.case,final),**input_case},
                    start_data=input_data, data={"relative_path":rel(target,final),
                                                 **fingerprint(staged_data or target, hash_file=staged_data is not None)},
                    pdf_table=({"relative_path":rel(pdf,final),**fingerprint(pdf,hash_file=True)} if pdf else None),
                    iterations=iteration_count, solver=solver_info or {}, options=asdict(job.outputs), monitor_reports=selected_reports,
                    animations=animations, output_files=files, warnings=warnings)
    with (out/"run.json").open("x",encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return out


class MissingRunInput(FileNotFoundError):
    """A matching input from the result manifest was not found."""
    def __init__(self, key):
        self.key = key
        super().__init__(f"找不到与清单匹配的 {key}。请恢复原相对目录，或选择原始配套文件。")


def read_run_manifest(path: Path, *, include_pdf=False, case_override=None):
    """Reopen a finished run using its original Case, even after moving its folder."""
    path = Path(path)
    if path.name.lower() == "run.previous.json":
        raise ValueError("这是覆盖前的历史记录，原 Data 已替换。请打开当前结果目录下的 run.json。")
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("不是有效的 Fluent run.json。")
    d = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(d, dict) or d.get("schema") != "fluent-batch-data-only-v1":
        raise ValueError("不是这个工具生成的 run.json。")

    def choose(key, allowed):
        entry = d.get(key)
        if not isinstance(entry, dict):
            raise ValueError(f"run.json 缺少 {key}。")
        candidates = [entry.get("relative_path"), entry.get("absolute_path")]
        if key == "case" and case_override is not None:
            candidates = [str(Path(case_override).expanduser().resolve())]
        for value in candidates:
            if not isinstance(value, str) or not value:
                continue
            p = (path.parent / value).resolve()
            if not p.is_file() or not p.name.lower().endswith(allowed):
                continue
            if entry.get("bytes") != p.stat().st_size:
                continue
            if entry.get("sha256") and fingerprint(p, hash_file=True)["sha256"] != entry["sha256"]:
                continue
            return p
        raise MissingRunInput(key)

    pair = choose("case",(".cas.h5",".cas",".cas.gz")), choose("data",(".dat.h5",))
    if include_pdf:
        pdf = None
        if d.get("pdf_table") is not None:
            try:
                pdf = choose("pdf_table",(".pdf",".pdf.gz"))
            except FileNotFoundError:
                # Fluent can still resolve the table beside a moved original.
                # If it cannot, the single-case editor offers explicit override.
                pass
        return (*pair, pdf)
    return pair
