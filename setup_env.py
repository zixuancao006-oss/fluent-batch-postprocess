"""Explicit per-user venv bootstrap; does not install Fluent or alter the OS."""
import argparse
from pathlib import Path
import os
import subprocess
import sys
import venv


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variant",choices=["desktop","server"])
    parser.add_argument("--venv-only",action="store_true",help="只新建本地环境；不下载依赖")
    args=parser.parse_args()
    if sys.version_info < (3,11):
        parser.error("需要 Python 3.11 或更新；推荐 Python 3.12。")
    folder=Path(__file__).resolve().parent/args.variant
    env=folder/".venv"
    venv.EnvBuilder(with_pip=True).create(env)
    python=env/("Scripts/python.exe" if os.name=="nt" else "bin/python")
    if not args.venv_only:
        subprocess.run([str(python),"-m","pip","install","-r",str(folder/"requirements.txt")],check=True)
    print(f"本地 Python 环境：{python}")
    if args.variant=="desktop":
        print(f"启动桌面版：'{python}' '{folder/'fluent_batch.py'}'")
    else:
        print(f"先从 config.example.toml 复制到 config.toml，再运行：'{python}' '{folder/'server_batch.py'}' config.toml --check")


if __name__=="__main__":
    main()
