"""Fast read-only CFF metadata for both GUI and CLI. Never changes Case physics."""

from __future__ import annotations
from dataclasses import dataclass
from functools import lru_cache
import gzip
import math
from pathlib import Path
import re


@dataclass(frozen=True)
class Info:
    pressure: float | None = None
    fgm: bool | None = None
    reference: str = ""
    uses_pdf: bool | None = None
    warning: str = ""

    @property
    def label(self):
        return f"{self.pressure:.12g}Pa" if self.pressure else ""


def name_pressure(text):
    from queue_paths import PRESSURE, PRESSURE_FACTOR

    values = {float(m[1]) * PRESSURE_FACTOR[m[2].lower()] for m in PRESSURE.finditer(text)}
    if len(values) == 1:
        value = values.pop()
        if 0 < value < math.inf:
            return value


def _read(text, key):
    match = re.search(r"\(" + re.escape(key) + r'\s+("[^"]*"|[^()\s]+)\)', text)
    return match[1].strip('"') if match else ""


def inspect_case(case):
    case = Path(case)
    try:
        st = case.stat()
        return _inspect(case.resolve(), st.st_size, st.st_mtime_ns)
    except OSError:
        return Info()


@lru_cache(maxsize=1024)
def _inspect(case, size, modified):
    names = {p for part in (case.name, case.parent.name) if (p := name_pressure(part))}
    fallback = next(iter(names)) if len(names) == 1 else None
    if case.name.lower().endswith(".cas.h5"):
        import h5py

        try:
            with h5py.File(case) as h:
                text = h["settings/Rampant Variables"][0].decode(errors="replace")
        except (OSError, KeyError, ValueError, IndexError):
            pass
        else:
            p = _read(text, "operating-pressure")
            try:
                value = float(p) if p else None
            except ValueError:
                value = None
            if value is not None and (
                not 0 < value < math.inf or _read(text, "operating-pressure-sel") not in ("", "constant")
            ):
                value = None
                fallback = None
            flags = [
                _read(text, k)
                for k in ("prepdf/prmx-flamelet?", "prepdf/prmx-flamelet-type", "premixed/solve?")
            ]
            fgm = flags == ["#t", "2", "#t"] if any(flags) else None
            ref = _read(text, "pdf/filename").replace("\\", "/")
            warning = (
                "命名与 Case 压力不一致，按 Case 校验"
                if value and any(abs(v - value) >= 1 for v in names)
                else ""
            )
            return Info(value or fallback, fgm, ref, bool(fgm or _read(text, "pdf/solve?") == "#t"), warning)
    return Info(fallback, warning="仅按名称推断" if fallback else "未读取到压力")


def table_pressure(path):
    path = Path(path)
    if not path.name.lower().endswith((".pdf", ".pdf.gz")):
        raise ValueError(f"请选择 Fluent PDF 表 {path}")
    with (gzip.open if path.suffix.lower() == ".gz" else open)(path, "rb") as stream:
        header = stream.read(131072)
    if header.startswith(b"%PDF-"):
        raise ValueError(f"这是文档 PDF，无法用于燃烧计算 {path.name}")
    found = re.search(rb"\(pdf/initpressure\s+([-+.\dEe]+)\s*\)", header)
    if found:
        p = float(found[1])
        if math.isfinite(p) and p > 0:
            return p


def verify_table(path, pressure, *, strict=False):
    p = table_pressure(path)
    if strict and (not p or not pressure):
        raise ValueError(f"无法核实表头压力或 Case 压力，禁止自动分配 {path}")
    if p and pressure and abs(p - float(pressure)) >= 1:
        raise ValueError(f"压力不匹配，Case {pressure} Pa，表头 {p} Pa，{path.name}")
    return path


def index_tables(paths):
    index = []
    for path in sorted(set(Path(p).resolve() for p in paths)):
        try:
            pressure = table_pressure(path)
        except (ValueError, OSError):
            continue
        if pressure:
            index.append((path, pressure))
    return index


def match_table(case, index):
    meta = inspect_case(case)
    if not meta.pressure or meta.uses_pdf is not True:
        raise ValueError("缺 Case 压力或未确认使用燃烧 PDF")
    valid = [p for p, pa in index if abs(pa - meta.pressure) < 1]
    exact = [p for p in valid if p.name.casefold() == Path(meta.reference).name.casefold()]
    candidates = exact or valid
    if len(candidates) != 1:
        raise ValueError(f"{meta.label} 有 {len(candidates)} 个匹配表，需单项指定")
    return candidates[0]


def table_files(root):
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"表目录不可用 {root}")
    return [p for p in root.rglob("*") if p.is_file() and p.name.lower().endswith((".pdf", ".pdf.gz"))]


def verify_reference(case, data, ref):
    """Accept renamed pairs only when BOTH files and the old name match the same ledger."""
    if ref.casefold() == case.name.casefold():
        return
    import csv
    from run_outputs import fingerprint
    if case.parent == data.parent and (case.name[:-7] == data.name[:-7] or
            (case.name.endswith("_UDS_MAIN.cas.h5") and re.fullmatch(re.escape(case.name[:-7])+r"_I\d+",data.name[:-7]))):
        for folder in list(case.parents)[:4]:
            ledger = folder / "文件核验.csv"
            if not ledger.is_file():
                continue
            with ledger.open(encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            def find(path):
                tail = path.relative_to(folder).as_posix().casefold()
                matches = [r for r in rows if (r.get("统一路径") or "").replace("\\", "/").casefold().endswith("/" + tail)]
                if not matches:
                    return []
                sha = fingerprint(path, hash_file=True)["sha256"]
                return [r for r in matches if r.get("新SHA256") == sha and r.get("旧号")]
            ids = {a["旧号"] for a in find(case)
                   if (a.get("原始路径") or "").replace("\\", "/").split("/")[-1].casefold() == ref.casefold()}
            if ids and any(b["旧号"] in ids and (b.get("Data内部Case") or "").casefold() == ref.casefold()
                           for b in find(data)):
                return
            break
    raise ValueError(f"起始 Data 引用 {ref}，与 {case.name} 不匹配，未通过历史配对核验。")


def verify_pair(case, data):
    """Use stored Case identity, including published manifest if present."""
    if not data.name.lower().endswith(".dat.h5"):
        return
    import h5py

    with h5py.File(data) as f:
        if "settings/Case File" in f:
            ref = f["settings/Case File"][0].decode().replace("\\", "/").rsplit("/", 1)[-1]
            verify_reference(case, data, ref)
    manifest = data.with_name(data.name[:-7] + "-run") / "run.json"
    if manifest.exists():
        import json
        from run_outputs import fingerprint

        obj = json.loads(manifest.read_text("utf-8-sig"))
        for key, path in (("case", case), ("data", data)):
            info = obj[key]
            if (
                info.get("bytes", path.stat().st_size) != path.stat().st_size
                or info.get("sha256")
                and info["sha256"] != fingerprint(path, hash_file=True)["sha256"]
            ):
                raise ValueError(f"与 {manifest} 记录不符 {path.name}")
