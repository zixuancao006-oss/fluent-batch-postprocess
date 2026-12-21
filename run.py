"""One launcher for interactive and unattended jobs."""

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))


def main():
    if sys.version_info < (3, 11):
        raise SystemExit("Python >= 3.11 required")
    args = sys.argv[1:]
    if args and args[0] == "resume":
        from live_resume import cli

        return cli(args[1:])
    if args and args[0] == "trace":
        from tracer import cli

        return cli(args[1:])
    if args and args[0] != "gui":
        from server_batch import main as batch

        return batch(args)
    if not args and sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        from server_batch import main as batch

        return batch(["--help"])
    try:
        from fluent_batch import main as gui
    except ImportError as exc:
        raise SystemExit(f"{exc}\nInstall Tk and dependencies via setup_env.py or run: python run.py --help")
    gui()


if __name__ == "__main__":
    raise SystemExit(main())
