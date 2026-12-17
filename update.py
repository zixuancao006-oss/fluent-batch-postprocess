"""Update an idle v3.1–v3.3 portable copy, or restore its backup. Standard library only."""
import argparse
import os
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp, NamedTemporaryFile
import sys

SOURCE = Path(__file__).resolve().parent
PREFIX = ".backup-before-v3.4-"
WINDOWS_MODULE = "desktop/windows_fluent_gui.py"
SOLVER = {
        "674cf26cd11663ba80f847976afcc2096adb707794b3a45587a726f7bcd6dc33",
        "73e5ba794ec74b2146dd73719d8df5341850543b1973a67efa59b8ba6b8c9ae4",
        "a48690c74525dcfac9eda77bfbc12cf582553d2025c9ff9e327782b94aa8bbdb",
        "c6ed021157d3990b9933588921d351a34726dd6eb080537eb27b83407048403c",
    }
BASE = {
    "desktop/fluent_batch.py": {
        "016e51edb84a04ce269fcd1234492157d75dca984d00aae28fae146ead480be7",
        "32dc756b9b91aec0a04d9b15888dc9b4e80f31c46bcc5b46c707850503d7f17c",
        "3624567dc6939594fb883f592608d8474443d516128a3acce76142abfd98f493",
        "e0e30c75df365c00be84ebe65f1b73aa0de309437b6004718904fba52b03ffa1",
    },
    "desktop/queue_paths.py": {
        "b2dcd52e841736f0b3c583708641e6880099dba57a4c9162096666676770f8c6",
        "dd6c294b0a3fb017067807ec09c7236c6f2fb5edf9c49a21c1974b7735790e92",
    },
    "desktop/solver_batch.py": SOLVER,
    "desktop/windows_fluent_gui.py": {
        "5405bb3e66af022f058e8c9e5c0a39bf8f2bcedaae7747de467320037478539c",
    },
    "server/server_batch.py": {
        "132bf1137155ac1dceb8f320b59f4815b0ba7fb47734e67ce29007c6d920f2ca",
        "ba81051aecd6b4c6a6cce27bd183c47c01c38325a1c324c1487403dcc44fdb57",
    },
    "server/solver_batch.py": SOLVER,
}


def digest(data):
    return sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def replace_file(path, data):
    if data is None:
        path.unlink()
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.close()
            if path.exists():
                temp.chmod(path.stat().st_mode)
                temp.replace(path)
            elif os.name == "nt":
                temp.rename(path)
            else:
                os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def update(target):
    target = Path(target).resolve(strict=True)
    restore = target.name.startswith(PREFIX)
    root = target.parent if restore else target
    if root == SOURCE:
        raise ValueError("请选择旧版安装目录，新包请单独解压。")
    # Accept the whole package or one standalone desktop/server directory.
    parts = [part for part in ("desktop", "server") if (root / part).is_dir()]
    flat = not parts
    if flat:
        parts = [part for part, marker in (("desktop", "fluent_batch.py"), ("server", "server_batch.py"))
                 if (root / marker).is_file()]
        if len(parts) != 1:
            raise ValueError("未识别旧版，请选择含 desktop 和 server 的目录或其中一个程序目录。")
    changes = {}
    originals = {}
    for key, original in BASE.items():
        part, filename = key.split("/")
        if part not in parts:
            continue
        rel = Path(filename if flat else key)
        path = root / rel
        if path.resolve() != path or path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"文件类型异常或为链接，已取消：{path}")
        if not path.exists() and key != WINDOWS_MODULE:
            raise ValueError(f"缺少文件：{path}")
        current = path.read_bytes() if path.is_file() else None
        originals[rel] = current
        new = (SOURCE / key).read_bytes()
        compile(new, key, "exec")
        if restore:
            if key == WINDOWS_MODULE and (target / "no-window-module").is_file():
                desired = None
            else:
                desired = (target / rel).read_bytes()
                if digest(desired) not in original | {digest(new)}:
                    raise ValueError(f"备份校验失败：{rel}")
            expected = {digest(new)}
        else:
            expected, desired = original, new
        if current == desired or (current and desired and digest(current) == digest(desired)):
            continue
        if current is not None and digest(current) not in expected:
            raise ValueError(f"版本不匹配或有本地修改，已取消：{path}")
        changes[rel] = current, desired
    if not changes:
        print("文件已是目标版本，无需更改。")
        return
    if not restore:
        backup = Path(mkdtemp(prefix=PREFIX, dir=root))
        for rel, old in originals.items():
            if old is None:
                (backup / "no-window-module").touch()
                continue
            saved = backup / rel
            saved.parent.mkdir(exist_ok=True)
            saved.write_bytes(old)
        print("备份目录（还原时将此目录拖到 Update.cmd）", backup)
    done = []
    try:
        for rel, (old, desired) in changes.items():
            path = root / rel
            if path.is_symlink() or (path.read_bytes() if path.exists() else None) != old:
                raise RuntimeError(f"操作期间文件发生变化：{rel}")
            replace_file(root / rel, desired)
            done.append(rel)
            if (path.read_bytes() if path.exists() else None) != desired:
                raise RuntimeError(f"写入校验失败：{rel}")
    except BaseException:
        for rel in reversed(done):
            replace_file(root / rel, changes[rel][0])
        raise
    print("已还原到升级前版本" if restore else "已更新至 v3.4", root, f"({len(done)} 个程序文件)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", help="旧版程序目录，或需要还原的备份目录")
    args = parser.parse_args()
    try:
        update(args.folder)
    except (ValueError, OSError, RuntimeError, SyntaxError) as error:
        sys.exit(str(error))
