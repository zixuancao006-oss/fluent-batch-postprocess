"""Offline Windows GUI regressions. No Fluent solver is started."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import fluent_batch as gui


class LiveQueueTests(unittest.TestCase):
    def setUp(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root = root
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        prefs = patch.object(gui, "preferences_dir", return_value=self.work / "prefs")
        prefs.start()
        self.addCleanup(prefs.stop)
        cpu = patch.object(gui, "available_cpus", return_value=112)
        cpu.start()
        self.addCleanup(cpu.stop)
        self.app = gui.BatchWindow(root, gui.CompletionLog(self.work / "done"))

    def case(self, name):
        case = self.work / (name+".cas.h5")
        case.touch()
        return case

    def running_with(self, case):
        self.app.add_to_queue([case], post_only=False)
        row = self.app.rows[0]
        item, _, _ = self.app.inspect_row(row)
        self.assertIsNotNone(item)
        self.app.ready = [item]
        self.app.locked_rows = {id(row)}
        self.app.running = True
        self.app.processors = 50
        self.app.render(0)
        return item

    def test_continue_two_completed_while_third_runs(self):
        cases = [self.case(name) for name in ("first","second","active")]
        self.app.add_to_queue(cases,post_only=False)
        with patch.object(self.app,"confirm_run",return_value=True),patch.object(gui.threading,"Thread"):
            self.app.start_batch()
            old = self.app.ready[:]
            for k in [0,1]:
                old[k].data_out.write_bytes(b"saved")
                self.app.events.put((k,"saved",str(old[k].data_out)))
            self.app.events.put((2,"running","active"))
            self.app.handle_events()
            self.app.tree.selection_set("0","1")
            self.app.render()
            with patch.object(gui.simpledialog,"askinteger",return_value=700):
                self.app.resume_selection()
            self.app.start_batch()
            self.assertEqual(self.app.ready,old)
            self.assertEqual(self.app.rows[2].state,"running")
            self.assertEqual(len(self.app.next_wave),2)
            for k,item in enumerate(self.app.next_wave):
                self.assertEqual(item.row.data,old[k].data_out)
                self.assertEqual(item.iterations,700)
                self.assertNotEqual(item.data_out,old[k].data_out)
            with self.assertRaises(ValueError):
                self.app.resume_sources(self.app.rows[:1])
            self.app.events.put((-1,"batch_done","next wave"))
            self.app.handle_events()
            self.assertEqual(len(self.app.ready),2)
            with patch("solver_batch.run_batch", return_value=False) as run:
                self.app.run_worker(self.app.ready)
                jobs=run.call_args.args[0]
                self.assertEqual([job.data for job in jobs],[i.data_out for i in old[:2]])
            for k in [0,1]:
                self.assertEqual(old[k].data_out.read_bytes(),b"saved")

    def test_continuation_fails_closed_if_input_changes(self):
        item=self.running_with(self.case("case"))
        item.data_out.write_bytes(b"old")
        self.app.events.put((0,"saved","done"))
        self.app.handle_events()
        self.app.add_resumes(self.app.resume_sources([item.row]),500)
        item.data_out.write_bytes(b"changed")
        self.assertIsNone(self.app.inspect_row(self.app.rows[-1])[0])
        with self.assertRaises(ValueError):
            self.app.resume_sources([item.row])

    def test_trace_dialog_can_open_without_launching(self):
        from tracer_dialog import open_tracer
        open_tracer(self.app)
        self.root.update_idletasks()
        self.assertFalse(self.app.tracing)
        self.assertTrue(any(isinstance(w,tk.Toplevel) for w in self.root.winfo_children()))

    def test_preview_completion_and_continuation(self):
        case = self.case("sample.01")
        self.app.add_to_queue([case], post_only=False)
        row = self.app.rows[0]
        first, _, _ = self.app.inspect_row(row)
        self.assertEqual(first.data_out, self.work / "sample.01.dat.h5")
        first.data_out.touch()
        self.app.completion_log.record(case, first.data_out, first.signature)
        self.assertEqual(self.app.inspect_row(row)[1], "已保存")
        row.data = first.data_out
        second, _, note = self.app.inspect_row(row)
        self.assertIn("另存", note)
        self.assertEqual(second.data_out, self.work / "sample.01-iter500.dat.h5")
        with patch("solver_batch.run_batch") as run:
            self.app.run_worker([second])
            job, = run.call_args.args[0]
            self.assertEqual(job.stem, second.stem)
            self.assertEqual(job.data, first.data_out)
        second.data_out.touch()
        self.app.completion_log.record(case, second.data_out, second.signature)
        self.assertEqual(self.app.inspect_row(row)[1], "已保存")
        row.folder = self.work / "central"
        row.refresh_route()
        self.assertEqual(self.app.inspect_row(row)[0].data_out, row.folder / first.data_out.name)

    def test_import_then_confirm_reuses_existing_batch_budget_after_save(self):
        a, b = self.case("case-a"), self.case("case-b")
        current = self.running_with(a)
        self.assertTrue(self.app.edit_controls[0].instate(["!disabled"]))
        with patch.object(gui.filedialog,"askopenfilenames",return_value=(str(b),str(b))):
            self.app.choose_cases()
        self.assertEqual(len(self.app.rows),2)
        pending = self.app.rows[1]
        self.assertEqual(pending.state,"draft")
        self.assertTrue(self.app.edit_controls[4].instate(["!disabled"]))
        with patch.object(gui.threading,"Thread") as start:
            self.app.start_batch()
            self.assertEqual(self.app.ready,[current])
            self.assertEqual(self.app.next_wave[0].row.case,b)
            self.assertEqual(pending.state,"queued")
            start.assert_not_called()
            self.app.events.put((-1,"batch_done","saved A"))
            self.app.handle_events()
            self.assertEqual(self.app.ready[0].row.case,b)
            self.assertEqual(self.app.processors,50)
            start.return_value.start.assert_called_once()
            self.assertEqual(self.app.next_wave,[])

    def test_remove_waiting_rows_without_changing_worker_indices(self):
        a, b, c = (self.case(name) for name in ("a", "b", "c"))
        self.app.add_to_queue([a, b, c], post_only=False)
        with patch.object(self.app, "confirm_run", return_value=True), patch.object(gui.threading, "Thread"):
            self.app.start_batch()
        first, second, third = self.app.ready
        remove = self.app.edit_controls[1]
        # Simulate the worker starting just before the UI processes its first event.
        self.app.render(0)
        self.assertTrue(first.slot.claim())
        self.app.remove_case()
        self.assertEqual(len(self.app.rows), 3)
        self.assertTrue(remove.instate(["disabled"]))
        self.app.render(1)
        self.assertTrue(remove.instate(["!disabled"]))
        remove.invoke()
        self.assertFalse(second.slot.claim())
        self.assertEqual([r.case for r in self.app.rows], [a, c])
        self.assertEqual(len(self.app.ready), 3)
        third.slot.claim()
        self.app.events.put((2, "running", "third"))
        self.app.handle_events()
        self.assertEqual(self.app.rows[1].message, "third")
        self.assertTrue(remove.instate(["disabled"]))
        # A removed case can be explicitly re-added without a false conflict.
        self.app.add_to_queue([b], post_only=False)
        self.app.start_batch()
        self.assertEqual(self.app.next_wave[0].row.case, b)
        self.app.render(2)
        remove.invoke()
        self.assertFalse(self.app.next_wave)
        self.app.add_to_queue([b], post_only=False)
        self.app.render(2)
        remove.invoke()
        self.assertEqual(len(self.app.rows), 2)
        self.assertTrue(self.app.start_button.instate(["disabled"]))
        with patch.object(gui.threading, "Thread") as thread:
            self.app.events.put((-1, "batch_done", "done"))
            self.app.handle_events()
            thread.assert_not_called()

    def test_batch_error_leaves_pending_unstarted(self):
        self.running_with(self.case("a"))
        self.app.add_to_queue([self.case("b")],post_only=False)
        self.app.start_batch()
        with patch.object(gui.threading,"Thread") as start, patch.object(gui.messagebox,"showerror"):
            self.app.events.put((-1,"batch_error","solver unavailable"))
            self.app.handle_events()
            start.assert_not_called()
        self.assertEqual(self.app.rows[1].state,"unstarted")
        self.assertFalse(self.app.running)
        self.assertFalse(self.app.locked_rows)

    def test_visible_mode_is_saved_and_worker_forwards_it(self):
        self.app.show_fluent_gui = True
        self.app.open_run_settings()
        frame = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)).winfo_children()[0]
        visible = next(w for w in frame.winfo_children() if w.winfo_class() == "TCheckbutton" and w.grid_info()["row"] == 14)
        buttons = next(w for w in frame.winfo_children() if w.winfo_class() == "TFrame" and w.grid_info()["row"] == 15)
        visible.invoke()
        buttons.winfo_children()[-1].invoke()
        self.assertFalse(self.app.show_fluent_gui)
        self.app.show_fluent_gui = True
        self.app.read_preferences()
        self.assertFalse(self.app.show_fluent_gui)
        row = self.running_with(self.case("show-native"))
        with patch("solver_batch.run_batch") as run:
            for show, expected in ((True, "gui"), (False, None)):
                self.app.batch_show_fluent_gui = show
                self.app.run_worker([row])
                self.assertEqual(run.call_args.kwargs["ui_mode"], expected)
                self.assertEqual(run.call_args.kwargs["processors"], 50)

    def test_control_buttons_and_stop_do_not_start_confirmed_queue(self):
        self.running_with(self.case("A"))
        self.app.add_to_queue([self.case("B")], post_only=False)
        self.app.start_batch()
        self.app.iteration_control.start()
        self.app.update_iteration_buttons()
        self.assertTrue(self.app.pause_button.instate(["!disabled"]))
        self.app.pause_button.invoke()
        self.assertEqual(self.app.iteration_control.status()[1], "pause")
        self.app.stop_button.invoke()
        self.assertEqual(self.app.iteration_control.status()[1], "stop")
        self.assertTrue(self.app.stop_button.instate(["disabled"]))
        self.app.events.put((0, "partial_saved", "partial path"))
        self.app.events.put((-1, "batch_stopped", "stopped"))
        with patch.object(gui.threading,"Thread") as start:
            self.app.handle_events()
            start.assert_not_called()
        self.assertFalse(self.app.running)
        self.assertEqual(self.app.rows[0].state, "partial_saved")
        self.assertEqual(self.app.rows[1].state, "unstarted")

    def test_settings_save_core_default_across_reopen_but_not_other_host(self):
        self.app.open_run_settings()
        window = next(w for w in self.root.winfo_children() if isinstance(w,tk.Toplevel))
        frame = window.winfo_children()[0]
        entry = next(w for w in frame.winfo_children() if w.winfo_class()=="TEntry" and w.grid_info()["row"]==12)
        entry.delete(0,"end")
        entry.insert(0,"50")
        buttons = next(w for w in frame.winfo_children() if w.winfo_class()=="TFrame" and w.grid_info()["row"]==15)
        buttons.winfo_children()[-1].invoke()
        self.assertEqual(self.app.default_processors, 50)
        self.app.processors = 24
        self.assertTrue(self.app.save_preferences())
        self.app.default_processors = 4
        self.app.read_preferences()
        self.assertEqual(self.app.default_processors, 50)
        self.assertEqual(self.app.processors, 50)
        cfg = json.loads(self.app.preferences.read_text(encoding="utf-8"))
        self.assertEqual(cfg["default_processors"],50)
        self.app.default_processors = 4
        with patch.object(gui.socket,"gethostname",return_value="another-machine"):
            self.app.read_preferences()
        self.assertEqual(self.app.default_processors,4)


if __name__ == "__main__":
    unittest.main()
