"""Optional reconstruction limited to the verified 24.2 heater FGM table layout."""

from functools import lru_cache
from pathlib import Path
import mmap
import re

import numpy as np
from scipy.interpolate import RegularGridInterpolator
from case_info import verify_table
from paper_archive import digest


def _block(data, signature):
    start = data.find(signature)
    if start < 0:
        raise ValueError("Unrecognized FGM layout")
    pos = data.find(b"\n", start + 1)
    end = data.find(b"))", pos)
    if end < pos or end - pos > 64000:
        raise ValueError("Invalid FGM axis")
    return data[pos + 1 : end]


@lru_cache(maxsize=1)
def _load(pdf, flamelet, p, pdf_stamp, flamelet_stamp):
    verify_table(pdf, p, strict=True)
    with pdf.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        species = _block(data, b"\n(100 (102 54)(").split()
        if len(species) != 54 or (species[16], species[8]) != (b"co", b"o2"):
            raise ValueError("Different species list")
        axes = [
            np.fromstring(_block(data, b"\n(200 (" + key + b")("), sep=" ")
            for key in (b"262 32", b"291 25", b"202 18", b"201 64")
        ]
        layout = b"\n(200 (299 64 18 25 32 55)("
        start = data.find(layout)
        if start < 0:
            raise ValueError("Unsupported manifold layout")
        start = data.find(b"\n", start + 1) + 1
        n = 64 * 18 * 25 * 32
        fields = {}
        for index in range(17):
            block = data[start : start + n * 16]
            ends = np.flatnonzero(np.frombuffer(block, "u1") == 10)
            if len(ends) < n:
                raise ValueError("Truncated FGM field")
            length = int(ends[n - 1]) + 1
            if index in (8, 16):
                fields[index] = np.fromstring(block[:length], sep=" ").reshape(32, 25, 18, 64)
            start += length
    table = RegularGridInterpolator(axes, np.stack([fields[16], fields[8]], axis=-1))
    text = flamelet.read_text("ascii", errors="replace")
    pressure = re.search(r"PRESSURE\s+([\d.+Ee-]+)", text)
    if not pressure or abs(float(pressure[1]) - p) >= 1:
        raise ValueError("Incompatible flamelet pressure")
    groups = text.split("HEADER")[1:]
    zgrid = np.array([float(re.search(r"^Z\s+([^\n]+)", g, re.M)[1]) for g in groups])
    eq = np.array(
        [
            sum(float(g.split("massfraction-" + sp + "\n")[1].split()[31]) for sp in ("co2", "co"))
            for g in groups
        ]
    )
    if len(eq) < 2 or not np.all(np.diff(zgrid) > 0):
        raise ValueError("Invalid flamelet grid")
    return table, zgrid, eq, digest(flamelet)


def load_species(case, source):
    text = case["settings/Rampant Variables"][0].decode(errors="replace")
    name = re.search(r'\(flamelet/filename "([^"]+)"', text)
    if not name or not source.get("pdf"):
        raise ValueError("Missing tables")
    pdf = Path(source["pdf"])
    original = Path(name[1].replace("\\", "/"))
    local = pdf.with_name(original.name)
    fla = next((p for p in [local, original, *(a/"flamelet-pdf"/original.name for a in pdf.parents[:3])]
                if p.is_file()), original)
    origin = re.search(r'\(pdf/filename "([^"]+)"', text)
    if not origin or Path(origin[1].replace(chr(92), "/")).name.casefold() != pdf.name.casefold():
        raise ValueError("当前 PDF 名称与 Case 的原配表不同")
    table, grid, eq, sha = _load(pdf, fla, source["P"], pdf.stat().st_mtime_ns, fla.stat().st_mtime_ns)

    def evaluate(fields, i):
        y, z, v, q = [fields[k][i] for k in ("PREMIXC", "FMEAN", "GVAR", "FVAR")]

        def div(a, b):
            return np.divide(a, b, out=np.zeros_like(a), where=b > 1.0e-24)

        c = div(y, np.interp(z, grid, eq)).clip(0, 1)
        variance = div(v, 4 * np.interp(z, grid, eq**2) * c * (1 - c)).clip(0, 0.25)
        result = table(np.c_[c, variance, div(q, 4 * z * (1 - z)).clip(0, 0.25), z.clip(0, 1)])
        return result[:, 0] * 28.0101 / fields["PDF_MW"][i], result[:, 1]

    return evaluate, sha
