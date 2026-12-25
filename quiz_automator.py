import copy
import ctypes
import json
import math
import os
import queue
import re
import shutil
import sys
import subprocess
import tempfile
import threading
import time
import uuid
import unicodedata
from collections import Counter
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
import tkinter as tk

import cv2
import numpy as np
import pyautogui
import pytesseract
from PIL import Image, ImageGrab, ImageTk

from question_capture import copy_image_to_clipboard, copy_text_to_clipboard, enable_dpi_awareness
from profile_packages import export_profile_package, import_profile_package, unique_profile_name
from window_placement import existing_windows, launch_geometry, launch_timeout, resize_process_window


APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR)).resolve()
CONFIG_PATH = APP_DIR / "quiz_automator.json"
PROFILES_PATH = APP_DIR / "quiz_automator_profiles.json"
TEMPLATE_DIR = APP_DIR / "templates"
BUILTIN_CHOICES = "ABCDEF"
CHOICES = BUILTIN_CHOICES
ANSWER_LABEL = re.compile(r"答[ \t]*案|ANSWER", re.IGNORECASE)
OPTION_SEPARATOR = r"[,、，./．和及与&+]"
BUTTONS = ("start", "next", "save", "submit", "confirm", "return_list")
ACTION_NAMES = ("yuanbao_input", "yuanbao_send") + BUTTONS + tuple(f"choice_{letter}" for letter in BUILTIN_CHOICES)
ACTION_LABELS = {
    "yuanbao_input": "元宝输入框",
    "yuanbao_send": "元宝发送",
    "answer_ocr": "答案 OCR",
    "start": "开始答题",
    "next": "下一题",
    "save": "保存",
    "submit": "提交",
    "confirm": "提交后确定",
    "return_list": "返回列表",
    **{f"choice_{letter}": f"选项 {letter}" for letter in BUILTIN_CHOICES},
}
RECOGNITION_LABELS = {"坐标点击": "coordinate", "视觉样本": "template"}
OCR_ENGINE_LABELS = {"Windows OCR": "windows", "Tesseract": "tesseract"}
START_MODE_LABELS = {"点击开始答题": "start_button", "从当前题目开始": "current_question"}
WORKFLOW_OPERATIONS = {
    "点击已配置按钮/选项": "click_action",
    "点击自定义按钮/选项": "click_custom",
    "截图并保存题目": "capture_question",
    "点击元宝输入框并粘贴题图": "paste_question",
    "点击元宝发送": "send_yuanbao",
    "读取元宝答案 OCR": "ocr_answer",
    "点击识别到的答案": "click_answer",
    "滚轮滚动": "scroll",
    "等待": "wait",
    "点击坐标或样本": "click_point",
    "移动鼠标并悬停": "move_mouse",
    "拖动鼠标对象": "drag",
    "按键/快捷键": "keypress",
    "等待样本出现": "wait_template",
    "等待自定义样本出现": "wait_custom",
    "识别到目标后退出逐题循环": "break_if_target",
    "未识别到目标后退出逐题循环": "break_if_target_missing",
    "目标命中时退出流程并提示人工接管": "exit_flow_if_target",
    "启动浏览器并打开网址": "launch_browser",
    "启动 AI 问答应用": "launch_ai",
    "发送答案格式指令": "send_answer_format",
}
WORKFLOW_CONTROL_LABELS = {
    "loop_start": "▼ 逐题循环开始",
    "loop_end": "▲ 逐题循环结束",
    "if_start": "如果",
    "if_else": "否则",
    "if_end": "条件结束",
    "repeat_start": "重复循环开始",
    "repeat_end": "重复结束",
}
WORKFLOW_CONDITIONS = {
    "answer_ready": "已识别到答案",
    "answer_missing": "未识别到答案",
    "save_visible": "识别到保存按钮",
    "sample_visible": "识别到指定样本",
    "sample_missing": "未识别到指定样本",
    "custom_visible": "识别到自定义样本",
    "custom_missing": "未识别到自定义样本",
}
WORKFLOW_CONDITION_LABELS = {label: key for key, label in WORKFLOW_CONDITIONS.items()}
WORKFLOW_CONTROL_OPS = set(WORKFLOW_CONTROL_LABELS) | {"if_start", "repeat_start"}
MOUSE_BUTTON_LABELS = {"left": "左键", "right": "右键", "middle": "中键"}
MOUSE_BUTTONS = tuple(MOUSE_BUTTON_LABELS)
MOUSE_BUTTON_CODES = {label: key for key, label in MOUSE_BUTTON_LABELS.items()}
OCR_READ_TIMEOUT = 18.0
OCR_PROCESS_TIMEOUT = 12.0
BREAK_LOOP = object()
EXIT_FLOW = object()
ANSWER_FORMAT_INSTRUCTION = (
    "请每次回答都严格使用以下格式，只输出答案，不要解释或附加其他文字：\n"
    "多选题：答案：A、B、D\n"
    "单选题：答案：A"
)


def hidden_subprocess_options():
    """Return Windows process flags that keep OCR helper consoles out of view."""
    options = {}
    if sys.platform != "win32":
        return options
    startupinfo_type = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_type is not None:
        startupinfo = startupinfo_type()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        options["startupinfo"] = startupinfo
    options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return options


def discover_chromium_browser():
    """Find a locally installed Edge or Chrome for the browser workflow block."""
    for command in ("msedge.exe", "msedge", "chrome.exe", "chrome"):
        found = shutil.which(command)
        if found:
            return str(Path(found).resolve())
    roots = (
        os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("PROGRAMFILES"),
        os.environ.get("LOCALAPPDATA"),
    )
    relative_paths = (
        Path("Microsoft/Edge/Application/msedge.exe"),
        Path("Google/Chrome/Application/chrome.exe"),
    )
    for root in roots:
        if not root:
            continue
        for relative in relative_paths:
            candidate = Path(root) / relative
            if candidate.is_file():
                return str(candidate)
    return ""


LOOP_EXITS = {"break_if_target", "break_if_target_missing"}


def parse_workflow_blocks(items):
    """Parse the same structure for editing, preflight and execution."""
    def parse_from(index, stop_ops, in_questions=False):
        blocks = []
        while index < len(items):
            item = items[index]
            op = item.get("op")
            if op in stop_ops:
                return blocks, index + 1, op
            if op == "loop_start":
                if in_questions:
                    raise ValueError("逐题循环不能互相嵌套，请插在已有逐题循环的外面")
                body, index, marker = parse_from(index + 1, {"loop_end"}, True)
                if marker != "loop_end":
                    raise ValueError("逐题循环缺少“逐题循环结束”标记")
                blocks.append({"type": "questions", "body": body})
                continue
            if op in LOOP_EXITS and not in_questions:
                raise ValueError("退出逐题循环的积木只能放在逐题循环内")
            if op in ("if_else", "if_end", "repeat_end", "loop_end"):
                raise ValueError(f"流程控制标记“{WORKFLOW_CONTROL_LABELS.get(op, op)}”没有对应的开始标记")
            if op == "if_start":
                condition = item.get("condition")
                if condition not in WORKFLOW_CONDITIONS:
                    raise ValueError("条件判断积木尚未设置有效条件")
                yes_blocks, index, marker = parse_from(index + 1, {"if_else", "if_end"}, in_questions)
                no_blocks = []
                if marker == "if_else":
                    no_blocks, index, marker = parse_from(index, {"if_end"}, in_questions)
                if marker != "if_end":
                    raise ValueError("条件判断缺少“条件结束”标记")
                blocks.append({"type": "if", "item": item, "yes": yes_blocks, "no": no_blocks})
                continue
            if op == "repeat_start":
                try:
                    count = int(item.get("count", 2))
                except (TypeError, ValueError) as exc:
                    raise ValueError("重复次数必须是整数") from exc
                if not 1 <= count <= 1000:
                    raise ValueError("重复次数需设置为 1 到 1000")
                nested, index, marker = parse_from(index + 1, {"repeat_end"}, in_questions)
                if marker != "repeat_end":
                    raise ValueError("重复循环缺少“重复结束”标记")
                blocks.append({"type": "repeat", "count": count, "body": nested})
                continue
            blocks.append({"type": "operation", "item": item})
            index += 1
        return blocks, index, None

    result, index, marker = parse_from(0, set())
    if marker or index != len(items):
        raise ValueError("流程控制标记顺序不完整")
    return result


def workflow_has_next(blocks):
    for block in blocks:
        if block["type"] == "operation":
            item = block["item"]
            if item.get("op") == "click_action" and item.get("action") == "next":
                return True
        elif block["type"] in ("repeat", "questions"):
            if workflow_has_next(block["body"]):
                return True
        elif workflow_has_next(block["yes"]) or workflow_has_next(block["no"]):
            return True
    return False

DEFAULT_CONFIG = {
    "recognition": {name: "coordinate" for name in ACTION_NAMES},
    "regions": {"question": None, "response": None},
    "points": {
        "yuanbao_input": None,
        "yuanbao_send": None,
        "start": None,
        "next": None,
        "save": None,
        "submit": None,
        "confirm": None,
        "return_list": None,
        **{f"choice_{letter}": None for letter in BUILTIN_CHOICES},
    },
    "templates": {
        **{name: None for name in ACTION_NAMES},
    },
    "recognition_settings": {},
    "steps": {
        "start": True,
        "capture_question": True,
        "yuanbao_input": True,
        "yuanbao_send": True,
        "answer_ocr": True,
        "answer_click": True,
        "next": True,
        "save": True,
        "submit": True,
        "confirm": True,
        "return_list": True,
    },
    "workflow": [],
    "custom_targets": [],
    "settings": {
        "cycles": 0,
        "start_mode": "start_button",
        "max_questions": 20,
        "response_timeout": 90,
        "poll_interval": 1.5,
        "action_delay": 1.0,
        "match_threshold": 0.88,
        "ocr_engine": "windows",
        "tesseract_cmd": "",
    },
}


def default_workflow(steps=None):
    enabled = copy.deepcopy(DEFAULT_CONFIG["steps"])
    if isinstance(steps, dict):
        enabled.update(steps)
    workflow = []
    if enabled.get("start", True):
        workflow.append({"op": "click_action", "action": "start"})
    workflow.append({"op": "loop_start"})
    if enabled.get("capture_question", True):
        workflow.append({"op": "capture_question"})
        if enabled["yuanbao_input"]:
            workflow.append({"op": "paste_question"})
        if enabled["yuanbao_send"]:
            workflow.append({"op": "send_yuanbao"})
        if enabled["answer_ocr"]:
            workflow.append({"op": "ocr_answer"})
            if enabled["answer_click"]:
                workflow.append({"op": "click_answer"})
    if enabled.get("next", True):
        workflow.append({"op": "click_action", "action": "next"})
    workflow.append({"op": "loop_end"})
    for name in ("save", "submit", "confirm", "return_list"):
        if enabled.get(name, True):
            workflow.append({"op": "click_action", "action": name})
    return workflow


DEFAULT_CONFIG["workflow"] = default_workflow()


def _template_fields(config):
    """Yield only image references, including nested mouse and drag targets."""
    for key in config["templates"]:
        yield config["templates"], key
    pending = [config["custom_targets"], config["workflow"]]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            if "template" in node:
                yield node, "template"
            pending.extend(node.values())


def _resolve_template_path(value, project_dir):
    path = Path(value)
    if not path.is_absolute():
        return project_dir / path
    if path.is_relative_to(project_dir / "templates"):
        return path

    # Old versions stored absolute paths. Match the complete subpath, never
    # just a filename: different profiles may each have a choice_A.png.
    for parent in path.parents:
        if parent.name.casefold() == "templates":
            suffix = path.relative_to(parent)
            if ".." not in suffix.parts:
                candidate = project_dir / "templates" / suffix
                if candidate.is_file():
                    return candidate
            break
    return path


def normalize_config(saved, *, project_dir=APP_DIR):
    config = copy.deepcopy(DEFAULT_CONFIG)
    for section in ("regions", "points", "templates", "recognition_settings", "settings", "steps"):
        values = saved.get(section, {}) if isinstance(saved, dict) else {}
        if isinstance(values, dict):
            config[section].update(values)
    if isinstance(saved, dict):
        custom_targets = saved.get("custom_targets", [])
        if isinstance(custom_targets, list):
            config["custom_targets"] = [
                copy.deepcopy(item) for item in custom_targets
                if isinstance(item, dict) and item.get("id") and item.get("name")
                and item.get("kind") in ("button", "option")
            ]
        legacy_mode = saved.get("mode", "coordinate")
        recognition = saved.get("recognition", {})
        if isinstance(recognition, dict):
            config["recognition"].update(recognition)
        if "recognition" not in saved:
            config["recognition"].update(
                {name: legacy_mode for name in ACTION_NAMES if name not in ("yuanbao_input", "yuanbao_send")}
            )
        workflow = saved.get("workflow")
        if isinstance(workflow, list):
            config["workflow"] = [copy.deepcopy(item) for item in workflow if isinstance(item, dict)]
        else:
            config["workflow"] = default_workflow(config["steps"])
    project_dir = project_dir.resolve()
    for owner, key in _template_fields(config):
        if owner[key]:
            owner[key] = str(_resolve_template_path(owner[key], project_dir))
    return config


def _config_for_storage(config, project_dir):
    """Keep runtime paths absolute, but store project samples portably."""
    project_dir = project_dir.resolve()
    stored = normalize_config(config, project_dir=project_dir)
    for owner, key in _template_fields(stored):
        if owner[key]:
            path = Path(owner[key])
            if path.is_relative_to(project_dir / "templates"):
                owner[key] = path.relative_to(project_dir).as_posix()
    return stored


def load_config():
    if CONFIG_PATH.exists():
        try:
            return normalize_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")), project_dir=CONFIG_PATH.parent)
        except (OSError, json.JSONDecodeError) as exc:
            messagebox.showwarning("配置读取失败", f"将使用默认配置。\n{exc}")
    return copy.deepcopy(DEFAULT_CONFIG)


def save_config(config):
    stored = _config_for_storage(config, CONFIG_PATH.parent)
    CONFIG_PATH.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")


def save_profile_store(profiles, active_name, profiles_path=PROFILES_PATH, legacy_path=CONFIG_PATH):
    profiles_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "active": active_name,
        "profiles": {name: _config_for_storage(config, profiles_path.parent) for name, config in profiles.items()},
    }
    profiles_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if active_name in payload["profiles"]:
        active_config = payload["profiles"][active_name]
        if legacy_path.parent != profiles_path.parent:
            active_config = _config_for_storage(profiles[active_name], legacy_path.parent)
        legacy_path.write_text(
            json.dumps(active_config, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def load_profile_store(profiles_path=PROFILES_PATH, legacy_path=CONFIG_PATH):
    if profiles_path.is_file():
        try:
            payload = json.loads(profiles_path.read_text(encoding="utf-8"))
            raw_profiles = payload.get("profiles", {})
            if isinstance(raw_profiles, dict) and raw_profiles:
                profiles = {
                    str(name): normalize_config(config, project_dir=profiles_path.parent)
                    for name, config in raw_profiles.items()
                    if isinstance(config, dict)
                }
                if profiles:
                    active = payload.get("active")
                    if active not in profiles:
                        active = next(iter(profiles))
                    return profiles, active
        except (OSError, json.JSONDecodeError, AttributeError, TypeError) as exc:
            messagebox.showwarning("方案读取失败", f"将从旧配置恢复。\n{exc}")

    if legacy_path.is_file():
        try:
            legacy = normalize_config(json.loads(legacy_path.read_text(encoding="utf-8")),
                                      project_dir=legacy_path.parent)
        except (OSError, json.JSONDecodeError) as exc:
            messagebox.showwarning("旧配置读取失败", f"将使用默认配置。\n{exc}")
            legacy = copy.deepcopy(DEFAULT_CONFIG)
    else:
        legacy = copy.deepcopy(DEFAULT_CONFIG)
    profiles = {"旧版配置": legacy}
    save_profile_store(profiles, "旧版配置", profiles_path, legacy_path)
    return profiles, "旧版配置"


def virtual_screen_origin():
    if sys.platform == "win32":
        user32 = ctypes.windll.user32
        return user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    return 0, 0


def space_key_pressed():
    """Read the global Windows Space key state without consuming the key event."""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetAsyncKeyState(0x20) & 0x8000)


def move_mouse_screen(x, y, duration=0, stop_event=None):
    """Move to virtual-desktop coordinates, including negative multi-monitor positions."""
    target = (int(x), int(y))
    duration = float(duration)
    if not math.isfinite(duration) or not 0 <= duration <= 60:
        raise ValueError("鼠标移动时长需设置为 0 到 60 秒")
    if duration:
        position = pyautogui.position()
        start = (int(position.x), int(position.y))
        steps = max(1, min(3000, math.ceil(duration * 60)))
        for step in range(1, steps + 1):
            if stop_event and stop_event.is_set():
                return False
            ratio = step / steps
            point = (
                round(start[0] + (target[0] - start[0]) * ratio),
                round(start[1] + (target[1] - start[1]) * ratio),
            )
            move_mouse_screen(*point)
            if step < steps:
                delay = duration / steps
                if stop_event:
                    if stop_event.wait(delay):
                        return False
                else:
                    time.sleep(delay)
        return True
    if sys.platform == "win32":
        user32 = ctypes.windll.user32
        if not user32.SetCursorPos(*target):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        pyautogui.moveTo(*target)
    return True


def set_mouse_button(button, pressed):
    if button not in MOUSE_BUTTONS:
        raise ValueError("鼠标按键只能是 left、right 或 middle")
    if sys.platform != "win32":
        (pyautogui.mouseDown if pressed else pyautogui.mouseUp)(button=button)
        return
    flags = {
        "left": (0x0002, 0x0004),
        "right": (0x0008, 0x0010),
        "middle": (0x0020, 0x0040),
    }
    ctypes.windll.user32.mouse_event(flags[button][0 if pressed else 1], 0, 0, 0, 0)


def click_screen(x, y, button="left", clicks=1):
    if button not in MOUSE_BUTTONS:
        raise ValueError("鼠标按键只能是 left、right 或 middle")
    clicks = int(clicks)
    if not 1 <= clicks <= 3:
        raise ValueError("点击次数需设置为 1 到 3")
    move_mouse_screen(x, y)
    for _ in range(clicks):
        set_mouse_button(button, True)
        try:
            if clicks > 1:
                time.sleep(0.06)
        finally:
            set_mouse_button(button, False)


def drag_screen(start, end, duration=0.5, button="left", stop_event=None):
    """Drag between virtual-desktop points and always release the held mouse button."""
    if button not in MOUSE_BUTTONS:
        raise ValueError("鼠标按键只能是 left、right 或 middle")
    if not start or len(start) < 2 or not end or len(end) < 2:
        raise ValueError("拖动积木需要设置起点和终点")
    duration = float(duration)
    if not math.isfinite(duration) or not 0 <= duration <= 60:
        raise ValueError("拖动时长需设置为 0 到 60 秒")
    start = (int(start[0]), int(start[1]))
    end = (int(end[0]), int(end[1]))
    move_mouse_screen(*start)
    set_mouse_button(button, True)
    try:
        steps = max(1, min(3000, math.ceil(duration * 60)))
        for step in range(1, steps + 1):
            if stop_event and stop_event.is_set():
                return False
            ratio = step / steps
            point = (
                round(start[0] + (end[0] - start[0]) * ratio),
                round(start[1] + (end[1] - start[1]) * ratio),
            )
            move_mouse_screen(*point)
            if step < steps and duration:
                delay = duration / steps
                if stop_event:
                    if stop_event.wait(delay):
                        return False
                else:
                    time.sleep(delay)
    finally:
        set_mouse_button(button, False)
    return True


def find_tesseract(configured_path=""):
    if configured_path:
        path = Path(configured_path).expanduser()
        if path.is_file():
            return str(path)
        raise RuntimeError(f"指定的 tesseract.exe 不存在：{path}")

    found = shutil.which("tesseract")
    if found:
        return found

    local_app_data = Path.home() / "AppData" / "Local"
    candidates = (
        Path("C:/Program Files/Tesseract-OCR/tesseract.exe"),
        Path("C:/Program Files (x86)/Tesseract-OCR/tesseract.exe"),
        local_app_data / "Programs" / "Tesseract-OCR" / "tesseract.exe",
        local_app_data / "Tesseract-OCR" / "tesseract.exe",
        Path.home() / "scoop" / "apps" / "tesseract" / "current" / "tesseract.exe",
    )
    return next((str(path) for path in candidates if path.is_file()), None)


class ScreenPicker:
    def __init__(self, root):
        self.root = root

    def pick(self, kind, callback):
        self.previous_grab = self.root.grab_current()
        if self.previous_grab:
            self.previous_grab.grab_release()
        self.root.withdraw()
        self.root.after(250, lambda: self._show(kind, callback))

    def _restore(self):
        self.root.deiconify()
        if self.previous_grab and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()
            self.previous_grab.lift()

    def _show(self, kind, callback):
        try:
            screenshot = ImageGrab.grab(all_screens=True)
        except Exception as exc:
            self._restore()
            messagebox.showerror("截图失败", str(exc), parent=self.root)
            return

        width, height = screenshot.size
        origin = virtual_screen_origin()
        overlay = tk.Toplevel(self.root)
        overlay.overrideredirect(True)
        overlay.attributes("-topmost", True)
        overlay.attributes("-alpha", 0.28)
        overlay.geometry(f"{width}x{height}+0+0")
        if sys.platform == "win32":
            overlay.update_idletasks()
            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL
            # Tk's winfo_id is the inner client; move its outer HWND so a
            # virtual desktop extending left/up of the primary screen is covered.
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            wrapper = user32.GetAncestor(overlay.winfo_id(), 2)  # GA_ROOT
            user32.SetWindowPos(
                wrapper or overlay.winfo_id(),
                wintypes.HWND(-1),
                origin[0],
                origin[1],
                width,
                height,
                0x0040,
            )
        overlay.configure(bg="#111111", cursor="crosshair")
        canvas = tk.Canvas(overlay, bg="#111111", highlightthickness=0, cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        instruction = "单击记录位置，按 Esc 取消" if kind == "point" else "拖动框选区域，按 Esc 取消"
        canvas.create_text(
            18,
            18,
            anchor="nw",
            text=instruction,
            fill="white",
            font=("Microsoft YaHei UI", 13, "bold"),
        )
        state = {"start": None, "rectangle": None, "done": False}

        def close(value=None):
            if state["done"]:
                return
            state["done"] = True
            overlay.destroy()
            self._restore()
            if value is not None:
                callback(value, screenshot, origin)

        def begin(event):
            if kind == "point":
                close((origin[0] + event.x, origin[1] + event.y))
                return
            state["start"] = (event.x, event.y)
            state["rectangle"] = canvas.create_rectangle(
                event.x, event.y, event.x, event.y, outline="#39d98a", width=3
            )

        def drag(event):
            if state["start"] is not None:
                x1, y1 = state["start"]
                canvas.coords(state["rectangle"], x1, y1, event.x, event.y)

        def finish(event):
            if state["start"] is None:
                return
            x1, y1 = state["start"]
            left, right = sorted((x1, event.x))
            top, bottom = sorted((y1, event.y))
            if right - left < 8 or bottom - top < 8:
                close()
                return
            close((origin[0] + left, origin[1] + top, right - left, bottom - top))

        canvas.bind("<ButtonPress-1>", begin)
        canvas.bind("<B1-Motion>", drag)
        canvas.bind("<ButtonRelease-1>", finish)
        overlay.bind("<Escape>", lambda _event: close())
        canvas.focus_force()


def read_visual_sample(path, label):
    if not path or not Path(path).is_file():
        raise ValueError(f"「{label}」尚未采集样本或样本文件不存在")
    try:
        data = np.fromfile(path, dtype=np.uint8)
        sample = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE) if data.size else None
    except (OSError, cv2.error) as exc:
        raise ValueError(f"「{label}」的视觉样本无法读取，请重新采集") from exc
    if sample is None:
        raise ValueError(f"「{label}」的视觉样本无法读取，请重新采集")
    # TM_CCOEFF_NORMED treats a template with zero variance as a perfect match everywhere.
    if sample.min() == sample.max():
        raise ValueError(f"「{label}」的样本是纯色图片，请重新采集包含文字或图标的区域")
    return sample


class QuizAutomator:
    def __init__(self, config, stop_event, report):
        self.config = config
        self.stop_event = stop_event
        self.report = report
        self.settings = config["settings"]
        self.ocr_engine = self.settings.get("ocr_engine", "windows")
        self.tesseract_path = None
        self._workflow_tracks_answer = False
        self._workflow_requires_answer = False
        self.manual_handoff_reason = None
        self._cycle_number = 0
        self._reset_question(0)
        self._ocr_ready = False
        if self.ocr_engine == "tesseract":
            self.tesseract_path = find_tesseract(self.settings.get("tesseract_cmd", ""))
            if self.tesseract_path:
                pytesseract.pytesseract.tesseract_cmd = self.tesseract_path

    def log(self, text):
        self.report(text)

    def wait(self, seconds):
        return self.stop_event.wait(max(0, seconds))

    def click_point(self, name):
        point = self.config["points"].get(name)
        if not point:
            raise RuntimeError(f"没有配置点击位置：{name}")
        coordinates = (int(point[0]), int(point[1]))
        click_screen(*coordinates)
        return coordinates

    def locate_image_template(self, path, label="自定义目标", recognition_settings=None):
        sample = read_visual_sample(path, label)
        screen = np.asarray(ImageGrab.grab(all_screens=True))
        screen_gray = cv2.cvtColor(screen, cv2.COLOR_RGB2GRAY)
        sh, sw = screen_gray.shape[:2]
        th, tw = sample.shape[:2]
        if th > sh or tw > sw:
            return None
        result = cv2.matchTemplate(screen_gray, sample, cv2.TM_CCOEFF_NORMED)
        _minimum, maximum, _minimum_location, location = cv2.minMaxLoc(result)
        if maximum < (recognition_settings or self._recognition_settings())["match_threshold"]:
            return None
        origin_x, origin_y = virtual_screen_origin()
        return (origin_x + location[0] + tw // 2, origin_y + location[1] + th // 2, maximum)

    def locate_image_templates(self, path, label="自定义目标", recognition_settings=None):
        """Find distinct screen occurrences and return them in reading order, left to right then top to bottom."""
        sample = read_visual_sample(path, label)
        screen = np.asarray(ImageGrab.grab(all_screens=True))
        screen_gray = cv2.cvtColor(screen, cv2.COLOR_RGB2GRAY)
        sh, sw = screen_gray.shape[:2]
        th, tw = sample.shape[:2]
        if th > sh or tw > sw:
            return []
        result = cv2.matchTemplate(screen_gray, sample, cv2.TM_CCOEFF_NORMED)
        origin_x, origin_y = virtual_screen_origin()
        threshold = (recognition_settings or self._recognition_settings())["match_threshold"]
        matches = []
        while not self.stop_event.is_set():
            _minimum, maximum, _minimum_location, location = cv2.minMaxLoc(result)
            if maximum < threshold:
                break
            x, y = location
            matches.append((origin_x + x + tw // 2, origin_y + y + th // 2, maximum))
            # Suppress the matched image and a small margin so neighboring score peaks
            # from one object do not get counted as separate objects.
            left = max(0, x - max(1, tw // 8))
            top = max(0, y - max(1, th // 8))
            right = min(result.shape[1], x + tw + max(1, tw // 8))
            bottom = min(result.shape[0], y + th + max(1, th // 8))
            result[top:bottom, left:right] = -1
        matches.sort(key=lambda point: (point[0], point[1]))
        return matches

    def _recognition_settings(self, action=None, target=None):
        values = {
            "timeout": float(self.settings.get("response_timeout", 90)),
            "poll_interval": float(self.settings.get("poll_interval", 1.5)),
            "match_threshold": float(self.settings.get("match_threshold", 0.88)),
        }
        overrides = target.get("settings", {}) if target is not None else (
            self.config.get("recognition_settings", {}).get(action, {})
        )
        return {key: float(overrides.get(key, value)) for key, value in values.items()}

    def locate_template(self, name):
        settings = self._recognition_settings(action=name)
        return self.locate_image_template(
            self.config["templates"].get(name), ACTION_LABELS.get(name, name), settings
        )

    def find_custom_target(self, target_id):
        return next(
            (target for target in self.config.get("custom_targets", []) if target.get("id") == target_id),
            None,
        )

    def resolve_mouse_target(self, target, label="鼠标目标"):
        """Resolve a fixed point or full-screen visual sample to virtual-desktop coordinates."""
        if isinstance(target, (list, tuple)) and len(target) >= 2:
            return int(target[0]), int(target[1]), None
        if not isinstance(target, dict):
            raise RuntimeError(f"{label}尚未设置")
        mode = target.get("mode", "coordinate")
        if mode == "coordinate":
            point = target.get("point")
            if not point or len(point) < 2:
                raise RuntimeError(f"{label}尚未设置固定坐标")
            return int(point[0]), int(point[1]), None
        if mode == "template":
            if target.get("match_mode") == "all":
                raise RuntimeError(f"{label}有多个命中，请在支持批量处理的点击积木中使用“全部命中”")
            matches = self.resolve_mouse_targets(target, label)
            return matches[0] if matches else None
        raise RuntimeError(f"{label}的定位方式无效：{mode!r}")

    def locate_custom_target(self, target):
        if target.get("mode", "coordinate") == "template":
            matches = self.locate_image_templates(
                target.get("template"), target.get("name", "自定义目标"),
                self._recognition_settings(target=target),
            )
            if not matches:
                return None
            match_mode = target.get("match_mode", "1")
            if match_mode == "all":
                return matches
            try:
                index = max(0, int(match_mode) - 1)
            except (TypeError, ValueError):
                index = 0
            return matches[index] if index < len(matches) else None
        point = target.get("point")
        return (*map(int, point[:2]), 1.0) if point and len(point) >= 2 else None

    def click_custom_target(self, target, button=None, clicks=None):
        label = target.get("name", "自定义按钮")
        button = button or target.get("button", "left")
        clicks = int(clicks if clicks is not None else target.get("clicks", 1))
        coordinates = self.resolve_mouse_targets(target, label)
        for index, (x, y, _score) in enumerate(coordinates, start=1):
            if self.stop_event.is_set():
                return False
            click_screen(x, y, button=button, clicks=clicks)
            self.log(f"已点击自定义目标「{label}」第 {index} 个：({x}, {y})")
        return coordinates[0] if len(coordinates) == 1 else coordinates or False

    def resolve_mouse_targets(self, target, label="鼠标目标"):
        if isinstance(target, (list, tuple)) and len(target) >= 2:
            return [(int(target[0]), int(target[1]), None)]
        if not isinstance(target, dict):
            raise RuntimeError(f"{label}尚未设置")
        if target.get("mode", "coordinate") != "template":
            return [self.resolve_mouse_target(target, label)]
        settings = self._recognition_settings(target=target)
        match_mode = target.get("match_mode", "1")
        match_index = 0 if match_mode == "all" else int(match_mode) - 1
        matches = []

        def find():
            nonlocal matches
            matches = self.locate_image_templates(target.get("template"), label, settings)
            return matches if len(matches) > match_index else None

        if "timeout" in target.get("settings", {}):
            if not self._wait_for_match(find, label, settings):
                return []
        else:
            find()
        if not matches:
            raise RuntimeError(f"屏幕上未识别到“{label}”样本")
        if target.get("match_mode", "1") == "all":
            self.log(f"识别到 {len(matches)} 个「{label}」，按从左到右、同列从上到下处理")
            return matches
        if match_index >= len(matches):
            raise RuntimeError(f"{label}只识别到 {len(matches)} 个对象，无法取得第 {match_index + 1} 个")
        found = matches[match_index]
        self.log(f"识别到 {label}第 {match_index + 1} 个：坐标 ({found[0]}, {found[1]}), 匹配度 {found[2]:.3f}")
        return [found]

    def click_custom_action(self, target_id):
        target = self.find_custom_target(target_id)
        if not target:
            raise RuntimeError("流程引用的自定义按钮/选项已删除，请编辑该积木")
        return self.click_custom_target(target)

    def locate_or_click(self, name):
        if self.config["recognition"].get(name, "coordinate") == "template":
            overrides = self.config.get("recognition_settings", {}).get(name, {})
            wait = name == "start" or "timeout" in overrides
            found = self.wait_for_template(name) if wait else self.locate_template(name)
            if self.stop_event.is_set():
                return None
            if not found:
                raise RuntimeError(f"屏幕上未识别到“{name}”样本")
            self.log(f"识别到 {ACTION_LABELS.get(name, name)}：坐标 ({found[0]}, {found[1]}), 匹配度 {found[2]:.3f}")
            click_screen(found[0], found[1])
            self.log(f"已向 {ACTION_LABELS.get(name, name)} 发送点击")
            return found
        else:
            coordinates = self.click_point(name)
            self.log(f"{ACTION_LABELS.get(name, name)} 使用固定坐标 ({coordinates[0]}, {coordinates[1]})")
            self.log(f"已向 {ACTION_LABELS.get(name, name)} 发送点击")
            return coordinates

    def wait_for_template(self, name, timeout=None):
        settings = self._recognition_settings(action=name)
        return self._wait_for_match(lambda: self.locate_template(name), ACTION_LABELS.get(name, name), settings, timeout)

    def wait_for_custom_template(self, target_id, timeout=None):
        target = self.find_custom_target(target_id)
        if not target:
            raise RuntimeError("等待的自定义按钮/选项已删除")
        if target.get("mode") != "template":
            raise RuntimeError(f"自定义目标「{target.get('name')}」使用固定坐标，不能等待视觉样本")
        return self._wait_for_match(
            lambda: self.locate_custom_target(target), target["name"],
            self._recognition_settings(target=target), timeout,
        )

    def _wait_for_match(self, find, label, settings, timeout=None):
        end = time.monotonic() + (settings["timeout"] if timeout is None else float(timeout))
        while not self.stop_event.is_set():
            found = find()
            if found:
                return found
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"等待样本「{label}」超时")
            if self.wait(min(settings["poll_interval"], remaining)):
                return None
            if time.monotonic() >= end:
                raise TimeoutError(f"等待样本「{label}」超时")
        return None

    def read_response(self, deadline=None):
        self.check_ocr_ready()
        x, y, width, height = self.config["regions"]["response"]
        image = ImageGrab.grab(bbox=(x, y, x + width, y + height))
        read_deadline = time.monotonic() + OCR_READ_TIMEOUT
        if deadline is not None:
            read_deadline = min(read_deadline, deadline)
        diagnostics = []
        for variant_name, variant in self._ocr_image_variants(image):
            remaining = read_deadline - time.monotonic()
            if remaining <= 0:
                diagnostics.append({
                    "variant": variant_name,
                    "text": "",
                    "answer": None,
                    "lines": [],
                    "error": "本轮 OCR 读取时间已用完",
                })
                break
            try:
                self.log(f"答案 OCR 开始：{variant_name}")
                if self.ocr_engine == "windows":
                    ocr_result = self._windows_ocr(
                        variant,
                        with_layout=(variant_name == "原图"),
                        timeout=min(OCR_PROCESS_TIMEOUT, remaining),
                    )
                    if isinstance(ocr_result, dict):
                        text = ocr_result.get("text", "")
                        lines = ocr_result.get("lines", [])
                    else:
                        text = ocr_result
                        lines = []
                else:
                    page_mode = "6" if variant_name == "原图" else "11"
                    text = pytesseract.image_to_string(
                        variant,
                        lang="chi_sim+eng",
                        config=f"--psm {page_mode}",
                        timeout=min(OCR_PROCESS_TIMEOUT, remaining),
                    )
                    lines = []
            except Exception as exc:
                self.log(f"答案 OCR 失败：{variant_name}：{exc}")
                diagnostics.append({
                    "variant": variant_name,
                    "text": "",
                    "answer": None,
                    "lines": [],
                    "error": str(exc),
                })
                continue
            text = text.strip()
            answers = self.extract_answers(text, choices=self.configured_choices())
            self.log(
                f"答案 OCR 完成：{variant_name}；候选={','.join(answers[-1]) if answers and answers[-1] else '无'}"
            )
            diagnostics.append({
                "variant": variant_name,
                "text": text,
                "answer": answers[-1] if answers else None,
                "lines": lines,
                "error": None,
            })

        recognized_answers = {item["answer"] for item in diagnostics if item["answer"]}
        if self.ocr_engine == "windows" and not recognized_answers:
            layout = next((item["lines"] for item in diagnostics if item["variant"] == "原图"), [])
            crop = self._answer_line_crop(image, layout)
            if crop is not None and time.monotonic() < read_deadline:
                for variant_name, variant in self._ocr_image_variants(crop):
                    remaining = read_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        self.log(f"答案行 OCR 开始：{variant_name}")
                        text = self._windows_ocr(
                            variant,
                            timeout=min(OCR_PROCESS_TIMEOUT, remaining),
                        ).strip()
                        answers = self.extract_answers(text, choices=self.configured_choices())
                        self.log(
                            f"答案行 OCR 完成：{variant_name}；候选={','.join(answers[-1]) if answers and answers[-1] else '无'}"
                        )
                        diagnostics.append({
                            "variant": f"答案行-{variant_name}",
                            "text": text,
                            "answer": answers[-1] if answers else None,
                            "lines": [],
                            "error": None,
                        })
                    except Exception as exc:
                        self.log(f"答案行 OCR 失败：{variant_name}：{exc}")
                        diagnostics.append({
                            "variant": f"答案行-{variant_name}",
                            "text": "",
                            "answer": None,
                            "lines": [],
                            "error": str(exc),
                        })

        self.last_ocr_diagnostics = diagnostics
        candidates = [item for item in diagnostics if item["answer"] and not item["error"]]
        if candidates:
            counts = Counter(frozenset(item["answer"]) for item in candidates)
            selected = max(
                candidates,
                key=lambda item: (len(set(item["answer"])), counts[frozenset(item["answer"])]),
            )
            self.log(
                f"OCR 采纳答案：{', '.join(selected['answer'])}；"
                f"来源={selected['variant']}，优先按选项数量，再按出现次数，最后按识别顺序选择"
            )
            return selected["text"]
        return next((item["text"] for item in diagnostics if item["text"]), "")

    @classmethod
    def _answer_line_crop(cls, image, lines):
        matching_lines = [
            line
            for line in lines
            if ANSWER_LABEL.search(cls.normalize_ocr_text(line.get("text", "")))
        ]
        if not matching_lines:
            return None

        line = matching_lines[-1]
        x = float(line.get("x", 0))
        y = float(line.get("y", 0))
        width = float(line.get("width", 0))
        height = max(8.0, float(line.get("height", 0)))
        padding_x = max(8.0, height * 0.25)
        option_room = max(28.0, height * 2.5)
        left = max(0, int(x - padding_x))
        top = max(0, int(y - height * 0.25))
        right = min(image.width, int(x + width + option_room))
        bottom = min(image.height, int(y + height * 1.25))
        if right <= left or bottom <= top:
            return None
        return image.crop((left, top, right, bottom))

    @staticmethod
    def _ocr_image_variants(image):
        rgb = np.asarray(image.convert("RGB"))
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        height, width = gray.shape[:2]
        scale = min(3.0, max(1.0, 1800 / max(height, width)))
        if scale > 1:
            size = (round(width * scale), round(height * scale))
            gray = cv2.resize(gray, size, interpolation=cv2.INTER_CUBIC)

        enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
        thresholded = cv2.adaptiveThreshold(
            enhanced,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            31,
            11,
        )
        return (
            ("原图", image),
            ("灰度增强放大", Image.fromarray(enhanced)),
            ("自适应二值化", Image.fromarray(thresholded)),
        )

    @staticmethod
    def _windows_ocr(image, with_layout=False, timeout=OCR_PROCESS_TIMEOUT):
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp_file:
            image_path = Path(temp_file.name)
        try:
            image.save(image_path)
            command = [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(RESOURCE_DIR / "windows_ocr.ps1"),
                "-ImagePath",
                str(image_path),
            ]
            if with_layout:
                command.append("-WithLayout")
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **hidden_subprocess_options(),
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "Windows OCR 调用失败")
            if with_layout:
                payload = json.loads(result.stdout)
                return {
                    "text": payload.get("Text", ""),
                    "lines": [
                        {
                            "text": line.get("Text", ""),
                            "x": line.get("X", 0),
                            "y": line.get("Y", 0),
                            "width": line.get("Width", 0),
                            "height": line.get("Height", 0),
                        }
                        for line in payload.get("Lines", [])
                    ],
                }
            return result.stdout.strip()
        finally:
            image_path.unlink(missing_ok=True)

    def check_ocr_ready(self):
        if self._ocr_ready:
            return self._ocr_languages
        if self.ocr_engine == "windows":
            if sys.platform != "win32":
                raise RuntimeError("Windows OCR 只能在 Windows 上使用")
            script = RESOURCE_DIR / "windows_ocr.ps1"
            if not script.is_file():
                raise RuntimeError(f"找不到 Windows OCR 脚本：{script}")
            command = [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "-ListLanguages",
            ]
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                **hidden_subprocess_options(),
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or "Windows OCR 初始化失败")
            languages = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            if not languages:
                raise RuntimeError("Windows OCR 没有可用的识别语言，请在 Windows 语言设置中安装中文 OCR")
            self._ocr_languages = languages
            self._ocr_ready = True
            return languages
        if not self.tesseract_path:
            raise RuntimeError(
                "未找到 Tesseract OCR。请安装 Tesseract 5，并在“循环与 OCR”页选择 tesseract.exe。"
            )
        try:
            languages = pytesseract.get_languages(config="")
        except pytesseract.pytesseract.TesseractNotFoundError as exc:
            raise RuntimeError(f"无法启动 Tesseract：{self.tesseract_path}") from exc
        except pytesseract.TesseractError as exc:
            raise RuntimeError(f"Tesseract 启动失败：{exc}") from exc
        missing = {"chi_sim", "eng"}.difference(languages)
        if missing:
            raise RuntimeError(
                "Tesseract 已找到，但缺少语言数据："
                + ", ".join(sorted(missing))
                + "。请安装对应的 traineddata 文件后重试。"
            )
        self._ocr_ready = True
        self._ocr_languages = sorted(languages)
        return self._ocr_languages

    @staticmethod
    def normalize_ocr_text(text):
        return unicodedata.normalize("NFKC", text or "").replace("**", "").replace("`", "")

    @classmethod
    def extract_answers(cls, text, choices=None):
        text = cls.normalize_ocr_text(text).upper()
        allowed_choices = "".join(dict.fromkeys(choices or CHOICES))
        options_pattern = re.compile(
            rf"[{re.escape(allowed_choices)}8]+(?:(?:[ \t]*{OPTION_SEPARATOR}[ \t]*|[ \t]+)[{re.escape(allowed_choices)}8]+)*",
            re.IGNORECASE,
        )
        answers = []
        for label in ANSWER_LABEL.finditer(text):
            tail = text[label.end():]
            tail = re.sub(
                r"^[ \t]*(?:(?:[:：=，,、·•．。.；;！？!?°℃])[ \t]*|(?:是|為|为|IS)[ \t]*|[ \t]+)*",
                "",
                tail,
            )
            answer_line = next((line.strip() for line in tail.splitlines() if line.strip()), "")
            # In "C. 15个", the number is option content, including 8 (otherwise corrected to B).
            option_text = re.split(
                rf"(?<=[{re.escape(allowed_choices)}8])[ \t]*\.[ \t]*(?=[0-9])",
                answer_line,
                maxsplit=1,
            )[0]
            match = options_pattern.match(option_text)
            choices = ""
            if match:
                remainder = option_text[match.end():].strip()
                truncated = bool(re.match(rf"^(?:{OPTION_SEPARATOR}[ \t]*)?[A-Z0-9]", remainder))
                explanation = re.match(
                    r"^(?:解析|理由|因为|说明|說明|解释|EXPLANATION|REASON)",
                    remainder,
                )
                if not truncated or explanation:
                    compact = "".join(re.findall(rf"[{re.escape(allowed_choices)}8]", match.group())).replace("8", "B")
                    choices = "".join(dict.fromkeys(compact))
            # Keep incomplete or invalid labels so an older answer is never reused in their place.
            answers.append(choices if choices and all(letter in allowed_choices for letter in choices) else None)
        return answers

    @classmethod
    def parse_answer(cls, text, choices=None):
        matches = cls.extract_answers(text, choices=choices)
        return matches[-1] if matches else None

    def configured_choices(self):
        custom = "".join(
            target.get("code", "").upper()
            for target in self.config.get("custom_targets", [])
            if target.get("kind") == "option" and re.fullmatch(r"[G-Z]", target.get("code", "").upper())
        )
        return "".join(dict.fromkeys(CHOICES + custom))

    @classmethod
    def response_fingerprint(cls, text):
        return re.sub(r"\s+", "", cls.normalize_ocr_text(text)).casefold()

    def step_enabled(self, name):
        return bool(self.config.get("steps", {}).get(name, True))

    def _reset_question(self, number):
        self._question_number = number
        self.current_question_image = None
        self.current_answer = None
        self._response_baseline = None

    def ask_yuanbao(self, question_image):
        previous_text = self.read_response() if self.step_enabled("answer_ocr") else ""
        if question_image is not None and self.step_enabled("yuanbao_input"):
            copy_image_to_clipboard(question_image)
        if self.step_enabled("yuanbao_input"):
            self.locate_or_click("yuanbao_input")
            if question_image is not None:
                pyautogui.hotkey("ctrl", "v")
                self.log("图片已粘贴到元宝输入框")
        if self.step_enabled("yuanbao_send"):
            if self.wait(0.5):
                return None
            self.locate_or_click("yuanbao_send")
        if not self.step_enabled("answer_ocr"):
            return None
        return self.wait_for_new_answer(previous_text)

    def wait_for_new_answer(self, previous_text=""):
        previous_answers = self.extract_answers(previous_text, choices=self.configured_choices())
        previous_answer = previous_answers[-1] if previous_answers else None
        previous_fingerprint = self.response_fingerprint(previous_text)
        recognition_settings = self._recognition_settings(action="answer_ocr")
        deadline = time.monotonic() + recognition_settings["timeout"]
        pending_answer = None
        pending_fingerprint = None
        last_status = "等待元宝回复"
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            remaining = max(0, deadline - time.monotonic())
            self.log(f"正在读取答案 OCR，剩余 {remaining:.0f} 秒…")
            current_text = self.read_response(deadline=deadline)
            current_answers = self.extract_answers(current_text, choices=self.configured_choices())
            answer = current_answers[-1] if current_answers else None
            fingerprint = self.response_fingerprint(current_text)
            changed = bool(fingerprint and fingerprint != previous_fingerprint)
            if not answer:
                last_status = "答案区尚未识别到有效的 A-F 答案"
                self.log(last_status)
                pending_answer = pending_fingerprint = None
            elif not changed and len(current_answers) <= len(previous_answers) and answer == previous_answer:
                last_status = f"识别到 {answer}，但答案区仍是发送前的旧回复"
                self.log(last_status)
                pending_answer = pending_fingerprint = None
            elif answer == pending_answer and fingerprint == pending_fingerprint:
                self.log(f"答案回复已更新且连续两次稳定：{', '.join(answer)}")
                return answer
            else:
                last_status = f"候选答案 {', '.join(answer)}，回复已更新；等待下一次稳定识别"
                self.log(last_status)
                pending_answer, pending_fingerprint = answer, fingerprint
            if self.stop_event.is_set() or time.monotonic() >= deadline:
                break
            if self.wait(recognition_settings["poll_interval"]):
                return None
        if self.stop_event.is_set():
            return None
        raise TimeoutError(
            f"等待答案超过 {recognition_settings['timeout']} 秒。最后状态：{last_status}。"
            "请检查元宝是否已发送回复、答案区域范围和单步 OCR 结果。"
        )

    def question_image(self, cycle, question_number, stage):
        x, y, width, height = self.config["regions"]["question"]
        image = ImageGrab.grab(bbox=(x, y, x + width, y + height))
        image_dir = APP_DIR / "question_images"
        image_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        image_path = image_dir / f"cycle_{cycle:03d}_{stage}_{question_number:03d}_{stamp}.png"
        image.save(image_path)
        return image, image_path

    def click_answer(self, answer):
        if not isinstance(answer, str) or not answer or any(letter not in self.configured_choices() for letter in answer):
            raise RuntimeError(f"答案选项无效：{answer!r}")
        choices = tuple(dict.fromkeys(answer))
        for index, letter in enumerate(choices):
            if self.stop_event.is_set() or (index and self.wait(0.15)):
                return False
            if letter in BUILTIN_CHOICES:
                self.locate_or_click(f"choice_{letter}")
            else:
                target = next((
                    item for item in self.config.get("custom_targets", [])
                    if item.get("kind") == "option" and item.get("code", "").upper() == letter
                ), None)
                if not target:
                    raise RuntimeError(f"答案包含选项 {letter}，请先在“自定义按钮/选项”中新增该选项")
                self.click_custom_target(target)
        return True

    def is_last_question(self):
        workflow = self.config.get("workflow", default_workflow(self.config.get("steps")))
        save_action_present = any(
            item.get("op") == "click_action" and item.get("action") == "save"
            for item in workflow
        )
        if not save_action_present:
            return False
        save_sample = self.config["templates"].get("save")
        if not save_sample or not Path(save_sample).is_file():
            return False
        save_visible = self.locate_template("save") is not None
        self.log(f"末题识别：保存按钮={'可见' if save_visible else '未识别'}")
        return save_visible

    def _workflow_plan(self):
        workflow = self.config.get("workflow", default_workflow(self.config.get("steps")))
        try:
            blocks = parse_workflow_blocks(workflow)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        if not any(item.get("op") not in WORKFLOW_CONTROL_OPS for item in workflow):
            raise RuntimeError("流程里还没有操作，请先添加积木")
        return workflow, blocks

    def _workflow_condition(self, item):
        condition = item.get("condition")
        if condition == "answer_ready":
            matched = bool(self.current_answer)
            self.log(f"条件判断：{WORKFLOW_CONDITIONS[condition]} → {'满足' if matched else '不满足'}")
            return matched
        if condition == "answer_missing":
            matched = not self.current_answer
            self.log(f"条件判断：{WORKFLOW_CONDITIONS[condition]} → {'满足' if matched else '不满足'}")
            return matched
        action = "save" if condition == "save_visible" else item.get("action")
        if condition in ("custom_visible", "custom_missing"):
            target = self.find_custom_target(item.get("target_id"))
            if not target or target.get("mode") != "template":
                raise RuntimeError("自定义样本条件需要有效的图像样本目标")
            visible = self.locate_custom_target(target) is not None
            if condition == "custom_missing":
                visible = not visible
            self.log(f"条件判断：{WORKFLOW_CONDITIONS[condition]}（{target.get('name')}）→ {'满足' if visible else '不满足'}")
            return visible
        if condition not in ("save_visible", "sample_visible", "sample_missing"):
            raise RuntimeError(f"不支持的条件：{condition!r}")
        found = self.locate_template(action)
        visible = found is not None
        if condition == "sample_missing":
            visible = not visible
        state = "满足" if visible else "不满足"
        self.log(f"条件判断：{WORKFLOW_CONDITIONS[condition]}（{ACTION_LABELS[action]}）→ {state}")
        return visible

    def locate_workflow_visual_target(self, item):
        target_kind = item.get("target_kind", "builtin")
        if target_kind == "custom":
            target = self.find_custom_target(item.get("target_id"))
            if not target or target.get("mode") != "template":
                raise RuntimeError("流程目标需要有效的自定义视觉样本")
            return self.locate_custom_target(target), target.get("name", "自定义目标")
        if target_kind != "builtin":
            raise RuntimeError("流程目标的类型设置无效")
        action = item.get("action")
        if action not in ACTION_NAMES or self.config["recognition"].get(action) != "template":
            raise RuntimeError("流程目标需要选择已采集的内置视觉样本")
        return self.locate_template(action), ACTION_LABELS.get(action, action)

    def _execute_workflow_blocks(self, blocks, before_operation=None):
        for block in blocks:
            if self.stop_event.is_set():
                return False
            kind = block["type"]
            if kind == "questions":
                result = self._execute_question_loop(block["body"])
                if result is EXIT_FLOW or result is False:
                    return result
                continue
            if kind == "if":
                matched = self._workflow_condition(block["item"])
                result = self._execute_workflow_blocks(
                    block["yes"] if matched else block["no"], before_operation
                )
                if result is BREAK_LOOP or result is EXIT_FLOW or result is False:
                    return result
                continue
            if kind == "repeat":
                for iteration in range(block["count"]):
                    self.log(f"固定循环第 {iteration + 1}/{block['count']} 次")
                    result = self._execute_workflow_blocks(block["body"], before_operation)
                    if result is BREAK_LOOP or result is EXIT_FLOW or result is False:
                        return result
                continue
            item = block["item"]
            if (
                item.get("op") == "click_action"
                and item.get("action") == "start"
                and self.settings.get("start_mode") == "current_question"
            ):
                self.log("当前题目模式：跳过开始答题积木")
                continue
            result = before_operation(item) if before_operation else None
            if result is None:
                result = self.execute_workflow_item(item)
            if result is BREAK_LOOP:
                return BREAK_LOOP
            if result is EXIT_FLOW:
                return EXIT_FLOW
            if result is False:
                return False
        return True

    def execute_workflow_item(self, item):
        operation = item.get("op")
        if operation == "click_action":
            action = item.get("action")
            if (
                action in ("next", "save", "submit")
                and self._workflow_requires_answer
                and not self.current_answer
            ):
                raise RuntimeError(
                    "本题没有识别到答案，已阻止翻页或提交；请在“如果”分支中添加重试或人工处理"
                )
            if action == "yuanbao_send":
                return self.execute_workflow_item({"op": "send_yuanbao"})
            self.locate_or_click(action)
            if self.stop_event.is_set():
                return False
        elif operation == "wait_template":
            action = item["action"]
            self.log(f"等待画面出现「{ACTION_LABELS[action]}」…")
            if not self.wait_for_template(action):
                return False
            self.log(f"已识别「{ACTION_LABELS[action]}」")
        elif operation == "click_custom":
            if not self.click_custom_action(item.get("target_id")):
                return False
        elif operation == "wait_custom":
            target_id = item.get("target_id")
            target = self.find_custom_target(target_id)
            if not target:
                raise RuntimeError("等待的自定义按钮/选项已删除")
            self.log(f"等待自定义样本出现「{target.get('name')}」…")
            if not self.wait_for_custom_template(target_id):
                return False
            self.log(f"已识别自定义样本「{target.get('name')}」")
        elif operation in ("break_if_target", "break_if_target_missing", "exit_flow_if_target"):
            found, label = self.locate_workflow_visual_target(item)
            visible = bool(found)
            if operation == "break_if_target":
                should_break = visible
            elif operation == "break_if_target_missing":
                should_break = not visible
            else:
                condition = item.get("condition", "visible")
                if condition not in ("visible", "missing"):
                    raise RuntimeError("流程退出条件无效")
                should_break = visible if condition == "visible" else not visible
                if should_break:
                    state = "已识别到" if visible else "未识别到"
                    self.manual_handoff_reason = f"{state}目标「{label}」，流程已退出，请人工接管并检查当前界面。"
                    self.log(self.manual_handoff_reason)
                    return EXIT_FLOW
            if should_break:
                state = "检测到" if visible else "未检测到"
                self.log(f"{state}目标「{label}」，退出逐题循环并继续执行循环后的步骤。")
                return BREAK_LOOP
            state = "已检测到" if visible else "未检测到"
            self.log(f"{state}目标「{label}」，继续当前题目。")
        elif operation == "capture_question":
            image, path = self.question_image(self._cycle_number, self._question_number, "答题")
            self.current_question_image = image
            self.log(f"题目图片已保存：{path}")
        elif operation == "paste_question":
            if self.current_question_image is None:
                raise RuntimeError("没有题图，请先添加「截图并保存题目」")
            copy_image_to_clipboard(self.current_question_image)
            self.log("题目图片已复制到剪贴板")
            self.locate_or_click("yuanbao_input")
            if self.stop_event.is_set():
                return False
            pyautogui.hotkey("ctrl", "v")
            self.log("题图已粘贴到元宝输入框")
        elif operation == "send_yuanbao":
            if self._workflow_tracks_answer:
                self.log("记录发送前答案区基线…")
                self._response_baseline = self.read_response()
            if self.stop_event.is_set():
                return False
            self.current_answer = None
            self.locate_or_click("yuanbao_send")
            self.log("题目已发送给元宝")
        elif operation == "ocr_answer":
            if self._response_baseline is None:
                text = self.read_response()
                answers = self.extract_answers(text, choices=self.configured_choices())
                self.current_answer = answers[-1] if answers else None
            else:
                try:
                    self.current_answer = self.wait_for_new_answer(self._response_baseline)
                except TimeoutError as exc:
                    self.current_answer = None
                    self.log(f"答案等待超时，可用“未识别到答案”条件进入处理分支：{exc}")
                else:
                    self._response_baseline = None
            if self.stop_event.is_set():
                return False
            if not self.current_answer:
                self.log("没有识别到有效答案，等待流程条件分支处理")
                return True
            self.log("识别到答案：" + ", ".join(self.current_answer))
        elif operation == "click_answer":
            if not self.current_answer:
                raise RuntimeError("尚未获取答案，请先添加「读取元宝答案 OCR」")
            if not self.click_answer(self.current_answer):
                return False
        elif operation == "scroll":
            point = item.get("point")
            if not point or len(point) < 2:
                raise RuntimeError("滚轮积木还没有设置鼠标位置")
            amount = int(item.get("amount", -3))
            move_mouse_screen(int(point[0]), int(point[1]))
            pyautogui.scroll(amount)
            self.log(f"滚轮滚动 {amount} 格，鼠标位置 ({point[0]}, {point[1]})")
        elif operation == "wait":
            seconds = max(0.0, float(item.get("seconds", 1)))
            self.log(f"等待 {seconds:g} 秒…")
            if self.wait(seconds):
                return False
        elif operation == "click_point":
            target = item.get("target", item.get("point"))
            button = item.get("button", "left")
            clicks = int(item.get("clicks", 1))
            click_type = "双击" if clicks == 2 else (f"点击 {clicks} 次" if clicks > 2 else "点击")
            for index, (x, y, _score) in enumerate(
                self.resolve_mouse_targets(target, "自定义点击目标"), start=1
            ):
                if self.stop_event.is_set():
                    return False
                click_screen(x, y, button=button, clicks=clicks)
                self.log(f"{click_type}自定义目标第 {index} 个 ({x}, {y})，鼠标键={button}")
        elif operation == "move_mouse":
            target = item.get("target", item.get("point"))
            duration = float(item.get("duration", 0.3))
            for index, (x, y, _score) in enumerate(
                self.resolve_mouse_targets(target, "鼠标移动目标"), start=1
            ):
                if not move_mouse_screen(x, y, duration=duration, stop_event=self.stop_event):
                    return False
                self.log(f"鼠标移动到第 {index} 个命中点 ({x}, {y})，用时 {duration:g} 秒")
        elif operation == "drag":
            start = item.get("start_target", item.get("start"))
            end = item.get("end_target", item.get("end"))
            start_point = self.resolve_mouse_target(start, "拖动起点")
            if self.stop_event.is_set():
                return False
            end_point = self.resolve_mouse_target(end, "拖动终点")
            if self.stop_event.is_set():
                return False
            duration = float(item.get("duration", 0.5))
            button = item.get("button", "left")
            if not drag_screen(start_point[:2], end_point[:2], duration, button, self.stop_event):
                return False
            self.log(
                f"拖动鼠标对象：({start_point[0]}, {start_point[1]}) → "
                f"({end_point[0]}, {end_point[1]})，"
                f"鼠标键={button}，用时 {duration:g} 秒"
            )
        elif operation == "keypress":
            keys = item.get("keys", "enter")
            key_list = [key.strip() for key in keys.split("+") if key.strip()]
            if not key_list:
                raise RuntimeError("按键积木没有设置按键")
            if len(key_list) == 1:
                pyautogui.press(key_list[0])
            else:
                pyautogui.hotkey(*key_list)
            self.log(f"已发送按键：{'+'.join(key_list)}")
        elif operation in ("launch_browser", "launch_ai"):
            is_browser = operation == "launch_browser"
            precise = item.get("window_bounds") is not None
            x, y, width, height = launch_geometry(item)
            timeout = launch_timeout(item)
            if is_browser:
                program = str(item.get("browser_path", "")).strip() or discover_chromium_browser()
                url = str(item.get("url", "")).strip()
                if not re.fullmatch(r"https?://[^/?#\s]+[^\s]*", url, re.IGNORECASE):
                    raise RuntimeError("请填写完整的 http:// 或 https:// 网址")
                args = [program, "--new-window", f"--window-position={x},{y}",
                        f"--window-size={width},{height}", url]
                label = "浏览器"
            else:
                program = str(item.get("app_path", "")).strip()
                args = [program]
                label = "AI 问答应用"
            if not program.lower().endswith(".exe") or not Path(program).is_file():
                raise RuntimeError(f"请选择有效的{label} .exe 文件")
            options = {}
            if precise:
                options.update(position=(x, y), executable=program, report=self.log)
                if is_browser:
                    options["exclude"] = existing_windows()
                elif str(item.get("window_title") or "").strip():
                    options["prior_windows"] = existing_windows()
            if self.stop_event.is_set():
                return False
            process = subprocess.Popen(args, close_fds=True)
            if precise or not is_browser:
                self.log(f"等待{label}窗口并调整位置…")
                title = resize_process_window(
                    process.pid, width, height, title_contains="" if is_browser else item.get("window_title", ""),
                    timeout=timeout, stop_event=self.stop_event, **options,
                )
                if self.stop_event.is_set():
                    return False
                if not title:
                    hint = "请检查是否打开了新窗口" if is_browser else "请检查窗口标题关键词"
                    raise RuntimeError(f"{label}已启动，但没有找到可调整的窗口；{hint}")
            if precise:
                self.log(f"{label}已完成窗口定位。")
            else:
                self.log(f"已启动{label}，窗口尺寸 {width}×{height}。")
        elif operation == "send_answer_format":
            instruction = str(item.get("instruction", ANSWER_FORMAT_INSTRUCTION)).strip()
            if not instruction:
                raise RuntimeError("答案格式指令不能为空")
            if self.stop_event.is_set():
                return False
            self.locate_or_click("yuanbao_input")
            if self.stop_event.is_set():
                return False
            copy_text_to_clipboard(instruction)
            pyautogui.hotkey("ctrl", "v")
            if self.wait(0.2):
                return False
            pyautogui.press("enter")
            self.log("已向 AI 问答应用发送答案格式指令。")
        else:
            raise RuntimeError(f"不支持的流程积木：{operation}")
        if operation in (
            "click_action", "click_custom", "paste_question", "send_yuanbao", "click_point", "move_mouse", "drag",
            "scroll", "click_answer", "keypress", "launch_browser", "launch_ai", "send_answer_format",
        ):
            if self.wait(float(self.settings["action_delay"])):
                return False
        return True

    def run_workflow(self, cycle, max_questions):
        workflow, blocks = self._workflow_plan()
        self._max_questions = max_questions
        self._ran_question_loop = False
        self._cycle_number = cycle
        self._reset_question(1)
        self._workflow_tracks_answer = any(item.get("op") == "ocr_answer" for item in workflow)
        self._workflow_requires_answer = (
            self._workflow_tracks_answer and any(item.get("op") == "click_answer" for item in workflow)
        )
        return self._execute_workflow_blocks(blocks)

    def _execute_question_loop(self, question_blocks):
        if not question_blocks:
            return True
        cycle, max_questions = self._cycle_number, self._max_questions
        # Keep an answer or screenshot prepared before the first loop.
        if self._ran_question_loop:
            self._reset_question(1)
        self._ran_question_loop = True
        repeatable = workflow_has_next(question_blocks)
        question_limit = max_questions if repeatable else min(max_questions, 1)
        for number in range(1, question_limit + 1):
            if self.stop_event.is_set():
                return False
            if number > 1:
                self._reset_question(number)
            self.log(f"第 {cycle} 轮，第 {number} 题…")
            last_page = self.is_last_question()
            def execute_question_operation(item):
                nonlocal last_page
                is_next = item.get("op") == "click_action" and item.get("action") == "next"
                if is_next:
                    last_page = last_page or number >= max_questions or self.is_last_question()
                    if last_page:
                        self.log("已到末题或题数上限，跳过下一题。")
                        return True
                try:
                    return self.execute_workflow_item(item)
                except (RuntimeError, TimeoutError):
                    if not is_next or not self.is_last_question():
                        raise
                    last_page = True
                    self.log("下一题已替换为保存，完成本题剩余步骤。")
                    return True

            result = self._execute_workflow_blocks(question_blocks, execute_question_operation)
            if result is EXIT_FLOW:
                return EXIT_FLOW
            if result is False:
                return False
            if result is BREAK_LOOP:
                break
            if last_page or not repeatable:
                self.log("当前题目已完成，退出逐题循环。")
                break

        return True

    def solve_question(self, cycle, question_number, stage, click_next=True):
        answer = None
        if self.step_enabled("capture_question"):
            image, path = self.question_image(cycle, question_number, stage)
            self.log(f"题目图片已保存：{path}")
            answer = self.ask_yuanbao(image)
        else:
            self.log("已关闭题目截图步骤，跳过题目识别和答案流程。")
        if self.stop_event.is_set():
            return False
        if answer and self.step_enabled("answer_click"):
            if not self.click_answer(answer):
                return False
        if click_next and self.step_enabled("next"):
            if self.is_last_question():
                return "last"
            self.locate_or_click("next")
        return not self.wait(float(self.settings["action_delay"]))

    def finish_cycle(self):
        for step in ("save", "submit", "confirm", "return_list"):
            if self.step_enabled(step):
                self.locate_or_click(step)
                if self.wait(float(self.settings["action_delay"])):
                    return False
        return True

    def run(self):
        cycles_limit = int(self.settings["cycles"])
        max_questions = int(self.settings["max_questions"])
        cycle = 0
        while not self.stop_event.is_set() and (cycles_limit == 0 or cycle < cycles_limit):
            cycle += 1
            self.log(f"开始第 {cycle} 轮…")
            result = self.run_workflow(cycle, max_questions)
            if result is EXIT_FLOW:
                return EXIT_FLOW
            if not result:
                return
            if cycles_limit == 0 or cycle < cycles_limit:
                self.wait(float(self.settings["action_delay"]))
        self.log("自动答题循环已完成。")


class QuizAutomatorApp:
    def __init__(self, root):
        self.root = root
        self.root.title("自动刷题助手")
        scale = max(1.0, self.root.winfo_fpixels("1i") / 96)
        width = min(int(1000 * scale), self.root.winfo_screenwidth() - 32)
        height = min(int(735 * scale), self.root.winfo_screenheight() - int(84 * scale))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(width, int(740 * scale)), min(height, int(510 * scale)))
        self.profiles, self.active_profile = load_profile_store()
        self.config = copy.deepcopy(self.profiles[self.active_profile])
        self.picker = ScreenPicker(root)
        self.stop_event = threading.Event()
        self.worker = None
        self.space_monitor = None
        self.test_worker = None
        self.messages = queue.Queue()
        self.region_status = {}
        self.point_status = {}
        self.recognition_vars = {}
        self.target_setting_vars = {}
        self.scale = scale
        self.previous_profile = next((name for name in self.profiles if name != self.active_profile), None)
        self.workflow_listbox = None
        self.workflow_block_clipboard = None
        self.workflow_full_clipboard = None
        self.workflow_undo = []
        self.workflow_popup = None
        self.insert_position = tk.StringVar(root, value="选中行后")
        self._cut_from_top = False

        self._build_ui()
        self._log_timer = self.root.after(150, self._drain_messages)
        self.root.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event):
        if event.widget is self.root:
            self.stop_event.set()
            self.root.after_cancel(self._log_timer)

    def _build_ui(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background="#f4f6fa", foreground="#192d46", font="TkDefaultFont")
        style.configure("TButton", background="#ffffff", bordercolor="#ced8e4", padding=(8, 5), width=0)
        style.map("TButton", background=[("active", "#e6eefc")])
        style.configure("Primary.TButton", background="#225bc5", foreground="white", bordercolor="#225bc5")
        style.configure("Stop.TButton", foreground="#a12b35")
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Section.TButton", anchor="w", padding=(12, 8))
        style.configure("TMenubutton", width=0, padding=(7, 5), background="#ffffff", bordercolor="#ced8e4")
        style.map("TMenubutton", background=[("active", "#e6eefc")])
        style.configure("Treeview", rowheight=round(27 * self.scale), background="white", fieldbackground="white")
        style.map("Treeview", background=[("selected", "#225bc5")], foreground=[("selected", "white")])
        style.map("Primary.TButton", background=[("disabled", "#96abc9"), ("active", "#1546a2")])
        style.configure("Note.TLabel", foreground="#546780")
        style.configure("TNotebook", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 7), background="#e7ecf4")
        style.map("TNotebook.Tab", background=[("selected", "#ffffff")], foreground=[("selected", "#174fae")])
        style.map("TCombobox", fieldbackground=[("readonly", "white")])
        style.map("TEntry", fieldbackground=[("invalid", "#ffeded")])
        bar = ttk.Frame(self.root, padding=(14, 12))
        bar.pack(fill="x")
        ttk.Label(bar, text="当前方案", style="Title.TLabel").pack(side="left")
        self.profile_var = tk.StringVar(value=self.active_profile)
        self.profile_selector = ttk.Combobox(
            bar, textvariable=self.profile_var, values=tuple(self.profiles), state="readonly", width=16
        )
        self.profile_selector.pack(side="left", padx=(10, 6))
        self.profile_selector.bind("<<ComboboxSelected>>", lambda _event: self._switch_profile())
        self.previous_button = ttk.Button(bar, text="切回上个方案", command=self._previous_profile)
        self.previous_button.pack(side="left", padx=3)
        ttk.Button(bar, text="保存方案", command=self._save_current_profile).pack(side="left", padx=3)
        manage = ttk.Menubutton(bar, text="管理方案")
        menu = tk.Menu(manage, tearoff=False)
        for label, command in (("新建空白方案", self._new_profile), ("复制当前方案", self._copy_profile),
                               ("重命名", self._rename_profile), ("删除方案", self._delete_profile)):
            menu.add_command(label=label, command=command)
        menu.add_separator()
        menu.add_command(label="导出当前方案包…", command=self._export_current_profile)
        menu.add_command(label="导出全部方案包…", command=self._export_all_profile_packages)
        menu.add_command(label="导入方案包…", command=self._import_profile_package)
        manage.configure(menu=menu)
        manage.pack(side="left", padx=3)
        self._refresh_profile_choices()
        self.stop_button = ttk.Button(bar, text="停止", command=self.stop, style="Stop.TButton", state="disabled")
        self.stop_button.pack(side="right")
        self.start_button = ttk.Button(bar, text="开始流程", command=self.start, style="Primary.TButton")
        self.start_button.pack(side="right", padx=8)
        self.check_button = ttk.Button(bar, text="检查流程", command=self._check_workflow)
        self.check_button.pack(side="right")

        # Keep the latest result visible even when the log is folded.
        footer = ttk.Frame(self.root, padding=(12, 6))
        footer.pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(value="就绪")
        self.log_toggle = ttk.Button(footer, text="展开日志", command=self._toggle_log)
        self.log_toggle.pack(side="right")
        self.clear_log = ttk.Button(footer, text="清空", command=self._clear_log)
        ttk.Label(footer, textvariable=self.status_var, style="Note.TLabel", width=1, anchor="w").pack(
            fill="x", expand=True, side="left", padx=(4, 8)
        )
        self.log_frame = ttk.Frame(self.root, padding=(12, 0))
        self.log_box = self._log_panel(self.log_frame, 5)
        notebook = self.notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=12)
        self.steps_tab = ttk.Frame(notebook, padding=10)
        self.targets_tab = ttk.Frame(notebook, padding=10)
        self.runtime_tab, runtime = self._scrollable_tab(notebook)
        notebook.add(self.steps_tab, text="流程")
        notebook.add(self.targets_tab, text="识别目标")
        notebook.add(self.runtime_tab, text="运行设置")
        self._build_settings(runtime)
        self.test_section = self._collapsible_section(runtime, "单步测试与诊断")
        self._build_step_test(self.test_section)
        self._build_targets(self.targets_tab)
        self._build_steps(self.steps_tab)

    def _toggle_log(self, show=None):
        if show is None:
            show = not self.log_frame.winfo_manager()
        if show:
            self.log_frame.pack(side="bottom", fill="x", before=self.notebook)
            self.clear_log.pack(side="right", padx=6, after=self.log_toggle)
            self.log_box.see("end")
        else:
            self.log_frame.pack_forget()
            self.clear_log.pack_forget()
        self.log_toggle.configure(text="收起日志" if show else "展开日志")

    def _clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _set_running(self, running):
        self.start_button.configure(state="disabled" if running else "normal")
        self.check_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")
        self.profile_selector.configure(state="disabled" if running else "readonly")
        self.previous_button.configure(state="disabled" if running or not self.previous_profile else "normal")

    @staticmethod
    def _collapsible_section(parent, title, expanded=False):
        section = ttk.Frame(parent)
        section.pack(fill="x", pady=(0, 7))
        content = ttk.Frame(section, padding=(12, 5, 8, 8))
        expanded_var = tk.BooleanVar(master=parent, value=expanded)

        def toggle():
            if expanded_var.get():
                content.pack_forget()
                expanded_var.set(False)
                button.configure(text=f"＋  {title}")
            else:
                content.pack(fill="x", padx=3)
                expanded_var.set(True)
                button.configure(text=f"−  {title}")

        section.expanded_var = expanded_var
        section.toggle_section = toggle
        content.expanded_var = expanded_var
        content.toggle_section = toggle
        button = ttk.Button(section, text=(f"−  {title}" if expanded else f"＋  {title}"), command=toggle,
                            style="Section.TButton")
        button.pack(fill="x")
        if expanded:
            content.pack(fill="x", padx=3)
        return content

    @staticmethod
    def _log_panel(frame, height):
        panel = ttk.Frame(frame)
        panel.pack(fill="both", expand=height > 5, pady=(5, 0))
        box = tk.Text(panel, height=height, width=1, wrap="word", state="disabled",
                      font="TkDefaultFont", background="#ffffff", foreground="#314763",
                      padx=9, pady=5, borderwidth=0, highlightthickness=1, highlightbackground="#ced8e4")
        scrollbar = ttk.Scrollbar(panel, orient="vertical", command=box.yview)
        box.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        box.pack(side="left", fill="both", expand=True)
        return box

    def _scrollable_tab(self, parent, padding=12):
        outer = ttk.Frame(parent)
        canvas = tk.Canvas(outer, width=1, height=1, highlightthickness=0, borderwidth=0, background="#f4f6fa")
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        outer.scroll_canvas = canvas
        canvas.pack(side="left", fill="both", expand=True)
        content = ttk.Frame(canvas, padding=padding)
        content.scroll_canvas = canvas
        window = canvas.create_window((0, 0), window=content, anchor="nw")

        def update_scroll(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            if content.winfo_reqheight() > canvas.winfo_height():
                if not scrollbar.winfo_manager():
                    scrollbar.pack(side="right", fill="y", before=canvas)
            else:
                if scrollbar.winfo_manager():
                    scrollbar.pack_forget()
                canvas.yview_moveto(0)

        def fit_width(event):
            canvas.itemconfigure(window, width=event.width)
            update_scroll()

        def wheel(event):
            if str(event.widget).startswith(str(outer) + ".") and content.winfo_height() > canvas.winfo_height():
                canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

        content.bind("<Configure>", update_scroll)
        canvas.bind("<Configure>", fit_width)
        self.root.bind("<MouseWheel>", wheel, add="+")
        return outer, content

    def _open_settings(self, section):
        self.notebook.select(self.runtime_tab)
        if not section.expanded_var.get():
            section.toggle_section()
        content = section.master.master
        content.update_idletasks()
        content.scroll_canvas.yview_moveto(section.master.winfo_y() / max(1, content.winfo_height()))

    def _split_editor(self, frame, left_width, left_min):
        panes = tk.PanedWindow(frame, orient="horizontal", background="#d7e0ec", borderwidth=0,
                               sashwidth=5, sashrelief="flat", opaqueresize=True)
        panes.pack(fill="both", expand=True)
        left = ttk.Frame(panes, padding=(0, 0, 12, 0))
        right = ttk.Frame(panes, padding=(12, 0, 0, 0))
        panes.add(left, width=round(left_width * self.scale), minsize=round(left_min * self.scale), stretch="always")
        panes.add(right, width=round((940 - left_width) * self.scale), minsize=round(310 * self.scale), stretch="always")
        for panel in (left, right):
            panel.columnconfigure(0, weight=1)
            panel.rowconfigure(1, weight=1)
        viewport, detail = self._scrollable_tab(right, padding=(0, 3, 8, 6))
        viewport.grid(row=1, column=0, sticky="nsew")
        detail.columnconfigure(1, weight=1)
        return left, right, detail

    def _workflow_busy(self):
        return bool(
            (self.worker and self.worker.is_alive())
            or (self.test_worker and self.test_worker.is_alive())
        )

    def _capture_form_values(self):
        self.config["settings"] = self._collect_settings()
        target_settings = self.config.setdefault("recognition_settings", {})
        for name, variables in self.target_setting_vars.items():
            target_settings[name] = self._read_recognition_setting_vars(variables, ACTION_LABELS[name])

    @staticmethod
    def _read_recognition_setting_vars(variables, label):
        try:
            values = {key: float(variable.get()) for key, variable in variables.items()}
        except ValueError as exc:
            raise ValueError(f"“{label}”的识别参数必须是数字") from exc
        if values.get("timeout", 0) <= 0:
            raise ValueError(f"“{label}”的超时必须大于 0 秒")
        if values.get("poll_interval", 0) <= 0:
            raise ValueError(f"“{label}”的识别间隔必须大于 0 秒")
        if not 0 < values.get("match_threshold", 0) <= 1:
            raise ValueError(f"“{label}”的样本阈值必须大于 0 且不超过 1")
        return values

    def _persist_active_profile(self):
        self.profiles[self.active_profile] = copy.deepcopy(self.config)
        save_profile_store(self.profiles, self.active_profile)

    def _refresh_profile_choices(self):
        self.profile_selector.configure(values=tuple(self.profiles))
        self.profile_var.set(self.active_profile)
        if self.previous_profile not in self.profiles or self.previous_profile == self.active_profile:
            self.previous_profile = next((name for name in self.profiles if name != self.active_profile), None)
        self.previous_button.configure(state="normal" if self.previous_profile else "disabled")

    def _previous_profile(self):
        if self.previous_profile in self.profiles:
            self.profile_var.set(self.previous_profile)
            self._switch_profile()

    def _refresh_ui_from_config(self):
        self.workflow_undo.clear()
        self._cut_from_top = False
        self.insert_position.set("选中行后")
        for key, variable in self.region_status.items():
            variable.set(self._format_region(self.config["regions"].get(key)))
        for key, variable in self.point_status.items():
            variable.set(self._format_point(self.config["points"].get(key)))
        for key, variable in self.recognition_vars.items():
            variable.set(self._format_recognition(self.config["recognition"].get(key, "coordinate")))
        configured = self.config.get("recognition_settings", {})
        for key, variables in self.target_setting_vars.items():
            target_values = configured.get(key, {})
            fallback_keys = {
                "timeout": "response_timeout",
                "poll_interval": "poll_interval",
                "match_threshold": "match_threshold",
            }
            for setting_key, variable in variables.items():
                fallback = self.config["settings"].get(
                    fallback_keys[setting_key], DEFAULT_CONFIG["settings"][fallback_keys[setting_key]]
                )
                variable.set(str(target_values.get(setting_key, fallback)))
        for key, variable in self.setting_vars.items():
            variable.set(str(self.config["settings"].get(key, DEFAULT_CONFIG["settings"][key])))
        start_mode = self.config["settings"].get("start_mode", "start_button")
        self.start_mode_var.set(next(
            (label for label, value in START_MODE_LABELS.items() if value == start_mode),
            "点击开始答题",
        ))
        engine = self.config["settings"].get("ocr_engine", "windows")
        self.ocr_engine_var.set(next(
            (label for label, value in OCR_ENGINE_LABELS.items() if value == engine),
            "Windows OCR",
        ))
        self.tesseract_var.set(self.config["settings"].get("tesseract_cmd", ""))
        self._refresh_engine_fields()
        self._refresh_target_list()
        self._draw_workflow(0)

    def _switch_profile(self):
        if self._workflow_busy():
            messagebox.showinfo("无法切换", "请先停止运行或等待单步测试完成。", parent=self.root)
            self.profile_var.set(self.active_profile)
            return
        target = self.profile_var.get().strip()
        if target not in self.profiles:
            self.profile_var.set(self.active_profile)
            return
        try:
            self._capture_form_values()
            self._persist_active_profile()
        except (ValueError, OSError) as exc:
            messagebox.showerror("方案保存失败", str(exc), parent=self.root)
            self.profile_var.set(self.active_profile)
            return
        self.previous_profile, self.active_profile = self.active_profile, target
        self.config = copy.deepcopy(self.profiles[target])
        self._refresh_profile_choices()
        self._refresh_ui_from_config()
        try:
            self._persist_active_profile()
            self.status_var.set(f"当前方案：{self.active_profile}")
        except OSError as exc:
            messagebox.showerror("方案切换失败", str(exc), parent=self.root)

    def _save_current_profile(self):
        try:
            self._capture_form_values()
            self._persist_active_profile()
            self.status_var.set(f"已保存方案：{self.active_profile}")
        except (ValueError, OSError) as exc:
            messagebox.showerror("方案保存失败", str(exc), parent=self.root)

    def _ask_profile_name(self, title, prompt, initialvalue=""):
        return simpledialog.askstring(title, prompt, initialvalue=initialvalue, parent=self.root)

    def _new_profile(self):
        if self._workflow_busy():
            messagebox.showinfo("无法新建", "请先停止运行或等待单步测试完成。", parent=self.root)
            return
        name = self._ask_profile_name("新建方案", "输入新方案名称")
        if name is None:
            return
        name = name.strip()
        if not name or name in self.profiles:
            messagebox.showerror("方案名称无效", "名称不能为空，也不能与已有方案重名。", parent=self.root)
            return
        try:
            self._capture_form_values()
            self._persist_active_profile()
            self.profiles[name] = copy.deepcopy(DEFAULT_CONFIG)
            self.profiles[name]["workflow"] = []
            self.profiles[name]["settings"].update(cycles=1, max_questions=1)
            self.previous_profile, self.active_profile = self.active_profile, name
            self.config = copy.deepcopy(self.profiles[name])
            save_profile_store(self.profiles, self.active_profile)
            self._refresh_profile_choices()
            self._refresh_ui_from_config()
        except (ValueError, OSError) as exc:
            messagebox.showerror("新建方案失败", str(exc), parent=self.root)

    def _copy_profile(self):
        if self._workflow_busy():
            messagebox.showinfo("无法复制", "请先停止运行或等待单步测试完成。", parent=self.root)
            return
        name = self._ask_profile_name("复制方案", "输入副本名称", f"{self.active_profile} 副本")
        if name is None:
            return
        name = name.strip()
        if not name or name in self.profiles:
            messagebox.showerror("方案名称无效", "名称不能为空，也不能与已有方案重名。", parent=self.root)
            return
        try:
            self._capture_form_values()
            self._persist_active_profile()
            self.profiles[name] = copy.deepcopy(self.config)
            self.previous_profile, self.active_profile = self.active_profile, name
            self.config = copy.deepcopy(self.profiles[name])
            save_profile_store(self.profiles, self.active_profile)
            self._refresh_profile_choices()
            self._refresh_ui_from_config()
        except (ValueError, OSError) as exc:
            messagebox.showerror("复制方案失败", str(exc), parent=self.root)

    def _rename_profile(self):
        if self._workflow_busy():
            messagebox.showinfo("无法重命名", "请先停止运行或等待单步测试完成。", parent=self.root)
            return
        if self.active_profile == "旧版配置":
            messagebox.showinfo("保留旧版配置", "旧版配置固定保留，复制后可按需要重命名副本。", parent=self.root)
            return
        name = self._ask_profile_name("重命名方案", "输入新名称", self.active_profile)
        if name is None:
            return
        name = name.strip()
        if not name or (name in self.profiles and name != self.active_profile):
            messagebox.showerror("方案名称无效", "名称不能为空，也不能与已有方案重名。", parent=self.root)
            return
        try:
            self._capture_form_values()
            old_name = self.active_profile
            self.profiles[name] = copy.deepcopy(self.config)
            if old_name != name:
                del self.profiles[old_name]
            self.active_profile = name
            save_profile_store(self.profiles, self.active_profile)
            self._refresh_profile_choices()
        except (ValueError, OSError) as exc:
            messagebox.showerror("重命名失败", str(exc), parent=self.root)

    def _delete_profile(self):
        if self._workflow_busy():
            messagebox.showinfo("无法删除", "请先停止运行或等待单步测试完成。", parent=self.root)
            return
        if self.active_profile == "旧版配置":
            messagebox.showinfo("保留旧版配置", "旧版配置会一直保留，方便随时切回。", parent=self.root)
            return
        if len(self.profiles) <= 1:
            messagebox.showinfo("无法删除", "至少需要保留一个方案。", parent=self.root)
            return
        if not messagebox.askyesno("删除方案", f"确定删除方案“{self.active_profile}”吗？", parent=self.root):
            return
        del self.profiles[self.active_profile]
        self.active_profile = next(iter(self.profiles))
        self.config = copy.deepcopy(self.profiles[self.active_profile])
        try:
            save_profile_store(self.profiles, self.active_profile)
            self._refresh_profile_choices()
            self._refresh_ui_from_config()
        except OSError as exc:
            messagebox.showerror("删除失败", str(exc), parent=self.root)

    def _export_current_profile(self):
        if self._workflow_busy():
            messagebox.showinfo("无法导出", "请先停止运行或等待单步测试完成。", parent=self.root)
            return
        try:
            self._capture_form_values()
            self._persist_active_profile()
        except (ValueError, OSError) as exc:
            messagebox.showerror("方案保存失败", str(exc), parent=self.root)
            return
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", self.active_profile).strip(" .") or "方案"
        destination = filedialog.asksaveasfilename(
            parent=self.root,
            title="导出当前方案包",
            initialdir=str(APP_DIR),
            initialfile=f"{safe_name}.quiz-profile.zip",
            defaultextension=".zip",
            filetypes=(("方案分享包", "*.zip"), ("所有文件", "*.*")),
        )
        if not destination:
            return
        try:
            result = export_profile_package(self.active_profile, self.config, APP_DIR, destination)
            self.status_var.set(f"方案包已导出：{result.name}")
            messagebox.showinfo("导出完成", f"方案和引用的样本已打包：\n{result}", parent=self.root)
        except (OSError, ValueError) as exc:
            messagebox.showerror("导出失败", str(exc), parent=self.root)

    def _export_all_profile_packages(self):
        if self._workflow_busy():
            messagebox.showinfo("无法导出", "请先停止运行或等待单步测试完成。", parent=self.root)
            return
        try:
            self._capture_form_values()
            self._persist_active_profile()
        except (ValueError, OSError) as exc:
            messagebox.showerror("方案保存失败", str(exc), parent=self.root)
            return
        directory = filedialog.askdirectory(parent=self.root, title="选择方案分享包保存文件夹")
        if not directory:
            return
        written = []
        used_names = set()
        try:
            for profile_name, profile_config in self.profiles.items():
                safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", profile_name).strip(" .") or "方案"
                candidate = f"{safe_name}.quiz-profile.zip"
                suffix = 2
                while candidate.casefold() in used_names:
                    candidate = f"{safe_name}_{suffix}.quiz-profile.zip"
                    suffix += 1
                used_names.add(candidate.casefold())
                written.append(export_profile_package(
                    profile_name, profile_config, APP_DIR, Path(directory) / candidate
                ))
            self.status_var.set(f"已导出 {len(written)} 个方案包")
            messagebox.showinfo(
                "导出完成", f"已为 {len(written)} 个方案分别创建 ZIP 分享包。\n保存位置：\n{directory}",
                parent=self.root,
            )
        except (OSError, ValueError) as exc:
            messagebox.showerror("导出失败", f"{exc}\n已成功生成 {len(written)} 个方案包。", parent=self.root)

    def _import_profile_package(self):
        if self._workflow_busy():
            messagebox.showinfo("无法导入", "请先停止运行或等待单步测试完成。", parent=self.root)
            return
        package_path = filedialog.askopenfilename(
            parent=self.root,
            title="导入方案分享包",
            filetypes=(("方案分享包", "*.zip"), ("所有文件", "*.*")),
        )
        if not package_path:
            return
        try:
            self._capture_form_values()
            self._persist_active_profile()
            imported_name, imported_config, _installed_dir = import_profile_package(package_path, APP_DIR)
            profile_name = unique_profile_name(imported_name, self.profiles)
            imported_config = normalize_config(imported_config, project_dir=APP_DIR)
            self.profiles[profile_name] = imported_config
            self.previous_profile, self.active_profile = self.active_profile, profile_name
            self.config = copy.deepcopy(imported_config)
            save_profile_store(self.profiles, self.active_profile)
            self._refresh_profile_choices()
            self._refresh_ui_from_config()
            self.status_var.set(f"已导入方案：{profile_name}")
            messagebox.showinfo(
                "导入完成",
                f"方案“{imported_name}”已导入为“{profile_name}”，其样本已安装到本机独立目录。",
                parent=self.root,
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            messagebox.showerror("导入失败", str(exc), parent=self.root)

    def _build_steps(self, frame):
        left, right, self.workflow_detail_frame = self._split_editor(frame, 525, 335)
        toolbar = ttk.Frame(left)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(toolbar, text="流程积木", style="Title.TLabel").pack(side="left", padx=(0, 10))
        add_button = ttk.Menubutton(toolbar, text="＋ 添加积木")
        add_menu = tk.Menu(add_button, tearoff=False)
        add_button.configure(menu=add_menu)

        def add_simple(menu, label, op):
            menu.add_command(label=label, command=lambda operation=op: self._add_workflow_item(operation))

        question_menu = tk.Menu(add_menu, tearoff=False)
        for label, op in (("截取题目", "capture_question"), ("粘贴题图", "paste_question"),
                          ("发送给元宝", "send_yuanbao"), ("读取答案 OCR", "ocr_answer"),
                          ("点击识别答案", "click_answer")):
            add_simple(question_menu, label, op)
        add_menu.add_cascade(label="题目与答案", menu=question_menu)
        launch_menu = tk.Menu(add_menu, tearoff=False)
        add_simple(launch_menu, "启动浏览器并打开网址", "launch_browser")
        add_simple(launch_menu, "启动 AI 问答应用", "launch_ai")
        add_menu.add_cascade(label="启动应用", menu=launch_menu)
        add_simple(add_menu, "发送答案格式指令", "send_answer_format")
        add_menu.add_cascade(label="点击按钮或选项", menu=self._target_action_menu(add_menu))
        add_menu.add_cascade(label="等待样本出现", menu=self._target_action_menu(add_menu, wait=True))
        mouse_menu = tk.Menu(add_menu, tearoff=False)
        for label, op in (("点击坐标或样本", "click_point"), ("滚动鼠标滚轮", "scroll"),
                          ("移动/悬停鼠标", "move_mouse"), ("拖动鼠标对象", "drag"),
                          ("按键或快捷键", "keypress"), ("等待指定秒数", "wait")):
            add_simple(mouse_menu, label, op)
        add_menu.add_cascade(label="鼠标、键盘与等待", menu=mouse_menu)
        control_menu = tk.Menu(add_menu, tearoff=False)
        control_menu.add_command(label="逐题循环", command=lambda: self._add_workflow_control("loop_start"))
        control_menu.add_command(label="条件分支", command=lambda: self._add_workflow_control("if_start"))
        control_menu.add_command(label="固定次数循环", command=lambda: self._add_workflow_control("repeat_start"))
        control_menu.add_command(
            label="识别到目标后退出逐题循环",
            command=lambda: self._add_workflow_item("break_if_target"),
        )
        control_menu.add_command(
            label="未识别到目标后退出逐题循环",
            command=lambda: self._add_workflow_item("break_if_target_missing"),
        )
        control_menu.add_command(
            label="目标命中时退出流程并提示人工接管",
            command=lambda: self._add_workflow_item("exit_flow_if_target"),
        )
        add_menu.add_cascade(label="条件与循环", menu=control_menu)
        add_button.pack(side="left")
        position = ttk.Combobox(toolbar, textvariable=self.insert_position, state="readonly", width=8,
                                values=("选中行后", "选中行前", "流程开头", "流程末尾"))
        position.pack(side="left", padx=(5, 0))
        position.bind("<<ComboboxSelected>>", lambda _e: self.workflow_listbox.focus_set())
        clipboard_button = ttk.Menubutton(toolbar, text="更多")
        clipboard_menu = tk.Menu(clipboard_button, tearoff=False)
        clipboard_menu.add_command(label="撤销上次积木编辑", accelerator="Ctrl+Z", command=self._undo_workflow)
        clipboard_menu.add_separator()
        clipboard_menu.add_command(label="复制整套流程", command=self._copy_full_workflow)
        clipboard_menu.add_command(label="粘贴整套流程（替换当前）", command=self._paste_full_workflow)
        clipboard_menu.add_separator()
        clipboard_menu.add_command(label="恢复推荐流程", command=self._reset_workflow)
        clipboard_button.configure(menu=clipboard_menu)
        clipboard_button.pack(side="right")
        self.flow_title = tk.StringVar()
        ttk.Label(toolbar, textvariable=self.flow_title, style="Note.TLabel").pack(side="left", padx=10)

        list_frame = ttk.Frame(left)
        list_frame.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical")
        self.workflow_listbox = tk.Listbox(
            list_frame, height=5, width=1, exportselection=False, yscrollcommand=scrollbar.set,
            selectmode="browse", font=("Microsoft YaHei UI", 10), activestyle="none",
            highlightbackground="#ced8e4", highlightcolor="#4678c9", highlightthickness=1,
            relief="flat", borderwidth=0, selectborderwidth=3, selectbackground="#225bc5",
            foreground="#203652", selectforeground="white",
        )
        scrollbar.configure(command=self.workflow_listbox.yview)
        self.workflow_listbox.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.drop_line = tk.Frame(self.workflow_listbox, bg="#225bc5", height=3)
        self.workflow_listbox.bind("<<ListboxSelect>>", self._workflow_selection_changed)
        self.workflow_listbox.bind("<ButtonPress-1>", self._workflow_drag_begin)
        self.workflow_listbox.bind("<B1-Motion>", self._workflow_drag_move)
        self.workflow_listbox.bind("<ButtonRelease-1>", self._workflow_drag_end)
        self.workflow_listbox.bind("<Double-Button-1>", lambda _e: self._configure_workflow_item())
        self.workflow_listbox.bind("<Button-3>", self._workflow_context_menu)

        def shortcut(command):
            def invoke(_event):
                command()
                return "break"
            return invoke

        for key, command in (
            ("Delete", self._delete_workflow_item), ("Control-d", self._duplicate_workflow_item),
            ("Control-c", self._copy_workflow_block), ("Control-x", self._cut_workflow_block),
            ("Control-v", self._paste_workflow_block), ("Control-z", self._undo_workflow),
            ("Control-Up", lambda: self._move_workflow_item(-1)),
            ("Control-Down", lambda: self._move_workflow_item(1)),
            ("Return", self._configure_workflow_item),
        ):
            self.workflow_listbox.bind(f"<{key}>", shortcut(command))
            if key.startswith("Control-") and len(key.split("-")[1]) == 1:
                self.workflow_listbox.bind(f"<Control-{key[-1].upper()}>", shortcut(command))
        controls = ttk.Frame(left)
        controls.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        actions = (("上移", lambda: self._move_workflow_item(-1)),
                   ("下移", lambda: self._move_workflow_item(1)),
                   ("剪切", self._cut_workflow_block),
                   ("复制", self._copy_workflow_block),
                   ("粘贴", self._paste_workflow_block),
                   ("删除", self._delete_workflow_item))
        for col, (label, command) in enumerate(actions):
            controls.columnconfigure(col, weight=1, uniform="edit")
            ttk.Button(controls, text=label, command=command, width=4).grid(
                row=0, column=col, sticky="ew", padx=2)
        heading = ttk.Frame(right)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(heading, text="步骤配置", style="Title.TLabel").pack(side="left")
        self.test_item_button = ttk.Button(heading, text="测试选中积木", command=self._test_workflow_item)
        self.test_item_button.pack(side="right")
        self._draw_workflow()

    def _workflow_context_menu(self, event):
        box = self.workflow_listbox
        box.focus_set()
        index = box.nearest(event.y) if box.size() else None
        if index is not None:
            box.selection_clear(0, "end")
            box.selection_set(index)
            box.activate(index)
            self._workflow_selection_changed()
        editable = self._workflow_block_range(index) is not None
        # Keep the menu and its Python callbacks alive until the next popup.
        if self.workflow_popup is not None:
            self.workflow_popup.destroy()
        menu = self.workflow_popup = tk.Menu(box, tearoff=False)
        for label, key, command, enabled in (
            ("剪切", "Ctrl+X", self._cut_workflow_block, editable),
            ("复制", "Ctrl+C", self._copy_workflow_block, editable),
            ("粘贴到此行前", "", lambda: self._paste_workflow_block("选中行前"), self.workflow_block_clipboard),
            ("粘贴到此行后", "Ctrl+V", lambda: self._paste_workflow_block("选中行后"), self.workflow_block_clipboard),
            ("创建副本", "Ctrl+D", self._duplicate_workflow_item, editable),
            ("删除", "Del", self._delete_workflow_item, editable),
            ("撤销上次积木编辑", "Ctrl+Z", self._undo_workflow, self.workflow_undo),
        ):
            menu.add_command(label=label, accelerator=key, command=command,
                             state="normal" if enabled else "disabled")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _workflow_selection_changed(self, _event=None):
        index = self._workflow_selected_index()
        if self._cut_from_top and index != 0:
            if self.insert_position.get() == "选中行前":
                self.insert_position.set("选中行后")
            self._cut_from_top = False
        self._render_workflow_details(index)

    def _workflow_detail_entry(self, parent, row, label, value, key, cast=float):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        variable = tk.StringVar(value=str(value))
        entry = ttk.Entry(parent, textvariable=variable, width=16)
        entry.grid(row=row, column=1, sticky="ew", pady=4)
        index = self._workflow_selected_index()
        item = self._workflow_items()[index]
        dirty = False

        def update(*_args):
            nonlocal dirty
            try:
                parsed = cast(variable.get().strip())
                valid = (bool(parsed) if key in ("keys", "amount") else
                         1 <= parsed <= 1000 if key == "count" else
                         1 <= parsed <= 3 if key == "clicks" else
                          200 <= parsed <= 10000 if key in ("width", "height") else
                          0.1 <= parsed <= 120 if key == "window_timeout" else
                         0 <= parsed <= 60 if key == "duration" else
                         math.isfinite(parsed) and parsed >= 0)
            except (TypeError, ValueError):
                valid = False
            if not valid:
                entry.state(["invalid"])
                return
            entry.state(["!invalid"])
            if item.get(key) != parsed:
                item[key] = parsed
                dirty = True

        def commit(event):
            nonlocal dirty
            if event.type == tk.EventType.Destroy:
                variable.trace_remove("write", trace)
            elif entry.instate(["invalid"]):
                variable.set(str(item.get(key, value)))
                self.status_var.set(f"{label}无效，已恢复上次有效值。")
            if not dirty:
                return
            dirty = False
            items = self._workflow_items()
            if index < len(items) and items[index] is item:
                if event.type != tk.EventType.Destroy:
                    self._draw_workflow(self._workflow_selected_index(), render_details=False)
                self._save()

        trace = variable.trace_add("write", update)
        entry.bind("<Return>", commit)
        entry.bind("<FocusOut>", commit)
        entry.bind("<Destroy>", commit)
        return entry

    def _sample_preview(self, parent, path):
        if not path:
            return
        try:
            with Image.open(path) as sample:
                sample.thumbnail((round(150 * self.scale), round(54 * self.scale)))
                photo = ImageTk.PhotoImage(sample, master=parent)
        except (OSError, ValueError):
            ttk.Label(parent, text="样本不可用，请重新采集", style="Note.TLabel").pack(side="left", padx=6)
            return
        preview = ttk.Label(parent, image=photo)
        preview.image = photo
        preview.pack(side="left", padx=6)

    def _target_description(self, frame, row, target, label=""):
        line = ttk.Frame(frame)
        line.grid(row=row, column=0, columnspan=2, sticky="ew", pady=5)
        if isinstance(target, dict) and target.get("mode") == "template":
            match = target.get("match_mode", "1")
            description = "全部命中" if match == "all" else f"第 {match} 个"
            ttk.Label(line, text=label + description, style="Note.TLabel").pack(side="left")
            self._sample_preview(line, target.get("template"))
        else:
            description = self._describe_target(target) if isinstance(target, dict) else self._format_point(target)
            ttk.Label(line, text=label + description, style="Note.TLabel").pack(side="left")
        return row + 1

    def _render_action_config(self, frame, row, name, require_template=False):
        ttk.Label(frame, text="定位方式").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        mode_var = self.recognition_vars[name]
        mode_box = ttk.Combobox(frame, textvariable=mode_var, values=tuple(RECOGNITION_LABELS),
                                state="readonly", width=24)
        mode_box.grid(row=row, column=1, sticky="ew", pady=4)
        mode_box.bind("<<ComboboxSelected>>", lambda _event, key=name, variable=mode_var:
                      self._recognition_changed(key, variable))
        row += 1

        if RECOGNITION_LABELS.get(mode_var.get()) != "template":
            if require_template:
                ttk.Label(frame, text="等待样本需要选择“视觉样本”。", style="Note.TLabel").grid(
                    row=row, column=0, columnspan=2, sticky="w", pady=6)
            else:
                point_row = ttk.Frame(frame)
                point_row.grid(row=row, column=0, columnspan=2, sticky="ew", pady=3)
                ttk.Button(point_row, text="记录坐标", command=lambda: self._pick_point(name)).pack(side="left")
                ttk.Label(point_row, textvariable=self.point_status[name]).pack(side="left", padx=8)
            return row + 1

        sample_row = ttk.Frame(frame)
        sample_row.grid(row=row, column=0, columnspan=2, sticky="ew", pady=3)
        ttk.Button(sample_row, text="采集样本", command=lambda: self._pick_template(name)).pack(side="left")
        path = self.config["templates"].get(name)
        if path:
            self._sample_preview(sample_row, path)
        else:
            ttk.Label(sample_row, text="未采集", style="Note.TLabel").pack(side="left", padx=8)
        row += 1

        settings = self.target_setting_vars.get(name, {})
        if settings:
            ttk.Label(frame, text="独立识别参数").grid(row=row, column=0, columnspan=2, sticky="w", pady=(7, 3))
            row += 1
            settings_row = ttk.Frame(frame)
            settings_row.grid(row=row, column=0, columnspan=2, sticky="ew")
            for key, label in (("timeout", "超时秒数"), ("poll_interval", "轮询秒数"),
                               ("match_threshold", "匹配阈值")):
                variable = settings.get(key)
                if variable is None:
                    continue
                field = ttk.Frame(settings_row)
                field.pack(side="left", padx=(0, 8))
                ttk.Label(field, text=label).pack(anchor="w")
                entry = ttk.Entry(field, textvariable=variable, width=8)
                entry.pack()

                def save_setting(_event=None, action=name, variables=settings):
                    try:
                        values = self._read_recognition_setting_vars(variables, ACTION_LABELS[action])
                    except ValueError:
                        return
                    self.config.setdefault("recognition_settings", {})[action] = values
                    self._save()

                entry.bind("<Return>", save_setting)
                entry.bind("<FocusOut>", save_setting)
            row += 1
        return row

    def _render_window_geometry(self, frame, row, index, item):
        precise = item.get("window_bounds") is not None
        toolbar = ttk.Frame(frame)
        toolbar.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(8, 4))
        toolbar.columnconfigure(1, weight=1)
        ttk.Label(toolbar, text="窗口定位").grid(row=0, column=0, sticky="w")
        mode = ttk.Combobox(toolbar, values=("仅设宽高", "四角定位"), state="readonly", width=9)
        mode.current(int(precise))
        mode.grid(row=0, column=1, sticky="ew", padx=6)

        def apply_bounds(bounds):
            if bounds is None:
                item.pop("window_bounds", None)
            else:
                try:
                    _, _, width, height = launch_geometry({"window_bounds": bounds})
                except ValueError as exc:
                    messagebox.showerror("窗口范围无效", str(exc), parent=self.root)
                    return
                item.update(window_bounds=bounds, width=width, height=height)
            self._draw_workflow(index)
            self._save()

        def switch_mode(_event):
            if mode.current() == int(precise):
                return
            if mode.current() == 0:
                apply_bounds(None)
            else:
                try:
                    x, y, width, height = launch_geometry(item)
                except ValueError as exc:
                    mode.current(0)
                    messagebox.showerror("窗口范围无效", str(exc), parent=self.root)
                    return
                apply_bounds([x, y, x + width, y + height])

        def picked(region, _image, _origin):
            x, y, width, height = region
            apply_bounds([x, y, x + width, y + height])

        mode.bind("<<ComboboxSelected>>", switch_mode)
        ttk.Button(toolbar, text="框选窗口", command=lambda: self.picker.pick("region", picked)).grid(
            row=0, column=2)
        row += 1
        if not precise:
            self._workflow_detail_entry(frame, row, "窗口宽度", item.get("width", 1280), "width", int)
            self._workflow_detail_entry(frame, row + 1, "窗口高度", item.get("height", 900), "height", int)
            row += 2
        else:
            panel = ttk.Frame(frame)
            panel.grid(row=row, column=0, columnspan=2, sticky="ew", pady=3)
            panel.columnconfigure((1, 2), weight=1, uniform="corner")
            for col, heading in enumerate(("四角", "X", "Y")):
                ttk.Label(panel, text=heading, style="Note.TLabel").grid(row=0, column=col)
            bounds = item["window_bounds"]
            if not isinstance(bounds, (tuple, list)) or len(bounds) != 4:
                bounds = [""] * 4
            edges = [tk.StringVar(panel, value=str(v)) for v in bounds]
            summary = ttk.Label(panel, wraplength=round(265 * self.scale), justify="left")
            summary.grid(row=5, column=0, columnspan=4, sticky="w", pady=(6, 2))

            def update(*_args):
                # Entries on the same edge share a variable, so four points always
                # describe a rectangle. Incomplete edits must fail preflight.
                values = []
                for edge in edges:
                    value = edge.get().strip()
                    try:
                        values.append(int(value))
                    except ValueError:
                        values.append(value)
                item["window_bounds"] = values
                try:
                    _, _, width, height = launch_geometry(item)
                except ValueError as exc:
                    summary.configure(text=str(exc), foreground="#a12b35")
                else:
                    item.update(width=width, height=height)
                    summary.configure(text=f"窗口尺寸  {width} × {height} 像素", foreground="#164f9c")

            def pick_corner(x_edge, y_edge):
                def set_point(point, _image, _origin):
                    edges[x_edge].set(point[0])
                    edges[y_edge].set(point[1])
                    self._save()
                self.picker.pick("point", set_point)

            corners = (("左上", 0, 1), ("右上", 2, 1), ("左下", 0, 3), ("右下", 2, 3))
            for line, (name, x_edge, y_edge) in enumerate(corners, start=1):
                ttk.Label(panel, text=name).grid(row=line, column=0, sticky="w", padx=(0, 6))
                for col, edge in enumerate((x_edge, y_edge), start=1):
                    entry = ttk.Entry(panel, textvariable=edges[edge], width=7, justify="center")
                    entry.grid(row=line, column=col, sticky="ew", padx=3, pady=2)
                    entry.bind("<FocusOut>", lambda _event: self._save())
                    entry.bind("<Return>", lambda _event: self._save())
                ttk.Button(panel, text="取点", command=lambda x=x_edge, y=y_edge: pick_corner(x, y)).grid(
                    row=line, column=3, padx=(4, 0), pady=2)
            traces = [(var, var.trace_add("write", update)) for var in edges]

            def clear_traces(_event):
                for var, token in traces:
                    var.trace_remove("write", token)

            panel.bind("<Destroy>", clear_traces)
            update()
            row += 1
            ttk.Label(frame, text="同一条边的坐标自动联动。可直接框选，或分别取左上和右下两个点。",
                      wraplength=round(260 * self.scale), style="Note.TLabel").grid(
                row=row, column=0, columnspan=2, sticky="w", pady=3)
            row += 1
        if precise or item["op"] == "launch_ai":
            self._workflow_detail_entry(frame, row, "等待窗口秒数", item.get("window_timeout", 20),
                                        "window_timeout", float)
            row += 1
        return row

    def _render_workflow_details(self, index):
        if not getattr(self, "workflow_detail_frame", None):
            return
        frame = self.workflow_detail_frame
        for child in frame.winfo_children():
            child.destroy()
        frame.scroll_canvas.yview_moveto(0)
        items = self._workflow_items()
        self.test_item_button.configure(state="disabled")
        if index is None or not 0 <= index < len(items):
            hint = "从左侧选择一个步骤。" if items else "流程为空，点击“添加积木”或粘贴已复制的步骤。"
            ttk.Label(frame, text=hint, style="Note.TLabel", wraplength=260).grid(
                row=0, column=0, sticky="w", pady=8
            )
            return

        item = items[index]
        op = item.get("op")
        if op not in WORKFLOW_CONTROL_LABELS:
            self.test_item_button.configure(state="normal")
        title = next((label for label, code in WORKFLOW_OPERATIONS.items() if op == code),
                     WORKFLOW_CONTROL_LABELS.get(op, "步骤"))
        ttk.Label(frame, text=title, style="Title.TLabel", wraplength=round(256 * self.scale)).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(2, 10)
        )
        row = 1

        def note(text):
            nonlocal row
            ttk.Label(frame, text=text, style="Note.TLabel", wraplength=round(255 * self.scale), justify="left").grid(
                row=row, column=0, columnspan=2, sticky="w", pady=5
            )
            row += 1

        def setting_link(label, command):
            nonlocal row
            ttk.Button(frame, text=label, command=command).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(8, 3))
            row += 1

        def choose_value(label, values, current, callback):
            nonlocal row
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            variable = tk.StringVar(value=current)
            selector = ttk.Combobox(frame, textvariable=variable, values=tuple(values), state="readonly", width=24)
            selector.grid(row=row, column=1, sticky="ew", pady=4)
            selector.bind("<<ComboboxSelected>>", lambda _event: callback(variable.get()))
            row += 1
            return variable

        def text_value(label, key, value, width=24):
            nonlocal row
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            variable = tk.StringVar(value=str(value or ""))
            entry = ttk.Entry(frame, textvariable=variable, width=width)
            entry.grid(row=row, column=1, sticky="ew", pady=4)

            # Buttons on Windows may run before FocusOut. Keep the selected
            # block current even when the user immediately tests or copies it.
            def update(*_args):
                item[key] = variable.get().strip()

            def commit(_event=None):
                items = self._workflow_items()
                if index < len(items) and items[index] is item:
                    self._draw_workflow(self._workflow_selected_index(), render_details=False)
                    self._save()

            trace = variable.trace_add("write", update)
            entry.bind("<Destroy>", lambda _e: variable.trace_remove("write", trace))
            entry.bind("<Return>", commit)
            entry.bind("<FocusOut>", commit)
            row += 1
            return entry

        frame.columnconfigure(1, weight=1)
        if op in ("click_action", "wait_template"):
            names = tuple(ACTION_NAMES)
            selected_action = item.get("action") if item.get("action") in names else names[0]
            choose_value("点击控件" if op == "click_action" else "等待控件", tuple(ACTION_LABELS[name] for name in names),
                         ACTION_LABELS[selected_action],
                         lambda value: self._set_workflow_action(index, names[tuple(ACTION_LABELS[name] for name in names).index(value)]))
            self._render_action_config(frame, row, selected_action, require_template=op == "wait_template")
        elif op in ("click_custom", "wait_custom"):
            targets = [target for target in self.config.get("custom_targets", [])
                       if op != "wait_custom" or target.get("mode") == "template"]
            labels = {target.get("id"): target.get("name", "未命名") for target in targets}
            ids = tuple(labels)
            if ids:
                current = item.get("target_id")
                if current not in labels:
                    current = ids[0]
                choose_value("目标", tuple(labels.values()), labels[current],
                             lambda value: self._set_workflow_target_id(index, next(
                                 key for key, name in labels.items() if name == value)))
                target = next((value for value in targets if value.get("id") == current), None)
                if target:
                    row = self._target_description(frame, row, target)
            else:
                note("还没有可用的自定义目标。请先添加按钮或样本。")
            if ids:
                setting_link("配置此目标", lambda: self._open_target(current))
            else:
                setting_link("新增自定义目标", self._edit_custom_target)
        elif op == "repeat_start":
            self._workflow_detail_entry(frame, row, "重复次数", item.get("count", 2), "count", int)
            row += 1
            note("循环内部的步骤会按此次数重复。")
            setting_link("移除循环，保留内部步骤", self._unwrap_workflow_loop)
        elif op == "if_start":
            choose_value("判断条件", tuple(WORKFLOW_CONDITIONS.values()),
                         WORKFLOW_CONDITIONS.get(item.get("condition"), next(iter(WORKFLOW_CONDITIONS.values()))),
                         lambda value: self._set_workflow_condition(index, value))
            condition = item.get("condition")
            if condition in ("sample_visible", "sample_missing"):
                names = tuple(ACTION_NAMES)
                choose_value("识别控件", tuple(ACTION_LABELS[name] for name in names),
                             ACTION_LABELS.get(item.get("action"), ACTION_LABELS[names[0]]),
                             lambda value: self._set_workflow_action(index, names[
                                 tuple(ACTION_LABELS[name] for name in names).index(value)]))
                setting_link("配置视觉样本", lambda: self._open_target(item.get("action", names[0])))
            elif condition in ("custom_visible", "custom_missing"):
                targets = [target for target in self.config.get("custom_targets", []) if target.get("mode") == "template"]
                labels = {target.get("id"): target.get("name", "未命名") for target in targets}
                if labels:
                    ids = tuple(labels)
                    selected_id = item.get("target_id") if item.get("target_id") in labels else ids[0]
                    choose_value("识别目标", tuple(labels.values()), labels[selected_id],
                                 lambda value: self._set_workflow_target_id(index, next(
                                     key for key, name in labels.items() if name == value)))
                else:
                    note("没有可用于判断的自定义样本，请先添加样本目标。")
                if labels:
                    setting_link("配置此样本", lambda: self._open_target(selected_id))
                else:
                    setting_link("新增自定义样本", self._edit_custom_target)
            elif condition == "save_visible":
                setting_link("配置保存按钮", lambda: self._open_target("save"))
        elif op == "wait":
            self._workflow_detail_entry(frame, row, "等待秒数", item.get("seconds", 1), "seconds", float)
            row += 1
        elif op in LOOP_EXITS or op == "exit_flow_if_target":
            targets = {}
            for name in ACTION_NAMES:
                path = self.config.get("templates", {}).get(name)
                if self.config.get("recognition", {}).get(name) == "template" and path and Path(path).is_file():
                    targets[f"builtin:{name}"] = f"内置：{ACTION_LABELS[name]}"
            for target in self.config.get("custom_targets", []):
                if target.get("mode") == "template" and target.get("template") \
                        and Path(target["template"]).is_file():
                    target_id = target.get("id")
                    targets[f"custom:{target_id}"] = f"自定义：{target.get('name', '未命名')}"
            current = (
                f"custom:{item.get('target_id')}"
                if item.get("target_kind") == "custom"
                else f"builtin:{item.get('action', 'save')}"
            )

            def set_target(value):
                key = next((key for key, label in targets.items() if label == value), None)
                if key:
                    kind, identifier = key.split(":", 1)
                    self._set_workflow_break_target(index, kind, identifier)

            if op == "exit_flow_if_target":
                choose_value("退出条件", ("识别到目标", "未识别到目标"),
                             "未识别到目标" if item.get("condition") == "missing" else "识别到目标",
                             lambda value: self._set_workflow_field(
                                 index, "condition", "missing" if value == "未识别到目标" else "visible"))
            if targets:
                choose_value("识别目标", tuple(targets.values()), targets.get(current, "请选择视觉样本"), set_target)
                if current not in targets:
                    note("原目标尚未配置或样本已失效，请重新选择。")
                elif current.startswith("custom:"):
                    target_id = current.split(":", 1)[1]
                    target = next((entry for entry in self.config.get("custom_targets", [])
                                   if entry.get("id") == target_id), None)
                    if target:
                        row = self._target_description(frame, row, target)
                        setting_link("配置此样本", lambda key=target_id: self._open_target(key))
                else:
                    action = current.split(":", 1)[1]
                    setting_link("配置此视觉样本", lambda key=action: self._open_target(key))
            else:
                note("没有已配置的视觉样本。先到“识别目标”页采集一个样本，再回来选择。")
                setting_link("配置内置目标样本", lambda: self._open_target(item.get("action", "save")))
                setting_link("新增自定义样本", self._edit_custom_target)
        elif op in ("launch_browser", "launch_ai"):
            is_browser = op == "launch_browser"
            key = "browser_path" if is_browser else "app_path"
            if is_browser:
                text_value("网址", "url", item.get("url", "https://"))
            text_value("浏览器程序" if is_browser else "应用程序", key, item.get(key, ""))
            setting_link("选择 Chrome / Edge…" if is_browser else "选择 AI 应用…",
                         lambda: self._pick_workflow_executable(index, key))
            if not is_browser:
                text_value("窗口标题关键词", "window_title", item.get("window_title", ""))
            row = self._render_window_geometry(frame, row, index, item)
            if is_browser:
                note("留空浏览器程序时，会自动查找已安装的 Edge 或 Chrome。")
        elif op == "send_answer_format":
            note("启动并切到 AI 输入框后，点击已配置的输入框，粘贴指令并按 Enter 发送。")
            setting_link("配置 AI 输入框位置", lambda: self._open_target("yuanbao_input"))
            text = tk.Text(frame, height=6, width=30, wrap="word", font=("Microsoft YaHei UI", 9))
            text.grid(row=row, column=0, columnspan=2, sticky="ew", pady=5)
            text.insert("1.0", item.get("instruction", ANSWER_FORMAT_INSTRUCTION))
            row += 1

            def update_instruction(_event=None):
                if text.edit_modified():
                    item["instruction"] = text.get("1.0", "end-1c").strip()
                    text.edit_modified(False)

            text.edit_modified(False)
            text.bind("<<Modified>>", update_instruction)
            text.bind("<FocusOut>", lambda _e: self._save())

            def save_instruction():
                self._set_workflow_field(index, "instruction", text.get("1.0", "end-1c").strip())

            ttk.Button(frame, text="保存答案格式指令", command=save_instruction).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=4
            )
            row += 1
        elif op == "scroll":
            self._workflow_detail_entry(frame, row, "滚动格数", item.get("amount", -3), "amount", int)
            row += 1
            point = item.get("point")
            note("滚轮位置：" + (self._format_point(point) if point else "未设置"))
            ttk.Button(frame, text="设置滚轮位置…", command=lambda: self._edit_scroll_target(index)).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=4
            )
            row += 1
        elif op in ("click_point", "move_mouse", "drag"):
            def choose_button():
                choose_value("鼠标按键", tuple(MOUSE_BUTTON_CODES), MOUSE_BUTTON_LABELS.get(item.get("button"), "左键"),
                             lambda value: self._set_workflow_field(index, "button", MOUSE_BUTTON_CODES[value]))

            def repick(key, old):
                initial = old if isinstance(old, dict) else {"mode": "coordinate", "point": old}
                self._pick_workflow_target(lambda target: self._set_workflow_field(index, key, target),
                                           initial, allow_all=op != "drag")

            if op == "drag":
                start = item.get("start_target", item.get("start"))
                end = item.get("end_target", item.get("end"))
                row = self._target_description(frame, row, start, "起点：")
                row = self._target_description(frame, row, end, "终点：")
                self._workflow_detail_entry(frame, row, "拖动时长（秒）", item.get("duration", 0.5), "duration", float)
                row += 1
                choose_button()
                buttons = ttk.Frame(frame)
                buttons.grid(row=row, column=0, columnspan=2, sticky="w", pady=5)
                ttk.Button(buttons, text="设置起点…", command=lambda: repick("start_target", start)).pack(side="left")
                ttk.Button(buttons, text="设置终点…", command=lambda: repick("end_target", end)).pack(side="left", padx=8)
            else:
                target = item.get("target", item.get("point"))
                row = self._target_description(frame, row, target, "目标：")
                if op == "move_mouse":
                    self._workflow_detail_entry(frame, row, "移动时长（秒）", item.get("duration", 0.3), "duration", float)
                    row += 1
                    label = "设置移动目标…"
                else:
                    self._workflow_detail_entry(frame, row, "点击次数", item.get("clicks", 1), "clicks", int)
                    row += 1
                    choose_button()
                    label = "设置点击目标…"
                setting_link(label, lambda: repick("target", target))
        elif op == "keypress":
            self._workflow_detail_entry(frame, row, "按键或组合", item.get("keys", "enter"), "keys", str)
            row += 1
            note("示例：enter、space、ctrl+v。")
        elif op in ("capture_question", "ocr_answer"):
            key = "question" if op == "capture_question" else "response"
            note(self.REGION_LABELS[key])
            ttk.Label(frame, textvariable=self.region_status[key]).grid(row=row, column=0, columnspan=2, sticky="w")
            row += 1
            setting_link("重新框选区域…" if self.config["regions"].get(key) else "框选区域…",
                         lambda: self._pick_region(key))
            if op == "ocr_answer":
                setting_link("答案 OCR 参数", lambda: self._open_settings(self.global_recognition_section))
        elif op in ("paste_question", "send_yuanbao"):
            action = "yuanbao_input" if op == "paste_question" else "yuanbao_send"
            self._render_action_config(frame, row, action)
        elif op == "click_answer":
            note("按当前答案逐个点击选项。单步测试会读取屏幕中的答案并点击。")
            setting_link("配置答案选项", lambda: self._open_target("choice_A"))
        elif op in ("loop_start", "loop_end"):
            note("选中开始行，在“添加积木”旁选择“选中行前”可插到循环前。选中结束行后添加可插到循环后。")
            note("剪切、复制和删除会操作整个循环。只想取消重复时，请保留内部步骤。")
            setting_link("移除循环，保留内部步骤", self._unwrap_workflow_loop)
            setting_link("设置循环次数和开始位置", lambda: self._open_settings(self.cycle_section))
        elif op == "repeat_end":
            setting_link("移除循环，保留内部步骤", self._unwrap_workflow_loop)
        elif op in WORKFLOW_CONTROL_LABELS:
            note("选中“如果”开始块可配置条件。剪切、复制和删除会操作整个条件块。")
        else:
            note("该步骤没有额外参数。")

    def _set_workflow_field(self, index, key, value):
        if not 0 <= index < len(self._workflow_items()):
            return
        self._workflow_items()[index][key] = value
        self._draw_workflow(index)
        self._save()

    def _set_workflow_action(self, index, action):
        self._set_workflow_field(index, "action", action)

    def _set_workflow_target_id(self, index, target_id):
        self._set_workflow_field(index, "target_id", target_id)

    def _set_workflow_break_target(self, index, target_kind, identifier):
        if not 0 <= index < len(self._workflow_items()):
            return
        item = self._workflow_items()[index]
        item["target_kind"] = target_kind
        if target_kind == "custom":
            item["target_id"] = identifier
            item.pop("action", None)
        else:
            item["action"] = identifier
            item.pop("target_id", None)
        self._draw_workflow(index)
        self._save()

    def _pick_workflow_executable(self, index, key):
        initial = self._workflow_items()[index].get(key, "") if index < len(self._workflow_items()) else ""
        filename = filedialog.askopenfilename(
            parent=self.root,
            title="选择浏览器程序" if key == "browser_path" else "选择 AI 问答应用",
            initialdir=str(Path(initial).parent) if initial else None,
            filetypes=(("Windows 程序", "*.exe"), ("所有文件", "*.*")),
        )
        if filename:
            self._set_workflow_field(index, key, filename)

    def _set_workflow_condition(self, index, condition_label):
        if not 0 <= index < len(self._workflow_items()):
            return
        item = self._workflow_items()[index]
        condition = item["condition"] = WORKFLOW_CONDITION_LABELS[condition_label]
        if condition in ("sample_visible", "sample_missing"):
            if item.get("action") not in ACTION_NAMES:
                item["action"] = next((name for name in ACTION_NAMES
                                       if self.config["recognition"].get(name) == "template"), ACTION_NAMES[0])
        else:
            item.pop("action", None)
        if condition in ("custom_visible", "custom_missing"):
            ids = [t["id"] for t in self.config.get("custom_targets", []) if t.get("mode") == "template"]
            if item.get("target_id") not in ids:
                item["target_id"] = ids[0] if ids else None
        else:
            item.pop("target_id", None)
        self._draw_workflow(index)
        self._save()

    def _edit_scroll_target(self, index):
        amount = self._workflow_items()[index].get("amount", -3)
        self.picker.pick("point", lambda point, _shot, _origin: self._update_scroll_item(index, point, amount))

    @staticmethod
    def _action_menu(widget, command):
        menu = tk.Menu(widget, tearoff=False)
        for name in BUTTONS + ("yuanbao_input", "yuanbao_send") + tuple(f"choice_{c}" for c in BUILTIN_CHOICES):
            if name in ("yuanbao_input", "choice_A"):
                menu.add_separator()
            menu.add_command(label=ACTION_LABELS[name], command=lambda key=name: command(key))
        return menu

    def _target_action_menu(self, parent, wait=False):
        menu = self._action_menu(parent, lambda name: self._insert_workflow_item({
            "op": "wait_template" if wait else "click_action", "action": name,
        }))
        custom_op = "wait_custom" if wait else "click_custom"
        menu.add_separator()
        menu.add_cascade(label="自定义目标", menu=self._custom_target_menu(
            menu, lambda key: self._insert_workflow_item({"op": custom_op, "target_id": key}), custom_op))
        return menu

    def _custom_target_menu(self, widget, command, operation="click_custom"):
        menu = tk.Menu(widget, tearoff=False)
        menu.configure(postcommand=lambda: self._populate_custom_target_menu(menu, command, operation))
        return menu

    def _populate_custom_target_menu(self, menu, command, operation="click_custom"):
        menu.delete(0, "end")
        kind = "option" if operation == "click_answer" else None
        targets = [
            item for item in self.config.get("custom_targets", [])
            if (kind is None or item.get("kind") == kind)
            and (operation != "wait_custom" or item.get("mode") == "template")
        ]
        if not targets:
            menu.add_command(label="新增自定义目标…", command=self._edit_custom_target)
        for target in targets:
            suffix = f"（选项 {target.get('code')}）" if target.get("kind") == "option" else ""
            menu.add_command(
                label=target.get("name", "未命名") + suffix,
                command=lambda key=target.get("id"): command(key),
            )

    def _profile_template_path(self, filename):
        profile_dir_name = re.sub(r'[<>:"/\\|?*]', "_", self.active_profile).strip(" .") or "profile"
        profile_template_dir = TEMPLATE_DIR / profile_dir_name
        profile_template_dir.mkdir(parents=True, exist_ok=True)
        return profile_template_dir / filename

    def _save_picked_template(self, region, screenshot, origin, filename):
        left = region[0] - origin[0]
        top = region[1] - origin[1]
        image = screenshot.crop((left, top, left + region[2], top + region[3]))
        low, high = image.convert("L").getextrema()
        if low == high:
            messagebox.showerror("样本为空白", "框选区域是纯色，请重新框选文字或图标。原样本已保留。", parent=self.root)
            return None
        path = self._profile_template_path(filename)
        image.save(path)
        return path

    def _pick_workflow_target(self, callback, initial=None, allow_all=True):
        labels = ("固定坐标", "屏幕样本图像")
        initial_label = "屏幕样本图像" if initial and initial.get("mode") == "template" else "固定坐标"
        mode = self._choose_workflow_option("鼠标目标", "选择鼠标目标的定位方式：", labels, initial_label)
        if not mode:
            return
        if mode == "固定坐标":
            self.picker.pick("point", lambda point, _shot, _origin: callback({
                "mode": "coordinate", "point": list(point),
            }))
            return

        filename = f"workflow_target_{uuid.uuid4().hex[:12]}.png"

        def picked(region, screenshot, origin):
            path = self._save_picked_template(region, screenshot, origin, filename)
            if path is None:
                return
            choices = tuple(f"第 {index} 个" for index in range(1, 11))
            if allow_all:
                choices += ("全部命中",)
            current_mode = initial.get("match_mode", "1") if initial else "1"
            if current_mode == "all" and allow_all:
                current_label = "全部命中"
            else:
                try:
                    current_label = f"第 {max(1, int(current_mode))} 个"
                except (TypeError, ValueError):
                    current_label = choices[0]
            selected = self._choose_workflow_option(
                "样本匹配顺序", "多个样本同时命中时，按从左到右、同列从上到下编号。选择要处理的对象：",
                choices, current_label,
            )
            if not selected:
                return
            match_mode = "all" if selected == "全部命中" else selected.split()[1]
            recognition_settings = self._choose_target_recognition_settings(
                initial.get("settings") if initial else None
            )
            if recognition_settings is None:
                return
            callback({
                "mode": "template", "template": str(path), "match_mode": match_mode,
                "settings": recognition_settings,
            })

        self.picker.pick("region", picked)

    def _choose_target_recognition_settings(self, initial=None):
        defaults = self.config.get("settings", DEFAULT_CONFIG["settings"])
        initial = initial or {}
        dialog = tk.Toplevel(self.root)
        dialog.title("样本识别参数")
        dialog.transient(self.root)
        form = ttk.Frame(dialog, padding=14)
        form.pack(fill="both", expand=True)
        fields = (
            ("timeout", "等待超时（秒）", defaults.get("response_timeout", 90)),
            ("poll_interval", "识别间隔（秒）", defaults.get("poll_interval", 1.5)),
            ("match_threshold", "匹配阈值（0–1）", defaults.get("match_threshold", 0.88)),
        )
        variables = {}
        for row_index, (key, label, fallback) in enumerate(fields):
            ttk.Label(form, text=label, width=22).grid(row=row_index, column=0, sticky="w", pady=4)
            variable = tk.StringVar(value=str(initial.get(key, fallback)))
            ttk.Entry(form, textvariable=variable, width=14).grid(row=row_index, column=1, sticky="w", pady=4)
            variables[key] = variable
        result = {"value": None}

        def accept():
            try:
                result["value"] = self._read_recognition_setting_vars(variables, "样本")
            except ValueError as exc:
                messagebox.showerror("参数无效", str(exc), parent=dialog)
                return
            dialog.destroy()

        buttons = ttk.Frame(form)
        buttons.grid(row=len(fields), column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="确定", style="Primary.TButton", command=accept).pack(side="right", padx=6)
        dialog.bind("<Return>", lambda _event: accept())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()
        self.root.wait_window(dialog)
        return result["value"]

    def _edit_custom_target(self, original=None):
        window = self.root
        original = copy.deepcopy(original) if original else None
        target_id = original.get("id") if original else f"custom_{uuid.uuid4().hex[:12]}"
        dialog = tk.Toplevel(window)
        dialog.title("编辑自定义目标" if original else "新增自定义目标")
        dialog.transient(window)
        dialog.resizable(False, False)
        form = ttk.Frame(dialog, padding=14)
        form.pack(fill="both", expand=True)
        name_var = tk.StringVar(value=original.get("name", "") if original else "")
        kind_var = tk.StringVar(value=("答案选项" if original and original.get("kind") == "option" else "普通按钮"))
        code_var = tk.StringVar(value=original.get("code", "") if original else "")
        mode_var = tk.StringVar(value=("样本图像" if original and original.get("mode") == "template" else "固定坐标"))
        button_var = tk.StringVar(value=MOUSE_BUTTON_LABELS.get((original or {}).get("button"), "左键"))
        clicks_var = tk.StringVar(value=str(original.get("clicks", 1)) if original else "1")
        match_var = tk.StringVar(value=(
            "全部命中" if original and original.get("match_mode") == "all"
            else f"第 {original.get('match_mode', '1')} 个" if original else "第 1 个"
        ))
        draft = copy.deepcopy(original) if original else {}
        initial_recognition = draft.get("settings", {})
        global_settings = self.config.get("settings", DEFAULT_CONFIG["settings"])
        recognition_vars = {}
        ttk.Label(form, text="显示名称").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(form, textvariable=name_var, width=34).grid(row=0, column=1, sticky="ew", pady=4)
        ttk.Label(form, text="目标类型").grid(row=1, column=0, sticky="w", pady=4)
        kind_box = ttk.Combobox(form, textvariable=kind_var, values=("普通按钮", "答案选项"),
                                state="readonly", width=31)
        kind_box.grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Label(form, text="答案字母（G–Z）").grid(row=2, column=0, sticky="w", pady=4)
        code_entry = ttk.Entry(form, textvariable=code_var, width=8)
        code_entry.grid(row=2, column=1, sticky="w", pady=4)
        ttk.Label(form, text="定位方式").grid(row=3, column=0, sticky="w", pady=4)
        mode_box = ttk.Combobox(form, textvariable=mode_var, values=("固定坐标", "样本图像"),
                                state="readonly", width=31)
        mode_box.grid(row=3, column=1, sticky="ew", pady=4)
        ttk.Label(form, text="鼠标按键 / 点击次数").grid(row=4, column=0, sticky="w", pady=4)
        behavior = ttk.Frame(form)
        behavior.grid(row=4, column=1, sticky="w", pady=4)
        ttk.Combobox(behavior, textvariable=button_var, values=tuple(MOUSE_BUTTON_CODES),
                     state="readonly", width=10).pack(side="left")
        ttk.Spinbox(behavior, textvariable=clicks_var, from_=1, to=3, width=5).pack(side="left", padx=6)
        status_var = tk.StringVar(value="尚未设置目标" if not draft else self._describe_target(draft))
        ttk.Label(form, text="重复样本处理").grid(row=5, column=0, sticky="w", pady=4)
        match_box = ttk.Combobox(
            form, textvariable=match_var,
            values=("第 1 个", "第 2 个", "第 3 个", "第 4 个", "第 5 个", "全部命中"),
            state="readonly", width=31,
        )
        match_box.grid(row=5, column=1, sticky="ew", pady=4)
        settings_row = ttk.Frame(form)
        settings_row.grid(row=6, column=0, columnspan=2, sticky="ew", pady=4)
        for key, label, fallback_key in (
            ("timeout", "超时", "response_timeout"),
            ("poll_interval", "间隔", "poll_interval"),
            ("match_threshold", "阈值", "match_threshold"),
        ):
            ttk.Label(settings_row, text=label).pack(side="left")
            variable = tk.StringVar(value=str(initial_recognition.get(
                key, global_settings.get(fallback_key, DEFAULT_CONFIG["settings"][fallback_key])
            )))
            ttk.Entry(settings_row, textvariable=variable, width=8).pack(side="left", padx=(3, 10))
            recognition_vars[key] = variable
        ttk.Label(form, text="目标位置").grid(row=7, column=0, sticky="w", pady=5)
        ttk.Label(form, textvariable=status_var, wraplength=330).grid(row=7, column=1, sticky="w", pady=5)

        def update_kind(_event=None):
            code_entry.configure(state="normal" if kind_var.get() == "答案选项" else "disabled")
        kind_box.bind("<<ComboboxSelected>>", update_kind)
        update_kind()

        def pick_target():
            if mode_var.get() == "固定坐标":
                def picked_point(point, _shot, _origin):
                    draft.update({"mode": "coordinate", "point": list(point)})
                    draft.pop("template", None)
                    status_var.set(self._describe_target(draft))
                    dialog.after(50, dialog.lift)
                self.picker.pick("point", picked_point)
            else:
                filename = f"{target_id}.png"

                def picked(region, screenshot, origin):
                    path = self._save_picked_template(region, screenshot, origin, filename)
                    if path is None:
                        return
                    draft.update({"mode": "template", "template": str(path)})
                    draft.pop("point", None)
                    status_var.set(self._describe_target(draft))
                    dialog.after(50, dialog.lift)

                self.picker.pick("region", picked)

        capture_button = ttk.Button(
            form, text="框选坐标" if mode_var.get() == "固定坐标" else "采集图像样本",
            command=pick_target,
        )
        capture_button.grid(row=8, column=1, sticky="w", pady=5)
        def update_mode(_event=None):
            visual = mode_var.get() == "样本图像"
            capture_button.configure(text="采集图像样本" if visual else "框选坐标")
            match_box.configure(state="readonly" if visual else "disabled")
            if visual:
                settings_row.grid()
            else:
                settings_row.grid_remove()

        mode_box.bind("<<ComboboxSelected>>", update_mode)
        update_mode()
        form.columnconfigure(1, weight=1)
        buttons = ttk.Frame(form)
        buttons.grid(row=9, column=0, columnspan=2, sticky="e", pady=(12, 0))

        def save_target():
            name = name_var.get().strip()
            kind = "option" if kind_var.get() == "答案选项" else "button"
            code = code_var.get().strip().upper() if kind == "option" else ""
            mode = "template" if mode_var.get() == "样本图像" else "coordinate"
            match_label = match_var.get()
            match_mode = "all" if match_label == "全部命中" else match_label.split()[1]
            button = MOUSE_BUTTON_CODES.get(button_var.get())
            try:
                clicks = int(clicks_var.get())
            except ValueError:
                clicks = 0
            if not name:
                messagebox.showerror("名称缺失", "请输入目标显示名称。", parent=dialog)
                return
            duplicate_name = next((entry for entry in self.config.get("custom_targets", [])
                                   if entry.get("id") != target_id
                                   and entry.get("name", "").casefold() == name.casefold()), None)
            if duplicate_name:
                messagebox.showerror("名称已使用", f"“{name}”已被另一个自定义目标使用。", parent=dialog)
                return
            if button not in MOUSE_BUTTONS or not 1 <= clicks <= 3:
                messagebox.showerror("点击设置无效", "鼠标按键无效；点击次数需设置为 1 到 3。", parent=dialog)
                return
            try:
                target_recognition = self._read_recognition_setting_vars(recognition_vars, name)
            except ValueError as exc:
                messagebox.showerror("参数无效", str(exc), parent=dialog)
                return
            if kind == "option":
                if not re.fullmatch(r"[G-Z]", code):
                    messagebox.showerror("选项字母无效", "新增答案选项使用 G 到 Z 之间的单个字母。", parent=dialog)
                    return
                duplicate = next((entry for entry in self.config.get("custom_targets", [])
                                  if entry.get("id") != target_id and entry.get("kind") == "option"
                                  and entry.get("code", "").upper() == code), None)
                if duplicate:
                    messagebox.showerror("选项已存在", f"答案选项 {code} 已被“{duplicate.get('name')}”使用。", parent=dialog)
                    return
            if draft.get("mode") != mode or (mode == "coordinate" and not draft.get("point")) or (
                mode == "template" and not draft.get("template")
            ):
                messagebox.showerror("目标未设置", "请按所选定位方式重新框选坐标或采集图像样本。", parent=dialog)
                return
            entry = {
                "id": target_id, "name": name, "kind": kind, "mode": mode,
                "button": button, "clicks": clicks,
                "settings": target_recognition,
            }
            if mode == "template":
                entry["match_mode"] = match_mode
            if kind == "option":
                entry["code"] = code
            entry.update({key: draft[key] for key in ("point", "template") if key in draft})
            targets = self.config.setdefault("custom_targets", [])
            found_index = next((i for i, value in enumerate(targets) if value.get("id") == target_id), None)
            if found_index is None:
                targets.append(entry)
            else:
                targets[found_index] = entry
            dialog.destroy()
            self._draw_workflow()
            self._save()
            self._refresh_target_list(target_id)

        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="保存", style="Primary.TButton", command=save_target).pack(side="right", padx=6)
        dialog.bind("<Return>", lambda _event: save_target())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()
        dialog.lift()

    def _delete_custom_target(self, target):
        window = self.root
        if not target:
            return
        if not messagebox.askyesno("删除目标", f"删除“{target.get('name')}”？引用它的流程步骤也会移除。", parent=window):
            return
        target_id = target.get("id")
        if any(
            (item.get("op") == "if_start" and item.get("condition") in ("custom_visible", "custom_missing")
             or item.get("op") in ("break_if_target", "break_if_target_missing", "exit_flow_if_target"))
            and item.get("target_id") == target_id
            for item in self._workflow_items()
        ):
            messagebox.showerror(
                "目标正在使用", "流程积木正在引用该样本。请先删除或编辑对应步骤，再删除目标。", parent=window
            )
            return
        self.workflow_undo.clear()
        self.config["custom_targets"] = [entry for entry in self.config.get("custom_targets", [])
                                          if entry.get("id") != target_id]
        self.config["workflow"] = [item for item in self._workflow_items()
                                     if not (item.get("op") in (
                                         "click_custom", "wait_custom", "break_if_target", "break_if_target_missing",
                                         "exit_flow_if_target",
                                     )
                                            and item.get("target_id") == target_id)]
        self._draw_workflow()
        self._save()
        self._refresh_target_list()

    @staticmethod
    def _describe_target(target):
        if target.get("mode") == "template":
            match_mode = target.get("match_mode", "1")
            match_label = "全部命中" if match_mode == "all" else f"第 {match_mode} 个"
            return f"样本图像：{Path(str(target.get('template') or '')).name or '未采集'} · {match_label}"
        point = target.get("point")
        return f"固定坐标：({point[0]}, {point[1]})" if point and len(point) >= 2 else "尚未设置目标"

    def _workflow_items(self):
        if "workflow" not in self.config:
            self.config["workflow"] = default_workflow(self.config.get("steps"))
        return self.config["workflow"]

    @staticmethod
    def _short_target(target):
        if isinstance(target, dict):
            if target.get("mode") == "template":
                match = target.get("match_mode", "1")
                return "所有匹配" if match == "all" else f"样本 #{match}"
            target = target.get("point")
        return f"({target[0]}, {target[1]})" if target and len(target) >= 2 else "未设置"

    def _workflow_item_label(self, item):
        operation = item.get("op")
        if operation in WORKFLOW_CONTROL_LABELS:
            if operation == "if_start":
                condition = WORKFLOW_CONDITIONS.get(item.get("condition"), "未设置条件")
                if item.get("condition") in ("custom_visible", "custom_missing", "sample_visible", "sample_missing"):
                    if item["condition"].startswith("custom"):
                        name = next((t["name"] for t in self.config.get("custom_targets", [])
                                     if t["id"] == item.get("target_id")), "未选择目标")
                    else:
                        name = ACTION_LABELS.get(item.get("action"), "未选择目标")
                    condition = ("看见" if item["condition"].endswith("visible") else "未看见") + f"「{name}」"
                return f"如果    {condition}"
            if operation == "repeat_start":
                return f"重复 {item.get('count', 2)} 次"
            return WORKFLOW_CONTROL_LABELS[operation]
        if operation in ("break_if_target", "break_if_target_missing", "exit_flow_if_target"):
            if item.get("target_kind") == "custom":
                name = next((target.get("name", "未命名") for target in self.config.get("custom_targets", [])
                             if target.get("id") == item.get("target_id")), "未选择目标")
            else:
                name = ACTION_LABELS.get(item.get("action"), "未选择目标")
            if operation == "break_if_target_missing":
                return f"未识别到「{name}」时退出循环"
            if operation == "exit_flow_if_target":
                condition = "未识别到" if item.get("condition") == "missing" else "识别到"
                return f"{condition}「{name}」时退出并人工接管"
            return f"识别到「{name}」后退出循环"
        if operation in ("launch_browser", "launch_ai"):
            mode = " · 四角定位" if item.get("window_bounds") is not None else ""
            if operation == "launch_browser":
                return f"启动浏览器{mode}    {item.get('url') or '未设置网址'}"
            name = Path(item.get("app_path", "")).name if item.get("app_path") else "未选择应用"
            return f"启动 AI 应用{mode}    {name}"
        if operation == "send_answer_format":
            return "发送答案格式指令"
        if operation in ("click_action", "wait_template"):
            name = item.get("action")
            label = ACTION_LABELS.get(name, "未设置")
            if operation == "wait_template":
                return f"等待样本出现    {label}"
            mode = self._format_recognition(self.config["recognition"].get(name))
            return f"点击    {label}    ·    {mode}"
        if operation == "scroll":
            point = item.get("point")
            if not point or len(point) < 2:
                point = ("未设位置", "")
            direction = "上滚" if int(item.get("amount", -3)) > 0 else "下滚"
            return f"滚轮：{direction} {abs(int(item.get('amount', -3)))} 格 @ ({point[0]}, {point[1]})"
        if operation == "wait":
            return f"等待：{item.get('seconds', 1)} 秒"
        if operation in ("click_point", "move_mouse"):
            target = self._short_target(item.get("target", item.get("point")))
            if operation == "move_mouse":
                return f"移动鼠标    {target}  ·  {item.get('duration', 0.3)} 秒"
            clicks = int(item.get("clicks", 1))
            verb = {1: "单击", 2: "双击"}.get(clicks, f"点击 {clicks} 次")
            return f"{verb}    {target}"
        if operation in ("click_custom", "wait_custom"):
            target = next((
                entry for entry in self.config.get("custom_targets", [])
                if entry.get("id") == item.get("target_id")
            ), None)
            name = target.get("name", "已删除") if target else "已删除的目标"
            return ("等待样本" if operation == "wait_custom" else "点击") + f"    {name}"
        if operation == "drag":
            start = self._short_target(item.get("start_target", item.get("start")))
            end = self._short_target(item.get("end_target", item.get("end")))
            return f"拖动    {start} → {end}"
        if operation == "keypress":
            return f"按键：{item.get('keys', 'enter')}"
        return next((name for name, op in WORKFLOW_OPERATIONS.items() if op == operation), "未知积木")

    def _draw_workflow(self, selected=None, render_details=True):
        if not self.workflow_listbox:
            return
        items = self._workflow_items()
        previous_selection = self._workflow_selected_index()
        if selected is None:
            if previous_selection is not None and previous_selection < len(items):
                selected = previous_selection
            elif items:
                selected = 0
        operation_count = sum(item.get("op") not in WORKFLOW_CONTROL_OPS for item in items)
        self.flow_title.set(f"{operation_count} 步")
        box = self.workflow_listbox
        box.delete(0, "end")
        number = 0
        depth = 0
        for index, item in enumerate(items):
            label = self._workflow_item_label(item)
            if item["op"] in WORKFLOW_CONTROL_LABELS:
                if item["op"] in ("if_else", "if_end", "repeat_end", "loop_end"):
                    depth = max(0, depth - 1)
                box.insert("end", "   " + "    " * depth + label)
                is_close = item["op"] in ("if_end", "repeat_end", "if_else", "loop_end")
                box.itemconfigure(index, background="#eef3fc" if is_close else "#e2edff",
                                  foreground="#536d93" if is_close else "#164f9c")
                if item["op"] in ("if_start", "if_else", "repeat_start", "loop_start"):
                    depth += 1
            else:
                number += 1
                box.insert("end", f"   {number:02d}   {'    ' * depth}{label}")
                if number % 2 == 0:
                    box.itemconfigure(index, background="#f6f8fb")
        if selected is not None and 0 <= selected < len(items):
            box.selection_set(selected)
            box.selection_anchor(selected)
            box.activate(selected)
            box.see(selected)
        else:
            box.yview_moveto(0)
            selected = None
        if render_details:
            self._render_workflow_details(selected)

    def _workflow_selected_index(self):
        selection = self.workflow_listbox.curselection()
        return selection[0] if selection else None

    def _workflow_block_range(self, index):
        """Both ends (and 'else') refer to one complete, movable block."""
        items = self._workflow_items()
        if index is None or not 0 <= index < len(items):
            return None
        if items[index].get("op") not in WORKFLOW_CONTROL_OPS:
            return index, index
        pairs = {"if_start": "if_end", "repeat_start": "repeat_end", "loop_start": "loop_end"}
        stack = []
        for cursor, item in enumerate(items):
            op = item.get("op")
            if op in pairs:
                stack.append((cursor, pairs[op]))
            elif op == "if_else" and cursor == index and stack:
                index = stack[-1][0]
            elif op in pairs.values() and stack:
                start, expected = stack.pop()
                if expected != op:
                    return None
                if index in (start, cursor):
                    return start, cursor
        return None

    def _apply_workflow_edit(self, candidate, selected, message):
        try:
            parse_workflow_blocks(candidate)
        except ValueError as exc:
            self.status_var.set(f"无法编辑：{exc}")
            return False
        items = self._workflow_items()
        self.workflow_undo.append((copy.deepcopy(items), self._workflow_selected_index()))
        del self.workflow_undo[:-30]
        items[:] = candidate
        self._cut_from_top = False
        self.insert_position.set("选中行后")
        self._draw_workflow(selected if items else None)
        self.workflow_listbox.focus_set()
        self._save()
        self.status_var.set(message)
        return True

    def _undo_workflow(self):
        if not self.workflow_undo:
            self.status_var.set("没有可撤销的积木编辑。")
            return
        items, selected = self.workflow_undo.pop()
        self.config["workflow"] = items
        self._cut_from_top = False
        self.insert_position.set("选中行后")
        self._draw_workflow(selected)
        self.workflow_listbox.focus_set()
        self._save()
        self.status_var.set("已撤销上次积木编辑。")

    def _selected_block(self):
        bounds = self._workflow_block_range(self._workflow_selected_index())
        if bounds is None:
            self.status_var.set("请先在左侧选择要操作的积木。")
        return bounds

    def _copy_workflow_block(self):
        bounds = self._selected_block()
        if bounds:
            start, end = bounds
            self.workflow_block_clipboard = copy.deepcopy(self._workflow_items()[start:end + 1])
            self.workflow_listbox.focus_set()
            self.status_var.set(f"已复制 {end - start + 1} 行积木。可选择插入位置后粘贴。")

    def _cut_workflow_block(self):
        self._delete_workflow_item(cut=True)

    def _delete_workflow_item(self, cut=False):
        bounds = self._selected_block()
        if not bounds:
            return
        start, end = bounds
        items = self._workflow_items()
        removed = items[start:end + 1]
        verb = "剪切" if cut else "删除"
        if self._apply_workflow_edit(items[:start] + items[end + 1:], max(0, start - 1),
                                     f"已{verb} {len(removed)} 行积木，可按 Ctrl+Z 撤销。"):
            if cut:
                self.workflow_block_clipboard = copy.deepcopy(removed)
                if start == 0 and items:
                    self._cut_from_top = True
                    self.insert_position.set("选中行前")

    def _unwrap_workflow_loop(self):
        bounds = self._selected_block()
        if not bounds:
            return
        start, end = bounds
        items = self._workflow_items()
        op = items[start].get("op")
        if op not in ("loop_start", "repeat_start"):
            return
        body = items[start + 1:end]
        if op == "loop_start" and any(item["op"] in LOOP_EXITS for item in body):
            self.status_var.set("请先移除循环内的“退出逐题循环”积木，再取消循环。")
            return
        candidate = items[:start] + body + items[end + 1:]
        self._apply_workflow_edit(candidate, min(start, len(candidate) - 1), "已移除循环，保留内部步骤。")

    def _paste_workflow_block(self, position=None):
        if not self.workflow_block_clipboard:
            self.status_var.set("流程剪贴板为空。先选中积木并复制或剪切。")
            return
        pasted = copy.deepcopy(self.workflow_block_clipboard)
        index = self._workflow_insert_index(position)
        # Copying a control and immediately pasting makes a sibling, not a nested copy.
        if position is None and self.insert_position.get() == "选中行后":
            bounds = self._workflow_block_range(self._workflow_selected_index())
            if bounds and index == bounds[0] + 1 and self._workflow_items()[bounds[0]:bounds[1] + 1] == pasted:
                index = bounds[1] + 1
        self._insert_workflow_items(pasted, index, f"已粘贴 {len(pasted)} 行积木。")

    def _copy_full_workflow(self):
        self.workflow_full_clipboard = copy.deepcopy(self._workflow_items())
        self.status_var.set(f"已复制整套流程（{len(self.workflow_full_clipboard)} 个积木）。")

    def _paste_full_workflow(self):
        if self.workflow_full_clipboard is None:
            self.status_var.set("整套流程剪贴板为空。")
            return
        if not messagebox.askyesno("替换流程", "用剪贴板中的整套流程替换当前流程？", parent=self.root):
            return
        candidate = copy.deepcopy(self.workflow_full_clipboard)
        self._apply_workflow_edit(candidate, 0, "已替换整套流程。")

    def _duplicate_workflow_item(self):
        bounds = self._selected_block()
        if bounds:
            start, end = bounds
            duplicate = copy.deepcopy(self._workflow_items()[start:end + 1])
            self._insert_workflow_items(duplicate, end + 1, "已创建积木副本。")

    def _workflow_insert_index(self, position=None):
        position = position or self.insert_position.get()
        selected = self._workflow_selected_index()
        if position == "流程开头":
            return 0
        if position == "流程末尾" or selected is None:
            return len(self._workflow_items())
        return selected if position == "选中行前" else selected + 1

    def _insert_workflow_items(self, blocks, index, message="已添加积木。"):
        items = self._workflow_items()
        index = max(0, min(index, len(items)))
        return self._apply_workflow_edit(items[:index] + blocks + items[index:], index, message)

    def _insert_workflow_item(self, item, index=None):
        self._insert_workflow_items([item], self._workflow_insert_index() if index is None else index)

    def _choose_workflow_option(self, title, prompt, options, initial=None):
        mouse_buttons = options is MOUSE_BUTTONS
        if mouse_buttons:
            options = tuple(MOUSE_BUTTON_CODES)
            initial = MOUSE_BUTTON_LABELS.get(initial, "左键")
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.grab_set()
        ttk.Label(dialog, text=prompt, padding=(14, 12, 14, 5)).pack(anchor="w")
        value = tk.StringVar(value=initial or options[0])
        selector = ttk.Combobox(dialog, textvariable=value, values=tuple(options),
                                state="readonly", width=30)
        selector.pack(fill="x", padx=14, pady=6)
        result = {"value": None}
        buttons = ttk.Frame(dialog, padding=(14, 8, 14, 12))
        buttons.pack(fill="x")

        def accept():
            result["value"] = MOUSE_BUTTON_CODES[value.get()] if mouse_buttons else value.get()
            dialog.destroy()

        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="确定", style="Primary.TButton", command=accept).pack(side="right", padx=6)
        selector.focus_set()
        dialog.bind("<Return>", lambda _event: accept())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        self.root.wait_window(dialog)
        return result["value"]

    def _configure_if_item(self, item, index):
        labels = tuple(WORKFLOW_CONDITION_LABELS)
        current = WORKFLOW_CONDITIONS.get(item.get("condition"), labels[0])
        chosen = self._choose_workflow_option("条件设置", "选择条件：", labels, current)
        if not chosen:
            return False
        condition = WORKFLOW_CONDITION_LABELS[chosen]
        action = None
        if condition in ("sample_visible", "sample_missing"):
            action_labels = tuple(ACTION_LABELS[name] for name in ACTION_NAMES)
            current_action = ACTION_LABELS.get(item.get("action"), action_labels[0])
            selected = self._choose_workflow_option("识别对象", "选择要匹配的视觉样本：",
                                                    action_labels, current_action)
            if not selected:
                return False
            action = next(name for name, label in ACTION_LABELS.items() if label == selected)
        elif condition in ("custom_visible", "custom_missing"):
            targets = [target for target in self.config.get("custom_targets", []) if target.get("mode") == "template"]
            if not targets:
                messagebox.showerror("缺少样本", "请先在“识别目标”页新增目标并采集图像样本。", parent=self.root)
                return False
            labels = tuple(target.get("name", "未命名") for target in targets)
            current = next((target.get("name") for target in targets if target.get("id") == item.get("target_id")), None)
            selected = self._choose_workflow_option("识别对象", "选择自定义图像样本：", labels, current)
            if not selected:
                return False
            item["target_id"] = next(target["id"] for target in targets if target.get("name") == selected)
        item["condition"] = condition
        if action:
            item["action"] = action
        else:
            item.pop("action", None)
        if condition not in ("custom_visible", "custom_missing"):
            item.pop("target_id", None)
        if index < len(self._workflow_items()) and self._workflow_items()[index] is item:
            self._draw_workflow(index)
            self._save()
        return True

    def _add_workflow_control(self, op):
        index = self._workflow_insert_index()
        if op == "loop_start":
            self._insert_workflow_items([{"op": op}, {"op": "loop_end"}], index)
        elif op == "if_start":
            item = {"op": op, "condition": "answer_ready"}
            if self._configure_if_item(item, index):
                self._insert_workflow_items([item, {"op": "if_else"}, {"op": "if_end"}], index)
        elif op == "repeat_start":
            count = simpledialog.askinteger("固定循环", "重复次数（1–1000）", initialvalue=2,
                                             minvalue=1, maxvalue=1000, parent=self.root)
            if count is not None:
                self._insert_workflow_items([{"op": op, "count": count}, {"op": "repeat_end"}], index)

    def _add_workflow_item(self, op):
        index = self._workflow_insert_index()
        if op in LOOP_EXITS:
            self._insert_workflow_item({"op": op, **self._default_workflow_visual_target()}, index)
            return
        if op == "exit_flow_if_target":
            self._insert_workflow_item({
                "op": op, **self._default_workflow_visual_target(), "condition": "visible",
            }, index)
            return
        if op == "launch_browser":
            self._insert_workflow_item({
                "op": op, "url": "https://", "browser_path": "", "width": 1280, "height": 900,
            }, index)
            return
        if op == "launch_ai":
            self._insert_workflow_item({
                "op": op, "app_path": "", "window_title": "", "width": 1280, "height": 900,
                "window_timeout": 20,
            }, index)
            return
        if op == "send_answer_format":
            self._insert_workflow_item({"op": op, "instruction": ANSWER_FORMAT_INSTRUCTION}, index)
            return
        if op == "scroll":
            amount = simpledialog.askinteger(
                "滚轮积木", "滚动格数（正数向上，负数向下）", initialvalue=-3, parent=self.root
            )
            if amount is None or amount == 0:
                return
            self.picker.pick("point", lambda point, _shot, _origin: self._insert_workflow_item(
                {"op": "scroll", "point": list(point), "amount": amount}, index
            ))
        elif op == "click_point":
            button_label = self._choose_workflow_option("点击设置", "选择鼠标按键：", MOUSE_BUTTONS, "left")
            if not button_label:
                return
            clicks = simpledialog.askinteger("点击设置", "点击次数（1 单击，2 双击，最多 3 次）",
                                             initialvalue=1, minvalue=1, maxvalue=3, parent=self.root)
            if clicks is None:
                return
            self._pick_workflow_target(lambda target: self._insert_workflow_item(
                {"op": "click_point", "target": target, "button": button_label, "clicks": clicks}, index
            ))
        elif op == "move_mouse":
            duration = simpledialog.askfloat("移动鼠标", "移动到目标位置所用秒数", initialvalue=0.3,
                                              minvalue=0.0, maxvalue=60.0, parent=self.root)
            if duration is None:
                return
            self._pick_workflow_target(lambda target: self._insert_workflow_item(
                {"op": "move_mouse", "target": target, "duration": duration}, index
            ))
        elif op == "drag":
            button_label = self._choose_workflow_option("拖动设置", "选择按住的鼠标按键：", MOUSE_BUTTONS, "left")
            if not button_label:
                return
            duration = simpledialog.askfloat("拖动设置", "拖动过程用时（秒）", initialvalue=0.5,
                                              minvalue=0.0, maxvalue=60.0, parent=self.root)
            if duration is None:
                return
            self._pick_workflow_target(lambda start: self._pick_workflow_target(
                lambda end: self._insert_workflow_item(
                    {"op": "drag", "start_target": start, "end_target": end,
                     "duration": duration, "button": button_label}, index
                )
            ))
        elif op == "wait":
            seconds = simpledialog.askfloat("等待积木", "等待秒数", initialvalue=1.0, minvalue=0.0, parent=self.root)
            if seconds is not None:
                self._insert_workflow_item({"op": op, "seconds": seconds}, index)
        elif op == "keypress":
            keys = simpledialog.askstring("按键积木", "输入按键名或组合，例如 enter、ctrl+v", initialvalue="enter", parent=self.root)
            if keys:
                self._insert_workflow_item({"op": op, "keys": keys.strip().lower()}, index)
        else:
            self._insert_workflow_item({"op": op}, index)

    def _default_workflow_visual_target(self):
        for name in ACTION_NAMES:
            path = self.config.get("templates", {}).get(name)
            if self.config.get("recognition", {}).get(name) == "template" and path and Path(path).is_file():
                return {"target_kind": "builtin", "action": name}
        for target in self.config.get("custom_targets", []):
            path = target.get("template")
            if target.get("mode") == "template" and path and Path(path).is_file():
                return {"target_kind": "custom", "target_id": target.get("id")}
        return {"target_kind": "builtin", "action": "save"}

    def _configure_workflow_item(self):
        index = self._workflow_selected_index()
        if index is None:
            return
        item = self._workflow_items()[index]
        op = item.get("op")
        if op == "if_start":
            self._configure_if_item(item, index)
        elif op == "repeat_start":
            count = simpledialog.askinteger("固定循环", "重复次数（1–1000）",
                                             initialvalue=int(item.get("count", 2)),
                                             minvalue=1, maxvalue=1000, parent=self.root)
            if count is not None:
                item["count"] = count
                self._draw_workflow(index)
                self._save()
        elif op in WORKFLOW_CONTROL_LABELS or op == "exit_flow_if_target":
            return
        elif op in ("click_action", "wait_template"):
            def choose(action):
                item["action"] = action
                menu.unpost()
                self._draw_workflow(index)
                self._save()
            box = self.workflow_listbox
            menu = self._action_menu(box, choose)
            self._open_workflow_action_menu = menu
            bounds = box.bbox(index)
            menu.tk_popup(box.winfo_rootx() + 45, box.winfo_rooty() + (bounds[1] if bounds else 0))
            menu.grab_release()
        elif op in ("click_custom", "wait_custom"):
            def choose(target_id):
                item["target_id"] = target_id
                menu.unpost()
                self._draw_workflow(index)
                self._save()
            box = self.workflow_listbox
            menu = self._custom_target_menu(box, choose, operation=op)
            bounds = box.bbox(index)
            menu.tk_popup(box.winfo_rootx() + 45, box.winfo_rooty() + (bounds[1] if bounds else 0))
            menu.grab_release()
        elif op == "scroll":
            amount = simpledialog.askinteger("滚轮积木", "滚动格数（正数向上，负数向下）", initialvalue=int(item.get("amount", -3)), parent=self.root)
            if amount is None or amount == 0:
                return
            self.picker.pick("point", lambda point, _shot, _origin: self._update_scroll_item(index, point, amount))
        elif op == "wait":
            seconds = simpledialog.askfloat("等待积木", "等待秒数", initialvalue=float(item.get("seconds", 1)), minvalue=0.0, parent=self.root)
            if seconds is not None:
                item["seconds"] = seconds
                self._draw_workflow(index)
                self._save()
        elif op == "click_point":
            button = self._choose_workflow_option("点击设置", "选择鼠标按键：", MOUSE_BUTTONS,
                                                  item.get("button", "left"))
            if not button:
                return
            clicks = simpledialog.askinteger("点击设置", "点击次数（1 单击，2 双击，最多 3 次）",
                                             initialvalue=int(item.get("clicks", 1)),
                                             minvalue=1, maxvalue=3, parent=self.root)
            if clicks is None:
                return
            initial = item.get("target")
            if initial is None and item.get("point") is not None:
                initial = {"mode": "coordinate", "point": item.get("point")}
            self._pick_workflow_target(lambda target:
                                       self._update_click_point_item(index, target, button, clicks), initial)
        elif op == "move_mouse":
            duration = simpledialog.askfloat("移动鼠标", "移动到目标位置所用秒数",
                                              initialvalue=float(item.get("duration", 0.3)),
                                              minvalue=0.0, maxvalue=60.0, parent=self.root)
            if duration is None:
                return
            initial = item.get("target")
            if initial is None and item.get("point") is not None:
                initial = {"mode": "coordinate", "point": item.get("point")}
            self._pick_workflow_target(lambda target:
                                       self._update_move_mouse_item(index, target, duration), initial)
        elif op == "drag":
            button = self._choose_workflow_option("拖动设置", "选择按住的鼠标按键：", MOUSE_BUTTONS,
                                                  item.get("button", "left"))
            if not button:
                return
            duration = simpledialog.askfloat("拖动设置", "拖动过程用时（秒）",
                                              initialvalue=float(item.get("duration", 0.5)),
                                              minvalue=0.0, maxvalue=60.0, parent=self.root)
            if duration is None:
                return
            initial_start = item.get("start_target")
            initial_end = item.get("end_target")
            if initial_start is None and item.get("start") is not None:
                initial_start = {"mode": "coordinate", "point": item.get("start")}
            if initial_end is None and item.get("end") is not None:
                initial_end = {"mode": "coordinate", "point": item.get("end")}
            self._pick_workflow_target(lambda start: self._pick_workflow_target(
                lambda end: self._update_drag_item(index, start, end, button, duration),
                initial_end, allow_all=False,
            ), initial_start, allow_all=False)
        elif op == "keypress":
            keys = simpledialog.askstring("按键积木", "输入按键名或组合", initialvalue=item.get("keys", "enter"), parent=self.root)
            if keys:
                item["keys"] = keys.strip().lower()
                self._draw_workflow(index)
                self._save()

    def _test_workflow_item(self):
        index = self._workflow_selected_index()
        if index is None or self._workflow_items()[index].get("op") in WORKFLOW_CONTROL_LABELS:
            return
        item = copy.deepcopy(self._workflow_items()[index])
        if item["op"] == "paste_question":
            return self._test_question_paste()
        if item["op"] == "ocr_answer":
            return self._test_answer_ocr()
        def test(automator):
            if item["op"] == "click_answer":
                automator.execute_workflow_item({"op": "ocr_answer"})
                if not automator.current_answer or automator.stop_event.is_set():
                    return
            automator.execute_workflow_item(item)

        self._start_step_test(test)

    def _update_scroll_item(self, index, point, amount):
        item = self._workflow_items()[index]
        item["point"] = list(point)
        item["amount"] = amount
        self._draw_workflow(index)
        self._save()

    def _update_point_item(self, index, point):
        self._workflow_items()[index]["point"] = list(point)
        self._draw_workflow(index)
        self._save()

    def _update_click_point_item(self, index, target, button, clicks):
        item = self._workflow_items()[index]
        item.update({"target": target, "button": button, "clicks": clicks})
        item.pop("point", None)
        self._draw_workflow(index)
        self._save()

    def _update_move_mouse_item(self, index, target, duration):
        item = self._workflow_items()[index]
        item.update({"target": target, "duration": duration})
        item.pop("point", None)
        self._draw_workflow(index)
        self._save()

    def _update_drag_item(self, index, start, end, button, duration):
        self._workflow_items()[index].update({
            "start_target": start, "end_target": end, "button": button, "duration": duration,
        })
        self._draw_workflow(index)
        self._save()

    def _move_workflow_item(self, delta):
        bounds = self._selected_block()
        if not bounds:
            return
        start, end = bounds
        neighbor = start - 1 if delta < 0 else end + 1
        items = self._workflow_items()
        if not 0 <= neighbor < len(items):
            self.status_var.set("已经在流程边界。")
            return
        # Step over a sibling block as a unit; crossing an enclosing marker
        # moves the selection into or out of that branch or loop.
        op = items[neighbor]["op"]
        moving_loop = items[start]["op"] == "loop_start"
        if (delta < 0 and (op in ("if_end", "repeat_end") or (moving_loop and op == "loop_end"))) or (
            delta > 0 and (op in ("if_start", "repeat_start") or (moving_loop and op == "loop_start"))
        ):
            other = self._workflow_block_range(neighbor)
            if other:
                neighbor = other[0 if delta < 0 else 1]
        self._reorder_workflow_item(start, neighbor)

    def _workflow_drag_begin(self, event):
        box = self.workflow_listbox
        self.workflow_drag_index = box.nearest(event.y) if box.size() else None
        box.focus_set()

    def _workflow_drag_move(self, event):
        box = self.workflow_listbox
        if event.y < 0 or event.y >= box.winfo_height():
            box.yview_scroll(-1 if event.y < 0 else 1, "units")
        source = getattr(self, "workflow_drag_index", None)
        target = box.nearest(event.y)
        bounds = self._workflow_block_range(source)
        row = box.bbox(target) if target >= 0 else None
        if row and bounds and not bounds[0] <= target <= bounds[1]:
            edge = row[1] + (row[3] if target > source else 0)
            self.drop_line.place(x=0, y=max(0, edge - 1), relwidth=1)
        else:
            self.drop_line.place_forget()
        return "break"

    def _workflow_drag_end(self, event):
        self.drop_line.place_forget()
        source = getattr(self, "workflow_drag_index", None)
        self.workflow_drag_index = None
        target = self.workflow_listbox.nearest(event.y)
        if source is not None and source != target:
            self._reorder_workflow_item(source, target)

    def _reorder_workflow_item(self, source, target):
        bounds = self._workflow_block_range(source)
        if not bounds or bounds[0] <= target <= bounds[1]:
            return False
        items = self._workflow_items()
        start, end = bounds
        block = items[start:end + 1]
        candidate = items[:start] + items[end + 1:]
        insert_at = target if target < start else target - len(block) + 1
        candidate[insert_at:insert_at] = block
        return self._apply_workflow_edit(candidate, insert_at, "已移动积木。")

    def _reset_workflow(self):
        if not messagebox.askyesno("恢复推荐流程", "用推荐顺序替换当前积木流程？", parent=self.root):
            return
        self._apply_workflow_edit(default_workflow(), 0, "已恢复推荐流程。")

    def _build_step_test(self, frame):
        ttk.Label(
            frame,
            text="选择一个操作，分别验证识别结果和点击调用；坐标模式会显示固定坐标，不做视觉匹配。",
            wraplength=680,
        ).pack(anchor="w", pady=(0, 10))
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="操作步骤").pack(side="left")
        self.test_step_var = tk.StringVar(value=ACTION_LABELS["yuanbao_input"])
        self.test_step_name_by_label = {ACTION_LABELS[name]: name for name in ACTION_NAMES}
        selector = ttk.Combobox(
            row,
            textvariable=self.test_step_var,
            values=tuple(self.test_step_name_by_label),
            state="readonly",
            width=22,
        )
        selector.pack(side="left", padx=8)
        ttk.Button(row, text="测试识别", command=self._test_selected_recognition).pack(side="left", padx=4)
        ttk.Button(row, text="测试点击", command=self._test_selected_click).pack(side="left", padx=4)

        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(10, 4))
        ttk.Button(row, text="测试题目截图", command=self._test_question_capture).pack(side="left")
        ttk.Button(row, text="测试题图粘贴", command=self._test_question_paste).pack(side="left", padx=8)
        ttk.Button(row, text="测试答案 OCR", command=self._test_answer_ocr).pack(side="left")

    REGION_LABELS = {"question": "题目截图区域", "response": "元宝答案区域"}

    def _build_targets(self, frame):
        left, right, self.target_detail_frame = self._split_editor(frame, 365, 270)
        toolbar = ttk.Frame(left)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(toolbar, text="目标列表", style="Title.TLabel").pack(side="left")
        ttk.Button(toolbar, text="＋ 新增目标", command=self._edit_custom_target).pack(side="right")
        group = ttk.Frame(left)
        group.grid(row=1, column=0, sticky="nsew")
        tree = self.target_list = ttk.Treeview(group, columns=("mode",), selectmode="browse", show="tree")
        tree.column("#0", width=round(210 * self.scale), minwidth=100)
        tree.column("mode", width=round(94 * self.scale), stretch=False, anchor="center")
        tree.tag_configure("section", background="#e2edff", foreground="#164f9c")
        tree.tag_configure("missing", foreground="#975400")
        scroll = ttk.Scrollbar(group, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        tree.bind("<<TreeviewSelect>>", self._render_target_details)
        ttk.Label(right, text="目标配置", style="Title.TLabel").grid(row=0, column=0, sticky="w", pady=(5, 12))
        for key in self.REGION_LABELS:
            self.region_status[key] = tk.StringVar(value=self._format_region(self.config["regions"].get(key)))
        for key in ACTION_NAMES:
            self.recognition_vars[key] = tk.StringVar(value=self._format_recognition(self.config["recognition"].get(key)))
            self.point_status[key] = tk.StringVar(value=self._format_point(self.config["points"].get(key)))
            self.target_setting_vars[key] = self._recognition_fields(key)
        self._refresh_target_list()

    def _recognition_fields(self, name):
        stored = self.config.get("recognition_settings", {}).get(name, {})
        settings = self.config["settings"]
        return {key: tk.StringVar(value=str(stored.get(key, settings[default])))
                for key, default in (("timeout", "response_timeout"), ("poll_interval", "poll_interval"),
                                     ("match_threshold", "match_threshold"))}

    def _refresh_target_list(self, select=None):
        tree = self.target_list
        previous = tree.selection()
        selected = select or (previous[0] if previous else "question")
        groups = {"regions": "截图区域", "actions": "答题按钮", "yuanbao": "元宝",
                  "choices": "答案选项"}
        opened = {key: tree.item(key, "open") for key in tree.get_children()}
        tree.delete(*tree.get_children())
        for key, label in groups.items():
            tree.insert("", "end", iid=key, text=label, tags=("section",), open=opened.get(key, True))
        for key, label in self.REGION_LABELS.items():
            tree.insert("regions", "end", iid=key, text=label)
        for key in BUTTONS + ACTION_NAMES[:2] + tuple(f"choice_{letter}" for letter in BUILTIN_CHOICES):
            group = "choices" if key.startswith("choice_") else "yuanbao" if key.startswith("yuanbao_") else "actions"
            tree.insert(group, "end", iid=key, text=ACTION_LABELS[key])
        for key in (*self.REGION_LABELS, *ACTION_NAMES):
            self._update_target_status(key)
        for target in self.config.get("custom_targets", []):
            option = target["kind"] == "option"
            label = f"选项 {target.get('code')} · {target['name']}" if option else target["name"]
            tree.insert("choices" if option else "actions", "end", iid=target["id"], text=label,
                        values=(self._format_recognition(target.get("mode")),))
        self._select_target(selected)

    def _update_target_status(self, key):
        if key in self.REGION_LABELS:
            status = "已框选" if self.config["regions"].get(key) else "未框选"
        elif self.config["recognition"].get(key) == "template":
            path = self.config["templates"].get(key)
            status = "视觉样本" if path and Path(path).is_file() else "未采集"
        else:
            status = "坐标点击" if self.config["points"].get(key) else "未定位"
        self.target_list.item(key, values=(status,), tags=("missing",) if status.startswith("未") else ())

    def _select_target(self, key):
        tree = self.target_list
        if not key or not tree.exists(key):
            key = "question"
        tree.selection_set(key)
        tree.focus(key)
        if key == "question":
            tree.item("regions", open=True)
            tree.yview_moveto(0)
        elif tree.winfo_ismapped():
            tree.see(key)
        else:
            tree.after_idle(lambda: tree.see(key) if tree.exists(key) and tree.selection() == (key,) else None)

    def _open_target(self, key):
        self.notebook.select(self.targets_tab)
        self._select_target(key)

    def _render_target_details(self, _event=None):
        tree = self.target_list
        selection = tree.selection()
        if not selection:
            return
        key = selection[0]
        frame = self.target_detail_frame
        for child in frame.winfo_children():
            child.destroy()
        frame.scroll_canvas.yview_moveto(0)
        ttk.Label(frame, text=tree.item(key, "text"), style="Title.TLabel", wraplength=320).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(2, 10))
        actions = ttk.Frame(frame)
        if key in self.REGION_LABELS:
            ttk.Label(frame, textvariable=self.region_status[key], style="Note.TLabel").grid(
                row=1, column=0, columnspan=2, sticky="w", pady=6)
            ttk.Button(actions, text="框选区域", command=lambda: self._pick_region(key)).pack(side="left")
            title, test = ("测试截图", self._test_question_capture) if key == "question" else (
                "测试答案 OCR", self._test_answer_ocr)
            ttk.Button(actions, text=title, command=test).pack(side="left", padx=8)
        elif key in ACTION_NAMES:
            self._render_action_config(frame, 1, key)
            ttk.Button(actions, text="测试识别", command=lambda: self._test_selected_recognition(key)).pack(side="left")
            ttk.Button(actions, text="测试点击", command=lambda: self._test_selected_click(key)).pack(side="left", padx=8)
        elif tree.parent(key):
            target = next(t for t in self.config["custom_targets"] if t["id"] == key)
            self._target_description(frame, 1, target)
            if target.get("mode") == "template":
                values = target.get("settings", {})
                defaults = self.config["settings"]
                info = (f"超时 {values.get('timeout', defaults['response_timeout'])} 秒    "
                        f"间隔 {values.get('poll_interval', defaults['poll_interval'])} 秒    "
                        f"阈值 {values.get('match_threshold', defaults['match_threshold'])}")
                ttk.Label(frame, text=info, style="Note.TLabel").grid(row=2, column=0, columnspan=2, sticky="w")
            ttk.Button(actions, text="编辑目标", command=lambda: self._edit_custom_target(target)).pack(side="left")
            ttk.Button(actions, text="测试识别", command=lambda: self._test_custom_target(target)).pack(side="left", padx=6)
            ttk.Button(actions, text="测试点击", command=lambda: self._test_custom_target(target, True)).pack(side="left")
            ttk.Button(frame, text="删除目标", style="Stop.TButton", command=lambda: self._delete_custom_target(target)).grid(
                row=51, column=0, columnspan=2, sticky="w", pady=(16, 0))
        else:
            ttk.Label(frame, text="在左侧选择具体目标，查看或修改设置。", style="Note.TLabel", wraplength=290).grid(
                row=1, column=0, columnspan=2, sticky="w")
        actions.grid(row=50, column=0, columnspan=2, sticky="w", pady=(14, 0))

    def _build_settings(self, frame):
        settings = self.config["settings"]
        self.setting_vars = {}
        sections = (
            ("循环控制", (
                ("cycles", "循环次数（0 表示持续循环）"),
                ("max_questions", "每轮题数/识别上限"),
                ("action_delay", "点击间隔（秒）"),
            )),
            ("OCR 与全局默认值", (
                ("response_timeout", "元宝回复超时（秒）"),
                ("poll_interval", "默认识别间隔（秒）"),
                ("match_threshold", "默认样本阈值（0–1）"),
            )),
        )
        cycle_content = None
        recognition_content = None
        for section_title, fields in sections:
            section = self._collapsible_section(frame, section_title, expanded=section_title == "循环控制")
            if section_title == "循环控制":
                cycle_content = section
                self.cycle_section = section
            elif section_title == "OCR 与全局默认值":
                recognition_content = section
                self.global_recognition_section = section
            for key, label in fields:
                row = ttk.Frame(section)
                row.pack(fill="x", pady=4)
                ttk.Label(row, text=label, width=30).pack(side="left")
                var = tk.StringVar(value=str(settings[key]))
                ttk.Entry(row, textvariable=var, width=18).pack(side="left")
                self.setting_vars[key] = var

        answer_settings = ttk.LabelFrame(recognition_content, text="答案 OCR 独立参数", padding=(8, 5))
        answer_settings.pack(fill="x", pady=(8, 3))
        variables = self.target_setting_vars["answer_ocr"] = self._recognition_fields("answer_ocr")
        for key, label in (("timeout", "等待超时（秒）"), ("poll_interval", "识别间隔（秒）")):
            ttk.Label(answer_settings, text=label).pack(side="left")
            ttk.Entry(answer_settings, textvariable=variables[key], width=8).pack(side="left", padx=(3, 12))

        row = ttk.Frame(cycle_content)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="开始位置", width=30).pack(side="left")
        start_mode = settings.get("start_mode", "start_button")
        start_mode_label = next(
            (label for label, value in START_MODE_LABELS.items() if value == start_mode),
            "点击开始答题",
        )
        self.start_mode_var = tk.StringVar(value=start_mode_label)
        ttk.Combobox(
            row,
            textvariable=self.start_mode_var,
            values=tuple(START_MODE_LABELS),
            state="readonly",
            width=22,
        ).pack(side="left")

        engine_section = self._collapsible_section(frame, "OCR 引擎", expanded=False)
        self.ocr_engine_section = engine_section
        row = ttk.Frame(engine_section)
        row.pack(fill="x", pady=5)
        ttk.Label(row, text="OCR 引擎", width=30).pack(side="left")
        engine = settings.get("ocr_engine", "windows")
        engine_label = next((label for label, value in OCR_ENGINE_LABELS.items() if value == engine), "Windows OCR")
        self.ocr_engine_var = tk.StringVar(value=engine_label)
        selector = ttk.Combobox(row, textvariable=self.ocr_engine_var, values=tuple(OCR_ENGINE_LABELS),
                                state="readonly", width=18)
        selector.pack(side="left")
        selector.bind("<<ComboboxSelected>>", self._refresh_engine_fields)
        ttk.Button(row, text="检查 OCR 配置", command=self._test_ocr_config).pack(side="left", padx=8)
        row = self.tesseract_row = ttk.Frame(engine_section)
        ttk.Label(row, text="Tesseract 程序路径", width=30).pack(side="left")
        self.tesseract_var = tk.StringVar(value=settings.get("tesseract_cmd", ""))
        ttk.Button(row, text="浏览", command=self._browse_tesseract).pack(side="right", padx=6)
        ttk.Entry(row, textvariable=self.tesseract_var, width=24).pack(side="left", fill="x", expand=True)
        self._refresh_engine_fields()

    def _refresh_engine_fields(self, _event=None):
        if OCR_ENGINE_LABELS.get(self.ocr_engine_var.get()) == "tesseract":
            self.tesseract_row.pack(fill="x", pady=5)
        else:
            self.tesseract_row.pack_forget()

    @staticmethod
    def _format_region(region):
        return "未设置" if not region else f"x={region[0]}, y={region[1]}, {region[2]}x{region[3]}"

    def _pick_region(self, key):
        def picked(region, _screenshot, _origin):
            self.config["regions"][key] = list(region)
            self.region_status[key].set(self._format_region(region))
            self._update_target_status(key)
            self._save()

        self.picker.pick("region", picked)

    def _pick_point(self, key):
        def picked(point, _screenshot, _origin):
            self.config["points"][key] = list(point)
            self.point_status[key].set(self._format_point(point))
            self._update_target_status(key)
            self._save()

        self.picker.pick("point", picked)

    def _pick_template(self, key):
        def picked(region, screenshot, origin):
            path = self._save_picked_template(region, screenshot, origin, f"{key}.png")
            if path is None:
                return
            self.config["templates"][key] = str(path)
            self._update_target_status(key)
            self._render_target_details()
            self._workflow_selection_changed()
            self._save()

        self.picker.pick("region", picked)

    def _recognition_changed(self, key, variable):
        self.config["recognition"][key] = RECOGNITION_LABELS[variable.get()]
        self._update_target_status(key)
        self._render_target_details()
        self._draw_workflow(self._workflow_selected_index())
        self._save()

    @staticmethod
    def _format_point(point):
        return "未设置" if not point else f"x={point[0]}, y={point[1]}"

    def _browse_tesseract(self):
        path = filedialog.askopenfilename(
            title="选择 tesseract.exe",
            filetypes=(("Tesseract executable", "tesseract.exe"), ("All files", "*.*")),
        )
        if path:
            self.tesseract_var.set(path)

    @staticmethod
    def _format_recognition(mode):
        return "视觉样本" if mode == "template" else "坐标点击"

    def _selected_test_name(self):
        return self.test_step_name_by_label[self.test_step_var.get()]

    def _start_step_test(self, operation):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在运行", "请先停止自动流程，再进行单步测试。", parent=self.root)
            return
        if self.test_worker and self.test_worker.is_alive():
            return
        try:
            self._capture_form_values()
            snapshot = copy.deepcopy(self.config)
        except ValueError as exc:
            messagebox.showerror("测试参数无效", str(exc), parent=self.root)
            return

        def run_test():
            try:
                automator = QuizAutomator(snapshot, self.stop_event, self._report)
                operation(automator)
            except Exception as exc:
                self._report(f"单步测试失败：{exc}")
            finally:
                self.root.after(0, self._test_finished)

        self.stop_event.clear()
        self._toggle_log(True)
        self._set_running(True)
        self.status_var.set("单步测试运行中")
        self.test_worker = threading.Thread(target=run_test, daemon=True)
        self.test_worker.start()

    def _test_finished(self):
        self._set_running(False)
        if self.stop_event.is_set():
            self.status_var.set("单步测试已停止")
        elif self.status_var.get() == "单步测试运行中":
            self.status_var.set("单步测试结束")

    def _test_custom_target(self, target, click=False):
        target = copy.deepcopy(target)

        def test(automator):
            if click:
                automator.click_custom_target(target)
                return
            found = automator.locate_custom_target(target)
            if not found:
                automator.log(f"未识别到 {target['name']}")
                return
            matches = found if isinstance(found, list) else [found]
            points = "、".join(f"({x}, {y})" for x, y, _ in matches)
            automator.log(f"{target['name']} 定位成功：{points}")

        self._start_step_test(test)

    def _test_selected_recognition(self, name=None):
        name = name or self._selected_test_name()

        def test(automator):
            mode = automator.config["recognition"].get(name, "coordinate")
            if mode == "template":
                found = automator.locate_template(name)
                if not found:
                    automator.log(f"未识别到 {ACTION_LABELS[name]} 样本")
                else:
                    automator.log(
                        f"识别成功：{ACTION_LABELS[name]} 位于 ({found[0]}, {found[1]}), 匹配度 {found[2]:.3f}"
                    )
            else:
                point = automator.config["points"].get(name)
                if not point:
                    raise RuntimeError(f"{ACTION_LABELS[name]} 尚未记录坐标")
                automator.log(f"坐标已设置：{ACTION_LABELS[name]} -> ({point[0]}, {point[1]})")

        self._start_step_test(test)

    def _test_selected_click(self, name=None):
        name = name or self._selected_test_name()

        def test(automator):
            automator.locate_or_click(name)
            automator.log(f"{ACTION_LABELS[name]} 单步点击已完成")

        self._start_step_test(test)

    def _test_question_capture(self):
        def test(automator):
            _image, path = automator.question_image(0, 0, "单步测试")
            automator.log(f"题目区域截图成功并已保存：{path}")

        self._start_step_test(test)

    def _test_question_paste(self):
        def test(automator):
            image, path = automator.question_image(0, 0, "粘贴测试")
            copy_image_to_clipboard(image)
            automator.log(f"截图已保存并复制到剪贴板：{path}")
            automator.locate_or_click("yuanbao_input")
            pyautogui.hotkey("ctrl", "v")
            automator.log("题图已粘贴到元宝输入框；尚未发送")

        self._start_step_test(test)

    def _test_answer_ocr(self):
        def test(automator):
            text = automator.read_response().strip()
            for item in automator.last_ocr_diagnostics:
                if item["error"]:
                    automator.log(f"OCR {item['variant']} 失败：{item['error']}")
                    continue
                raw = item["text"] or "(未识别到文字)"
                normalized = automator.normalize_ocr_text(item["text"])
                automator.log(f"OCR {item['variant']} 原始结果：{raw}")
                automator.log(f"OCR {item['variant']} 规范化结果：{normalized or '(空)'}")
                if item["answer"]:
                    automator.log(f"OCR {item['variant']} 解析答案：{', '.join(item['answer'])}")
            answer = automator.parse_answer(text, choices=automator.configured_choices())
            automator.log(f"答案区域 OCR 结果：{text or '(未识别到文字)'}")
            if answer:
                automator.log(f"解析到答案选项：{', '.join(answer)}")
            else:
                automator.log("未解析到“答案：”后的已配置选项")

        self._start_step_test(test)

    def _test_ocr_config(self):
        def test(automator):
            languages = automator.check_ocr_ready()
            name = "Windows OCR" if automator.ocr_engine == "windows" else f"Tesseract：{automator.tesseract_path}"
            automator.log(f"OCR 引擎可用：{name}")
            automator.log(f"已加载语言：{', '.join(languages)}")

        self._start_step_test(test)

    def _collect_settings(self):
        values = {}
        try:
            values["cycles"] = int(self.setting_vars["cycles"].get())
            values["max_questions"] = int(self.setting_vars["max_questions"].get())
            values["response_timeout"] = float(self.setting_vars["response_timeout"].get())
            values["poll_interval"] = float(self.setting_vars["poll_interval"].get())
            values["action_delay"] = float(self.setting_vars["action_delay"].get())
            values["match_threshold"] = float(self.setting_vars["match_threshold"].get())
        except ValueError as exc:
            raise ValueError("循环参数必须是有效数字") from exc
        if not all(math.isfinite(values[k]) for k in ("response_timeout", "poll_interval", "action_delay")):
            raise ValueError("超时、识别间隔和点击间隔必须是有限数字")
        if values["cycles"] < 0 or values["action_delay"] < 0:
            raise ValueError("循环次数和点击间隔不能为负数")
        if (
            values["max_questions"] < 1
            or values["response_timeout"] <= 0
            or values["poll_interval"] <= 0
        ):
            raise ValueError("题数和超时时间设置不合法")
        if not 0 < values["match_threshold"] <= 1:
            raise ValueError("模板匹配阈值应在 0 到 1 之间")
        values["start_mode"] = START_MODE_LABELS[self.start_mode_var.get()]
        values["ocr_engine"] = OCR_ENGINE_LABELS[self.ocr_engine_var.get()]
        values["tesseract_cmd"] = self.tesseract_var.get().strip()
        return values

    def _validate(self):
        operations, blocks = QuizAutomator(
            self.config, threading.Event(), lambda _message: None
        )._workflow_plan()
        for op, key, label in (("capture_question", "question", "题目"), ("ocr_answer", "response", "元宝答案")):
            if not any(item.get("op") == op for item in operations):
                continue
            region = self.config["regions"].get(key)
            if not (isinstance(region, (list, tuple)) and len(region) == 4
                    and all(isinstance(v, int) for v in region) and min(region[2:]) > 0):
                raise ValueError(f"请先框选有效的{label}区域")

        def check_order(plan, available):
            # Reject impossible dependencies, but allow a later conditional to
            # handle data produced by just one branch of an earlier decision.
            available = set(available)
            for block in plan:
                if block["type"] == "if":
                    available = check_order(block["yes"], available) | check_order(block["no"], available)
                elif block["type"] in ("repeat", "questions"):
                    available = check_order(block["body"], available)
                else:
                    item = block["item"]
                    op = item["op"]
                    if op == "paste_question" and "capture_question" not in available:
                        raise ValueError("粘贴题图之前需要先添加“截取题目”积木")
                    if op == "click_answer" and "ocr_answer" not in available:
                        raise ValueError("点击识别答案之前需要先添加“读取答案 OCR”积木")
                    if op == "send_yuanbao" or (op == "click_action" and item.get("action") == "yuanbao_send"):
                        available.discard("ocr_answer")
                    available.add(op)
            return available

        check_order(blocks, set())
        checked_samples = set()

        def check_sample(path, label):
            if path not in checked_samples:
                read_visual_sample(path, label)
                checked_samples.add(path)

        required_actions = set()
        valid_operations = set(WORKFLOW_OPERATIONS.values()) | WORKFLOW_CONTROL_OPS
        visual_conditions = set()
        target_by_id = {item.get("id"): item for item in self.config.get("custom_targets", [])}
        target_ids = [item.get("id") for item in self.config.get("custom_targets", [])]
        if len(target_ids) != len(set(target_ids)):
            raise ValueError("自定义按钮/选项的内部标识重复，请重新编辑这些目标")

        def validate_recognition_settings(values, label):
            try:
                timeout = float(values.get("timeout", self.config["settings"]["response_timeout"]))
                interval = float(values.get("poll_interval", self.config["settings"]["poll_interval"]))
                threshold = float(values.get("match_threshold", self.config["settings"]["match_threshold"]))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"“{label}”的识别参数必须是数字") from exc
            if not math.isfinite(timeout) or not math.isfinite(interval) or timeout <= 0 or interval <= 0:
                raise ValueError(f"“{label}”的超时和识别间隔必须大于 0")
            if not 0 < threshold <= 1:
                raise ValueError(f"“{label}”的匹配阈值必须大于 0 且不超过 1")

        def check_point(point, label):
            if not (isinstance(point, (list, tuple)) and len(point) == 2
                    and all(isinstance(v, int) for v in point)):
                raise ValueError(f"{label}坐标不完整，请重新记录位置")

        def validate_mouse_target(target, label, allow_all=True):
            if isinstance(target, (list, tuple)):
                check_point(target, label)
                return
            if not isinstance(target, dict):
                raise ValueError(f"{label}尚未设置")
            validate_recognition_settings(target.get("settings", {}), label)
            mode = target.get("mode", "coordinate")
            if mode == "coordinate":
                check_point(target.get("point"), label)
            elif mode == "template":
                path = target.get("template")
                check_sample(path, label)
                match_mode = target.get("match_mode", "1")
                if match_mode == "all":
                    if not allow_all:
                        raise ValueError(f"{label}只能指定一个编号，不能选择全部命中")
                else:
                    try:
                        if int(match_mode) < 1:
                            raise ValueError
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"{label}的样本编号必须是正整数或“全部命中”") from exc
            else:
                raise ValueError(f"{label}的定位方式无效")

        for line, item in enumerate(operations, start=1):
            op = item.get("op")
            if op not in valid_operations:
                raise ValueError(f"流程包含未知积木：{op!r}")
            if op == "click_action":
                action = item.get("action")
                if action not in ACTION_NAMES:
                    raise ValueError("点击积木需要选择“识别目标”页中已配置的操作")
                if action in ACTION_NAMES and not (
                    action == "start" and self.start_mode_var.get() == "从当前题目开始"
                ):
                    required_actions.add(action)
            elif op == "paste_question":
                required_actions.add("yuanbao_input")
            elif op == "send_yuanbao":
                required_actions.add("yuanbao_send")
            elif op in ("click_custom", "wait_custom"):
                target_id = item.get("target_id")
                target = target_by_id.get(target_id)
                if not target:
                    raise ValueError("流程引用了已删除或不存在的自定义按钮/选项")
                validate_mouse_target(target, target.get("name", "自定义目标"))
                if op == "wait_custom" and target.get("mode") != "template":
                    raise ValueError(f"等待自定义目标「{target.get('name')}」需要选择屏幕样本图像")
            elif op == "wait_template":
                action = item.get("action")
                if action not in ACTION_NAMES:
                    raise ValueError("等待样本积木需要选择要识别的操作")
                if self.config["recognition"].get(action) != "template":
                    raise ValueError(f"等待样本「{ACTION_LABELS[action]}」需要将其识别方式设置为视觉样本")
                required_actions.add(action)
            elif op in LOOP_EXITS or op == "exit_flow_if_target":
                if op == "exit_flow_if_target" and item.get("condition", "visible") not in ("visible", "missing"):
                    raise ValueError("人工接管积木的触发条件无效")
                target_kind = item.get("target_kind", "builtin")
                if target_kind == "custom":
                    target = target_by_id.get(item.get("target_id"))
                    if not target or target.get("mode") != "template":
                        raise ValueError("退出条件需要选择有效的自定义图像样本")
                    validate_mouse_target(target, target.get("name", "退出目标"))
                elif target_kind == "builtin":
                    action = item.get("action")
                    if action not in ACTION_NAMES:
                        raise ValueError("退出条件需要选择有效的内置视觉样本")
                    visual_conditions.add(action)
                else:
                    raise ValueError("退出条件中的样本类型无效")
            elif op in ("launch_browser", "launch_ai"):
                try:
                    launch_geometry(item)
                    launch_timeout(item)
                except ValueError as exc:
                    raise ValueError(f"第 {line} 行：{exc}") from exc
                if op == "launch_browser":
                    url = str(item.get("url", "")).strip()
                    if not re.fullmatch(r"https?://[^/?#\s]+[^\s]*", url, re.IGNORECASE):
                        raise ValueError(f"第 {line} 行：请输入完整的浏览器网址，不能只填 http:// 或 https://")
                    program = str(item.get("browser_path", "")).strip() or discover_chromium_browser()
                else:
                    program = str(item.get("app_path", "")).strip()
                if not program.lower().endswith(".exe") or not Path(program).is_file():
                    raise ValueError(f"第 {line} 行：请为启动应用积木选择有效的 .exe 文件")
            elif op == "send_answer_format":
                if not str(item.get("instruction", ANSWER_FORMAT_INSTRUCTION)).strip():
                    raise ValueError("答案格式指令不能为空")
                required_actions.add("yuanbao_input")
            elif op == "if_start":
                condition = item.get("condition")
                if condition not in WORKFLOW_CONDITIONS:
                    raise ValueError("条件判断积木需要先选择有效条件")
                if condition in ("sample_visible", "sample_missing"):
                    action = item.get("action")
                    if action not in ACTION_NAMES:
                        raise ValueError("视觉样本条件需要选择要识别的控件")
                    visual_conditions.add(action)
                elif condition == "save_visible":
                    visual_conditions.add("save")
                elif condition in ("custom_visible", "custom_missing"):
                    target = target_by_id.get(item.get("target_id"))
                    if not target or target.get("mode") != "template":
                        raise ValueError("自定义样本条件需要选择有效的图像样本目标")
                    validate_mouse_target(target, target.get("name", "自定义样本"))
            elif op == "repeat_start":
                try:
                    count = int(item.get("count", 0))
                    if not 1 <= count <= 1000:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise ValueError("固定循环次数需设置为 1 到 1000") from exc
            elif op == "click_answer":
                configured_builtin = []
                for letter in BUILTIN_CHOICES:
                    name = f"choice_{letter}"
                    if self.config.get("recognition", {}).get(name, "coordinate") == "template":
                        if self.config.get("templates", {}).get(name):
                            configured_builtin.append(name)
                    elif self.config.get("points", {}).get(name):
                        configured_builtin.append(name)
                required_actions.update(configured_builtin)
                option_codes = [
                    target.get("code", "").upper()
                    for target in self.config.get("custom_targets", [])
                    if target.get("kind") == "option"
                ]
                if len(option_codes) != len(set(option_codes)):
                    raise ValueError("自定义答案选项的字母不能重复")
                for target in self.config.get("custom_targets", []):
                    if target.get("kind") == "option":
                        if not re.fullmatch(r"[G-Z]", target.get("code", "").upper()):
                            raise ValueError("自定义答案选项需使用 G–Z 之间的单个字母")
                        validate_mouse_target(target, f"答案选项 {target.get('code', '?')}")
                if not configured_builtin and not option_codes:
                    raise ValueError("自动点击答案前，请至少设置一个 A–F 选项，或新增 G–Z 答案选项")
            elif op == "scroll":
                check_point(item.get("point"), "滚轮积木")
                if not int(item.get("amount", -3)):
                    raise ValueError(f"第 {line} 行：滚轮格数不能为零")
            elif op == "click_point":
                validate_mouse_target(item.get("target", item.get("point")), "自定义点击目标")
                if item.get("button", "left") not in MOUSE_BUTTONS:
                    raise ValueError("自定义坐标点击积木的鼠标按键无效")
                try:
                    if not 1 <= int(item.get("clicks", 1)) <= 3:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise ValueError("自定义坐标点击次数需设置为 1 到 3") from exc
            elif op == "move_mouse":
                validate_mouse_target(item.get("target", item.get("point")), "鼠标移动目标")
                try:
                    duration = float(item.get("duration", 0.3))
                    if not math.isfinite(duration) or not 0 <= duration <= 60:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise ValueError("鼠标移动时长需设置为 0 到 60 秒") from exc
            elif op == "drag":
                validate_mouse_target(item.get("start_target", item.get("start")), "拖动起点", allow_all=False)
                validate_mouse_target(item.get("end_target", item.get("end")), "拖动终点", allow_all=False)
                if item.get("button", "left") not in MOUSE_BUTTONS:
                    raise ValueError("拖动积木的鼠标按键无效")
                try:
                    duration = float(item.get("duration", 0.5))
                    if not math.isfinite(duration) or not 0 <= duration <= 60:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise ValueError("拖动时长需设置为 0 到 60 秒") from exc
            elif op == "keypress":
                keys = [key.strip().lower() for key in item.get("keys", "").split("+")]
                if not all(key and key in pyautogui.KEYBOARD_KEYS for key in keys):
                    raise ValueError(f"第 {line} 行：按键名或快捷键无效，例如 enter、ctrl+v")
            elif op == "wait":
                try:
                    seconds = float(item.get("seconds", 1))
                    if not math.isfinite(seconds) or seconds < 0:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise ValueError("等待积木的秒数设置无效") from exc
        for name, values in self.config.get("recognition_settings", {}).items():
            if name in ACTION_NAMES:
                validate_recognition_settings(values, ACTION_LABELS[name])
        for target in self.config.get("custom_targets", []):
            validate_recognition_settings(target.get("settings", {}), target.get("name", "自定义目标"))
        for name in required_actions:
            mode = self.config["recognition"].get(name, "coordinate")
            if mode == "template":
                path = self.config["templates"].get(name)
                check_sample(path, ACTION_LABELS[name])
            else:
                check_point(self.config["points"].get(name), ACTION_LABELS[name])
        for name in visual_conditions:
            path = self.config["templates"].get(name)
            if self.config["recognition"].get(name) != "template":
                raise ValueError(f"“{ACTION_LABELS[name]}”需要选择视觉样本并采集有效的样本图片")
            check_sample(path, ACTION_LABELS[name])

    def _check_workflow(self):
        """Validate the current form and OCR environment without performing workflow actions."""
        if self._workflow_busy():
            return
        try:
            self._capture_form_values()
            self._validate()
        except (ValueError, RuntimeError, OSError, TypeError) as exc:
            self.status_var.set(f"流程检查未通过：{exc}")
            messagebox.showerror("流程检查未通过", str(exc), parent=self.root)
            return

        def check(automator):
            items = automator.config["workflow"]
            if any(item.get("op") == "ocr_answer" for item in items):
                automator.log("正在检查 OCR 语言组件…")
                languages = automator.check_ocr_ready()
                automator.log("OCR 已就绪：" + ", ".join(languages))
            loops = sum(item.get("op") == "loop_start" for item in items)
            cycles = automator.settings["cycles"]
            rounds = f"{cycles} 轮" if cycles else "持续循环"
            automator.log(f"流程配置检查通过：{loops} 个逐题循环，外层{rounds}。未执行点击、发送或提交。")

        self._start_step_test(check)

    def start(self):
        if self.worker and self.worker.is_alive():
            return
        if self.test_worker and self.test_worker.is_alive():
            messagebox.showinfo("单步测试运行中", "请等待当前测试结束后再开始自动流程。", parent=self.root)
            return
        try:
            self._capture_form_values()
            self._validate()
            self._persist_active_profile()
        except (ValueError, OSError, RuntimeError, TypeError) as exc:
            messagebox.showerror("配置未完成", str(exc), parent=self.root)
            return
        self.stop_event.clear()
        self._set_running(True)
        self.status_var.set("运行中")
        snapshot = copy.deepcopy(self.config)
        self.worker = threading.Thread(target=self._run_worker, args=(snapshot,), daemon=True)
        self.worker.start()
        self.space_monitor = threading.Thread(target=self._watch_space_to_stop, daemon=True)
        self.space_monitor.start()
        self.root.iconify()
        self._report("流程已启动，窗口已最小化；按空格键可停止。")

    def _watch_space_to_stop(self):
        was_pressed = False
        while self.worker and self.worker.is_alive() and not self.stop_event.is_set():
            pressed = space_key_pressed()
            if pressed and not was_pressed:
                self.stop_event.set()
                self._report("检测到空格键，正在停止流程…")
                return
            was_pressed = pressed
            time.sleep(0.03)

    def _run_worker(self, config):
        try:
            automator = QuizAutomator(config, self.stop_event, self._report)
            workflow = config.get("workflow", default_workflow(config.get("steps")))
            if any(item.get("op") == "ocr_answer" for item in workflow):
                if self.stop_event.is_set():
                    return
                self._report("正在后台初始化 OCR，请稍候…")
                languages = automator.check_ocr_ready()
                self._report("OCR 已就绪：" + ", ".join(languages))
            result = None
            if not self.stop_event.is_set():
                result = automator.run()
        except Exception as exc:
            self._report(f"运行停止：{exc}")
        finally:
            reason = getattr(locals().get("automator"), "manual_handoff_reason", None)
            self.root.after(0, lambda value=reason: self._workflow_finished(value))

    def _workflow_finished(self, manual_handoff_reason=None):
        self._set_running(False)
        self.status_var.set("等待人工接管" if manual_handoff_reason else "已停止")
        self.root.deiconify()
        self.root.lift()
        if manual_handoff_reason:
            messagebox.showwarning("请人工接管", manual_handoff_reason, parent=self.root)

    def stop(self):
        self.stop_event.set()
        self.status_var.set("正在停止…")

    def _report(self, message):
        self.messages.put(message)

    def _drain_messages(self):
        while True:
            try:
                message = self.messages.get_nowait()
            except queue.Empty:
                break
            self.status_var.set(message)
            self.log_box.configure(state="normal")
            self.log_box.insert("end", message + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self._log_timer = self.root.after(150, self._drain_messages)

    def _save(self):
        try:
            self._persist_active_profile()
        except OSError as exc:
            messagebox.showerror("方案保存失败", str(exc), parent=self.root)


if __name__ == "__main__":
    enable_dpi_awareness()
    app_root = tk.Tk()
    QuizAutomatorApp(app_root)
    app_root.mainloop()
