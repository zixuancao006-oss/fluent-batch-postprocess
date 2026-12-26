"""Standalone read-only batch, also called by the desktop queue."""

from pathlib import Path
from datetime import datetime
import json, traceback
from paper_archive import save, choose
from paper_engine import analyze
from paper_tecplot import DEFAULT_EXE, prepare, render, SCALES

DEFAULTS = dict(
    window=200,
    axis=True,
    sections=True,
    levels=[59, 83, 90, 95, 107, 125],
    mode="render" if DEFAULT_EXE else "native",
    fields=["T", "W", "Z"],
    exe=DEFAULT_EXE,
    experiment=False,
)
BASE = Path(__file__).resolve().parent
import os
from portable import discover_cases

PROJECT = Path(os.environ.get("FLUENT_CASE_DATA_ROOT") or BASE / "case_data")


def discover(root):
    return [(c, None) for c in discover_cases(root) if c.name.lower().endswith(".cas.h5")]


def batch(items, destination, options, log=print, stop=lambda: False):
    if not items:
        raise ValueError("未找到 .cas.h5 文件")
    if not (4 <= options["window"] <= 100000):
        raise ValueError("窗口应在 4 到 100000 步之间")
    if options["sections"] and (
        not options["levels"] or any(not 48 <= v <= 129 or round(v, 2) != v for v in options["levels"])
    ):
        raise ValueError("截面应位于 48–129 mm 之间，最多两位小数")
    if options["mode"] != "none" and (
        not options["sections"] or not options["fields"] or set(options["fields"]) - set(SCALES)
    ):
        raise ValueError("请开启截面提取并选择云图变量")
    out = Path(destination) / datetime.now().strftime("Paper_%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True)
    log("输出目录 " + str(out))
    (out / "settings.json").write_text(json.dumps(options, ensure_ascii=False, indent=2), encoding="utf8")
    rows, sections, states = [], [], []
    seen = set()
    for i, (case, data) in enumerate(items, 1):
        if stop():
            log("已停止，保留已完成的工况")
            break
        case = Path(case).resolve()
        if (case, data) in seen:
            continue
        seen.add((case, data))
        folder = out / f"case_{i:02}"
        log(f"[{i}/{len(items)}] {case.name}")
        state = dict(case=str(case), status="待检查", folder="", notes="")
        states.append(state)
        try:
            data = choose(case, data)
            if data is None:
                state.update(status="跳过", notes="尚无 Data")
                continue
            data = data.resolve()
            folder.mkdir()
            state["folder"] = folder.name
            initial = [(p.stat().st_size, p.stat().st_mtime_ns) for p in (case, data)]
            s, warn, sec, hist = analyze(case, data, folder, options, log)
            if initial != [(p.stat().st_size, p.stat().st_mtime_ns) for p in (case, data)]:
                raise ValueError("读取期间输入发生变化，请在写入完成后重试")
            s["folder"] = folder.name
            if sec and options["mode"] != "none":
                planes = ["X0", "Y0"] + [f"Z{row['z_mm']:g}" for row in sec]
                expected = [] if options["mode"]=="native" else prepare(folder, planes, options["fields"])
                if options["mode"] == "render":
                    try:
                        log(f"Tecplot 360 正在输出 {len(expected)} 张云图")
                        render(folder, options["exe"], expected)
                    except Exception as e:
                        warn.append(str(e))
                        (folder / "render_error.txt").write_text(traceback.format_exc(), encoding="utf8")
                s["png_count"] = len(list(folder.glob("*.png")))
            s["notes"] = " / ".join(warn)
            state.update(status="含提示" if warn else "已提取", notes=s["notes"])
            save(folder / "result.csv", [s])
            rows.append(s)
            sections.extend(dict(case=s["case"], folder=folder.name, **v) for v in sec)
        except Exception as e:
            state.update(status="失败", notes=str(e))
            (out / (folder.name + "_error.txt")).write_text(traceback.format_exc(), encoding="utf8")
        finally:
            log(state["status"] + " " + state["notes"])
            save(out / "status.csv", states)
            save(out / "summary.csv", rows)
            save(out / "sections.csv", sections)
    from paper_report import report

    if rows:
        from research import export
        export(out, rows, sections, states, options, log)
    report(out, rows, states, options)
    log(
        f"已提取 {len(rows)} 组，失败 {sum(r['status'] == '失败' for r in states)} 组，跳过 {sum(r['status'] == '跳过' for r in states)} 组"
    )
    return out


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--mode", choices=["none", "prepare", "render", "native"], default=DEFAULTS["mode"])
    parser.add_argument("--tecplot", default=DEFAULT_EXE)
    args = parser.parse_args()
    batch(discover(args.root), args.output, dict(DEFAULTS, mode=args.mode, exe=args.tecplot))
