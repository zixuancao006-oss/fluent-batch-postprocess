import json
import os
from dataclasses import replace
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
from types import SimpleNamespace as NS
from threading import Event, Thread
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"app"))
from portable import find_fluent
import solver_batch as sb
from run_outputs import RunOutputs, file_stamp, read_run_manifest, verify_data, place_no_replace, _make_video
from server_batch import _write_discovery, _load_outputs, _load_job
from postprocess_batch import result_directory, process_saved_case, PostOptions
from postprocess_extra import outlet_monitor_series

class Setting:
    def __init__(self,value,values=None,active=True):self.value=value;self.values=values;self.active=active
    def is_active(self):return self.active
    def get_state(self):return self.value
    def set_state(self,v):self.value=v
    def allowed_values(self):return self.values

class Group(dict):
    def is_active(self):return True
    def get_object_names(self):return list(self)

class FakeFluent:
    def __init__(self, graph=True):
        self.calls=[]
        self.iteration = 0
        self.scheme = NS(eval=lambda expr: self.iteration)
        self.exit = lambda: self.calls.append(('exit', None))
        self.reports=Group()
        for label,defs in [("fgm output",["co-lookup","mass-co-out"]),("heat",["t-out"])]:
            self.reports[label]=NS(active=Setting(True),report_defs=Setting(defs),file_name=Setting("do-not-write.out"),
                  frequency=Setting(2),frequency_of=Setting("iteration"),flow_frequency=Setting(1),
                  write_instantaneous_values=Setting(True))
        self.animations=Group()
        if graph:
            for label in ["Temperature frames","Other animation"]:
                self.animations[label]=NS(storage_type=Setting("in-memory",["png-image","in-memory"]),
                    storage_dir=Setting("."),append_filename=Setting(False),frequency=Setting(5),
                    frequency_of=Setting("iteration",["iteration"]))
        calc=NS(reporting_interval=Setting(5),iterate=self.iterate)
        res=NS(options=NS(print=Setting(False),plot=Setting(False)),equations=Group())
        self.settings=NS(file=NS(
            auto_save=NS(data_frequency=Setting(5)), read_case=lambda **kw:self.calls.append(("read_case",kw)),
            read_data=lambda **kw:self.calls.append(("read_data",kw)),write_data=self.write_data,
            write_case=lambda **kw: self.fail("write_case"),write_case_data=lambda **kw:self.fail("write_case_data"),
            cff_files=Setting(False),async_optimize=Setting(True),
            start_transcript=lambda file_name:setattr(self,"log",Path(file_name)),stop_transcript=lambda:None),
            setup=NS(general=NS(solver=NS(time=Setting("steady")))),
            solution=NS(calculation_activity=NS(case_modification=NS(is_active=lambda:True,enabled=Setting(False)),
                                                 execute_commands=Group(),solution_animations=self.animations),
                        monitor=NS(residual=res, report_files=self.reports, convergence_conditions=NS(is_active=lambda:False)),
                        initialization=NS(hybrid_initialize=lambda:self.calls.append(("initialize",None))),
                        run_calculation=calc))
        self.application_runtime=NS(is_solution_data_available=lambda:True)
    def fail(self,name): raise AssertionError(name+" was called")
    def chdir(self,path): self.calls.append(("chdir",path))
    def write_data(self,file_name):
        import h5py
        self.calls.append(("write_data",file_name))
        with h5py.File(file_name,"x") as h:h.create_group("results").create_dataset("co",data=[1e-4])
    def iterate(self,iter_count):
        self.residual_plot_during_iteration = self.settings.solution.monitor.residual.options.plot.get_state()
        self.calls.append(("iterate",iter_count))
        self.iteration += iter_count
        self.log.write_text("iter continuity k time/iter\n"+
            "\n".join(f"{j} 1e-03 1e-03 00:00:01 {iter_count-j}" for j in range(1,iter_count+1)),encoding="utf-8")
        for report in self.reports.values():
            path=Path(report.file_name.get_state())
            assert self.log.parent == path.parent
            names=report.report_defs.get_state()
            path.write_text('"Iteration" '+" ".join('"'+x+'"' for x in names)+"\n"+
                          "\n".join(str(j)+" "+" ".join(["1e-06"]*len(names)) for j in range(1,iter_count+1)),encoding="utf-8")
        for anim in self.animations.values():
            folder=Path(anim.storage_dir.get_state())
            assert folder.parent == self.log.parent/"animations"
            (folder/"frame_0001.png").write_bytes(b"synthetic frame payload")
            (folder/"frame_0002.png").write_bytes(b"synthetic frame payload")
            (folder/"index.cxa").write_text("synthetic native index",encoding="utf-8")


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.work=tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.directory=Path(self.work.name).resolve()
        self.case=self.directory/"original.cas.h5"
        self.case.write_bytes(b"arbitrary original case bytes; not opened by simulator")
        self.stage=self.directory/"staged";self.stage.mkdir()
        self.setup=sb.CaseSetup(3,"double",False,None)

    def test_pause_and_resume_preserve_solver_and_verified_progress(self):
        control = sb.IterationControl()
        solver = FakeFluent(graph=False)
        solver.reports.clear()
        solver.iteration = 200
        solver.log = self.stage/"fake.trn"
        paused = Event()
        errors = []
        result = []
        def notify(_idx, state, message):
            if message.startswith("已完成 5 /"):
                control.toggle_pause()
            if state == "paused":
                paused.set()
        def worker():
            try:
                result.append(sb._controlled_iterations(solver, 12, control, notify, 0,
                                                       read_iteration=sb._iteration_reader(solver)))
            except Exception as exc:
                errors.append(exc)
        thread = Thread(target=worker, daemon=True)
        thread.start()
        try:
            self.assertTrue(paused.wait(2))
            self.assertEqual(solver.iteration, 205)
            self.assertEqual(control.status(), (True, "paused"))
            control.toggle_pause()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(result, [12])
            self.assertEqual(solver.iteration, 212)
        finally:
            if thread.is_alive():
                control.stop()
                thread.join(2)

    def test_stop_writes_partial_data_and_does_not_run_next_case(self):
        import ansys.fluent.core as pyfluent
        control = sb.IterationControl()
        solver = FakeFluent(graph=False)
        events = []
        def notify(idx, state, message):
            events.append((idx, state, message))
            if message.startswith("已完成 5 /"):
                control.stop()
        second = self.directory/"second.cas.h5"
        second.write_bytes(b"second")
        jobs = [sb.BatchJob(c,None,12,self.directory,c.stem,"") for c in (self.case, second)]
        with patch.object(sb,"_case_setup",return_value=self.setup), \
             patch.object(sb,"find_fluent",return_value=NS(executable=Path("fluent.exe"),source="mock",release="242")), \
             patch.object(pyfluent,"launch_fluent",return_value=solver) as launch:
            stopped = sb.run_batch(jobs, notify, ui_mode="gui", control=control)
        self.assertTrue(stopped)
        self.assertEqual(launch.call_args.kwargs["ui_mode"], "gui")
        data, = self.directory.glob("*stopped5*.dat.h5")
        verify_data(data)
        self.assertTrue(any(e[0] == 0 and e[1] == "partial_saved" for e in events))
        self.assertFalse(any(e[0] == 1 for e in events))
        self.assertFalse(any(e[1] == "saved" for e in events))
        self.assertEqual([c[0] for c in solver.calls].count("read_case"),1)
        [manifest] = self.directory.glob("*stopped5*-run/run.json")
        actual = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(actual["iterations"],5)
        self.assertEqual(actual["solver"]["termination"],"user_stopped")
        self.assertEqual(read_run_manifest(manifest),(self.case,data))

    def test_remove_waiting_case_during_iterations(self):
        import ansys.fluent.core as pyfluent
        solver = FakeFluent(graph=False)
        jobs = []
        for name in ("first", "skip", "last"):
            case = self.directory / f"{name}.cas.h5"
            case.write_bytes(b"sample")
            jobs.append(sb.BatchJob(case, None, 6, self.directory, name, "", slot=sb.QueueSlot()))
        saved = []
        def report(index, state, message):
            if index == 0 and state == "progress" and "5 /" in message:
                self.assertFalse(jobs[0].slot.remove())
                self.assertTrue(jobs[1].slot.remove())
            if state == "saved":
                saved.append(index)
        install = NS(executable=Path("fluent.exe"), source="mock", release="242")
        with patch.object(sb, "_case_setup", return_value=self.setup), \
             patch.object(sb, "find_fluent", return_value=install), \
             patch.object(pyfluent, "launch_fluent", return_value=solver) as launch:
            stopped = sb.run_batch(jobs, report, control=sb.IterationControl())
        launch.assert_called_once()
        self.assertFalse(stopped)
        self.assertEqual(saved, [0, 2])
        self.assertEqual([v["file_name"] for k, v in solver.calls if k == "read_case"],
                         [jobs[i].case.as_posix() for i in (0, 2)])
        self.assertTrue(jobs[1].case.exists())
        self.assertFalse(any(p.exists() for p in sb._result_paths(jobs[1])))

    def test_visible_gui_enables_residual_plot_only_during_solve(self):
        solver=FakeFluent(graph=False)
        branch=self.directory/"gui";branch.mkdir()
        job=sb.BatchJob(self.case,None,3,branch,"visible","")
        sb._run_one(solver,job,self.setup,self.stage,lambda *a:None,0,"242",visible_gui=True)
        self.assertTrue(solver.residual_plot_during_iteration)
        self.assertFalse(solver.settings.solution.monitor.residual.options.plot.get_state())
        verify_data(branch/"visible.dat.h5")

    def test_data_reports_and_native_frames_without_case_resave(self):
        original=self.case.read_bytes()
        solver=FakeFluent()
        out=RunOutputs(animations=True,animation_names=("Temperature frames",),
                       monitor_names=("co-lookup",),transcript=True,video=False,animation_every=2,reports_beside_case=False)
        branch=self.directory/"archive";branch.mkdir()
        job=sb.BatchJob(self.case,None,3,branch,"batch-result","",outputs=out)
        status=sb._run_one(solver,job,self.setup,self.stage,lambda *a:None,0,"242")
        data=branch/"batch-result.dat.h5"; run=branch/"batch-result-run"
        self.assertEqual(status,[])
        verify_data(data)
        self.assertEqual(self.case.read_bytes(),original)
        self.assertEqual(list(branch.glob("*.cas*")),[])
        self.assertEqual(len(list((run/"monitors").glob("*.out"))),1)
        manifest=json.loads((run/"run.json").read_text())
        self.assertEqual(manifest["solver"]["release"],"242")
        self.assertEqual(manifest["animations"][0]["frame_count"],2)
        self.assertTrue((run/"animations"/"sequence-001"/"index.cxa").is_file())
        self.assertTrue((run/"solve.trn").is_file())
        self.assertEqual(read_run_manifest(run/"run.json"),(self.case,data))
        self.assertEqual(list(solver.animations),["Temperature frames"])
        self.assertEqual(solver.animations["Temperature frames"].frequency.get_state(),2)
        self.assertEqual(solver.animations["Temperature frames"].storage_type.get_state(),"png-image")
        relocated=self.directory/"moved-original.cas.h5"
        self.case.rename(relocated)
        with self.assertRaises(FileNotFoundError):
            read_run_manifest(run/"run.json")
        self.assertEqual(read_run_manifest(run/"run.json",case_override=relocated),(relocated,data))
        relocated.write_bytes(b"x"*len(original))  # Same size, wrong Case.
        with self.assertRaises(FileNotFoundError):
            read_run_manifest(run/"run.json",case_override=relocated)

    def test_reports_beside_case_with_windows_paths_and_no_overwrite(self):
        old = self.directory / "old.out"
        old.write_text("old results")
        fs = FakeFluent(graph=False)
        fs.reports["fgm output"].file_name.set_state(r"F:\work\old.out")
        for stem in ("job-a", "job-b"):
            archive = self.directory / "central"
            archive.mkdir(exist_ok=True)
            stage = self.directory / f"stage-{stem}"
            stage.mkdir()
            job = sb.BatchJob(self.case, None, 3, archive, stem, "", outputs=RunOutputs())
            self.assertEqual(sb._run_one(fs, job, self.setup, stage, lambda *a:None, 0), [])
            run = archive / f"{stem}-run"
            manifest = json.loads((run/"run.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["monitor_reports"]), 2)
            files = [(run / name).resolve() for report in manifest["monitor_reports"] for name in report["case_side_files"]]
            self.assertEqual(len(manifest["output_files"]), 2)
            self.assertTrue(all((run / name).is_file() for name in manifest["output_files"]))
            self.assertTrue(all(p.parent == self.directory and p.is_file() for p in files))
            self.assertEqual(len(list(stage.glob("*.out"))), 2)
        self.assertEqual(len(list(self.directory.glob("job-*.out"))), 4)
        self.assertEqual(old.read_text(), "old results")

    def test_unwritable_case_folder_falls_back_to_archive(self):
        job = sb.BatchJob(self.case, None, 2, self.directory, "fallback", "", outputs=RunOutputs())
        with patch("run_outputs._copy_report", side_effect=PermissionError("read only")):
            issues = sb._run_one(FakeFluent(graph=False), job, self.setup, self.stage, lambda *a:None, 0)
        self.assertEqual(len(issues), 2)
        run = self.directory/"fallback-run"
        self.assertEqual(len(list((run/"monitors").glob("*.out"))), 2)
        self.assertTrue((self.directory/"fallback.dat.h5").is_file())

    def test_paper_labels_do_not_override_case_physics(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("queue_paths", ROOT/"app"/"queue_paths.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        tag = "D03_M6_P60000Pa_CM_B45"
        case = self.directory / tag / (tag + ".cas.h5")
        info = mod.paper_case_labels(case)
        self.assertEqual(info, dict(pressure="60000Pa",secondary="M6",variant="D03 / CM / B45"))
        self.assertEqual(mod.portable_route(case).stem, tag)
        self.assertEqual(mod.paper_case_labels(case.with_name("B01_M1_P80000Pa_CM_B30.cas.h5")), {})
        self.assertEqual(mod.paper_case_labels(self.directory/"E01_P101325Pa_CM_TBD.cas.h5"), {})

    def test_default_no_animation_and_no_monitor_when_off(self):
        fs=FakeFluent()
        job=sb.BatchJob(self.case,None,2,self.directory,"run2","",
                        outputs=RunOutputs(monitors=False,animations=False))
        self.assertEqual(sb._run_one(fs,job,self.setup,self.stage,lambda *a:None,0),[])
        folder=self.directory/"run2-run"
        self.assertEqual(list(folder.iterdir()),[folder/"run.json"])
        self.assertFalse(fs.animations)
        self.assertEqual(fs.settings.file.auto_save.data_frequency.get_state(),5)
        self.assertTrue((self.directory/"run2.dat.h5").is_file())
        cp=self.directory/"other.dat.h5";cp.write_text("new")
        with self.assertRaises(FileExistsError):place_no_replace(cp,self.directory/"run2.dat.h5")
        with self.assertRaises(FileExistsError):sb._check_inputs([job])

    def test_animation_not_configured_warning_data_saved(self):
        job=sb.BatchJob(self.case,None,2,self.directory,"run3","",outputs=RunOutputs(animations=True))
        dr=sb._run_one(FakeFluent(graph=False),job,self.setup,self.stage,lambda *a:None,0)
        self.assertTrue(any("未设置 Solution Animation" in k for k in dr))
        self.assertTrue((self.directory/"run3.dat.h5").is_file())

    def test_real_ffmpeg_and_frame_order(self):
        if not shutil.which("ffmpeg"):self.skipTest("FFmpeg optional")
        from PIL import Image
        for i in (1,2):
            Image.new("RGB",(19,17),(100*i,0,20)).save(self.stage/f"frame-{i}.png")
        self.assertIsNone(_make_video(self.stage,12))
        self.assertTrue((self.stage/"preview.mp4").stat().st_size>0)

    def test_batch_discovery_and_outputs_config(self):
        conf=self.directory/"config.toml"
        ignored=self.directory/"Fluent_Results"
        ignored.mkdir()
        (ignored/"old-export.cas.h5").touch()
        self.assertEqual(_write_discovery(self.directory,conf),0)
        parsed=tomllib.loads(conf.read_text(encoding="utf-8"))
        self.assertEqual(len(parsed["jobs"]),1)
        with self.assertRaises(FileExistsError):_write_discovery(self.directory,conf)
        options=_load_outputs({"monitors":True,"animation_names":["One"],"animations":True})
        self.assertEqual(options.animation_names,("One",))
        with self.assertRaises(ValueError):_load_outputs({"animation_every":-1})
        job=_load_job(parsed["jobs"][0],self.directory,set()).job
        self.assertEqual(job.folder,self.directory)
        self.assertEqual(job.stem,"original")

    def test_auto_pair_continue_and_multiple_versions(self):
        spec = {"case": self.case.name, "iterations": 3}
        first = self.directory / "original.dat.h5"
        for n, stem in enumerate(("original", "original-iter3", "original-iter3-v2")):
            job = _load_job(spec, self.directory, set()).job
            sb._check_inputs([job])
            self.assertEqual(job.stem, stem)
            stage = self.directory / f"tmp-{n}"
            stage.mkdir()
            solver = FakeFluent(graph=False)
            sb._run_one(solver, job, self.setup, stage, lambda *a: None, 0)
            target, run = sb._result_paths(job)
            self.assertEqual(target, self.directory / f"{stem}.dat.h5")
            self.assertEqual(read_run_manifest(run / "run.json"), (self.case, target))
            self.assertTrue(list((run / "monitors").glob("*.out")))
            meta = json.loads((run / "run.json").read_text(encoding="utf8"))
            self.assertTrue(meta["options"]["reports_beside_case"])
            if n == 0:
                stamp = sb.fingerprint(first, hash_file=True)
                spec["data"] = first.name
            else:
                self.assertIn(("read_data", {"file_name": first.as_posix()}), solver.calls)
                self.assertNotIn(("initialize", None), solver.calls)
                self.assertEqual(meta["start_data"]["name"], first.name)
                self.assertEqual(sb.fingerprint(first, hash_file=True), stamp)
        self.assertEqual(len(list(self.directory.glob("*.out"))), 6)
        self.assertFalse((self.directory / "Fluent_Results").exists())

    def test_conflicts_and_explicit_paths(self):
        spec = {"case": self.case.name}
        (self.directory / "original-run").mkdir()
        (self.directory / "original-iter500.cas.h5").touch()
        job = _load_job(spec, self.directory, set()).job
        self.assertEqual(job.stem, "original-iter500-v2")
        with self.assertRaises(FileExistsError):
            sb._check_inputs([job, job])
        fixed = _load_job(dict(spec, output_name="original"), self.directory, set()).job
        with self.assertRaises(FileExistsError):
            sb._check_inputs([fixed])
        central = self.directory / "central"
        self.assertEqual(_load_job(spec, self.directory, set(), output_root=central).job.folder, central)
        custom = _load_job(dict(spec, output_folder="elsewhere", output_name="custom"),
                           self.directory, set(), output_root=central).job
        self.assertEqual(sb._result_paths(custom)[0], self.directory / "elsewhere/custom.dat.h5")
        target, _ = sb._result_paths(job)
        target.write_bytes(b"other writer")
        with self.assertRaises(FileExistsError):
            sb._run_one(FakeFluent(False), job, self.setup, self.stage, lambda *a: None, 0)
        self.assertEqual(target.read_bytes(), b"other writer")

    def test_old_manifest_and_suffixes(self):
        for ext in (".CAS.H5", ".cas.gz", ".cas"):
            case = self.directory / ("sample.01" + ext)
            case.touch()
            self.assertEqual(_load_job({"case": case.name}, self.directory, set()).job.stem, "sample.01")
            case.unlink()
        old = self.directory / "Fluent_Results"
        old.mkdir()
        job = sb.BatchJob(self.case, None, 3, old, "original-iter3", "")
        sb._run_one(FakeFluent(False), job, self.setup, self.stage, lambda *a: None, 0)
        data, run = sb._result_paths(job)
        self.assertEqual(read_run_manifest(run / "run.json"), (self.case, data))
        queued = _load_job({"case": self.case.name, "data": str(data), "post_only": True,
                            "modules": ["monitor_csv"]}, self.directory, {"monitor_csv"})
        self.assertEqual(queued.job.data, data)
        self.assertTrue(queued.job.post_only)

    def test_cross_machine_discovery(self):
        install=self.directory/"v242"
        exe=install/"fluent"/("ntbin/win64/fluent.exe" if os.name=="nt" else "bin/fluent")
        exe.parent.mkdir(parents=True);exe.write_bytes(b"no execution");exe.chmod(0o755)
        self.assertEqual(find_fluent(env={"AWP_ROOT242":str(install),"PATH":""}).executable,exe)
        self.assertEqual(find_fluent(explicit=install,env={"PATH":""}).release,"242")

    def test_multi_report_does_not_merge_same_channel_labels(self):
        (self.stage/"report-001.out").write_text('("Iteration" "co")\n1 2.5D-04\n')
        (self.stage/"report-002.out").write_text('("Iteration" "co")\n1 1.5e-05\n')
        h=outlet_monitor_series(self.stage/"solve.trn")
        self.assertEqual(len(h),2)
        self.assertEqual({d[1] for d in h.values()},{2.5e-4,1.5e-5})

    def test_only_post_can_reuse_stored_reports_without_transcript(self):
        job=sb.BatchJob(self.case,None,2,self.directory,"post-run","",outputs=RunOutputs(transcript=False))
        sb._run_one(FakeFluent(graph=False),job,self.setup,self.stage,lambda *a:None,0)
        data=self.directory/"post-run.dat.h5"
        folder,saved,failed=process_saved_case(None,self.case,data,PostOptions(selected=frozenset({"monitor_csv"})),
                                               None,lambda *a:None)
        self.assertEqual(result_directory(self.case,data),self.directory/"post-run-post")
        self.assertEqual((saved,failed),(1,0))
        self.assertTrue((folder/"outlet_monitor_history.csv").is_file())

    def test_adaptive_or_custom_execute_commands_rejected(self):
        from ansys.fluent.core.filereader import case_file
        for rp in ({"adapt/dynamic?":True},{"monitor/commands":[["x",1,"Iteration","/file/write-case elsewhere"]]}):
            with patch.object(case_file,"CaseFile",return_value=NS(rp_vars=lambda:rp)),self.assertRaises(ValueError):
                sb._case_setup(sb.BatchJob(self.case,None,2,self.directory,"verify",""))


class OverwriteTests(unittest.TestCase):
    def setUp(self):
        import h5py

        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.case = self.root / "original.cas.h5"
        self.case.write_bytes(b"synthetic case")
        self.setup = sb.CaseSetup(3, "double", False, None)
        self.stage = self.root / "stage"
        self.stage.mkdir()
        first = sb.BatchJob(self.case, None, 2, self.root, "saved", "",
                            outputs=RunOutputs(reports_beside_case=False))
        self.data, self.archive = sb._result_paths(first)
        # Two valid solutions can have identical byte counts.
        seed = FakeFluent(False)

        def write_seed(file_name):
            seed.write_data(file_name)
            with h5py.File(file_name, "r+") as f:
                f["results/co"][0] = 0.5

        seed.settings.file.write_data = write_seed
        with tempfile.TemporaryDirectory(dir=self.root) as stage:
            sb._run_one(seed, first, self.setup, Path(stage), lambda *a: None, 0)
        self.original = self.data.read_bytes()
        self.manifest = self.archive / "run.json"
        self.report = self.archive / "monitors" / "report-001.out"
        self.old_manifest = self.manifest.read_bytes()
        self.old_report = self.report.read_bytes()
        self.job = replace(first, data=self.data, iterations=8,
                           overwrite_stamp=[file_stamp(self.case), file_stamp(self.data)])
        self.solver = FakeFluent(False)

    def solve(self, report=lambda *a: None, control=None):
        sb._run_one(self.solver, self.job, self.setup, self.stage, report, 0, control=control)

    def assert_preserved(self, expected=None):
        self.assertEqual(self.data.read_bytes(), self.original if expected is None else expected)
        self.assertEqual(self.manifest.read_bytes(), self.old_manifest)
        self.assertEqual(self.report.read_bytes(), self.old_report)

    def test_overwrite_resumes_selected_data_and_replaces_active_manifest(self):
        import ansys.fluent.core as pyfluent
        install = NS(executable=Path("fluent.exe"), source="mock", release="242")
        saved = []
        with patch.object(sb, "_case_setup", return_value=self.setup), \
             patch.object(sb, "find_fluent", return_value=install), \
             patch.object(pyfluent, "launch_fluent", return_value=self.solver):
            stopped = sb.run_batch([self.job], lambda *a: None,
                                   after_save=lambda i, s, case, data, tr: saved.append((case, data)))
        self.assertFalse(stopped)
        self.assertEqual(saved, [(self.case, self.data)])
        self.assertIn(("read_data", {"file_name": self.data.as_posix()}), self.solver.calls)
        self.assertNotIn(("initialize", None), self.solver.calls)
        self.assertIn(("iterate", 8), self.solver.calls)
        self.assertEqual(self.case.read_bytes(), b"synthetic case")
        verify_data(self.data)
        self.assertNotEqual(self.data.read_bytes(), self.original)
        self.assertEqual(read_run_manifest(self.manifest), (self.case, self.data))
        meta = json.loads(self.manifest.read_bytes())
        self.assertEqual(meta["iterations"], 8)
        self.assertEqual(meta["start_data"]["name"], self.data.name)
        self.assertNotEqual(meta["start_data"]["sha256"], meta["data"]["sha256"])
        self.assertTrue(meta["solver"]["overwrote_data"])
        self.assertNotEqual(self.report.read_bytes(), self.old_report)
        old, = [p for p in self.root.rglob(self.report.name) if p.read_bytes() == self.old_report]
        self.assertFalse((old.parent.parent / "run.json").exists())
        with self.assertRaises(ValueError):
            read_run_manifest(old.parent.parent / "run.previous.json")
        self.assertEqual((old.parent.parent / "run.previous.json").read_bytes(), self.old_manifest)

    def test_overwrite_external_data_creates_first_archive_and_allows_next_resume(self):
        data = self.root / "imported.01.DAT.H5"
        data.write_bytes(self.original)
        self.job = replace(self.job, data=data, stem="imported.01",
                           overwrite_stamp=[file_stamp(self.case), file_stamp(data)])
        sb._check_inputs([self.job])
        self.solve()
        manifest = self.root / "imported.01-run" / "run.json"
        self.assertEqual(read_run_manifest(manifest), (self.case, data))
        self.assertNotEqual(data.read_bytes(), self.original)
        sb._check_inputs([replace(self.job, overwrite_stamp=[file_stamp(self.case), file_stamp(data)])])
        self.assert_preserved()

    def test_overwrite_requires_selected_hdf5_target_and_unchanged_pair(self):
        sb._check_inputs([self.job])
        legacy = self.root / "saved.dat"
        legacy.write_bytes(b"legacy")
        for changes in (dict(stem="different"), dict(folder=self.stage), dict(data=None), dict(post_only=True),
                        dict(data=legacy, overwrite_stamp=[file_stamp(self.case), file_stamp(legacy)])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                sb._check_inputs([replace(self.job, **changes)])
        for path in (self.case, self.data):
            with self.subTest(stale=path):
                stamp = path.stat().st_mtime_ns
                os.utime(path, ns=(stamp, stamp + 2_000_000_000))
                with self.assertRaises(ValueError):
                    sb._check_inputs([self.job])
                os.utime(path, ns=(stamp, stamp))

    def test_overwrite_excludes_concurrent_readers_and_writers_in_either_order(self):
        reader = replace(self.job, stem="new", overwrite_stamp=None)
        for other in (reader, replace(reader, post_only=True), self.job):
            for jobs in ([self.job, other], [other, self.job]):
                with self.subTest(jobs=jobs), self.assertRaises((ValueError, FileExistsError)):
                    sb._check_inputs(jobs)
        self.assert_preserved()

    def test_overwrite_detects_external_change_even_when_size_and_time_match(self):
        changed = self.original[:-1] + bytes([self.original[-1] ^ 1])
        stamp = self.data.stat().st_mtime_ns

        def write_data(file_name):
            self.solver.write_data(file_name)
            self.data.write_bytes(changed)
            os.utime(self.data, ns=(stamp, stamp))

        self.solver.settings.file.write_data = write_data
        with self.assertRaises(RuntimeError):
            self.solve()
        self.assert_preserved(changed)

    def test_overwrite_detects_changed_manifest_during_write(self):
        def write_data(file_name):
            self.solver.write_data(file_name)
            self.manifest.write_bytes(self.old_manifest + b"\n")

        self.solver.settings.file.write_data = write_data
        with self.assertRaises(RuntimeError):
            self.solve()
        self.assertEqual(self.data.read_bytes(), self.original)
        self.assertEqual(self.manifest.read_bytes(), self.old_manifest + b"\n")

    def test_overwrite_rejects_incomplete_solver_output(self):
        self.solver.settings.file.write_data = lambda file_name: Path(file_name).write_bytes(b"incomplete")
        with self.assertRaises(RuntimeError):
            self.solve()
        self.assert_preserved()

    def test_overwrite_rolls_back_if_manifest_write_fails(self):
        with patch("run_outputs.json.dump", side_effect=OSError("disk full")) as write:
            with self.assertRaises((OSError, RuntimeError)):
                self.solve()
        write.assert_called()
        self.assert_preserved()

    def test_overwrite_rolls_back_if_data_is_locked(self):
        real_replace = os.replace

        def locked(src, dst):
            if Path(dst) == self.data:
                raise PermissionError("locked by another application")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=locked) as commit:
            with self.assertRaises((OSError, RuntimeError)):
                self.solve()
        self.assertTrue(any(Path(call.args[1]) == self.data for call in commit.call_args_list))
        self.assert_preserved()

    def test_overwrite_stop_saves_partial_result_separately(self):
        control = sb.IterationControl()

        def interrupt(index, state, message):
            if state == "progress":
                control.stop()

        with self.assertRaises(sb._StoppedRun) as caught:
            self.solve(interrupt, control)
        self.assertEqual(caught.exception.actual, 5)
        partial, = self.root.glob("saved-stopped5*.dat.h5")
        self.assertEqual(caught.exception.data, partial)
        verify_data(partial)
        self.assert_preserved()


if __name__=="__main__":
    unittest.main()
