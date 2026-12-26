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

    def test_smart_extensions_capped_without_reinitialization(self):
        import solver_batch as sb
        from test_data_only import FakeFluent
        import run_policy as rp
        from unittest.mock import patch
        opts=rp.validate(dict(auto=True,extra=10,cap=65))
        def watch(step):
            return dict(step=step,label="需观察",flags=["CO 漂移"])
        self.assertEqual(rp.extension(opts,watch(50),50,True),0)
        self.assertEqual(rp.extension(opts,watch(49),50,False),0)
        self.assertEqual(rp.extension(opts,dict(watch(50),label="异常复核"),50,False),0)
        self.assertEqual(rp.extension(opts,dict(watch(50),reason="未知"),50,False),0)
        stage=self.root/"stage"
        stage.mkdir()
        job=sb.BatchJob(self.case,None,50,self.root,"result","",policy=opts)
        solver=FakeFluent(False)
        with patch.object(quality,"screen",side_effect=lambda *a,**k:watch(solver.iteration)):
            sb._run_one(solver,job,sb.CaseSetup(3,"double",False,None),stage,
                        lambda *a:None,0,control=sb.IterationControl())
        self.assertEqual(solver.iteration,65)
        self.assertEqual(solver.calls.count(("initialize",None)),1)
        meta=json.loads((self.root/"result-run"/"run.json").read_text(encoding="utf8"))
        self.assertEqual(meta["iterations"],65)
        self.assertEqual(meta["solver"]["additional_iterations"],15)

    def test_failure_policy_and_resources(self):
        from unittest.mock import patch, Mock
        import run_policy as rp
        opts=rp.validate(dict(isolate=True,retries=1))
        self.assertTrue(rp.isolated(opts,"找不到 Case：abc"))
        self.assertFalse(rp.isolated(opts,"MPI 1717"))
        with patch.object(rp.time,"sleep"):
            start=Mock(side_effect=[RuntimeError("license not available"),1])
            self.assertEqual(rp.launch(start,opts,lambda *a:None),1)
            with self.assertRaises(RuntimeError):
                rp.launch(Mock(side_effect=RuntimeError("MPI 1717")),opts,lambda *a:None)
        self.assertIn("GB",rp.resources(self.root))

    def test_research_export_and_tracer_binding(self):
        from research import export
        from paper_archive import save
        from zipfile import ZipFile
        import xml.etree.ElementTree as ET
        folder=self.root/"case_01"
        folder.mkdir()
        src=dict(case_sha256="abc",data_sha256="def",step=30)
        save(folder/"sources.csv",[src])
        trace=self.root/"Trace"/"case_001"
        trace.mkdir(parents=True)
        (trace/"source.json").write_text(json.dumps(src))
        save(trace/"sections.csv",[dict(step=30,core_share_pct=50,z_mm=80)])
        rows=[dict(case="sample",folder="case_01",step=30,quality="需观察",beta_pct=2.5)]
        export(self.root,rows,[],[],dict(trace_root=str(trace.parent)),print)
        self.assertIn("sample",(self.root/"trace.csv").read_text(encoding="utf8"))
        self.assertNotIn("/*CASES*/",(self.root/"compare.html").read_text(encoding="utf8"))
        with ZipFile(self.root/"study.xlsx") as z:
            self.assertIsNone(z.testzip())
            ET.fromstring(z.read("xl/worksheets/sheet2.xml"))
        from research import attach_trace
        (trace/"source.json").write_text(json.dumps(dict(src,data_sha256="old")))
        self.assertEqual(attach_trace(trace.parent,self.root,rows,lambda m:None),[])

    def test_molar_co_integral(self):
        import postprocess_fields as pf
        from unittest.mock import patch
        with h5py.File(self.case,"w"),h5py.File(self.data,"w"):
            pass
        field={"o2":np.array([.1]),"molef-o2":np.array([.1]),"molef-h2o":np.array([.1]),
               "molef-co":np.array([.001])}
        with patch.object(pf,"h5_faces",return_value=(1,1,None,None)), \
                patch.object(pf,"face_values",side_effect=[np.array([.002]),np.array([1400.])]), \
                patch.object(pf,"_native_outlet_fields",return_value=(field,np.array([0]),[])):
            result=pf.read_outlet(None,self.case,self.data)
        self.assertAlmostEqual(result.flow["CO_mg_s"],.002/31.9988*.001*28.01*1e6)
        self.assertAlmostEqual(result.values["CO"]["wet"],1000)
        self.assertAlmostEqual(result.values["CO"]["dry"],1000/.9)

    def test_offline_legacy_monitor(self):
        from unittest.mock import patch
        with h5py.File(self.data,"w") as h:
            h["settings/Data Variables"]=[b"(autosave/solution-points ((400 (unsteady? . #f))))"]
        path=self.root/"x_I00400.out"
        path.write_text('a\nb\n("Iteration" "mass-t-out" "mdot-out" "mole-co-out" "mole-o2-out")\n'+
                        "".join(f"{i} 1500 -.002 .001 .06\n" for i in range(1,401)))
        with patch.object(quality,"balance",return_value=(0,False,1500)):
            self.assertEqual(quality.inspect_saved(self.case,self.data)["label"],"初筛通过")
