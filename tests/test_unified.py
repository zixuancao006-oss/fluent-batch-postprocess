"""Regression tests use generated metadata, no solver or proprietary files."""

import gzip
from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch
import h5py
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from case_info import inspect_case, index_tables, match_table, verify_pair, verify_table, name_pressure
from queue_paths import portable_route
from tracer import candidates, validate
from portable import discover_cases
from tracer_analysis import section, plot, report_html


class UnifiedTests(unittest.TestCase):
    def setUp(self):
        t = TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.case = self.root / "CV_B05_60kPa_Z83_4xD6.cas.h5"
        with h5py.File(self.case, "w") as f:
            f["settings/Rampant Variables"] = [
                b'(operating-pressure 60000.)\n(premixed/solve? #t)\n(prepdf/prmx-flamelet-type 2)\n(prepdf/prmx-flamelet? #t)\n(pdf/filename "D:/old/verified.pdf")'
            ]
        self.data = self.root / "flow-iter500-v2.dat.h5"
        with h5py.File(self.data, "w") as f:
            f["settings/Case File"] = [("D:\\old\\" + self.case.name).encode()]

    def test_pressure_and_model(self):
        self.assertTrue(inspect_case(self.case).fgm)
        self.assertEqual(portable_route(self.case).model, "FGM")
        self.assertEqual(portable_route(self.case).pressure, "60000Pa")
        for name in ("b_P60000Pa_CM", "60kPa", "0.06MPa", "0.6bar"):
            self.assertEqual(name_pressure(name), 60000)
        self.assertEqual(name_pressure("1atm"), 101325)
        self.assertIsNone(name_pressure("B05_Z83_4xD6"))

    def test_case_beats_name(self):
        new = self.case.rename(self.root / "misleading_80kPa.cas.h5")
        self.assertEqual(portable_route(new).pressure, "60000Pa")
        self.assertTrue(inspect_case(new).warning)

    def test_tables(self):
        a = self.root / "wrong.pdf"
        a.write_bytes(b"(pdf/initpressure 80000.00000)")
        b = self.root / "alt.pdf.gz"
        with gzip.open(b, "wb") as f:
            f.write(b"(pdf/initpressure 6.0E4)")
        self.assertEqual(match_table(self.case, index_tables([a, b])), b)
        with self.assertRaises(ValueError):
            verify_table(a, 60000)
        c = self.root / "same.pdf"
        c.write_bytes(b"(pdf/initpressure 60000.0)")
        with self.assertRaises(ValueError):
            match_table(self.case, index_tables([a, b, c]))
        c = c.rename(self.root / "verified.pdf")
        self.assertEqual(match_table(self.case, index_tables([b, c])), c)
        c.write_bytes(b"%PDF-1.7")
        with self.assertRaises(ValueError):
            verify_table(c, 60000)

    def test_version_and_internal_reference(self):
        verify_pair(self.case, self.data)
        self.assertEqual(list(candidates(self.root)), [(self.case, self.data)])
        with self.assertRaises(ValueError):
            verify_pair(self.root / "other.cas.h5", self.data)
        for name in ("Tracer_Results", "a-tracer", "x-run", "p-post", "UDS_a"):
            (self.root / name).mkdir()
            (self.root / name / "base.cas.h5").touch()
        self.assertEqual(discover_cases(self.root), [self.case])

    def test_parameters(self):
        with self.assertRaises(ValueError):
            validate([dict(status="可选", case="abc")], 1, 12, 24, [7], None)
        with self.assertRaises(ValueError):
            validate([dict(status="可选", case="abc")] * 2, 1, 24, 12, [7], None)

    def test_cut_with_backflow_and_report(self):
        rec = dict(case="test.cas.h5", step=50, beta=5, P=60000, target=0.05)
        xy = np.array([[0, 0], [18, 0], [-18, 0]])
        poly = (
            np.arange(1, 4),
            xy,
            np.ones(3),
            np.vstack([p + np.array([[0, 0], [1, 0], [0, 1]]) for p in xy]),
            np.full(3, 3),
        )
        fields = dict(W=np.array([1.0, 2.0, -1.0]), T=np.full(3, 1200), DENSITY=np.ones(3))
        cut = section(poly, fields, np.array([0.05, 0.1, 0.75]), rec, 90, 7, 24, 12, None)
        r = cut[0]
        self.assertAlmostEqual(r["core_share_pct"], 20)
        self.assertAlmostEqual(r["forward_tracer_mg_s"], 0.25)
        self.assertAlmostEqual(r["net_tracer_mg_s"], -0.5)
        for rel in [False, True]:
            plot([cut], self.root, 24, 12, 0.05, rel)
        check = dict(
            uds_scaled_residual=1e-9, tracer_imbalance_pct=0.01, min_phi=0, max_phi=1, uds_goal_met=False
        )
        report_html(self.root, [(".", [r], check, [])])
        self.assertIn("未达", (self.root / "index.html").read_text("utf8"))
        for name in ["absolute.png", "normalized.pdf", "comparison.csv"]:
            self.assertTrue((self.root / name).stat().st_size)

    def test_cli_resume_atomic_during_wave(self):
        from parallel_batch import ParallelJob
        from solver_batch import BatchJob, _result_paths
        from server_batch import _run
        from live_resume import submit

        jobs = [
            ParallelJob(BatchJob(self.case, None, 50, self.root, name, ""), 1) for name in ("first", "active")
        ]
        received = []

        def execute(wave, report, **kw):
            received.append(wave)
            for k, item in enumerate(wave):
                result = _result_paths(item.job)[0]
                result.write_bytes(b"saved")
                report(k, "saved", str(result))
                if len(received) == 1 and k == 0:
                    log = next((self.root / "logs").iterdir())
                    with self.assertRaises(ValueError):
                        submit(log, [1, 2], 120)
                    submit(log, [1], 120)
                    with self.assertRaises(ValueError):
                        submit(log, [1], 120)
            return dict.fromkeys(range(len(wave)), "saved")

        with patch("parallel_batch.run_parallel", side_effect=execute):
            self.assertEqual(_run(self.root / "test.toml", jobs, 1, 1, self.root / "logs", None, None), 0)
        self.assertEqual(len(received), 2)
        self.assertEqual(received[1][0].job.data, _result_paths(jobs[0].job)[0])
        self.assertEqual(received[1][0].job.iterations, 120)
        with self.assertRaises(ValueError):
            submit(next((self.root / "logs").iterdir()), [3], 50)

    def test_end_to_end_trace_worker_no_license(self):
        from tracer import batch

        r = dict(status="可选", case="base.cas.h5", data="base.dat.h5", step=120, P=60000, beta=5)
        info = dict(
            uds_scaled_residual=1e-10, tracer_imbalance_pct=0, min_phi=0, max_phi=1, uds_goal_met=True
        )
        calls = []

        def run(source, work, *args):
            work.mkdir()
            calls.append("solve")
            return info

        def analyze(*args, **kwargs):
            calls.append("analysis")
            return [dict(r, z_hole_mm=83, core_mm=12, radius_mm=24, outside=0)], []

        with (
            patch("tracer.preflight"),
            patch("tracer.run_one", side_effect=run),
            patch("tracer_analysis.analyze", side_effect=analyze),
        ):
            root = batch([r], self.root, 1, log=lambda msg: None)
        self.assertEqual(calls, ["solve", "analysis"])
        self.assertTrue((root / "comparison.csv").exists())
        self.assertTrue((root / "index.html").exists())
