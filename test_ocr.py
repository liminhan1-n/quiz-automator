import copy
import json
import threading
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from quiz_automator import (
    ANSWER_FORMAT_INSTRUCTION,
    BREAK_LOOP,
    DEFAULT_CONFIG,
    EXIT_FLOW,
    QuizAutomator,
    _template_fields,
    hidden_subprocess_options,
    load_profile_store,
    normalize_config,
    parse_workflow_blocks,
    save_profile_store,
)
from profile_packages import export_profile_package, import_profile_package, unique_profile_name


class AnswerParsingTests(unittest.TestCase):
    def test_common_single_and_multiple_answer_formats(self):
        samples = {
            "答案：B": "B",
            "答案：ACD": "ACD",
            "答案：A、C、D": "ACD",
            "答案：A. C. D": "ACD",
            "答 案 ： A. C. D\n解 析 ： 民 族 资 产 阶 级\n所 虻 ACDO": "ACD",
            "答案：E": "E",
            "答案：F": "F",
            "答案：A. C. E. F": "ACEF",
            "答案：B、F": "BF",
            "答案为 A C D": "ACD",
            "Answer: AC": "AC",
            "答案：\nAC": "AC",
        }
        for text, expected in samples.items():
            with self.subTest(text=text):
                self.assertEqual(QuizAutomator.parse_answer(text), expected)

    def test_windows_ocr_punctuation_misreads(self):
        samples = (
            "答 案 ℃",
            "答 案 ． C",
            "答 案 · C",
            "答 案 ， C",
            "答案 :C",
        )
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(QuizAutomator.parse_answer(text), "C")

    def test_latest_incomplete_or_invalid_answer_is_not_replaced(self):
        self.assertIsNone(QuizAutomator.parse_answer("答案：B\n答案："))
        self.assertIsNone(QuizAutomator.parse_answer("答案：A、G"))
        self.assertIsNone(QuizAutomator.parse_answer("答案：A. G"))
        self.assertIsNone(QuizAutomator.parse_answer("答案：A、G"))
        self.assertIsNone(QuizAutomator.parse_answer("答案：B1"))

    def test_answer_explanation_does_not_become_an_option(self):
        self.assertEqual(QuizAutomator.parse_answer("答案：A 解析：选择 A"), "A")
        self.assertIsNone(QuizAutomator.parse_answer("选项 A、B 都正确"))

    def test_numeric_option_content_after_period_is_not_an_extra_choice(self):
        samples = {
            "答 案 ： C. 15 个": "C",
            "答 案 ： c. 15 个 《 中 共 ** 中 央 关 于 制 定 国 民 经 济 和 社 会 发 展 第 十 五 个 五 年 规 划 的 建 议 》 全 文 共 分 为 15 个 部 分 。 需 要 我 帮 你 忄 里 十 五 五 规 划 建 议 的 整 体 框 架 吗 ？ 凸 0 0 ）": "C",
            "答案：C.15个": "C",
            "答案：C．15个": "C",
            "答案：C. 8个": "C",
            "答案：C. 80个": "C",
            "答案：A. C. 15个": "AC",
            "答案：A. C. D": "ACD",
        }
        for text, expected in samples.items():
            with self.subTest(text=text):
                self.assertEqual(QuizAutomator.parse_answer(text), expected)

    def test_custom_answer_letters_are_enabled_only_when_configured(self):
        text = "答案：A、G"
        self.assertIsNone(QuizAutomator.parse_answer(text))
        self.assertEqual(QuizAutomator.parse_answer(text, choices="ABCDEFG"), "AG")


class OCRPreprocessingTests(unittest.TestCase):
    def test_preprocessing_returns_original_enhanced_and_thresholded_images(self):
        image = Image.new("RGB", (160, 50), "white")
        variants = QuizAutomator._ocr_image_variants(image)
        self.assertEqual([name for name, _image in variants], ["原图", "灰度增强放大", "自适应二值化"])
        self.assertEqual(variants[0][1].size, image.size)
        self.assertGreater(variants[1][1].width, image.width)
        self.assertEqual(variants[1][1].size, variants[2][1].size)

    def test_preprocessing_selects_most_options_then_frequency_then_first_result(self):
        cases = (
            (("答案：A、B", "答案：A", "答案：A"), "AB"),
            (("答案：A", "答案：B", "答案：A"), "A"),
            (("答案：BC", "答案：AB", "答案：AB"), "AB"),
            (("答案：BC", "答案：AB", "答案：DE"), "BC"),
            (("答案：A", "答案：B", "答案：C"), "A"),
            (("答案：F", "答案：A. E. F", ""), "AEF"),
            (("", "答 案 ： C. 15 个", "答 案 ： C. 15 个"), "C"),
            (("答案：ABCDEF", "答案：A", "答案：A、G"), "ABCDEF"),
            (("答案：CD", "答案：BA", "答案：AB"), "BA"),
            (("", "答案：", "答案：G"), None),
        )
        for results, expected in cases:
            with self.subTest(results=results):
                config = copy.deepcopy(DEFAULT_CONFIG)
                config["regions"]["response"] = [0, 0, 10, 10]
                automator = QuizAutomator(config, threading.Event(), lambda _message: None)
                automator.check_ocr_ready = lambda: []
                responses = iter(results)
                automator._windows_ocr = lambda _image, with_layout=False, timeout=12: next(responses)

                with patch("quiz_automator.ImageGrab.grab", return_value=Image.new("RGB", (10, 10), "white")):
                    text = automator.read_response()

                self.assertEqual(QuizAutomator.parse_answer(text), expected)

    def test_missing_answer_character_is_retried_from_localized_answer_line(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["regions"]["response"] = [0, 0, 100, 100]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.check_ocr_ready = lambda: []
        responses = iter((
            {
                "text": "答 案 ：",
                "lines": [{"text": "答 案 ：", "x": 20, "y": 30, "width": 42, "height": 18}],
            },
            "答 案 ：",
            "答 案 ：",
            "答 案 ： D",
            "答案：D",
            "答案：D",
        ))
        automator._windows_ocr = lambda _image, with_layout=False, timeout=12: next(responses)

        with patch("quiz_automator.ImageGrab.grab", return_value=Image.new("RGB", (100, 100), "white")):
            text = automator.read_response()

        self.assertEqual(QuizAutomator.parse_answer(text), "D")
        self.assertEqual(
            [item["answer"] for item in automator.last_ocr_diagnostics[-3:]],
            ["D", "D", "D"],
        )


class QuizFlowTests(unittest.TestCase):
    def test_windows_ocr_subprocesses_are_created_hidden(self):
        class StartupInfo:
            def __init__(self):
                self.dwFlags = 0
                self.wShowWindow = -1

        with patch("quiz_automator.sys.platform", "win32"), \
             patch("quiz_automator.subprocess.STARTUPINFO", StartupInfo, create=True), \
             patch("quiz_automator.subprocess.STARTF_USESHOWWINDOW", 2, create=True), \
             patch("quiz_automator.subprocess.SW_HIDE", 0, create=True), \
             patch("quiz_automator.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True):
            options = hidden_subprocess_options()

        self.assertEqual(options["creationflags"], 0x08000000)
        self.assertEqual(options["startupinfo"].dwFlags & 2, 2)
        self.assertEqual(options["startupinfo"].wShowWindow, 0)

    def test_break_if_target_propagates_through_nested_blocks_then_finishes_cycle(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["workflow"] = [
            {"op": "loop_start"},
            {"op": "if_start", "condition": "answer_missing"},
            {"op": "repeat_start", "count": 3},
            {"op": "break_if_target", "target_kind": "builtin", "action": "save"},
            {"op": "wait", "seconds": 0},
            {"op": "repeat_end"},
            {"op": "if_else"},
            {"op": "click_action", "action": "next"},
            {"op": "if_end"},
            {"op": "loop_end"},
            {"op": "click_action", "action": "save"},
        ]
        config["settings"]["action_delay"] = 0
        config["recognition"]["save"] = "template"
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.current_answer = "A"
        automator.is_last_question = lambda: False
        automator.locate_template = lambda _action: (20, 30, 0.99)
        automator.wait = lambda _seconds: False
        events = []
        automator.locate_or_click = events.append

        self.assertTrue(automator.run_workflow(1, 4))
        self.assertEqual(events, ["save"])

    def test_break_if_target_continues_when_target_is_missing(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["recognition"]["save"] = "template"
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.locate_template = lambda _action: None

        self.assertTrue(automator.execute_workflow_item({
            "op": "break_if_target", "target_kind": "builtin", "action": "save",
        }))

    def test_break_if_target_returns_loop_signal_when_target_is_visible(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["recognition"]["save"] = "template"
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.locate_template = lambda _action: (20, 30, 0.99)

        result = automator.execute_workflow_item({
            "op": "break_if_target", "target_kind": "builtin", "action": "save",
        })

        self.assertIs(result, BREAK_LOOP)

    def test_break_if_target_missing_exits_loop_only_when_sample_is_missing(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["recognition"]["save"] = "template"
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.locate_template = lambda _action: None

        result = automator.execute_workflow_item({
            "op": "break_if_target_missing", "target_kind": "builtin", "action": "save",
        })

        self.assertIs(result, BREAK_LOOP)

    def test_manual_handoff_exit_propagates_without_running_submission(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["workflow"] = [
            {"op": "loop_start"},
            {"op": "exit_flow_if_target", "target_kind": "builtin", "action": "save", "condition": "visible"},
            {"op": "loop_end"},
            {"op": "click_action", "action": "submit"},
        ]
        config["recognition"]["save"] = "template"
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.locate_template = lambda _action: (30, 40, 0.99)
        events = []
        automator.locate_or_click = events.append

        result = automator.run_workflow(1, 5)

        self.assertIs(result, EXIT_FLOW)
        self.assertIn("人工接管", automator.manual_handoff_reason)
        self.assertEqual(events, [])

    def test_exit_flow_if_target_handles_missing_target_condition(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["recognition"]["save"] = "template"
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.locate_template = lambda _action: None

        result = automator.execute_workflow_item({
            "op": "exit_flow_if_target", "target_kind": "builtin", "action": "save", "condition": "missing",
        })

        self.assertIs(result, EXIT_FLOW)
        self.assertIn("未识别到", automator.manual_handoff_reason)

    def test_launch_browser_uses_configured_url_and_window_size(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        with tempfile.TemporaryDirectory() as directory:
            browser = Path(directory) / "browser.exe"
            browser.touch()
            with patch("quiz_automator.subprocess.Popen") as launch:
                self.assertTrue(automator.execute_workflow_item({
                    "op": "launch_browser", "browser_path": str(browser),
                    "url": "https://example.test", "width": 1440, "height": 960,
                }))

        args = launch.call_args.args[0]
        self.assertIn("--window-size=1440,960", args)
        self.assertEqual(args[-1], "https://example.test")

    def test_launch_ai_starts_app_and_resizes_its_window(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / "assistant.exe"
            app.touch()
            with patch("quiz_automator.subprocess.Popen") as launch, patch(
                "quiz_automator.resize_process_window", return_value="AI Assistant"
            ) as resize:
                self.assertTrue(automator.execute_workflow_item({
                    "op": "launch_ai", "app_path": str(app), "width": 1360, "height": 820,
                    "window_title": "AI", "window_timeout": 10,
                }))

        resize.assert_called_once_with(launch.return_value.pid, 1360, 820,
                                       title_contains="AI", timeout=10.0, stop_event=automator.stop_event)

    def test_answer_format_block_clicks_ai_input_and_sends_configured_prompt(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"]["action_delay"] = 0
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        events = []
        automator.locate_or_click = lambda action: events.append(("click", action))
        automator.wait = lambda seconds: events.append(("wait", seconds)) or False
        instruction = "每次回答格式：答案：A、B、D"

        with patch("quiz_automator.copy_text_to_clipboard", side_effect=lambda text: events.append(("copy", text))), \
             patch("quiz_automator.pyautogui.hotkey", side_effect=lambda *keys: events.append(("hotkey", keys))), \
             patch("quiz_automator.pyautogui.press", side_effect=lambda key: events.append(("press", key))):
            self.assertTrue(automator.execute_workflow_item({"op": "send_answer_format", "instruction": instruction}))

        self.assertEqual(events[:4], [
            ("click", "yuanbao_input"), ("copy", instruction), ("hotkey", ("ctrl", "v")), ("wait", 0.2),
        ])
        self.assertIn(("press", "enter"), events)
        self.assertEqual(ANSWER_FORMAT_INSTRUCTION.splitlines()[-1], "单选题：答案：A")

    def test_recognition_settings_can_be_overridden_per_action_or_custom_target(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["recognition_settings"]["answer_ocr"] = {
            "timeout": 41, "poll_interval": 0.7,
        }
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        self.assertEqual(automator._recognition_settings(action="answer_ocr"), {
            "timeout": 41.0,
            "poll_interval": 0.7,
            "match_threshold": DEFAULT_CONFIG["settings"]["match_threshold"],
        })
        target_settings = {"settings": {"timeout": 12, "poll_interval": 0.2, "match_threshold": 0.97}}
        self.assertEqual(automator._recognition_settings(target=target_settings), {
            "timeout": 12.0, "poll_interval": 0.2, "match_threshold": 0.97,
        })

    def test_condition_uses_true_or_else_branch(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["workflow"] = [
            {"op": "loop_start"},
            {"op": "if_start", "condition": "answer_ready"},
            {"op": "click_action", "action": "choice_A"},
            {"op": "if_else"},
            {"op": "click_action", "action": "next"},
            {"op": "if_end"},
            {"op": "loop_end"},
            {"op": "click_action", "action": "save"},
        ]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.current_answer = None
        automator.is_last_question = lambda: False
        events = []
        automator.execute_workflow_item = lambda item: events.append(item.get("action")) or True
        automator.wait = lambda _seconds: False

        self.assertTrue(automator.run_workflow(1, 2))
        self.assertEqual(events, ["next", "save"])

    def test_fixed_repeat_executes_exactly_configured_count(self):
        blocks = parse_workflow_blocks([
            {"op": "repeat_start", "count": 3},
            {"op": "wait", "seconds": 0},
            {"op": "repeat_end"},
        ])
        automator = QuizAutomator(copy.deepcopy(DEFAULT_CONFIG), threading.Event(), lambda _message: None)
        events = []
        automator.execute_workflow_item = lambda item: events.append(item["op"]) or True

        self.assertTrue(automator._execute_workflow_blocks(blocks))
        self.assertEqual(events, ["wait", "wait", "wait"])

    def test_unclosed_conditional_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "条件结束"):
            parse_workflow_blocks([{"op": "if_start", "condition": "answer_ready"}])

    def test_answer_click_supports_e_and_f(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        actions = []
        automator.locate_or_click = actions.append

        self.assertTrue(automator.click_answer("EF"))
        self.assertEqual(actions, ["choice_E", "choice_F"])

    def test_submission_clicks_confirm_after_submit(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"]["action_delay"] = 0
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        actions = []
        automator.locate_or_click = actions.append
        automator.wait = lambda _seconds: False

        self.assertTrue(automator.finish_cycle())
        self.assertEqual(actions, ["save", "submit", "confirm", "return_list"])

    def test_disabled_finish_steps_are_skipped_individually(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["steps"].update({"save": False, "confirm": False})
        config["settings"]["action_delay"] = 0
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        actions = []
        automator.locate_or_click = actions.append
        automator.wait = lambda _seconds: False

        self.assertTrue(automator.finish_cycle())
        self.assertEqual(actions, ["submit", "return_list"])

    def test_disabled_capture_skips_answer_pipeline(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["steps"].update({"capture_question": False, "next": False})
        config["settings"]["action_delay"] = 0
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.question_image = lambda *_args: self.fail("question capture should be disabled")
        automator.ask_yuanbao = lambda *_args: self.fail("answer pipeline should be skipped")
        actions = []
        automator.locate_or_click = actions.append
        automator.wait = lambda _seconds: False

        self.assertTrue(automator.solve_question(1, 1, "测试", click_next=False))
        self.assertEqual(actions, [])

    def test_disabled_next_step_does_not_click_next(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["steps"]["next"] = False
        config["settings"]["action_delay"] = 0
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.question_image = lambda *_args: (Image.new("RGB", (2, 2)), "test.png")
        automator.ask_yuanbao = lambda _image: "A"
        automator.click_answer = lambda _answer: True
        automator.is_last_question = lambda: False
        actions = []
        automator.locate_or_click = actions.append
        automator.wait = lambda _seconds: False

        self.assertTrue(automator.solve_question(1, 1, "测试", click_next=True))
        self.assertEqual(actions, [])

    def test_current_question_start_skips_start_button(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"].update({"cycles": 1, "max_questions": 4, "action_delay": 0, "start_mode": "current_question"})
        config["workflow"] = [
            {"op": "click_action", "action": "start"},
            {"op": "loop_start"},
            {"op": "click_action", "action": "next"},
            {"op": "loop_end"},
            {"op": "click_action", "action": "save"},
            {"op": "click_action", "action": "submit"},
            {"op": "click_action", "action": "confirm"},
            {"op": "click_action", "action": "return_list"},
        ]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        actions = []
        automator.locate_or_click = actions.append
        automator.wait = lambda _seconds: False
        automator.is_last_question = lambda: False

        automator.run()
        self.assertEqual(actions, ["next", "next", "next", "save", "submit", "confirm", "return_list"])

    def test_workflow_answers_final_page_before_saving_and_submitting(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"]["action_delay"] = 0
        config["workflow"] = [
            {"op": "loop_start"},
            {"op": "click_answer"},
            {"op": "click_action", "action": "next"},
            {"op": "loop_end"},
            {"op": "click_action", "action": "save"},
            {"op": "click_action", "action": "submit"},
            {"op": "click_action", "action": "confirm"},
            {"op": "click_action", "action": "return_list"},
        ]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        page = [1]
        events = []
        automator.wait = lambda _seconds: False

        def last_page():
            return page[0] == 2

        def execute(item):
            if item["op"] == "click_answer":
                events.append(f"answer_{page[0]}")
            else:
                action = item["action"]
                events.append(action)
                if action == "next":
                    page[0] += 1
            return True

        automator.is_last_question = last_page
        automator.execute_workflow_item = execute

        self.assertTrue(automator.run_workflow(1, 5))
        self.assertEqual(
            events,
            ["answer_1", "next", "answer_2", "save", "submit", "confirm", "return_list"],
        )

    def test_legacy_step_switches_are_converted_to_their_original_order(self):
        legacy = {"steps": {
            "start": False, "capture_question": True, "yuanbao_input": False,
            "yuanbao_send": True, "answer_ocr": True, "answer_click": False,
            "next": True, "save": True, "submit": False, "confirm": True, "return_list": True,
        }}
        config = normalize_config(legacy)
        self.assertEqual(config["workflow"], [
            {"op": "loop_start"}, {"op": "capture_question"}, {"op": "send_yuanbao"},
            {"op": "ocr_answer"}, {"op": "click_action", "action": "next"},
            {"op": "loop_end"}, {"op": "click_action", "action": "save"},
            {"op": "click_action", "action": "confirm"}, {"op": "click_action", "action": "return_list"},
        ])

    def test_legacy_without_next_processes_current_question_once(self):
        config = normalize_config({"steps": {"next": False}})
        _, blocks = QuizAutomator(config, threading.Event(), lambda _message: None)._workflow_plan()
        questions = next(block for block in blocks if block["type"] == "questions")
        self.assertEqual(questions["body"][-1]["item"], {"op": "click_answer"})
        self.assertNotIn({"op": "click_action", "action": "next"}, config["workflow"])

    def test_missing_ocr_answer_is_available_for_condition_branch(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.read_response = lambda deadline=None: "暂时没有识别到答案"
        self.assertTrue(automator.execute_workflow_item({"op": "ocr_answer"}))
        self.assertIsNone(automator.current_answer)
        with self.assertRaisesRegex(RuntimeError, "尚未获取答案"):
            automator.execute_workflow_item({"op": "click_answer"})

    def test_answer_retry_keeps_original_reply_baseline(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator._response_baseline = "旧答案：B"
        automator.wait_for_new_answer = lambda _baseline: (_ for _ in ()).throw(TimeoutError("等回复"))

        self.assertTrue(automator.execute_workflow_item({"op": "ocr_answer"}))
        self.assertIsNone(automator.current_answer)
        self.assertEqual(automator._response_baseline, "旧答案：B")

        automator.wait_for_new_answer = lambda _baseline: "A"
        self.assertTrue(automator.execute_workflow_item({"op": "ocr_answer"}))
        self.assertEqual(automator.current_answer, "A")
        self.assertIsNone(automator._response_baseline)

    def test_missing_answer_guard_blocks_next_and_submission(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator._workflow_requires_answer = True
        for action in ("next", "save", "submit"):
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, "没有识别到答案"):
                automator.execute_workflow_item({"op": "click_action", "action": action})

    def test_workflow_executes_blocks_in_configured_order_and_repeats_loop(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"].update({"cycles": 1, "max_questions": 2, "action_delay": 0})
        config["workflow"] = [
            {"op": "wait", "seconds": 0},
            {"op": "loop_start"},
            {"op": "click_action", "action": "start"},
            {"op": "click_action", "action": "next"},
            {"op": "loop_end"},
            {"op": "click_action", "action": "save"},
        ]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        events = []
        automator.execute_workflow_item = lambda item: events.append(item.get("action", item["op"])) or True
        automator.is_last_question = lambda: False
        automator.wait = lambda _seconds: False

        automator.run()

        self.assertEqual(events, ["wait", "start", "next", "start", "save"])

    def test_scroll_block_moves_pointer_and_scrolls_configured_amount(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        events = []
        with patch("quiz_automator.move_mouse_screen", side_effect=lambda *args: events.append(("move", args))), patch(
            "quiz_automator.pyautogui.scroll", side_effect=lambda amount: events.append(("scroll", amount))
        ):
            self.assertTrue(automator.execute_workflow_item({"op": "scroll", "point": [400, 500], "amount": -6}))
        self.assertEqual(events, [("move", (400, 500)), ("scroll", -6)])

    def test_drag_block_moves_between_points_and_releases_button(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"]["action_delay"] = 0
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        events = []
        with patch("quiz_automator.move_mouse_screen", side_effect=lambda *args: events.append(("move", args))), patch(
            "quiz_automator.set_mouse_button", side_effect=lambda button, pressed: events.append(("button", button, pressed))
        ), patch("quiz_automator.time.sleep"):
            self.assertTrue(automator.execute_workflow_item({
                "op": "drag", "start": [10, 20], "end": [30, 40], "duration": 0, "button": "right",
            }))
        self.assertEqual(events, [
            ("move", (10, 20)), ("button", "right", True),
            ("move", (30, 40)), ("button", "right", False),
        ])

    def test_drag_releases_button_when_pointer_move_fails(self):
        events = []

        def move(*_point):
            events.append("move")
            if events.count("move") == 2:
                raise RuntimeError("pointer failed")

        with patch("quiz_automator.move_mouse_screen", side_effect=move), patch(
            "quiz_automator.set_mouse_button", side_effect=lambda button, pressed: events.append((button, pressed))
        ):
            with self.assertRaisesRegex(RuntimeError, "pointer failed"):
                from quiz_automator import drag_screen
                drag_screen([0, 0], [5, 5], duration=0, button="left")
        self.assertEqual(events[-1], ("left", False))

    def test_drag_releases_button_when_stopped(self):
        stop_event = threading.Event()
        stop_event.set()
        events = []
        with patch("quiz_automator.move_mouse_screen", side_effect=lambda *args: events.append(("move", args))), patch(
            "quiz_automator.set_mouse_button", side_effect=lambda button, pressed: events.append(("button", button, pressed))
        ):
            from quiz_automator import drag_screen
            self.assertFalse(drag_screen([0, 0], [5, 5], duration=1, stop_event=stop_event))
        self.assertEqual(events[-1], ("button", "left", False))

    def test_click_answer_supports_configured_custom_option(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["custom_targets"] = [{
            "id": "custom_g", "name": "选项 G", "kind": "option", "code": "G",
            "mode": "coordinate", "point": [700, 800],
        }]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        calls = []
        with patch("quiz_automator.click_screen", side_effect=lambda *args, **kwargs: calls.append((args, kwargs))):
            self.assertTrue(automator.click_answer("G"))
        self.assertEqual(calls, [((700, 800), {"button": "left", "clicks": 1})])

    def test_configured_custom_letter_is_used_by_answer_parser(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["custom_targets"] = [{
            "id": "custom_h", "name": "选项 H", "kind": "option", "code": "H",
            "mode": "coordinate", "point": [700, 800],
        }]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        self.assertEqual(automator.extract_answers("答案：A、H", choices=automator.configured_choices())[-1], "AH")

    def test_custom_visual_condition_checks_named_sample(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["custom_targets"] = [{
            "id": "custom_submit", "name": "新式提交", "kind": "button", "mode": "template",
            "template": "submit.png",
        }]
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        with patch.object(automator, "locate_custom_target", return_value=(10, 20, 0.95)):
            self.assertTrue(automator._workflow_condition({
                "condition": "custom_visible", "target_id": "custom_submit",
            }))

    def test_click_point_can_locate_a_full_screen_image_sample(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        events = []
        with patch.object(automator, "locate_image_templates", return_value=[(500, 600, 0.97)]), patch(
            "quiz_automator.click_screen", side_effect=lambda *args, **kwargs: events.append((args, kwargs))
        ):
            self.assertTrue(automator.execute_workflow_item({
                "op": "click_point", "target": {"mode": "template", "template": "sample.png"},
                "button": "right", "clicks": 2,
            }))
        self.assertEqual(events, [((500, 600), {"button": "right", "clicks": 2})])

    def test_drag_can_resolve_each_endpoint_from_a_sample(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        matches = iter(((100, 200, 0.96), (800, 900, 0.95)))
        with patch.object(automator, "locate_image_templates", side_effect=lambda *_args: [next(matches)]), patch(
            "quiz_automator.drag_screen", return_value=True
        ) as drag:
            self.assertTrue(automator.execute_workflow_item({
                "op": "drag",
                "start_target": {"mode": "template", "template": "start.png"},
                "end_target": {"mode": "template", "template": "end.png"},
                "duration": 0.4,
            }))
        drag.assert_called_once_with((100, 200), (800, 900), 0.4, "left", automator.stop_event)

    def test_template_instances_are_sorted_by_x_then_y_and_can_all_be_clicked(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"]["action_delay"] = 0
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        rng = np.random.default_rng(913)
        sample = rng.integers(0, 256, size=(9, 11), dtype=np.uint8)
        screen = np.full((75, 95), 245, dtype=np.uint8)
        screen[10:19, 10:21] = sample
        screen[30:39, 10:21] = sample
        screen[10:19, 35:46] = sample
        with tempfile.TemporaryDirectory() as directory:
            sample_path = Path(directory) / "sample.png"
            Image.fromarray(sample).save(sample_path)
            with patch("quiz_automator.ImageGrab.grab", return_value=Image.fromarray(np.repeat(screen[:, :, None], 3, axis=2))), \
                 patch("quiz_automator.virtual_screen_origin", return_value=(-100, -50)):
                matches = automator.locate_image_templates(str(sample_path))
            self.assertEqual([(x, y) for x, y, _score in matches], [(-85, -36), (-85, -16), (-60, -36)])

            clicks = []
            with patch.object(automator, "locate_image_templates", return_value=matches), patch(
                "quiz_automator.click_screen", side_effect=lambda x, y, **kwargs: clicks.append((x, y))
            ):
                self.assertTrue(automator.execute_workflow_item({
                    "op": "click_point",
                    "target": {"mode": "template", "template": str(sample_path), "match_mode": "all"},
                }))
            self.assertEqual(clicks, [(-85, -36), (-85, -16), (-60, -36)])

    def test_space_key_monitor_stops_the_active_workflow(self):
        from quiz_automator import QuizAutomatorApp

        class ActiveWorker:
            def is_alive(self):
                return True

        app = QuizAutomatorApp.__new__(QuizAutomatorApp)
        app.worker = ActiveWorker()
        app.stop_event = threading.Event()
        messages = []
        app._report = messages.append
        with patch("quiz_automator.space_key_pressed", return_value=True):
            app._watch_space_to_stop()
        self.assertTrue(app.stop_event.is_set())
        self.assertEqual(messages, ["检测到空格键，正在停止流程…"])

    def test_save_detection_marks_last_question_even_if_next_is_visible(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        with tempfile.TemporaryDirectory() as directory:
            save_sample = Path(directory) / "save.png"
            next_sample = Path(directory) / "next.png"
            save_sample.touch()
            config["templates"]["save"] = str(save_sample)
            config["templates"]["next"] = str(next_sample)
            calls = []
            automator.locate_template = lambda name: calls.append(name) or (1, 2, 0.99)

            self.assertTrue(automator.is_last_question())
            self.assertEqual(calls, ["save"])

    def test_save_appearing_after_answer_skips_next(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.question_image = lambda _cycle, _number, _stage: (Image.new("RGB", (4, 4)), "test.png")
        automator.ask_yuanbao = lambda _image: "A"
        automator.wait = lambda _seconds: False
        actions = []
        automator.locate_or_click = actions.append
        automator.is_last_question = lambda: True

        result = automator.solve_question(1, 10, "答题", click_next=True)

        self.assertEqual(result, "last")
        self.assertEqual(actions, ["choice_A"])

    def test_same_answer_is_accepted_when_reply_text_updates(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["settings"]["response_timeout"] = 2
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        responses = iter((
            "答案：C",
            "答案：C",
            "答案：C\n解析：这是新一题的回复",
            "答案：C\n解析：这是新一题的回复",
        ))
        automator.read_response = lambda deadline=None: next(responses)
        automator.wait = lambda _seconds: False
        automator.locate_or_click = lambda _name: None

        with patch("quiz_automator.copy_image_to_clipboard"), patch("quiz_automator.pyautogui.hotkey"):
            self.assertEqual(automator.ask_yuanbao(Image.new("RGB", (4, 4))), "C")

    def test_largest_ocr_candidate_continues_through_answer_wait_and_click(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["regions"]["response"] = [0, 0, 10, 10]
        config["settings"]["response_timeout"] = 2
        automator = QuizAutomator(config, threading.Event(), lambda _message: None)
        automator.check_ocr_ready = lambda: []
        responses = iter((
            "答案：D", "答案：D", "答案：D",
            "答案：A", "答案：A、B", "答案：A",
            "答案：A", "答案：A、B", "答案：A",
        ))
        automator._windows_ocr = lambda _image, with_layout=False, timeout=12: next(responses)
        automator.wait = lambda _seconds: False
        actions = []
        automator.locate_or_click = actions.append
        image = Image.new("RGB", (10, 10), "white")

        with patch("quiz_automator.copy_image_to_clipboard"), patch("quiz_automator.pyautogui.hotkey"), patch(
            "quiz_automator.ImageGrab.grab", return_value=image
        ):
            answer = automator.ask_yuanbao(image)

        self.assertEqual(answer, "AB")
        self.assertTrue(automator.click_answer(answer))
        self.assertEqual(actions, ["yuanbao_input", "yuanbao_send", "choice_A", "choice_B"])


class ProfilePackageTests(unittest.TestCase):
    def test_package_round_trip_installs_referenced_samples_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample_a = root / "templates" / "方案甲" / "按钮.png"
            sample_b = root / "templates" / "方案甲" / "拖动终点.png"
            sample_a.parent.mkdir(parents=True)
            sample_a.write_bytes(b"button-template")
            sample_b.write_bytes(b"drag-end-template")
            config = copy.deepcopy(DEFAULT_CONFIG)
            config["templates"]["start"] = str(sample_a)
            config["custom_targets"] = [{
                "id": "drag_end", "name": "终点", "kind": "button", "mode": "template",
                "template": str(sample_b),
            }]
            config["workflow"] = [
                {"op": "loop_start"},
                {"op": "click_point", "target": {"mode": "template", "template": str(sample_a)}},
                {"op": "loop_end"},
            ]
            package = root / "分享包.zip"

            export_profile_package("方案甲", config, root, package)
            imported_name, imported, installed_dir = import_profile_package(package, root)

            self.assertEqual(imported_name, "方案甲")
            imported_refs = [Path(owner[key]) for owner, key in _template_fields(imported) if owner[key]]
            self.assertEqual(len(imported_refs), 3)
            self.assertTrue(all(path.is_file() for path in imported_refs))
            self.assertTrue(all(path.is_relative_to(root / "templates" / "shared") for path in imported_refs))
            self.assertEqual(Path(imported["templates"]["start"]).read_bytes(), b"button-template")
            self.assertEqual(Path(imported["custom_targets"][0]["template"]).read_bytes(), b"drag-end-template")
            self.assertTrue(installed_dir.is_dir())
            self.assertEqual(imported["workflow"][1]["op"], "click_point")
            self.assertEqual(
                Path(imported["workflow"][1]["target"]["template"]).read_bytes(), b"button-template"
            )

    def test_package_rejects_traversal_paths_before_installing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "unsafe.zip"
            config = copy.deepcopy(DEFAULT_CONFIG)
            config["templates"]["start"] = "samples/../../outside.png"
            manifest = {
                "format": "quiz-automator-profile", "version": 1,
                "profile_name": "恶意方案", "config": config,
                "samples": [{"path": "samples/../../outside.png", "size": 1, "sha256": "0" * 64}],
            }
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("manifest.json", json.dumps(manifest))
                archive.writestr("samples/../../outside.png", b"x")

            with self.assertRaisesRegex(ValueError, "不安全路径"):
                import_profile_package(package, root)
            self.assertFalse((root / "outside.png").exists())

    def test_package_detects_sample_tampering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / "templates" / "sample.png"
            sample.parent.mkdir(parents=True)
            sample.write_bytes(b"original")
            config = copy.deepcopy(DEFAULT_CONFIG)
            config["templates"]["start"] = str(sample)
            package = root / "share.zip"
            export_profile_package("sample", config, root, package)

            rewritten = root / "tampered.zip"
            with zipfile.ZipFile(package, "r") as source, zipfile.ZipFile(rewritten, "w") as target:
                for info in source.infolist():
                    content = source.read(info.filename)
                    if info.filename.startswith("samples/"):
                        content = b"tampered"
                    target.writestr(info.filename, content)

            with self.assertRaisesRegex(ValueError, "校验失败"):
                import_profile_package(rewritten, root)

    def test_imported_duplicate_profile_gets_a_non_conflicting_name(self):
        self.assertEqual(unique_profile_name("我的方案", {"我的方案"}), "我的方案（导入）")
        self.assertEqual(
            unique_profile_name("我的方案", {"我的方案", "我的方案（导入）"}),
            "我的方案（导入 2）",
        )


class ProfileStoreTests(unittest.TestCase):
    def test_legacy_config_is_imported_as_a_switchable_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profiles_path = root / "profiles.json"
            legacy_path = root / "quiz_automator.json"
            legacy = copy.deepcopy(DEFAULT_CONFIG)
            legacy["regions"]["question"] = [11, 22, 33, 44]
            legacy["settings"]["max_questions"] = 17
            legacy_path.write_text(json.dumps(legacy), encoding="utf-8")

            profiles, active = load_profile_store(profiles_path, legacy_path)

            self.assertEqual(active, "旧版配置")
            self.assertEqual(profiles[active]["regions"]["question"], [11, 22, 33, 44])
            self.assertEqual(profiles[active]["settings"]["max_questions"], 17)
            self.assertTrue(profiles[active]["steps"]["answer_ocr"])
            self.assertTrue(profiles_path.is_file())

    def test_profiles_round_trip_without_overwriting_each_other(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profiles_path = root / "profiles.json"
            legacy_path = root / "quiz_automator.json"
            first = copy.deepcopy(DEFAULT_CONFIG)
            second = copy.deepcopy(DEFAULT_CONFIG)
            first["settings"]["max_questions"] = 12
            second["settings"]["max_questions"] = 48
            second["steps"]["answer_click"] = False
            profiles = {"旧版配置": first, "快速模式": second}

            save_profile_store(profiles, "快速模式", profiles_path, legacy_path)
            loaded, active = load_profile_store(profiles_path, legacy_path)

            self.assertEqual(active, "快速模式")
            self.assertEqual(loaded["旧版配置"]["settings"]["max_questions"], 12)
            self.assertEqual(loaded["快速模式"]["settings"]["max_questions"], 48)
            self.assertFalse(loaded["快速模式"]["steps"]["answer_click"])
            self.assertEqual(
                json.loads(legacy_path.read_text(encoding="utf-8"))["settings"]["max_questions"],
                48,
            )

    def test_custom_workflow_order_survives_profile_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile_path = root / "profiles.json"
            legacy_path = root / "legacy.json"
            first = copy.deepcopy(DEFAULT_CONFIG)
            first["workflow"] = [
                {"op": "loop_start"},
                {"op": "scroll", "point": [420, 680], "amount": -5},
                {"op": "wait", "seconds": 0.25},
                {"op": "loop_end"},
                {"op": "click_action", "action": "save"},
            ]

            save_profile_store({"自定义流程": first}, "自定义流程", profile_path, legacy_path)
            loaded, active = load_profile_store(profile_path, legacy_path)

            self.assertEqual(active, "自定义流程")
            self.assertEqual(loaded[active]["workflow"], first["workflow"])

    def test_custom_targets_survive_config_normalization(self):
        config = normalize_config({"custom_targets": [{
            "id": "custom_1", "name": "下一页图标", "kind": "button", "mode": "template",
            "template": "templates/next-icon.png",
        }]})
        self.assertEqual(config["custom_targets"][0]["name"], "下一页图标")

    def test_moved_absolute_sample_paths_resolve_by_profile_relative_path(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "new project"
            samples = (
                "templates/选择题/choice_A.png",
                "templates/选择题/custom_button.png",
                "templates/选择题/drag_start.png",
                "templates/选择题/drag_end.png",
            )
            for sample in samples:
                path = project / Path(sample)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"sample")

            old_root = Path(directory) / "old project"
            for sample in samples:
                stale_copy = old_root / sample
                stale_copy.parent.mkdir(parents=True, exist_ok=True)
                stale_copy.write_bytes(b"stale sample")
            config = normalize_config({
                "templates": {"choice_A": str(old_root / samples[0])},
                "custom_targets": [{
                    "id": "custom_1", "name": "自定义按钮", "kind": "button", "mode": "template",
                    "template": str(old_root / samples[1]),
                }],
                "workflow": [
                    {"op": "loop_start"},
                    {"op": "click_point", "target": {
                        "mode": "template", "template": str(old_root / samples[2]),
                    }},
                    {"op": "drag", "start_target": {
                        "mode": "template", "template": str(old_root / samples[2]),
                    }, "end_target": {
                        "mode": "template", "template": str(old_root / samples[3]),
                    }},
                    {"op": "loop_end"},
                ],
            }, project_dir=project)

            refs = [Path(owner[key]) for owner, key in _template_fields(config) if owner[key]]
            self.assertEqual(len(refs), 5)
            self.assertTrue(all(path.is_file() for path in refs))
            self.assertTrue(all(path.is_relative_to(project / "templates") for path in refs))
            self.assertEqual(
                {path.relative_to(project).as_posix() for path in refs},
                {samples[0], samples[1], samples[2], samples[3]},
            )

    def test_profile_store_writes_portable_sample_paths_and_resolves_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            sample = root / "templates" / "方案 A" / "choice_A.png"
            sample.parent.mkdir(parents=True)
            sample.write_bytes(b"sample")
            config = copy.deepcopy(DEFAULT_CONFIG)
            config["templates"]["choice_A"] = str(sample)
            profiles_path = root / "quiz_automator_profiles.json"
            legacy_path = root / "quiz_automator.json"

            save_profile_store({"方案 A": config}, "方案 A", profiles_path, legacy_path)

            stored = json.loads(profiles_path.read_text(encoding="utf-8"))
            stored_sample = stored["profiles"]["方案 A"]["templates"]["choice_A"]
            self.assertEqual(stored_sample, "templates/方案 A/choice_A.png")
            self.assertFalse(Path(stored_sample).is_absolute())
            loaded, active = load_profile_store(profiles_path, legacy_path)
            self.assertEqual(active, "方案 A")
            self.assertEqual(loaded[active]["templates"]["choice_A"], str(sample))


if __name__ == "__main__":
    unittest.main()
