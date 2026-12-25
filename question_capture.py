import ctypes
import io
import sys
import tempfile
import tkinter as tk
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from tkinter import messagebox

from PIL import ImageGrab


def copy_image_to_clipboard(image):
    if sys.platform != "win32":
        raise OSError("复制图片到剪贴板目前仅支持 Windows。")

    bmp = io.BytesIO()
    image.convert("RGB").save(bmp, format="BMP")
    dib = bmp.getvalue()[14:]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    if not user32.OpenClipboard(None):
        raise ctypes.WinError(ctypes.get_last_error())

    handle = None
    transferred = False
    try:
        if not user32.EmptyClipboard():
            raise ctypes.WinError(ctypes.get_last_error())
        handle = kernel32.GlobalAlloc(0x0002, len(dib))  # GMEM_MOVEABLE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            ctypes.memmove(pointer, dib, len(dib))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(8, handle):  # CF_DIB
            raise ctypes.WinError(ctypes.get_last_error())
        transferred = True
    finally:
        if handle and not transferred:
            kernel32.GlobalFree(handle)
        user32.CloseClipboard()


def copy_text_to_clipboard(text):
    if sys.platform != "win32":
        raise OSError("复制文本到剪贴板目前仅支持 Windows。")

    payload = str(text).encode("utf-16le") + b"\0\0"
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    if not user32.OpenClipboard(None):
        raise ctypes.WinError(ctypes.get_last_error())
    handle = None
    transferred = False
    try:
        if not user32.EmptyClipboard():
            raise ctypes.WinError(ctypes.get_last_error())
        handle = kernel32.GlobalAlloc(0x0002, len(payload))  # GMEM_MOVEABLE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            ctypes.memmove(pointer, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            raise ctypes.WinError(ctypes.get_last_error())
        transferred = True
    finally:
        if handle and not transferred:
            kernel32.GlobalFree(handle)
        user32.CloseClipboard()


class QuestionCaptureApp:
    def __init__(self, root):
        self.root = root
        self.root.title("题目截图助手")
        self.root.resizable(False, False)

        tk.Label(root, text="框选题目区域，图片会复制到剪贴板。", font=("Microsoft YaHei UI", 11)).pack(
            padx=24, pady=(22, 8), anchor="w"
        )
        tk.Label(
            root,
            text="切换到元宝后按 Ctrl+V 上传；答案、选项和提交请自行核对。",
            font=("Microsoft YaHei UI", 9),
            fg="#555555",
        ).pack(padx=24, pady=(0, 16), anchor="w")

        self.capture_button = tk.Button(
            root,
            text="框选并复制图片",
            command=self.start_selection,
            width=22,
            height=2,
            font=("Microsoft YaHei UI", 10),
        )
        self.capture_button.pack(padx=24, anchor="w")
        self.status = tk.StringVar(value="尚未截图")
        tk.Label(root, textvariable=self.status, font=("Microsoft YaHei UI", 9), fg="#444444").pack(
            padx=24, pady=(16, 20), anchor="w"
        )

        root.bind("<Control-Shift-s>", lambda _event: self.start_selection())

    def start_selection(self):
        self.root.withdraw()
        self.root.after(250, self.show_selection_overlay)

    def show_selection_overlay(self):
        try:
            screenshot = ImageGrab.grab()
        except Exception as exc:
            self.root.deiconify()
            messagebox.showerror("截图失败", str(exc), parent=self.root)
            return

        width, height = screenshot.size
        overlay = tk.Toplevel(self.root)
        overlay.overrideredirect(True)
        overlay.attributes("-topmost", True)
        overlay.attributes("-alpha", 0.28)
        overlay.geometry(f"{width}x{height}+0+0")
        overlay.configure(bg="#111111", cursor="crosshair")
        canvas = tk.Canvas(overlay, bg="#111111", highlightthickness=0, cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        canvas.create_text(
            18,
            18,
            anchor="nw",
            text="拖动框选题目区域，按 Esc 取消",
            fill="white",
            font=("Microsoft YaHei UI", 13, "bold"),
        )

        selection = {"start": None, "rectangle": None}

        def begin(event):
            selection["start"] = (event.x, event.y)
            if selection["rectangle"] is not None:
                canvas.delete(selection["rectangle"])
            selection["rectangle"] = canvas.create_rectangle(
                event.x, event.y, event.x, event.y, outline="#39d98a", width=3
            )

        def drag(event):
            if selection["start"] is not None:
                x1, y1 = selection["start"]
                canvas.coords(selection["rectangle"], x1, y1, event.x, event.y)

        def finish(event):
            if selection["start"] is None:
                return
            x1, y1 = selection["start"]
            left, right = sorted((x1, event.x))
            top, bottom = sorted((y1, event.y))
            overlay.destroy()
            self.root.deiconify()
            if right - left < 8 or bottom - top < 8:
                self.status.set("已取消")
                return
            self.save_selection(screenshot.crop((left, top, right, bottom)))

        def cancel(_event=None):
            overlay.destroy()
            self.root.deiconify()
            self.status.set("已取消")

        canvas.bind("<ButtonPress-1>", begin)
        canvas.bind("<B1-Motion>", drag)
        canvas.bind("<ButtonRelease-1>", finish)
        overlay.bind("<Escape>", cancel)
        canvas.focus_force()

    def save_selection(self, image):
        try:
            output_dir = Path(tempfile.gettempdir()) / "question_capture"
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / f"question_{datetime.now():%Y%m%d_%H%M%S}.png"
            image.save(output_path)
            copy_image_to_clipboard(image)
        except Exception as exc:
            messagebox.showerror("处理图片失败", str(exc), parent=self.root)
            return
        self.status.set(f"已复制并保存：{output_path}")


def enable_dpi_awareness():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


if __name__ == "__main__":
    enable_dpi_awareness()
    app_root = tk.Tk()
    QuestionCaptureApp(app_root)
    app_root.mainloop()
