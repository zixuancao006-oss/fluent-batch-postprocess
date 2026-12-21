"""Portable discovery and machine-local settings, without starting Fluent."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess


@dataclass(frozen=True)
class FluentInstall:
    executable: Path
    release: str | None
    source: str


def _install_candidates(path: Path) -> tuple[Path, ...]:
    return (path, path / "fluent", path / "fluent.exe",
            path / "ntbin/win64/fluent.exe", path / "bin/fluent",
            path / "fluent/ntbin/win64/fluent.exe", path / "fluent/bin/fluent")


def _find(candidate, source) -> FluentInstall | None:
    if not candidate:
        return None
    raw = str(candidate).strip().strip('"')
    path = Path(os.path.expandvars(raw)).expanduser()
    for p in _install_candidates(path):
        if p.is_file() and p.name.lower() in {"fluent", "fluent.exe"} and (
            os.name == "nt" or os.access(p, os.X_OK)
        ):
            # The pinned Linux launcher assembles a command string internally.
            if os.name != "nt" and not re.fullmatch(r"[/A-Za-z0-9._+@:-]+", str(p.resolve())):
                raise ValueError("Linux Fluent 安装路径含空格或命令特殊字符。请使用无空格的安装路径。")
            m = re.search(r"(?:^|[/\\])v(\d{3})(?:[/\\]|$)", str(p.resolve()), re.I)
            return FluentInstall(p.resolve(), m[1] if m else None, source)
    return None


def find_fluent(explicit=None, *, env=None) -> FluentInstall:
    env = os.environ if env is None else env
    chosen = explicit or env.get("FLUENT_EXE") or env.get("FLUENT_HOME")
    if chosen:
        result = _find(chosen, "手动指定 / FLUENT_EXE / FLUENT_HOME")
        if result is None:
            raise FileNotFoundError(f"指定的 Fluent 不可用：{chosen}。请选择真实的 Fluent 程序或安装目录。")
        return result
    if env.get("PYFLUENT_FLUENT_ROOT"):
        result = _find(env["PYFLUENT_FLUENT_ROOT"], "PYFLUENT_FLUENT_ROOT")
        if result:
            return result
    roots = sorted(((int(m[1]), key, val) for key, val in env.items()
                    if (m := re.fullmatch(r"AWP_ROOT(\d{3})", key, re.I))), reverse=True)
    for _, key, val in roots:
        result = _find(val, key)
        if result:
            return result
    executable = shutil.which("fluent.exe" if os.name == "nt" else "fluent", path=env.get("PATH", ""))
    if executable and (result := _find(executable, "PATH")):
        return result
    if os.name == "nt":
        bases = [Path(env[k]) / "ANSYS Inc" for k in ("ProgramFiles", "ProgramW6432") if env.get(k)]
    else:
        bases = [Path(p) for p in ("/ansys_inc", "/opt/ansys_inc", "/usr/ansys_inc", "/apps/ansys_inc")]
    for base in bases:
        try:
            candidates = sorted((p for p in base.iterdir() if re.fullmatch(r"v\d{3}", p.name, re.I)),
                                key=lambda p: p.name.lower(), reverse=True)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        for path in candidates:
            if result := _find(path, "常见 Ansys 安装目录"):
                return result
    raise FileNotFoundError("未找到可执行的 Fluent。请在桌面版「运行与保存」选择程序，或设置 FLUENT_EXE / 服务器 batch.fluent_path。")


def available_cpus(env=None) -> int:
    env = os.environ if env is None else env
    for key in ("SLURM_JOB_NUM_NODES", "SLURM_NNODES"):
        value = env.get(key, "")
        if value.isdecimal() and int(value) > 1:
            raise ValueError("该工具使用单节点 Fluent，请提交单节点作业。")
    values = [os.cpu_count() or 1]
    if os.name == "nt":
        import ctypes
        proc, machine = ctypes.c_size_t(), ctypes.c_size_t()
        api = ctypes.windll.kernel32
        if api.GetProcessAffinityMask(ctypes.c_void_p(-1), ctypes.byref(proc), ctypes.byref(machine)) and proc.value:
            values.append(proc.value.bit_count())
    if hasattr(os, "process_cpu_count"):
        values.append(os.process_cpu_count() or 1)
    if hasattr(os, "sched_getaffinity"):
        try:
            values.append(len(os.sched_getaffinity(0)) or 1)
        except OSError:
            pass
    for key in ("SLURM_CPUS_PER_TASK", "FLUENT_MAX_CORES"):
        value = env.get(key, "")
        if value.isdecimal() and int(value) > 0:
            values.append(int(value))
    return min(values)


def discover_cases(directory: Path, *, limit=500) -> list[Path]:
    """Find input cases, skipping generated folders and directory symlinks."""
    directory = Path(directory).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError(f"目录不存在：{directory}")
    cases = []
    for dirpath, dirs, names in os.walk(directory, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not d.lower().startswith("uds_") and not d.lower().endswith(("-post","-run","-tracer")) and d.casefold() not in
                         {"tracer_results","fluent_results", "logs", "results", "__pycache__"})
        for name in sorted(names):
            src = Path(dirpath) / name
            if not name.lower().endswith("_uds.cas.h5") and name.lower().endswith((".cas.h5", ".cas", ".cas.gz")) and not src.is_symlink() and src.is_file():
                cases.append(src)
                if len(cases) > limit:
                    raise ValueError(f"一次最多添加 {limit} 个算例，建议分批导入子文件夹。")
    return cases


def preferences_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "FluentBatchQueue"
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "FluentBatchQueue"


def open_folder(path: Path) -> None:
    if os.name == "nt":
        os.startfile(str(path))
    else:
        opener = shutil.which("xdg-open")
        if not opener:
            raise OSError("系统未提供 xdg-open，请从文件管理器打开该目录。")
        subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
