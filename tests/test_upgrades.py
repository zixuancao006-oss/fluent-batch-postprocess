import csv
import sys
import tempfile
import unittest
from pathlib import Path

import h5py
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import quality
from case_info import verify_reference
from paper_archive import saved_step
from run_outputs import fingerprint


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.case = self.root / "x.cas.h5"
        self.data = self.root / "x.dat.h5"
        self.case.write_bytes(b"case")
        self.data.write_bytes(b"data")

    def test_history_requires_both_files(self):
        with (self.root / "文件核验.csv").open("w", encoding="utf8",newline="") as f:
            w = csv.writer(f)
            w.writerow(["统一路径","旧号","新SHA256","原始路径","Data内部Case"])
            for p in [self.case,self.case,self.data]:
                w.writerow(["F:/a/"+p.name,"A",fingerprint(p,hash_file=True)["sha256"],"old.cas.h5","old.cas.h5"])
        verify_reference(self.case,self.data,"old.cas.h5")
        with self.assertRaises(ValueError):
            verify_reference(self.case,self.data,"other.cas.h5")
        self.data.write_bytes(b"xxxx")
        with self.assertRaises(ValueError):
            verify_reference(self.case,self.data,"old.cas.h5")

    def test_resumed_step_must_match_residual(self):
        with h5py.File(self.data,"w") as f:
            f["settings/Data Variables"] = [b"(autosave/solution-points ((3000 (unsteady? . #f)) (3500 (unsteady? . #f))))"]
            f["results/residuals/phase-1/u/iterations"] = [3500]
            self.assertEqual(saved_step(f),3500)
            f["results/residuals/phase-1/v/iterations"] = [3100]
            with self.assertRaises(ValueError):
                saved_step(f)

    def test_monitor(self):
        a = np.tile([1.,1500.,2.,600.,6.],(400,1))
        self.assertFalse(quality.metrics(a)["flags"])
        a[200:,3] *= 1.2
        self.assertIn("CO 漂移",quality.metrics(a)["flags"])
        self.assertEqual(quality.screen(self.root)["label"],"监控不足")
        with self.assertRaises(ValueError):
            quality.metrics(a[:399])
