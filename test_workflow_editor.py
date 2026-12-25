"""Real Tk events and isolated profiles; no desktop clicks or network activity."""
import copy
import json
import tempfile
import threading
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

import quiz_automator as q


def steps(*ops):
    return [{"op": op} for op in ops]


def runner(workflow):
    config = q.normalize_config({"workflow": workflow, "settings": {"cycles": 1, "action_delay": 0}})
    return q.QuizAutomator(config, threading.Event(), lambda _: None)


class ExecutionTests(unittest.TestCase):
    def test_browser_position_targets_only_new_windows(self):
        auto = runner([])
        with tempfile.TemporaryDirectory() as temp:
            program = Path(temp) / "edge.exe"
            program.touch()
            item = {"op": "launch_browser", "url": "https://example.test/",
                    "browser_path": str(program), "window_bounds": [-1400, 100, -100, 980]}
            with patch.object(q, "existing_windows", return_value={17}), patch.object(
                    q.subprocess, "Popen", return_value=SimpleNamespace(pid=31)) as start, patch.object(
                    q, "resize_process_window", return_value="Test") as place:
                self.assertTrue(auto.execute_workflow_item(item))
                self.assertIn("--window-position=-1400,100", start.call_args.args[0])
                self.assertIn("--window-size=1300,880", start.call_args.args[0])
                self.assertEqual(place.call_args.args, (31, 1300, 880))
                self.assertEqual(place.call_args.kwargs["exclude"], {17})
                self.assertEqual(place.call_args.kwargs["position"], (-1400, 100))

    def test_ai_bounds_override_old_size_and_failure_stops_later_click(self):
        with tempfile.TemporaryDirectory() as temp:
            program = Path(temp) / "test.exe"
            program.touch()
            auto = runner([
                {"op": "launch_ai", "app_path": str(program), "width": 640, "height": 480,
                 "window_bounds": [200, -1200, 1520, -80], "window_title": "Test"},
                {"op": "click_action", "action": "submit"},
            ])
            with patch.object(q, "existing_windows", return_value={17}), patch.object(
                    q.subprocess, "Popen", return_value=SimpleNamespace(pid=51)), patch.object(
                    q, "resize_process_window", return_value="") as place, patch.object(auto, "locate_or_click") as click:
                with self.assertRaisesRegex(RuntimeError, "没有找到"):
                    auto.run()
                self.assertEqual(place.call_args.args, (51, 1320, 1120))
                self.assertEqual(place.call_args.kwargs["position"], (200, -1200))
                self.assertEqual(place.call_args.kwargs["prior_windows"], {17})
                click.assert_not_called()

    def test_launcher_finds_new_window_with_short_timeout_without_moving_old_title_match(self):
        with patch("window_placement.DesktopWindows") as desktop, patch("window_placement.time") as timer:
            elapsed = [0.0]
            timer.monotonic.side_effect = lambda: elapsed[0]
            timer.sleep.side_effect = lambda delay: elapsed.__setitem__(0, elapsed[0] + delay)
            windows = desktop.return_value
            old = (17, "App help", 40, 2000000)
            new = (42, "App", 52, 500000)
            windows.windows.side_effect = [[old], [old, new], [old, new], [old, new]]
            windows.executable.return_value = Path("app.exe")
            windows.minimized.return_value = windows.maximized.return_value = False
            windows.place.side_effect = [(50, 50, 850, 650), (0, 0, 800, 600), (0, 0, 800, 600)]
            title = q.resize_process_window(51, 800, 600, "App", timeout=0.1, position=(0, 0),
                                            executable="launcher.exe", prior_windows={17})
            self.assertEqual(title, "App")
            self.assertEqual({c.args[0] for c in windows.place.call_args_list}, {42})
            windows.foreground.assert_called_once_with(42)

    def test_invalid_corners_do_not_start_an_app(self):
        auto = runner([])
        for bounds in ([500, 500, 10, 800], [0, 0, 30, 400], [0, 0, 800, ""], [0, 0, 800]):
            with self.subTest(bounds=bounds), patch.object(q.subprocess, "Popen") as start:
                with self.assertRaises(ValueError):
                    auto.execute_workflow_item({"op": "launch_ai", "window_bounds": bounds})
                start.assert_not_called()

    def test_no_loop_honors_outer_rounds_and_fixed_repeat(self):
        auto = runner([{"op": "repeat_start", "count": 2}, {"op": "wait"}, {"op": "repeat_end"},
                       {"op": "click_action", "action": "next"}])
        auto.settings.update(cycles=2, max_questions=1)
        events = []
        auto.execute_workflow_item = lambda item: events.append(item["op"]) or True
        auto.run()
        self.assertEqual(events, ["wait", "wait", "click_action"] * 2)

    def test_independent_question_loops_and_nested_exit(self):
        auto = runner([
            {"op": "click_action", "action": "start"},
            {"op": "loop_start"}, {"op": "if_start", "condition": "answer_missing"},
            {"op": "break_if_target_missing", "action": "save"}, {"op": "if_end"},
            {"op": "click_action", "action": "submit"}, {"op": "loop_end"},
            {"op": "click_action", "action": "confirm"},
            {"op": "loop_start"}, {"op": "click_action", "action": "choice_C"},
            {"op": "click_action", "action": "next"}, {"op": "loop_end"},
            {"op": "click_action", "action": "return_list"},
        ])
        auto.config["recognition"]["save"] = "template"
        auto.locate_template = lambda _name: None
        events = []
        auto.locate_or_click = events.append
        self.assertTrue(auto.run_workflow(1, 2))
        self.assertEqual(events, ["start", "confirm", "choice_C", "next", "choice_C", "return_list"])

    def test_handoff_before_loop_stops_all_rounds(self):
        auto = runner([{"op": "exit_flow_if_target", "condition": "missing", "action": "save"},
                       *steps("loop_start", "wait", "loop_end"), {"op": "click_action", "action": "submit"}])
        auto.settings["cycles"] = 2
        auto.config["recognition"]["save"] = "template"
        auto.locate_template = lambda _name: None
        with patch.object(auto, "locate_or_click") as click:
            self.assertIs(auto.run(), q.EXIT_FLOW)
            click.assert_not_called()

    def test_invalid_structure_fails_before_the_first_action(self):
        for ops in [(), ("loop_start", "loop_end"), ("loop_start", "wait"),
                    ("loop_end",), ("loop_start", "loop_start", "wait", "loop_end", "loop_end"),
                    ("wait", "break_if_target_missing")]:
            auto = runner(steps(*ops))
            with self.subTest(ops=ops), patch.object(auto, "execute_workflow_item") as execute:
                with self.assertRaises(RuntimeError):
                    auto.run()
                execute.assert_not_called()


class EditorTests(unittest.TestCase):
    def setUp(self):
        root = self.root = tk.Tk()
        root.attributes("-alpha", 0.0)
        root.geometry("+30000+30000")
        self.errors = []
        root.report_callback_exception = lambda *args: self.errors.append(args[1])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = [Path(folder.name) / name for name in ("profiles.json", "legacy.json")]
        save = q.save_profile_store
        store = {"test": q.normalize_config({"workflow": steps("loop_start", "wait", "loop_end")})}
        self.enterContext(patch.object(q, "load_profile_store", return_value=(store, "test")))
        self.enterContext(patch.object(q, "save_profile_store", side_effect=lambda p, a: save(p, a, *self.paths)))
        self.dialogs = self.enterContext(patch.object(q, "messagebox"))
        self.addCleanup(root.destroy)
        self.app = q.QuizAutomatorApp(root)
        self.box = self.app.workflow_listbox
        root.update()
        self.box.focus_force()
        root.update()

    def tearDown(self):
        self.assertFalse(self.errors, self.errors)
        self.dialogs.showerror.assert_not_called()

    def ops(self):
        self.root.update()
        items = self.app.config["workflow"]
        self.assertEqual(len(items), self.box.size())
        return [item["op"] for item in items]

    def button(self, label):
        left = self.box.master.master
        controls = left.grid_slaves(row=2)[0]
        next(child for child in controls.winfo_children() if child.cget("text") == label).invoke()
        self.root.update()

    def press(self, key):
        self.box.event_generate(f"<{key}>")
        self.root.update()

    def test_window_corners_pick_edit_copy_and_reload(self):
        for op in ("launch_browser", "launch_ai"):
            with self.subTest(op=op):
                self.app._add_workflow_item(op)
                frame = self.app.workflow_detail_frame

                def button_in_details(label):
                    return next(w for panel in frame.winfo_children() for w in panel.winfo_children()
                                if w.winfo_class() == "TButton" and w.cget("text") == label)

                with patch.object(self.app.picker, "pick", side_effect=lambda kind, cb:
                                  cb((-1250, 35, 1130, 810), None, None)):
                    button_in_details("框选窗口").invoke()
                item = self.app._workflow_items()[self.app._workflow_selected_index()]
                self.assertEqual(item["window_bounds"], [-1250, 35, -120, 845])
                panel = button_in_details("取点").master
                with patch.object(self.app.picker, "pick", side_effect=lambda kind, cb:
                                  cb((-1350, 60), None, None)):
                    panel.grid_slaves(row=1, column=3)[0].invoke()
                self.assertEqual(panel.grid_slaves(row=2, column=2)[0].get(), "60")
                self.assertEqual(panel.grid_slaves(row=3, column=1)[0].get(), "-1350")
                right = panel.grid_slaves(row=4, column=1)[0]
                right.delete(0, "end")
                right.insert(0, "-80")
                self.assertEqual(panel.grid_slaves(row=2, column=1)[0].get(), "-80")
                self.assertEqual(q.launch_geometry(item), (-1350, 60, 1270, 785))
                self.button("复制")
                self.button("粘贴")
                saved, active = q.load_profile_store(*self.paths)
                index = self.app._workflow_selected_index()
                self.assertEqual(saved[active]["workflow"][index]["window_bounds"], [-1350, 60, -80, 845])
                mode = next(w for panel in frame.winfo_children() for w in panel.winfo_children()
                            if w.winfo_class() == "TCombobox")
                mode.current(0)
                mode.event_generate("<<ComboboxSelected>>")
                self.root.update()
                self.assertEqual(q.launch_geometry(self.app._workflow_items()[index]), (80, 80, 1270, 785))
                self.assertEqual(q.launch_geometry(item), (-1350, 60, 1270, 785))

    def test_list_selection_buttons_and_shortcuts(self):
        y = self.box.bbox(1)[1] + 4
        for event in ("<ButtonPress-1>", "<ButtonRelease-1>"):
            self.box.event_generate(event, x=45, y=y)
        self.root.update()
        self.button("复制")
        self.button("粘贴")
        self.assertEqual(self.ops(), ["loop_start", "wait", "wait", "loop_end"])
        self.button("剪切")
        self.button("删除")
        self.assertEqual(self.ops(), ["loop_start", "loop_end"])
        self.press("Control-v")
        self.press("Control-c")
        self.press("Control-v")
        self.assertEqual(self.ops(), ["loop_start", "wait", "wait", "loop_end"])
        self.press("Control-x")
        self.press("Delete")
        self.assertEqual(self.ops(), ["loop_start", "loop_end"])
        self.press("Control-z")
        self.assertEqual(self.ops(), ["loop_start", "wait", "loop_end"])

    def test_empty_stays_empty_across_save_and_paste(self):
        self.app._draw_workflow(2)
        self.button("剪切")
        self.assertEqual(self.ops(), [])
        for path in self.paths:
            data = json.loads(path.read_text(encoding="utf-8"))
            stored = data["profiles"]["test"] if "profiles" in data else data
            self.assertEqual(q.normalize_config(stored)["workflow"], [])
        with self.assertRaisesRegex(RuntimeError, "没有操作"):
            self.app._validate()
        self.button("粘贴")
        self.assertEqual(self.ops(), ["loop_start", "wait", "loop_end"])
        self.button("删除")
        self.app._add_workflow_control("loop_start")
        self.assertEqual(self.ops(), ["loop_start", "loop_end"])

    def test_add_paste_and_move_across_both_boundaries(self):
        self.app.insert_position.set("选中行前")
        self.app._add_workflow_item("launch_browser")
        self.button("复制")
        self.app._draw_workflow(3)
        self.button("粘贴")
        self.assertEqual(self.ops(), ["launch_browser", "loop_start", "wait", "loop_end", "launch_browser"])
        self.app._draw_workflow(2)
        self.button("上移")
        self.assertEqual(self.ops()[1:4], ["wait", "loop_start", "loop_end"])
        self.button("下移")
        self.button("下移")
        self.assertEqual(self.ops()[1:4], ["loop_start", "loop_end", "wait"])
        self.app._reorder_workflow_item(3, 0)
        self.assertEqual(self.ops()[0], "wait")
        self.app.insert_position.set("流程末尾")
        self.app._add_workflow_item("launch_ai")
        self.assertEqual(self.ops()[-1], "launch_ai")

    def test_menu_callbacks_and_loop_unwrap(self):
        with patch.object(tk.Menu, "tk_popup"):
            self.app._workflow_context_menu(SimpleNamespace(y=self.box.bbox(2)[1]+4, x_root=0, y_root=0))
        menu = self.app.workflow_popup
        menu.invoke("复制")
        self.button("粘贴")
        self.assertEqual(self.ops(), ["loop_start", "wait", "loop_end"] * 2)
        self.app._unwrap_workflow_loop()
        self.assertEqual(self.ops(), ["loop_start", "wait", "loop_end", "wait"])
        self.app._draw_workflow(0)
        self.button("删除")
        self.assertEqual(self.ops(), ["wait"])
        self.app._validate()

    def test_else_copies_nested_group_and_invalid_move_preserves_it(self):
        self.app.config["workflow"] = [
            {"op": "loop_start"}, {"op": "if_start", "condition": "answer_ready"},
            {"op": "repeat_start", "count": 2}, {"op": "wait"}, {"op": "repeat_end"},
            {"op": "if_else"}, {"op": "break_if_target"}, {"op": "if_end"}, {"op": "loop_end"}]
        self.app._draw_workflow(5)
        original = copy.deepcopy(self.app.config["workflow"])
        self.button("剪切")
        self.assertEqual(self.ops(), ["loop_start", "loop_end"])
        self.app.insert_position.set("流程末尾")
        self.button("粘贴")
        self.assertEqual(self.ops(), ["loop_start", "loop_end"])
        self.app.insert_position.set("选中行后")
        self.button("粘贴")
        self.assertEqual(original, self.app.config["workflow"])
        self.assertFalse(self.app._reorder_workflow_item(6, 8))
        self.assertEqual(original, self.app.config["workflow"])

    def test_add_controls_is_atomic_and_paste_is_independent(self):
        self.app._draw_workflow(0)
        with patch.object(q.simpledialog, "askinteger", return_value=2):
            self.app._add_workflow_control("repeat_start")
        self.assertEqual(self.ops(), ["loop_start", "repeat_start", "repeat_end", "wait", "loop_end"])
        self.button("复制")
        self.button("粘贴")
        self.app._set_workflow_field(3, "count", 4)
        self.assertEqual(self.app.config["workflow"][1]["count"], 2)
        self.app._undo_workflow()
        self.app._undo_workflow()
        self.assertEqual(self.ops(), ["loop_start", "wait", "loop_end"])

    def test_check_does_not_execute_configured_click(self):
        self.app.config["workflow"] = [{"op": "click_point", "point": [100, 80]}]
        with patch.object(q, "click_screen") as click, patch.object(q.QuizAutomator, "run") as run:
            self.app.check_button.invoke()
            self.root.after(450, self.root.quit)
            self.root.mainloop()
            self.assertIn("流程配置检查通过", self.app.log_box.get("1.0", "end"))
            run.assert_not_called()
            click.assert_not_called()

    def test_missing_prerequisites_are_checked_per_branch(self):
        self.app.config["workflow"] = [{"op": "click_answer"}]
        with self.assertRaisesRegex(ValueError, "读取答案 OCR"):
            self.app._validate()
        self.app.config["regions"]["question"] = [0, 0, 30, 60]
        self.app.config["workflow"] = [
            {"op": "if_start", "condition": "answer_ready"},
            *steps("capture_question", "if_else", "paste_question", "if_end"),
        ]
        with self.assertRaisesRegex(ValueError, "截取题目"):
            self.app._validate()

    def test_preflight_rejects_unreadable_and_uniform_samples(self):
        path = self.paths[0].with_name("sample.png")
        self.app.config["workflow"] = [{"op": "click_action", "action": "choice_C"}]
        self.app.config["recognition"]["choice_C"] = "template"
        self.app.config["templates"]["choice_C"] = str(path)
        path.write_bytes(b"not a picture")
        with self.assertRaisesRegex(ValueError, "无法读取"):
            self.app._validate()
        Image.new("RGB", (12, 12), "white").save(path)
        with self.assertRaisesRegex(ValueError, "纯色"):
            self.app._validate()

    def test_url_is_current_before_focus_leaves_field(self):
        self.app._add_workflow_item("launch_browser")
        with self.assertRaisesRegex(ValueError, "第 2 行"):
            self.app._validate()
        entry = self.app.workflow_detail_frame.grid_slaves(row=1, column=1)[0]
        entry.insert("end", "example.test")
        self.button("复制")
        self.assertEqual(self.app.workflow_block_clipboard[0]["url"], "https://example.test")
