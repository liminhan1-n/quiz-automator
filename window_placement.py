"""Window geometry shared by application launching, preflight and the Tk editor."""

import ctypes
import math
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path


def launch_geometry(item):
    """Return screen X/Y and size. Explicit bounds use exclusive right/bottom edges."""
    bounds = item.get("window_bounds")
    if bounds is not None:
        if not (isinstance(bounds, (list, tuple)) and len(bounds) == 4
                and all(type(v) is int and -(2**31) <= v < 2**31 for v in bounds)):
            raise ValueError("窗口四角的 X、Y 坐标必须为整数")
        left, top, right, bottom = bounds
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            raise ValueError("右边界必须大于左边界，下边界必须大于上边界")
    else:
        left, top = 80, 80
        try:
            width, height = int(item.get("width", 1280)), int(item.get("height", 900))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("窗口宽高必须为整数") from exc
    if not (200 <= width <= 10000 and 200 <= height <= 10000):
        raise ValueError("窗口宽高需在 200 到 10000 像素之间")
    return left, top, width, height


def launch_timeout(item):
    try:
        timeout = float(item.get("window_timeout", 20))
    except (TypeError, ValueError) as exc:
        raise ValueError("等待窗口的时间需设置为 0.1 到 120 秒") from exc
    if not math.isfinite(timeout) or not 0.1 <= timeout <= 120:
        raise ValueError("等待窗口的时间需设置为 0.1 到 120 秒")
    return timeout


def _api(dll, name, result, *args):
    func = getattr(dll, name)
    func.argtypes = args
    func.restype = result
    return func


class DesktopWindows:
    """Keep HWNDs pointer-sized, including in the x64 portable build."""

    def __init__(self):
        if sys.platform != "win32":
            raise RuntimeError("窗口调整功能目前只支持 Windows")
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        rectptr = ctypes.POINTER(wintypes.RECT)
        hwnd, flag, dword = wintypes.HWND, wintypes.BOOL, wintypes.DWORD
        self.callback = ctypes.WINFUNCTYPE(flag, hwnd, wintypes.LPARAM)
        self.enumerate = _api(user, "EnumWindows", flag, self.callback, wintypes.LPARAM)
        self.visible = _api(user, "IsWindowVisible", flag, hwnd)
        self.minimized = _api(user, "IsIconic", flag, hwnd)
        self.maximized = _api(user, "IsZoomed", flag, hwnd)
        self.pid = _api(user, "GetWindowThreadProcessId", dword, hwnd, ctypes.POINTER(dword))
        self.text = _api(user, "GetWindowTextW", ctypes.c_int, hwnd, wintypes.LPWSTR, ctypes.c_int)
        self.rect = _api(user, "GetWindowRect", flag, hwnd, rectptr)
        self.frame = _api(ctypes.WinDLL("dwmapi"), "DwmGetWindowAttribute", ctypes.c_long,
                          hwnd, dword, rectptr, dword)
        self.show = _api(user, "ShowWindowAsync", flag, hwnd, ctypes.c_int)
        self.move = _api(user, "SetWindowPos", flag, hwnd, hwnd, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, wintypes.UINT)
        self.foreground = _api(user, "SetForegroundWindow", flag, hwnd)
        self.open_process = _api(kernel, "OpenProcess", wintypes.HANDLE, dword, flag, dword)
        self.image_name = _api(kernel, "QueryFullProcessImageNameW", flag, wintypes.HANDLE, dword,
                               wintypes.LPWSTR, ctypes.POINTER(dword))
        self.close = _api(kernel, "CloseHandle", flag, wintypes.HANDLE)

    def executable(self, pid):
        handle = self.open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if self.image_name(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value)
        finally:
            self.close(handle)

    def windows(self, title_filter=""):
        result = []

        @self.callback
        def collect(hwnd, _param):
            if not self.visible(hwnd):
                return True
            pid = wintypes.DWORD()
            self.pid(hwnd, ctypes.byref(pid))
            if not pid.value or pid.value == os.getpid():
                return True
            title = ctypes.create_unicode_buffer(1024)
            self.text(hwnd, title, len(title))
            rect = wintypes.RECT()
            if (title.value and title_filter in title.value.casefold()
                    and self.rect(hwnd, ctypes.byref(rect))):
                area = (rect.right - rect.left) * (rect.bottom - rect.top)
                if area > 0:
                    result.append((hwnd, title.value, pid.value, area))
            return True

        self.enumerate(collect, 0)
        return result

    def bounds(self, hwnd):
        outer, visible = wintypes.RECT(), wintypes.RECT()
        if not self.rect(hwnd, ctypes.byref(outer)):
            raise ctypes.WinError(ctypes.get_last_error())
        # GetWindowRect includes the invisible resize border. Match the visible frame
        # the user actually drew, recalculating after any move across DPI boundaries.
        if self.frame(hwnd, 9, ctypes.byref(visible), ctypes.sizeof(visible)) != 0:
            visible = outer
        return (outer.left, outer.top, outer.right, outer.bottom), (
            visible.left, visible.top, visible.right, visible.bottom)

    def place(self, hwnd, desired):
        outer, visible = self.bounds(hwnd)
        if visible == desired:
            return visible
        left, top, right, bottom = (o + d - v for o, d, v in zip(outer, desired, visible))
        # SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
        if not self.move(hwnd, None, left, top, right - left, bottom - top, 0x4014):
            raise ctypes.WinError(ctypes.get_last_error())
        return visible


def existing_windows():
    return {entry[0] for entry in DesktopWindows().windows()}


def resize_process_window(process_id, width, height, title_contains="", timeout=20, stop_event=None,
                          *, position=None, executable=None, exclude=(), prior_windows=None, report=None):
    """Prefer the launched PID. Single-instance apps can hand off to another process."""
    desktop = DesktopWindows()
    program = Path(executable).resolve() if executable else None
    title_filter = str(title_contains or "").strip().casefold()
    deadline = time.monotonic() + timeout
    # Leave room to observe the move and confirm stability even for a short timeout.
    poll_interval = min(0.15, timeout / 5)
    left, top = position if position is not None else (80, 80)
    target = (left, top, left + width, top + height)
    last_rect = None
    previous = None
    stable_reads = 0
    while time.monotonic() < deadline:
        if stop_event and stop_event.is_set():
            return ""
        candidates = [w for w in desktop.windows(title_filter) if w[0] not in exclude]
        matches = [w for w in candidates if w[2] == process_id]
        if not matches and program:
            paths = {pid: desktop.executable(pid) for pid in {w[2] for w in candidates}}
            matches = [w for w in candidates if paths[w[2]] == program]
        if not matches and title_filter:
            if not program:
                matches = candidates
            elif prior_windows is not None:
                # A launcher may hand off to a differently named child. Only use
                # the explicit title if it identifies one newly opened window.
                new_matches = [w for w in candidates if w[0] not in prior_windows]
                if len(new_matches) == 1:
                    matches = new_matches
        if matches:
            hwnd, title, _, _ = max(matches, key=lambda w: w[3])
            if desktop.minimized(hwnd) or desktop.maximized(hwnd):
                desktop.show(hwnd, 9)  # SW_RESTORE
                previous = None
            elif position is None:
                # Legacy size-only blocks use the outer window size.
                if not desktop.move(hwnd, None, left, top, width, height, 0x0014):
                    raise ctypes.WinError(ctypes.get_last_error())
                desktop.foreground(hwnd)
                return title
            else:
                last_rect = desktop.place(hwnd, target)
                current = (hwnd, last_rect)
                stable_reads = stable_reads + 1 if previous == current else 1
                previous = current
                # At fractional DPI a legacy app may be unable to represent an
                # exact physical pixel. Retry first; never tolerate larger shifts.
                delta = max(abs(a - b) for a, b in zip(last_rect, target))
                if (delta == 0 and stable_reads >= 2) or (delta == 1 and stable_reads >= 3):
                    desktop.foreground(hwnd)
                    if report:
                        x1, y1, x2, y2 = last_rect
                        rounding = "（系统缩放取整，偏差 1 像素）" if delta else ""
                        report(f"可见窗口：左上 ({x1}, {y1})，右下 ({x2}, {y2})，"
                               f"尺寸 {x2 - x1}×{y2 - y1}{rounding}")
                    return title
        else:
            previous = None
        delay = min(poll_interval, max(0, deadline - time.monotonic()))
        if stop_event:
            if stop_event.wait(delay):
                return ""
        else:
            time.sleep(delay)
    if last_rect:
        raise RuntimeError(f"窗口未能对齐：目标 {target}，实际 {last_rect}。请检查应用的最小尺寸和屏幕范围")
    return ""
