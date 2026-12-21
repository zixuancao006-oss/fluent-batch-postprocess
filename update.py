"""Install one unified version beside a legacy copy. No edits to a running tool."""

from pathlib import Path
import argparse
import shutil
from datetime import datetime

ROOT = Path(__file__).resolve().parent


def migrate(old):
    old = Path(old).expanduser().resolve()
    if not old.is_dir() or not any(
        (old / k / "solver_batch.py").is_file() for k in (".", "desktop", "server", "app")
    ):
        raise ValueError("请选择原工具目录")
    if old == ROOT:
        raise ValueError("请指定旧安装目录")
    dest = old.parent / ("FluentBatch-v4-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    dest.mkdir()
    for p in ROOT.iterdir():
        if p.is_file() and (
            p.suffix.lower() in {".md", ".py", ".cmd"}
            or p.name in {"requirements.txt", "config.example.toml"}
        ):
            shutil.copy2(p, dest / p.name)
    for key in ("app", "tests"):
        target = dest / key
        target.mkdir()
        for p in (ROOT / key).iterdir():
            if p.is_file() and p.suffix in (".py", ".cmd", ".c"):
                shutil.copy2(p, target / p.name)
    # Original TOML paths must keep their original base directory.
    for k in (".", "desktop", "server", "app"):
        source = old / k
        if (source / "config.toml").exists():
            print("保留原配置及相对路径，请使用 run.py 加原配置绝对路径", source / "config.toml")
        refs = source / "references"
        if refs.is_dir() and not (dest / "app/references").exists():
            shutil.copytree(refs, dest / "app/references", symlinks=True)
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="在旧版旁建立统一版。旧安装、环境、配置和运行记录保留。")
    parser.add_argument("old", type=Path)
    args = parser.parse_args()
    print("统一版", migrate(args.old))
    print("在新目录执行 python setup_env.py，确认新入口可用后再切换。")
