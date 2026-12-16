"""Offline Windows GUI regressions. No Fluent solver is started."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "desktop"))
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

    def test_settings_save_core_default_across_reopen_but_not_other_host(self):
        self.app.open_run_settings()
        window = next(w for w in self.root.winfo_children() if isinstance(w,tk.Toplevel))
        frame = window.winfo_children()[0]
        entry = next(w for w in frame.winfo_children() if w.winfo_class()=="TEntry" and w.grid_info()["row"]==12)
        entry.delete(0,"end")
        entry.insert(0,"50")
        buttons = next(w for w in frame.winfo_children() if w.winfo_class()=="TFrame" and w.grid_info()["row"]==13)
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
