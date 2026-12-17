"""Update an idle v3.2.1 portable copy, or restore its backup. Standard library only."""
import argparse
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp, NamedTemporaryFile
import sys

SOURCE = Path(__file__).resolve().parent
PREFIX = ".backup-before-v3.3-"
SOLVER = "a48690c74525dcfac9eda77bfbc12cf582553d2025c9ff9e327782b94aa8bbdb"
BASE = {
    "desktop/fluent_batch.py": "3624567dc6939594fb883f592608d8474443d516128a3acce76142abfd98f493",
    "desktop/queue_paths.py": "b2dcd52e841736f0b3c583708641e6880099dba57a4c9162096666676770f8c6",
    "desktop/solver_batch.py": SOLVER,
    "server/server_batch.py": "132bf1137155ac1dceb8f320b59f4815b0ba7fb47734e67ce29007c6d920f2ca",
    "server/solver_batch.py": SOLVER,
}


def digest(data):
    return sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def replace_file(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.close()
            temp.chmod(path.stat().st_mode)
            temp.replace(path)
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
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"文件缺失或为链接，已取消：{path}")
        current = path.read_bytes()
        originals[rel] = current
        new = (SOURCE / key).read_bytes()
        compile(new, key, "exec")
        if restore:
            saved = (target / rel).read_bytes()
            if digest(saved) not in {original, digest(new)}:
                raise ValueError(f"备份校验失败：{rel}")
            expected, desired = digest(new), saved
        else:
            expected, desired = original, new
        if digest(current) == digest(desired):
            continue
        if digest(current) != expected:
            raise ValueError(f"版本不匹配或有本地修改，已取消：{path}")
        changes[rel] = current, desired
    if not changes:
        print("文件已是目标版本，无需更改。")
        return
    if not restore:
        backup = Path(mkdtemp(prefix=PREFIX, dir=root))
        for rel, old in originals.items():
            saved = backup / rel
            saved.parent.mkdir(exist_ok=True)
            saved.write_bytes(old)
        print("备份目录（还原时将此目录拖到 Update.cmd）", backup)
    done = []
    try:
        for rel, (old, desired) in changes.items():
            if (root / rel).read_bytes() != old:
                raise RuntimeError(f"操作期间文件发生变化：{rel}")
            replace_file(root / rel, desired)
            done.append(rel)
            if (root / rel).read_bytes() != desired:
                raise RuntimeError(f"写入校验失败：{rel}")
    except BaseException:
        for rel in reversed(done):
            replace_file(root / rel, changes[rel][0])
        raise
    print("已还原 v3.2.1" if restore else "已更新至 v3.3", root, f"({len(done)} 个程序文件)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", help="旧版程序目录，或需要还原的备份目录")
    args = parser.parse_args()
    try:
        update(args.folder)
    except (ValueError, OSError, RuntimeError, SyntaxError) as error:
        sys.exit(str(error))
