import csv
import json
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

    def test_heater_name(self):
        from workbench import parse_name
        x=parse_name("P060_M213_Z083_8D4p24_B00p1")
        self.assertEqual((x["air"],x["diameter"],x["beta"]),(2.13,4.24,.1))
        self.assertEqual(parse_name("P060_M213_Z059_4D6_B00_CAP")["mode"],"封口")
        self.assertEqual(parse_name("P101p325_M270_NH_B00")["p"],101.325)

    def test_checkpoint_rotation_and_restore(self):
        import solver_batch as sb
        from test_data_only import FakeFluent
        import workbench as w
        import fluent_batch as g
        from unittest.mock import patch
        stage=self.root/"stage"
        stage.mkdir()
        job=sb.BatchJob(self.case,None,22,self.root,"result","",checkpoint_every=5)
        events=[]
        sb._run_one(FakeFluent(False),job,sb.CaseSetup(3,"double",False,None),stage,
                    lambda i,s,m:events.append((s,m)),0,control=sb.IterationControl())
        cp=[json.loads(m) for s,m in events if s=="checkpoint"]
        self.assertEqual([p["left"] for p in cp],[17,12,7,2])
        self.assertEqual(sum(Path(p["path"]).is_file() for p in cp),2)
        root=g.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        with patch.object(g,"preferences_dir",return_value=self.root):
            app=g.BatchWindow(root,g.CompletionLog(self.root/"log"))
        app.add_to_queue([self.case],post_only=False)
        row=app.rows[0]
        row.checkpoint=cp[-1]
        row.overwrite_data=True
        w.snapshot(app)
        app.rows=[]
        with patch.object(w.filedialog,"askopenfilename",return_value=str(app.snapshot)):
            w.restore(app)
        restored=app.rows[0]
        self.assertEqual(restored.iterations,2)
        self.assertFalse(restored.overwrite_data)
        self.assertEqual(restored.data,Path(cp[-1]["path"]))
        restored.data.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            w.from_point(row)
        for cb in root.tk.splitlist(root.tk.call("after","info")):
            root.after_cancel(cb)
