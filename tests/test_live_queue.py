"""Offline Windows GUI regressions. No Fluent solver is started."""
import json
from multiprocessing import get_context
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import fluent_batch as gui


def wait_at_boundary(control, ready, proceed, paused):
    control.start()
    ready.set()
    if not proceed.wait(10):
        raise TimeoutError
    if control.boundary(paused.set):
        raise AssertionError("unexpected resume")
    control.finish()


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

    def tearDown(self):
        # Each test owns a new Tk interpreter. Do not leak polling callbacks
        # into a later test's modal event loop.
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(callback)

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
            with patch.object(gui, "ask_resume", return_value=(700, False)):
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
                self.assertTrue(all(job.overwrite_stamp is None for job in jobs))
            for k in [0,1]:
                self.assertEqual(old[k].data_out.read_bytes(),b"saved")

    def test_imported_case_resumes_as_new_data_by_default(self):
        case = self.case("input")
        data = self.work / "input.dat.h5"
        data.write_bytes(b"saved")
        self.app.add_to_queue([case], post_only=True)
        with patch.object(gui, "ask_resume", return_value=None):
            self.app.resume_selection()
        self.assertTrue(self.app.rows[0].post_only)
        self.app.add_resumes(self.app.resume_sources(self.app.rows), 350)
        row, = self.app.rows
        item, _, _ = self.app.inspect_row(row)
        self.assertFalse(row.post_only)
        self.assertFalse(row.overwrite_data)
        self.assertEqual(row.data, data)
        self.assertEqual(item.data_out, self.work / "input-iter350.dat.h5")
        self.assertIsNone(self.app.make_job(item).overwrite_stamp)

    def test_resume_dialog_and_repeated_overwrite(self):
        case = self.case("paired")
        data = self.work / "paired.dat.h5"
        data.write_bytes(b"before")
        self.app.add_to_queue([case], post_only=False)
        defaults = []

        def accept():
            dialog, = [w for w in self.root.winfo_children() if isinstance(w, gui.simpledialog.Dialog)]
            defaults.append(dialog.overwrite.get())
            dialog.steps.insert(0, "125")
            dialog.overwrite.set(True)
            dialog.ok()

        for result in (b"first saved", b"second saved"):
            self.root.after(50, accept)
            self.app.resume_selection()
            row, = self.app.rows
            item, _, _ = self.app.inspect_row(row)
            self.assertEqual(item.iterations, 125)
            self.assertEqual(item.data_out, data)
            self.assertEqual(self.app.make_job(item).overwrite_stamp[1], gui.file_stamp(data))
            self.app.ready = [item]
            data.write_bytes(result)
            self.app.events.put((0, "saved", str(data)))
            self.app.handle_events()
            self.assertFalse(row.overwrite_data)
            self.assertEqual(self.app.inspect_row(row)[0].data_out, data)
        self.assertEqual(defaults, [False, False])

    def test_manifest_overwrite_uses_exact_data_and_requires_confirmation(self):
        case = self.case("input")
        data = self.work / "archive" / "input-iter900.dat.h5"
        data.parent.mkdir()
        data.write_bytes(b"saved")
        self.app.output_root = self.work / "central"
        with patch.object(gui.filedialog, "askopenfilename", return_value="run.json"), \
                patch.object(gui, "read_run_manifest", return_value=(case, data, None)):
            self.app.choose_manifest()
        with patch.object(gui, "ask_resume", return_value=(250, True)), \
                patch.object(gui.messagebox, "showwarning", side_effect=AssertionError):
            self.app.resume_selection()
        row, = self.app.rows
        item, _, _ = self.app.inspect_row(row)
        self.assertTrue(row.overwrite_data)
        self.assertEqual(item.data_out, data)
        job = self.app.make_job(item, parallel=True)
        self.assertEqual(job.data, data)
        self.assertEqual(job.overwrite_stamp, [gui.file_stamp(case), gui.file_stamp(data)])
        with patch.object(self.app, "confirm_run", return_value=True), \
                patch.object(gui.messagebox, "askyesno", side_effect=[False, True]) as confirm, \
                patch.object(gui.threading, "Thread") as thread:
            self.app.start_batch()
            thread.assert_not_called()
            self.assertFalse(self.app.running)
            self.app.start_batch()
            self.assertEqual(confirm.call_count, 2)
            self.assertEqual(self.app.ready[0].data_out, data)
            thread.assert_called_once()
        self.assertEqual(data.read_bytes(), b"saved")
        data.write_bytes(b"changed before worker started")
        with self.assertRaises(ValueError):
            self.app.make_job(self.app.ready[0])

    def test_append_overwrite_only_after_source_is_idle_and_confirmed(self):
        self.app.add_to_queue([self.case("done"), self.case("other")], post_only=False)
        with patch.object(self.app, "confirm_run", return_value=True), patch.object(gui.threading, "Thread"):
            self.app.start_batch()
        first, other = self.app.ready
        first.data_out.write_bytes(b"saved")
        self.app.events.put((0, "saved", "done"))
        self.app.events.put((0, "post_running", "reading data"))
        self.app.handle_events()
        with self.assertRaises(ValueError):
            self.app.add_resumes(self.app.resume_sources([first.row]), 300, overwrite=True)
        self.app.events.put((0, "post_saved", "done"))
        self.app.events.put((1, "running", "busy"))
        self.app.handle_events()
        self.app.add_resumes(self.app.resume_sources([first.row]), 300, overwrite=True)
        self.assertEqual(len(self.app.rows), 2)
        with patch.object(gui.messagebox, "askyesno", side_effect=[False, True]) as confirm, \
                patch.object(gui.messagebox, "showwarning", side_effect=AssertionError):
            self.app.start_batch()
            self.assertEqual(self.app.next_wave, [])
            self.app.start_batch()
            self.assertEqual(confirm.call_count, 2)
        added, = self.app.next_wave
        self.assertEqual(added.data_out, first.data_out)
        self.assertIs(added.row, self.app.rows[0])
        self.assertEqual(other.row.state, "running")

    def test_append_rejects_overwrite_when_another_case_reads_data(self):
        source = self.case("source")
        data = self.work / "source.dat.h5"
        data.write_bytes(b"saved")
        self.app.add_to_queue([self.case("reader")], post_only=False)
        self.app.rows[0].data = data
        with patch.object(self.app, "confirm_run", return_value=True), patch.object(gui.threading, "Thread"):
            self.app.start_batch()
        self.app.add_to_queue([source], post_only=True)
        self.app.add_resumes(self.app.resume_sources(self.app.rows[1:]), 300, overwrite=True)
        with patch.object(gui.messagebox, "askyesno") as confirm, \
                patch.object(gui.messagebox, "showwarning") as warning:
            self.app.start_batch()
            warning.assert_called_once()
            confirm.assert_not_called()
        self.assertEqual(self.app.next_wave, [])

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

    def test_settings_and_modules_use_same_tick(self):
        style = gui.ttk.Style(self.root)
        for name in ("TCheckbutton", "Module.TCheckbutton"):
            self.assertIn("BatchTick.indicator", str(style.layout(name)))
        self.app.open_run_settings()
        dialog = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
        frame = dialog.winfo_children()[0]
        boxes = [w for w in frame.winfo_children() if isinstance(w, gui.ttk.Checkbutton)]
        self.assertEqual(len(boxes), 6)
        for box in boxes:
            original = box.instate(["selected"])
            box.invoke()
            self.assertNotEqual(box.instate(["selected"]), original)
            box.invoke()
            self.assertEqual(box.instate(["selected"]), original)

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

    def test_parallel_defaults_reopen_edit_and_reject_oversubscription(self):
        self.assertEqual(self.app.max_sessions, 1)
        for count in (2, 3, 1):
            self.app.open_run_settings()
            dialog = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
            frame = dialog.winfo_children()[0]
            spin = next(w for w in frame.winfo_children() if isinstance(w, gui.ttk.Spinbox))
            apply = frame.grid_slaves(row=15)[0].winfo_children()[-1]
            for invalid in ("0", "-1", "1.5", "29"):
                spin.set(invalid)
                with patch.object(gui.messagebox, "showerror") as error:
                    apply.invoke()
                    error.assert_called_once()
            spin.set(str(count))
            apply.invoke()
            self.app.max_sessions = 99
            self.app.read_preferences()
            self.assertEqual(self.app.max_sessions, count)
        with self.assertRaises(ValueError):
            gui.parallel_limits("25", "3", 56)
        self.assertEqual(gui.parallel_limits("25", "2", 56), (25, 2))

    def test_confirm_remembers_only_accepted_settings(self):
        item = self.running_with(self.case("test"))
        def confirm(accept, value):
            def click():
                dialog = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
                controls = dialog.winfo_children()[0].winfo_children()[-1]
                spin = next(w for w in controls.winfo_children() if isinstance(w, gui.ttk.Spinbox))
                spin.set(str(value))
                controls.winfo_children()[-2 if accept else -1].invoke()
            self.root.after(20, click)
            self.assertEqual(self.app.confirm_run([item]), accept)
        confirm(True, 2)
        confirm(False, 5)
        self.app.read_preferences()
        self.assertEqual(self.app.max_sessions, 2)

    def test_parallel_refill_skip_removed_and_stop_selected(self):
        self.app.add_to_queue([self.case(k) for k in "abc"], post_only=False)
        self.app.max_sessions = 2
        with patch.object(self.app, "confirm_run", return_value=True), patch.object(gui.threading, "Thread") as thread:
            self.app.start_batch()
            a, b, c = self.app.ready
            self.assertEqual(thread.call_count, 2)
            self.assertIsNone(self.app.make_job(a, parallel=True).slot)
            self.app.render(2)
            self.app.remove_case()
            self.assertEqual(c.slot.status(), "removed")
            self.app.add_to_queue([self.case("d")], post_only=False)
            self.app.start_batch()
            d = self.app.ready[-1]
            self.assertEqual(thread.call_count, 2)
            a.control.start()
            b.control.start()
            self.app.render(1)
            self.app.pause_button.invoke()
            self.assertEqual(b.control.status(), (True, "pause"))
            self.app.stop_button.invoke()
            self.assertEqual(b.control.status(), (True, "stop"))
            self.assertEqual(a.control.status(), (True, "running"))
            self.app.events.put((1, "partial_saved", "partial"))
            self.app.events.put((1, "case_exit", "partial_saved"))
            self.app.events.put((0, "progress", "已完成 10 / 500 步"))
            self.app.handle_events()
            self.assertEqual(thread.call_count, 3)
            self.assertEqual(d.slot.status(), "started")
            self.assertEqual(self.app.tree.set("0", "state"), "10 / 500")
            for index in (3, 0):
                item = self.app.ready[index]
                item.data_out.write_bytes(b"saved")
                self.app.events.put((index, "saved", "done"))
                self.app.events.put((index, "case_exit", "saved"))
            self.app.handle_events()
            self.assertFalse(self.app.active_cases)
            self.assertFalse(self.app.running)
            self.assertEqual(d.row.saved_data, d.data_out)
            self.assertEqual(b.row.state, "partial_saved")

    def test_failed_case_stops_admission_but_preserves_other_solver(self):
        self.app.add_to_queue([self.case(k) for k in "abc"], post_only=False)
        self.app.max_sessions = 2
        with patch.object(self.app, "confirm_run", return_value=True), patch.object(gui.threading, "Thread") as thread:
            self.app.start_batch()
            self.app.events.put((0, "error", "launch failed"))
            self.app.events.put((0, "case_exit", "error"))
            self.app.handle_events()
            self.assertTrue(self.app.running)
            self.assertEqual(thread.call_count, 2)
            self.app.events.put((1, "stopped", "done"))
            self.app.events.put((1, "case_exit", "stopped"))
            with patch.object(gui.messagebox, "showerror"):
                self.app.handle_events()
            self.assertFalse(self.app.running)
            self.assertEqual(self.app.rows[2].state, "unstarted")

    def test_control_crosses_spawn_boundary(self):
        ctx = get_context("spawn")
        control = gui.IterationControl(ctx)
        ready, proceed, paused = (ctx.Event() for _ in range(3))
        process = ctx.Process(target=wait_at_boundary, args=(control, ready, proceed, paused))
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            control.toggle_pause()
            proceed.set()
            self.assertTrue(paused.wait(10))
            self.assertEqual(control.status(), (True, "paused"))
        finally:
            control.stop()
            proceed.set()
            process.join(10)
        self.assertEqual(process.exitcode, 0)
        self.assertEqual(control.status(), (False, "stop"))
        process.close()


if __name__ == "__main__":
    unittest.main()
