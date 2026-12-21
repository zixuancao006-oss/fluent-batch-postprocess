"""Generate portable Tecplot ASCII + macros. Only tec360 renders contour images."""

import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import numpy as np

DEFAULT_EXE = os.environ.get("TECPLOT_EXE") or shutil.which("tec360") or ""
SCALES = {
    "T": (3, 200, 2200, 100),
    "W": (4, -15, 55, 5),
    "Z": (5, 0, 0.10, 0.005),
    "C": (6, 0, 0.3, 0.02),
    "Source": (7, 0, 60, 3),
}


def macro(plane, fields, width=2600):
    cross = plane.startswith("Z")
    body = f"""$!NewLayout
$!ReadDataSet  '"{plane}.dat"'
  ReadDataOption = New
  ResetStyle = Yes
  InitialPlotType = Cartesian2D
$!FrameLayout ShowBorder = No
$!FrameLayout Width = 10
$!FrameLayout Height = {8 if cross else 5}
$!FieldLayers ShowMesh = No
$!FieldLayers ShowShade = No
$!FieldLayers ShowContour = Yes
$!FieldMap [1] Contour {{ContourType = Flood}}
$!TwoDAxis AxisMode = Independent
$!TwoDAxis ViewportPosition {{X1 = 12 X2 = 82 Y1 = {10 if cross else 20} Y2 = {97.5 if cross else 80}}}
$!TwoDAxis XDetail {{RangeMin = {-28 if cross else 0} RangeMax = {28 if cross else 280}}}
$!TwoDAxis YDetail {{RangeMin = {-28 if cross else -60} RangeMax = {28 if cross else 60}}}
"""
    for field in fields:
        num, lo, hi, inc = SCALES[field]
        values = np.linspace(lo, hi, round((hi - lo) / inc) + 1)
        levels = "\n".join(f"{x:.6g}" for x in values)
        body += f"""$!GlobalContour 1 Var = {num}
$!GlobalContour 1 ColorMapName = 'Sequential - Viridis'
$!ContourLevels New
  ContourGroup = 1
  RawData
{len(values)}
{levels}
$!GlobalContour 1 Legend
  {{
  Show = Yes
  XYPos {{ X = 98 Y = 91 }}
  AutoResize = Yes
  OverlayBarGrid = No
  }}
$!ExportSetup ExportFormat = PNG
$!ExportSetup ImageWidth = {width}
$!ExportSetup ExportFName = '{plane}_{field}.png'
$!Export
  ExportRegion = CurrentFrame
"""
    return body


def prepare(folder, planes, fields, width=2600):
    body = "#!MC 1410\n" + "".join(macro(p, fields, width) for p in planes)
    (folder / "render.mcr").write_text(body, encoding="ascii")
    return [p + "_" + f + ".png" for p in planes for f in fields]


def render(folder, exe, expected, width=2600):
    from PIL import Image

    if not Path(exe).is_file():
        raise FileNotFoundError("请选择 Tecplot 360 的 tec360.exe")
    with tempfile.TemporaryDirectory(prefix="heater_tp_") as temp:
        tmp = Path(temp)
        for file in [folder / "render.mcr", *folder.glob("*.dat")]:
            shutil.copyfile(file, tmp / file.name)
        try:
            run = subprocess.run(
                [str(Path(exe).resolve()), "-b", "render.mcr"],
                cwd=tmp,
                timeout=180 + 20 * len(expected),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            (folder / "tec360.log").write_bytes(run.stdout)
        finally:
            if (tmp / "batch.log").exists():
                shutil.copyfile(tmp / "batch.log", folder / "batch.log")
        bad = []
        for name in expected:
            try:
                with Image.open(tmp / name) as im:
                    im.load()
                    if (
                        im.width != width
                        or im.height < 200
                        or im.convert("RGB").resize((128, 96)).getcolors(39) is not None
                    ):
                        raise ValueError("输出图像异常")
                shutil.copyfile(tmp / name, folder / name)
            except (OSError, ValueError):
                bad.append(name)
        if run.returncode or bad:
            raise RuntimeError(f"Tecplot 返回 {run.returncode}，{len(bad)} 张未通过检查。请看 batch.log。")
