"""Command-line continuation requests. Only a job number and step count cross processes."""

import argparse
from dataclasses import replace
from pathlib import Path
import sqlite3

from solver_batch import plan_stem, _result_paths


def signature(job):
    return tuple((s.st_size, s.st_mtime_ns) for s in (p.stat() for p in (job.case, _result_paths(job)[0])))


class LiveQueue:
    def __init__(self, folder):
        self.db = sqlite3.connect(folder / "continue.sqlite")
        self.saved = {}
        with self.db:
            self.db.execute("create table live (open integer)")
            self.db.execute("insert into live values (1)")
            self.db.execute(
                "create table saved (job integer primary key, steps integer, consumed integer default 0)"
            )

    def record(self, number, item):
        if item.job.post_only:
            return
        self.saved[number] = signature(item.job)
        with self.db:
            self.db.execute("insert or ignore into saved(job) values (?)", (number,))

    def take(self, all_jobs):
        # End of wave and the last client submission serialize in a single transaction.
        with self.db:
            self.db.execute("begin immediate")
            requests = self.db.execute(
                "select job,steps from saved where consumed=0 and steps is not null order by rowid"
            ).fetchall()
            if not requests:
                self.db.execute("update live set open=0")
                return []
            self.db.execute("update saved set consumed=1 where steps is not null")
        result = []
        for number, steps in requests:
            item = all_jobs[number - 1]
            job = item.job
            if signature(job) != self.saved[number]:
                raise ValueError(f"续算任务 {number} 的起始文件已改变")
            data = _result_paths(job)[0]
            stem = plan_stem(job.folder, job.stem, steps)
            result.append(replace(item, job=replace(job, data=data, iterations=steps, stem=stem)))
        return result

    def close(self):
        with self.db:
            self.db.execute("update live set open=0")
        self.db.close()


def submit(folder, numbers, steps):
    if not numbers or steps < 1 or len(set(numbers)) != len(numbers):
        raise ValueError("需要不同的已保存任务号和正整数步数")
    path = Path(folder) / "continue.sqlite"
    if not path.is_file():
        raise ValueError("请选择本轮启动时打印的批次日志目录")
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute("begin immediate")
            if not db.execute("select open from live").fetchone()[0]:
                raise ValueError("批次已结束，请用原 Case 和已保存 Data 新建续算任务")
            for n in numbers:
                updated = db.execute("update saved set steps=? where job=? and steps is null", (steps, n))
                if updated.rowcount != 1:
                    raise ValueError(f"任务 {n} 未保存或已经提交。此次整组未加入。")
    finally:
        db.close()


def cli(args):
    parser = argparse.ArgumentParser(description="本批次剩余任务完成后，继续已保存的求解任务。")
    parser.add_argument("log_dir", type=Path)
    parser.add_argument("--jobs", type=int, nargs="+", required=True)
    parser.add_argument("--steps", type=int, required=True)
    args = parser.parse_args(args)
    try:
        submit(args.log_dir, args.jobs, args.steps)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print("已提交续算请求。请在原控制台核实后续启动和结果。")
