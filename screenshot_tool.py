"""
ScreenOCR (Windows) - system tray app

Hold a key where you want the selection to START, move the mouse to where it should END,
then release the key. No mouse clicking needed.

    F1  ->  screenshot of the rectangle: saved as a PNG in SAVE_DIR AND copied to the clipboard.
            A preview pops up bottom-right (X or swipe right to dismiss, click to open the editor).
            The editor (pen, highlighter, shapes, crop, rotate) copies to the clipboard on every change.
    F2  ->  text in the rectangle is read with Windows' built-in OCR and copied to the clipboard
    F3  ->  instantly repeats the last F1 screenshot (same position and size), saved + copied
            to the clipboard the same way. Just tap it, no holding. Paused together with F1.
            A thin blue border flashes around the area for 0.2 s so you can see where it is.

While the key is held, Esc cancels the selection.
A paused feature's key behaves normally in other apps (F1 = Help, F2 = Rename, ...).

Tray icon (bottom-right, maybe under the ^ arrow):
    left-click                 > Pause all / Resume all (resumes exactly the state you had before)
    right-click                > Pause/Resume Screenshot (F1), Pause/Resume Screenshot OCR (F2),
                                 Pause all / Resume all, Quit

Setup (one line):
    pip install pynput mss pillow pyperclip pystray pywin32 winrt-runtime winrt-Windows.Foundation winrt-Windows.Foundation.Collections winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging winrt-Windows.Storage.Streams

Run:
    python screen_ocr_tray.py
"""

import asyncio
import ctypes
import io
import math
import os
import queue
import sys
import subprocess
import time
import tkinter as tk
from datetime import datetime
from tkinter import colorchooser, messagebox

import mss
import pyperclip
import pystray
import win32clipboard
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageTk
from pynput import keyboard

from winrt.windows.graphics.imaging import BitmapDecoder
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

# Where F1 screenshots are saved
SAVE_DIR = r"C:\Users\jeelv\Pictures\Screenshots_ScreenOCR"
SHOW_STROKE_OVERLAY = False

# Make coordinates match real pixels on scaled (HiDPI) displays
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

VK_F1 = 0x70
VK_F2 = 0x71
VK_F3 = 0x72
VK_ESCAPE = 0x1B
HOTKEYS = {VK_F1: "shot", VK_F2: "ocr"}
KEYDOWN_MSGS = (0x0100, 0x0104)  # WM_KEYDOWN, WM_SYSKEYDOWN
KEYUP_MSGS = (0x0101, 0x0105)    # WM_KEYUP, WM_SYSKEYUP

events = queue.Queue()
shot_enabled = True   # individual switch: F1 screenshot
ocr_enabled = True    # individual switch: F2 text OCR
all_paused = False    # master switch (tray left-click); individual switches are kept as-is
held_vk = None        # which hotkey is currently held, if any
f3_down = False       # F3 is physically down (to ignore key auto-repeat)
last_shot_region = None  # (left, top, width, height) of the latest F1 screenshot
tk_root = None          # the hidden Tk root (set in main)
current_toast = None    # the screenshot preview popup currently on screen
listener = None
icon = None


def mode_enabled(mode):
    if all_paused:
        return False
    return shot_enabled if mode == "shot" else ocr_enabled


# ------------------------------ helpers -------------------------------------
class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor_pos():
    pt = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def notify(title, message):
    try:
        if icon is not None:
            icon.notify(message, title)
    except Exception:
        pass


def grab_image(left, top, width, height):
    with mss.mss() as sct:
        shot = sct.grab({"left": left, "top": top, "width": width, "height": height})
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def copy_image_to_clipboard(img):
    """Put a PIL image on the Windows clipboard (pastes into Paint, Discord, Word, ...)."""
    out = io.BytesIO()
    img.convert("RGB").save(out, "BMP")
    dib = out.getvalue()[14:]  # strip the 14-byte BMP file header -> DIB format

    for _ in range(10):  # the clipboard can be briefly locked by another app
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:
            time.sleep(0.05)
    else:
        raise RuntimeError("Could not open the clipboard")
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib)
    finally:
        win32clipboard.CloseClipboard()


# ---------------------------- keyboard hook ---------------------------------
def keyboard_filter(msg, data):
    """Runs for every key event. Handles F1/F2 itself and swallows them while their
    feature is on, so they don't also trigger 'Help' / 'Rename' in the app in front."""
    global held_vk, f3_down
    vk = data.vkCode

    if vk in HOTKEYS:
        if held_vk is not None and held_vk != vk:
            # the other hotkey is mid-selection: ignore this one completely
            listener.suppress_event()
        elif msg in KEYDOWN_MSGS:
            if held_vk == vk:  # auto-repeat of the held key
                listener.suppress_event()
            elif mode_enabled(HOTKEYS[vk]):
                held_vk = vk
                events.put(("press", HOTKEYS[vk], cursor_pos()))
                listener.suppress_event()
        elif msg in KEYUP_MSGS and held_vk == vk:
            held_vk = None
            events.put(("release", cursor_pos()))
            listener.suppress_event()
    elif vk == VK_F3:
        if msg in KEYUP_MSGS:
            if f3_down:
                f3_down = False
                listener.suppress_event()
        elif msg in KEYDOWN_MSGS:
            if f3_down or held_vk is not None:  # auto-repeat, or mid-selection
                listener.suppress_event()
            elif mode_enabled("shot"):
                f3_down = True
                events.put(("repeat",))
                listener.suppress_event()
    elif vk == VK_ESCAPE and held_vk is not None and msg in KEYDOWN_MSGS:
        events.put(("cancel",))
    return True


# ------------------------------ screenshot (F1) -----------------------------
def save_screenshot(left, top, width, height, preview=False, captured_image=None):
    """Capture, save to SAVE_DIR and copy to the clipboard.
    preview=True (F1 only) also shows the Snipping Tool-style popup."""
    try:
        os.makedirs(SAVE_DIR, exist_ok=True)
        img = captured_image if captured_image is not None else grab_image(left, top, width, height)
        now = datetime.now()
        name = now.strftime("Screenshot_%Y-%m-%d_%H-%M-%S") + f"_{now.microsecond // 1000:03d}.png"
        path = os.path.join(SAVE_DIR, name)
        img.save(path)
    except Exception as exc:
        print(f"Screenshot failed: {exc!r}")
        notify("ScreenOCR error", str(exc)[:200])
        return

    print(f"Saved screenshot: {path}")
    clip_ok = True
    try:
        copy_image_to_clipboard(img)
    except Exception as exc:
        clip_ok = False
        print(f"Clipboard copy failed: {exc!r}")

    if preview and tk_root is not None:
        try:
            show_preview(tk_root, img, path)
            if not clip_ok:
                notify("ScreenOCR", "Screenshot saved, but copying it to the clipboard failed.")
            return
        except Exception as exc:
            print(f"Preview popup failed: {exc!r}")  # fall back to the tray notification

    notify(
        "Screenshot saved",
        f"{name}\n(also copied to clipboard)" if clip_ok else f"{name}\n(clipboard copy failed)",
    )


FLASH_MS = 200          # how long the F3 border stays visible
FLASH_THICKNESS = 3     # border thickness in pixels
FLASH_COLOR = "#4da6ff"


def _click_through(win):
    """Make a Tk window ignore the mouse and never take focus."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        GWL_EXSTYLE = -20
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        # LAYERED | TRANSPARENT | TOOLWINDOW | NOACTIVATE
        style |= 0x00080000 | 0x00000020 | 0x00000080 | 0x08000000
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    except Exception:
        pass


def flash_region(root, left, top, width, height):
    """Briefly outline a screen rectangle. The border is drawn just OUTSIDE the area
    (as four thin bars), so it never ends up inside the screenshot itself."""
    t = FLASH_THICKNESS
    bars = [
        (left - t, top - t, width + 2 * t, t),       # top
        (left - t, top + height, width + 2 * t, t),  # bottom
        (left - t, top, t, height),                  # left
        (left + width, top, t, height),              # right
    ]
    wins = []
    for x, y, w, h in bars:
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=FLASH_COLOR)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.update_idletasks()
        _click_through(win)
        wins.append(win)

    def cleanup():
        for win in wins:
            try:
                win.destroy()
            except tk.TclError:
                pass

    root.after(FLASH_MS, cleanup)


def repeat_last_screenshot(root):
    """F3: re-take the previous F1 screenshot area (same position and size)."""
    if last_shot_region is None:
        notify("ScreenOCR", "No previous screenshot area yet. Take one with F1 first.")
        return
    flash_region(root, *last_shot_region)
    save_screenshot(*last_shot_region)


# --------------------- screenshot preview popup + editor (F1) ----------------
def hex_to_rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def work_area():
    """Primary monitor area not covered by the taskbar: (left, top, right, bottom)."""
    rect = _RECT()
    try:
        ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
        if rect.right > rect.left:
            return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        pass
    user32 = ctypes.windll.user32
    return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def _no_activate(win):
    """Show a window without stealing keyboard focus or adding a taskbar button."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        style |= 0x00000080 | 0x08000000          # TOOLWINDOW | NOACTIVATE
        user32.SetWindowLongW(hwnd, -20, style)
    except Exception:
        pass


class PreviewToast:
    """Bottom-right popup like Snipping Tool's: thumbnail, X button, click to edit,
    click-and-drag right to dismiss."""

    THUMB = (336, 190)

    def __init__(self, root, img, path):
        self.root = root
        self.img = img
        self.path = path
        self.closed = False
        self._press_active = False
        self._press_x = 0
        self._moved = False

        thumb = img.copy().convert("RGB")
        thumb.thumbnail(self.THUMB, Image.LANCZOS)
        self.photo = ImageTk.PhotoImage(thumb)

        bg = "#14171d"
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="#2a303c")  # 1px border colour
        card = tk.Frame(self.win, bg=bg)
        card.pack(padx=1, pady=1)

        header = tk.Frame(card, bg=bg)
        header.pack(fill="x", padx=10, pady=(8, 4))
        title = tk.Label(header, text="Screenshot saved", fg="white", bg=bg, font=("Segoe UI", 10, "bold"))
        title.pack(side="left")
        close = tk.Label(header, text="\u2715", fg="#9aa3b2", bg=bg, font=("Segoe UI", 11), cursor="hand2", padx=6)
        close.pack(side="right")
        close.bind("<Button-1>", lambda e: self.dismiss())
        close.bind("<Enter>", lambda e: close.config(fg="white", bg="#c42b1c"))
        close.bind("<Leave>", lambda e: close.config(fg="#9aa3b2", bg=bg))

        pic = tk.Label(card, image=self.photo, bg=bg, cursor="hand2")
        pic.pack(padx=10)
        name_lbl = tk.Label(card, text=os.path.basename(path), fg="#e8eaf0", bg=bg,
                            font=("Segoe UI", 9), anchor="w")
        name_lbl.pack(fill="x", padx=12, pady=(6, 0))
        hint = tk.Label(
            card, text="Click to edit  \u2022  drag right to dismiss",
            fg="#7c8494", bg=bg, font=("Segoe UI", 9),
        )
        hint.pack(pady=(4, 8))

        self.win.update_idletasks()
        _no_activate(self.win)
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        _, _, right, bottom = work_area()
        self.width = w
        self.screen_right = right
        self.x = right - w - 32
        self.y = bottom - h - 16
        start_x = right - w
        self.win.geometry(f"{w}x{h}+{start_x}+{self.y}")

        for widget in (self.win, card, header, title, pic, name_lbl, hint):  # everything except the X
            widget.bind("<ButtonPress-1>", self._press)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._release)

        self._slide(start_x, self.x)

    # --- animation ---
    def _slide(self, x_from, x_to, on_done=None, steps=8):
        def step(i):
            try:
                if not self.win.winfo_exists():
                    return
            except tk.TclError:
                return
            frac = 1 - (1 - i / steps) ** 2  # ease-out
            self.win.geometry(f"+{int(x_from + (x_to - x_from) * frac)}+{self.y}")
            if i < steps:
                self.root.after(15, step, i + 1)
            elif on_done:
                on_done()
        step(0)

    # --- mouse: click = open editor, click-and-drag right = dismiss ---
    def _press(self, e):
        self._press_active = True
        self._press_x = e.x_root
        self._moved = False

    def _drag(self, e):
        if not self._press_active or self.closed:
            return
        dx = e.x_root - self._press_x
        if abs(dx) > 4:
            self._moved = True
        if dx > 4:
            self._press_active = False
            self.dismiss()

    def _release(self, e):
        if not self._press_active:
            return
        self._press_active = False
        if self.closed:
            return
        dx = e.x_root - self._press_x
        if dx > 4:
            self.dismiss()
            return
        if not self._moved:
            self.open_editor()

    # --- closing ---
    def dismiss(self):
        """Slide to the edge of this monitor, then close without entering another."""
        if self.closed:
            return
        self.closed = True
        self._press_active = False
        try:
            current = self.win.winfo_x()
        except tk.TclError:
            return
        self._slide(
            current, self.screen_right - self.width,
            on_done=self.destroy, steps=6
        )

    def destroy(self):
        global current_toast
        self.closed = True
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        if current_toast is self:
            current_toast = None

    def open_editor(self):
        img, path, root = self.img, self.path, self.root
        self.destroy()
        try:
            ImageEditor(root, img, path)
        except Exception as exc:
            print(f"Could not open the editor: {exc!r}")
            notify("ScreenOCR error", f"Could not open the editor: {exc}"[:200])


def show_preview(root, img, path):
    global current_toast
    if current_toast is not None:
        current_toast.destroy()
    current_toast = PreviewToast(root, img, path)


class ToolTip:
    """Small hover tooltip for toolbar controls."""

    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip = None
        self.tip_label = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _show(self, _event=None):
        if self.tip is not None or not self.text:
            return
        try:
            if not self.widget.winfo_exists():
                return
            x = self.widget.winfo_rootx() + self.widget.winfo_width() // 2
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 7
            self.tip = tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            tip.configure(bg="#2a303c")
            label = tk.Label(
                tip, text=self.text, justify="left",
                bg="#171b23", fg="#e8eaf0",
                font=("Segoe UI", 9), padx=10, pady=6,
                bd=1, relief="solid",
            )
            label.pack()
            self.tip_label = label
            tip.update_idletasks()
            tip.geometry(f"+{x - tip.winfo_reqwidth() // 2}+{y}")
        except tk.TclError:
            self.tip = None

    def _hide(self, _event=None):
        if self.tip is not None:
            try:
                self.tip.destroy()
            except tk.TclError:
                pass
            self.tip = None
            self.tip_label = None

    def set_text(self, text):
        self.text = text
        if self.tip_label is not None:
            try:
                self.tip_label.configure(text=text)
                self.tip.update_idletasks()
            except tk.TclError:
                pass


class ImageEditor:
    """Small annotation editor. Every change is copied to the clipboard automatically."""

    TOOLS = [
        ("pen", "Pen", "P"),
        ("highlighter", "Highlighter", "H"),
        ("line", "Line", "L"),
        ("arrow", "Arrow", "A"),
        ("rect", "Rectangle", "R"),
        ("ellipse", "Ellipse", "O"),
        ("text", "Text", "T"),
        ("eraser", "Eraser", "E"),
        ("crop", "Crop", "X"),
    ]
    TOOL_ICONS = {
        "pen": "Toolbar_Pencil.png",
        "highlighter": "Toolbar_Highlighter.png",
        "line": "Toolbar_Line.png",
        "arrow": "Toolbar_Arrow.png",
        "rect": "Toolbar_Square.png",
        "ellipse": "Toolbar_Circle.png",
        "text": "Toolbar_Text.png",
        "eraser": "Toolbar_Eraser.png",
        "crop": "Toolbar_Crop.png",
    }
    COLORS = ["#e53935", "#fb8c00", "#fdd835", "#43a047", "#1e88e5", "#8e24aa", "#000000", "#ffffff"]
    TEXT_COLORS = [
        "#000000", "#ffffff", "#9e9e9e", "#e53935", "#fb8c00",
        "#fdd835", "#43a047", "#1e88e5", "#8e24aa",
    ]
    DEFAULT_COLOR = "#e53935"
    HIGHLIGHT_COLOR = "#fdd835"
    HIGHLIGHT_FACTOR = 4    # the highlighter is this many times thicker than the pen
    HIGHLIGHT_ALPHA = 110   # 0-255 transparency of the highlighter
    MAX_UNDO = 30

    def __init__(self, root, img, path):
        self.root = root
        self.path = path
        self.base = img.convert("RGBA")  # the image being edited (full resolution)
        self.original = self.base.copy()  # untouched screenshot used as the annotation base
        self.annotations = []  # independently removable annotation layers (image-space)
        self.annotation_undo_stack = []
        self.annotation_redo_stack = []
        self.undo_stack = []
        self.redo_stack = []
        self.original_undo_stack = []
        self.original_redo_stack = []
        self.color = self.DEFAULT_COLOR
        self.color_touched = False       # True once the user picks a colour themselves
        self.scale = 1.0
        self.zoom_factor = 1.0
        self.zoom_target = 1.0
        self.zoom_anchor = (0, 0, 0, 0)
        self.zoom_last_frame = time.monotonic()
        self.borderless_mode = False
        self.corner_grips = []
        self.corner_drag = None
        self.ox = 0
        self.oy = 0
        self.has_rendered_image = False  # center only on the initial render
        self.photo = None
        self.photo_bounds = None
        self.canvas_bg_photo = None
        self.drag_start = None
        self.points = []
        self.shift_line = False
        self.cursor_preview_pos = None
        self.crop_box = None
        self.crop_canvas_box = None
        self.crop_preview_size = None
        self.crop_return_tool = "pen"
        self.copy_job = None
        self.resize_job = None
        self.zoom_animation_job = None
        self.glass_background_cache = {}
        self.pan_last = None
        self.text_color = "#000000"
        self.text_background_color = None
        self.text_font_size = 18
        self.text_edit = None

        self.win = tk.Toplevel(root)
        self.win.title("ScreenOCR Editor")
        self.win.configure(bg="#0f1218")
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        W, H = self.base.size
        win_w = min(max(W + 40, 1040), int(sw * 0.94))
        win_h = min(max(H + 120, 560), int(sh * 0.92))
        self.win.geometry(f"{win_w}x{win_h}+{(sw - win_w) // 2}+{max(0, (sh - win_h) // 3)}")
        self.win.minsize(420, 420)

        self.tool = tk.StringVar(master=self.win, value="pen")
        self.thickness = tk.IntVar(master=self.win, value=4)
        self.status_var = tk.StringVar(master=self.win, value="")
        self.text_size_var = tk.StringVar(master=self.win, value=str(self.text_font_size))
        self.crop_width_var = tk.StringVar(
            master=self.win, value=str(self.base.width)
        )
        self.crop_height_var = tk.StringVar(
            master=self.win, value=str(self.base.height)
        )
        self.crop_x_var = tk.StringVar(master=self.win, value="0")
        self.crop_y_var = tk.StringVar(master=self.win, value="0")
        self.show_stroke_overlay = tk.BooleanVar(master=self.win, value=SHOW_STROKE_OVERLAY)
        self._build_ui()
        # Use a fixed, textured backdrop instead of platform-dependent acrylic.
        self.tool.trace_add("write", lambda *_: self._tool_changed())
        self.win.lift()
        self.win.focus_force()

    # ------------------------------ UI ------------------------------
    def _build_ui(self):
        win = self.win
        bar = tk.Frame(win, bg="#11141a", padx=12, pady=4, height=50)
        bar.pack_propagate(False)
        self.toolbar = bar
        bar.pack(side="top", fill="x")
        content = tk.Frame(win, bg="#0f1218")
        self.content = content
        content.pack(side="top", fill="both", expand=True)

        button_style = {
            "font": ("Segoe UI Symbol", 12),
            "width": 3, "height": 1, "bd": 0,
            "relief": "flat", "cursor": "hand2",
            "bg": "#1c212b", "fg": "#e8eaf0",
            "activebackground": "#2a3140",
            "activeforeground": "#ffffff",
            "highlightthickness": 0, "takefocus": True,
        }

        tool_style = dict(button_style, bg="#1c212b")

        def separator(parent):
            tk.Frame(parent, bg="#2a303c", width=1, height=24).pack(
                side="left", padx=11, pady=4
            )

        # Drawing tools: all visible, one click each.
        tools_frame = tk.Frame(bar, bg="#1c212b", padx=3, pady=3)
        tools_frame.pack(side="left")
        self.tool_buttons = {}
        self.tool_icon_images = {}
        icon_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "assets", "icons"
        )
        with Image.open(os.path.join(icon_dir, "Toolbar_SliderCircle.png")) as source:
            slider_thumb = source.convert("RGBA")
        self.stroke_slider_thumb = ImageTk.PhotoImage(slider_thumb, master=win)
        for key, filename in self.TOOL_ICONS.items():
            with Image.open(os.path.join(icon_dir, filename)) as source:
                image = source.convert("RGBA")
            image.thumbnail((24, 24), Image.Resampling.LANCZOS)
            self.tool_icon_images[key] = ImageTk.PhotoImage(image, master=win)
        with Image.open(os.path.join(icon_dir, "Toolbar_PopOut.png")) as source:
            popout_image = source.convert("RGBA")
        popout_image.thumbnail((24, 24), Image.Resampling.LANCZOS)
        self.popout_icon_image = ImageTk.PhotoImage(popout_image, master=win)
        icon_button_style = {
            key: value for key, value in tool_style.items()
            if key not in ("width", "height")
        }
        icon_button_style.update(
            highlightthickness=2,
            highlightbackground="#1c212b",
            highlightcolor="#1c212b",
        )
        win.bind("<Shift-KeyPress-e>", self.erase_annotation_at_cursor)
        win.bind("<Shift-KeyPress-E>", self.erase_annotation_at_cursor)
        for key, label, shortcut in self.TOOLS:
            btn = tk.Button(
                tools_frame, image=self.tool_icon_images[key],
                command=lambda k=key: self.select_tool(k), **icon_button_style
            )
            btn.pack(side="left", padx=2)
            self.tool_buttons[key] = btn
            btn.bind("<Enter>", lambda e, k=key, b=btn: self.tool.get() != k and b.configure(bg="#2a3140"), add="+")
            btn.bind("<Leave>", lambda e: self._update_tool_buttons(), add="+")
            ToolTip(btn, f"{label}  ·  {shortcut}")
        separator(bar)

        # Color swatches remain individually visible.
        colors_frame = tk.Frame(bar, bg="#11141a")
        colors_frame.pack(side="left")
        self.color_buttons = {}
        for c in self.COLORS:
            btn = tk.Button(
                colors_frame, text="", bg=c, activebackground=c,
                width=2, height=1, bd=2, relief="flat",
                highlightthickness=1, highlightbackground="#4b5363",
                cursor="hand2", command=lambda color=c: self.set_color(color)
            )
            btn.pack(side="left", padx=2, pady=3)
            self.color_buttons[c] = btn
            ToolTip(btn, f"Color {c}")
        more_btn = tk.Button(
            colors_frame, text="＋", bg="#1c212b", fg="#e8eaf0",
            activebackground="#2a3140", activeforeground="#ffffff",
            width=2, height=1, bd=2, relief="flat", padx=0, pady=0,
            highlightthickness=1, highlightbackground="#4b5363",
            cursor="hand2", command=self.choose_color
        )
        more_btn.pack(side="left", padx=(4, 2))
        ToolTip(more_btn, "Choose custom color")

        self.stroke_controls_section = tk.Frame(bar, bg="#11141a")
        self.stroke_controls_section.pack(side="left")
        separator(self.stroke_controls_section)
        stroke_frame = tk.Frame(self.stroke_controls_section, bg="#11141a")
        stroke_frame.pack(side="left")
        tk.Label(
            stroke_frame, text="Stroke", bg="#11141a", fg="#9aa3b2",
            font=("Segoe UI", 9)
        ).pack(side="left", padx=(0, 5))
        stroke_slider_frame = tk.Frame(stroke_frame, bg="#11141a")
        stroke_slider_frame.pack(side="left")
        self.thickness_scale = tk.Canvas(
            stroke_slider_frame, width=190, height=28, bg="#11141a",
            highlightthickness=0, cursor="hand2"
        )
        self.thickness_scale.pack(side="top")
        self.thickness_scale.bind("<Button-1>", self._stroke_slider_click)
        self.thickness_scale.bind("<B1-Motion>", self._stroke_slider_click)
        self.thickness_scale.bind("<Motion>", self._stroke_slider_hover)
        self.stroke_tip = ToolTip(self.thickness_scale, f"Stroke size: {self.thickness.get()} px")
        tk.Label(
            stroke_slider_frame, text="Shift + Scroll",
            bg="#11141a", fg="#737d8b", font=("Segoe UI", 8), anchor="center"
        ).pack(side="top", fill="x")
        self.stroke_preview = tk.Canvas(
            stroke_frame, width=28, height=26, bg="#11141a",
            highlightthickness=0
        )
        self.stroke_preview.pack(side="left", padx=(2, 5))
        separator(self.stroke_controls_section)

        # Eraser is a normal one-click tool and shares the Stroke size slider.

        # Window mode stays visible; editing/history actions live in the overflow menu.
        actions = tk.Frame(bar, bg="#11141a")
        self.actions_frame = actions
        actions.pack(side="left")

        self.float_btn = tk.Button(
            actions, image=self.popout_icon_image,
            command=self.toggle_borderless, **icon_button_style
        )
        self.float_btn.pack(side="left", padx=(5, 2))
        ToolTip(self.float_btn, "Borderless window + pin on top")

        # Three-dot menu keeps secondary actions out of the toolbar.
        self.more_btn = tk.Menubutton(bar, text="⋮", **button_style)
        self.more_menu = tk.Menu(self.more_btn, tearoff=False)
        self.more_menu.add_command(label="Save", command=self.save, accelerator="Ctrl+S")
        self.more_menu.add_command(label="Undo", command=self.undo, accelerator="Ctrl+Z", state="disabled")
        self.more_menu.add_command(label="Redo", command=self.redo, accelerator="Ctrl+Y", state="disabled")
        self.more_menu.add_separator()
        self.more_menu.add_command(label="Rotate Left", command=lambda: self.rotate(False))
        self.more_menu.add_command(label="Rotate Right", command=lambda: self.rotate(True))
        self.more_menu.add_separator()
        self.more_menu.add_command(label="Open Folder", command=self.open_folder)
        self.more_menu.add_command(label="Copy to Clipboard   (C)", command=self.copy_to_clipboard)
        self.more_menu.add_command(label="Open in Paint", command=self.open_in_paint)
        self.more_menu.add_separator()
        self.more_menu.add_checkbutton(
            label="Show stroke icon overlay", variable=self.show_stroke_overlay,
            command=self._toggle_stroke_overlay
        )
        self.more_menu.add_separator()
        self.more_menu.add_command(label="Delete image", command=self.delete_image)
        self.more_menu.add_separator()
        self.more_menu.add_command(label="Help", command=self._show_help)
        self.more_btn.configure(menu=self.more_menu)
        ToolTip(self.more_btn, "More actions")

        # Keep the overflow menu at the far right; status messages are not displayed.
        self.more_btn.pack(side="right", padx=(5, 0))

        self._update_tool_buttons()
        self._update_color_buttons()
        self._update_thickness_preview()

        self.text_options_panel = tk.Frame(
            content, bg="#11141a", width=104, padx=8, pady=12
        )
        self.text_options_panel.pack_propagate(False)
        tk.Label(
            self.text_options_panel, text="Text", bg="#11141a",
            fg="#8fa8ff", font=("Segoe UI", 9, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 10))
        tk.Frame(self.text_options_panel, bg="#2a303c", height=1).pack(fill="x", pady=(0, 12))

        tk.Label(
            self.text_options_panel, text="Font size (px)", bg="#11141a",
            fg="#9aa3b2", font=("Segoe UI", 9), anchor="w"
        ).pack(fill="x", pady=(0, 5))
        text_size = tk.Spinbox(
            self.text_options_panel, from_=1, to=500, width=8,
            textvariable=self.text_size_var, command=self._apply_text_size_entry,
            bg="#1c212b", fg="#e8eaf0", insertbackground="#ffffff",
            buttonbackground="#1c212b", activebackground="#2a3140",
            buttondownrelief="flat", buttonuprelief="flat",
            disabledbackground="#11141a", disabledforeground="#737d8b",
            relief="flat", bd=0, font=("Segoe UI", 10),
            highlightthickness=1, highlightbackground="#2a303c",
            highlightcolor="#4f7cff"
        )
        text_size.pack(fill="x", pady=(0, 2))
        tk.Label(
            self.text_options_panel, text="Shift + Scroll",
            bg="#11141a", fg="#737d8b", font=("Segoe UI", 8), anchor="center"
        ).pack(fill="x", pady=(0, 14))
        text_size.bind("<Return>", self._apply_text_size_entry)
        text_size.bind("<FocusOut>", self._apply_text_size_entry)

        no_background_image = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        ImageDraw.Draw(no_background_image).line(
            (1, 15, 15, 1), fill="#e53935", width=2
        )
        self.no_background_icon = ImageTk.PhotoImage(
            no_background_image, master=win
        )
        no_background_selected_image = no_background_image.copy()
        ImageDraw.Draw(no_background_selected_image).rectangle(
            (1, 1, 14, 14), outline="#8fa8ff", width=2
        )
        self.no_background_selected_icon = ImageTk.PhotoImage(
            no_background_selected_image, master=win
        )
        self.color_swatch_image = ImageTk.PhotoImage(
            Image.new("RGBA", (16, 16), (0, 0, 0, 0)), master=win
        )
        selected_swatch_image = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        ImageDraw.Draw(selected_swatch_image).rectangle(
            (1, 1, 14, 14), outline="#8fa8ff", width=2
        )
        self.selected_color_swatch_image = ImageTk.PhotoImage(
            selected_swatch_image, master=win
        )

        def add_color_palette(label, colors, on_select):
            tk.Label(
                self.text_options_panel, text=label, bg="#11141a",
                fg="#9aa3b2", font=("Segoe UI", 9), anchor="w",
                wraplength=80, justify="left"
            ).pack(fill="x", pady=(0, 5))
            palette = tk.Frame(self.text_options_panel, bg="#11141a")
            palette.pack(fill="x", pady=(0, 12))
            buttons = {}
            for index, color in enumerate(colors):
                column = index % 3
                if column == 0:
                    row = tk.Frame(palette, bg="#11141a")
                    row.pack(fill="x", pady=1)
                    for column_index in range(3):
                        row.grid_columnconfigure(
                            column_index, weight=1, uniform="palette"
                        )
                options = {
                    "text": "",
                    "image": self.color_swatch_image,
                    "command": lambda value=color: on_select(value),
                    "width": 20,
                    "height": 20,
                    "bd": 0,
                    "relief": "flat",
                    "padx": 0,
                    "pady": 0,
                    "cursor": "hand2",
                    "highlightthickness": 1,
                    "highlightbackground": "#4b5363",
                    "highlightcolor": "#4b5363",
                }
                if color is None:
                    options.update(
                        image=self.no_background_icon,
                        bg="#1c212b",
                        activebackground="#2a3140",
                    )
                else:
                    options.update(bg=color, activebackground=color)
                button = tk.Button(row, **options)
                button.grid(row=0, column=column, padx=2)
                buttons[color] = button
            return buttons

        self.text_color_buttons = add_color_palette(
            "Text color", self.TEXT_COLORS, self._set_text_color
        )
        self.text_background_buttons = add_color_palette(
            "Background color", [None] + self.TEXT_COLORS[:8],
            self._set_text_background_color
        )
        self._update_text_palette_buttons()

        self.crop_options_panel = tk.Frame(
            content, bg="#11141a", width=208, padx=14, pady=16
        )
        self.crop_options_panel.pack_propagate(False)
        tk.Label(
            self.crop_options_panel, text="Crop", bg="#11141a",
            fg="#8fa8ff", font=("Segoe UI", 9, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 10))
        tk.Frame(self.crop_options_panel, bg="#2a303c", height=1).pack(
            fill="x", pady=(0, 12)
        )
        tk.Label(
            self.crop_options_panel, text="Select an area to crop",
            bg="#11141a", fg="#9aa3b2", font=("Segoe UI", 9),
            anchor="w", wraplength=176, justify="left"
        ).pack(fill="x", pady=(0, 10))
        crop_dimensions = tk.Frame(self.crop_options_panel, bg="#11141a")
        crop_dimensions.pack(fill="x", pady=(0, 14))
        self.crop_width_spinbox = tk.Spinbox(
            crop_dimensions, from_=1, to=self.base.width, width=6,
            textvariable=self.crop_width_var, command=self._apply_crop_dimensions,
            state=tk.DISABLED, justify="center",
            bg="#1c212b", fg="#e8eaf0", insertbackground="#ffffff",
            buttonbackground="#1c212b", activebackground="#2a3140",
            buttondownrelief="flat", buttonuprelief="flat",
            disabledbackground="#11141a", disabledforeground="#737d8b",
            relief="flat", bd=0, font=("Segoe UI", 9),
            highlightthickness=1, highlightbackground="#2a303c",
            highlightcolor="#4f7cff"
        )
        self.crop_height_spinbox = tk.Spinbox(
            crop_dimensions, from_=1, to=self.base.height, width=6,
            textvariable=self.crop_height_var, command=self._apply_crop_dimensions,
            state=tk.DISABLED, justify="center",
            bg="#1c212b", fg="#e8eaf0", insertbackground="#ffffff",
            buttonbackground="#1c212b", activebackground="#2a3140",
            buttondownrelief="flat", buttonuprelief="flat",
            disabledbackground="#11141a", disabledforeground="#737d8b",
            relief="flat", bd=0, font=("Segoe UI", 9),
            highlightthickness=1, highlightbackground="#2a303c",
            highlightcolor="#4f7cff"
        )
        self.crop_x_spinbox = tk.Spinbox(
            crop_dimensions, from_=0, to=self.base.width, width=6,
            textvariable=self.crop_x_var, command=self._apply_crop_dimensions,
            state=tk.DISABLED, justify="center",
            bg="#1c212b", fg="#e8eaf0", insertbackground="#ffffff",
            buttonbackground="#1c212b", activebackground="#2a3140",
            buttondownrelief="flat", buttonuprelief="flat",
            disabledbackground="#11141a", disabledforeground="#737d8b",
            relief="flat", bd=0, font=("Segoe UI", 9),
            highlightthickness=1, highlightbackground="#2a303c",
            highlightcolor="#4f7cff"
        )
        self.crop_y_spinbox = tk.Spinbox(
            crop_dimensions, from_=0, to=self.base.height, width=6,
            textvariable=self.crop_y_var, command=self._apply_crop_dimensions,
            state=tk.DISABLED, justify="center",
            bg="#1c212b", fg="#e8eaf0", insertbackground="#ffffff",
            buttonbackground="#1c212b", activebackground="#2a3140",
            buttondownrelief="flat", buttonuprelief="flat",
            disabledbackground="#11141a", disabledforeground="#737d8b",
            relief="flat", bd=0, font=("Segoe UI", 9),
            highlightthickness=1, highlightbackground="#2a303c",
            highlightcolor="#4f7cff"
        )
        for row, fields in enumerate((
            (
                ("Width (px)", self.crop_width_spinbox),
                ("Height (px)", self.crop_height_spinbox),
            ),
            (
                ("X (px)", self.crop_x_spinbox),
                ("Y (px)", self.crop_y_spinbox),
            ),
        )):
            label_row, spinbox_row = row * 2, row * 2 + 1
            for column, (label, spinbox) in enumerate(fields):
                crop_dimensions.grid_columnconfigure(
                    column, weight=1, uniform="crop"
                )
                tk.Label(
                    crop_dimensions, text=label, bg="#11141a",
                    fg="#9aa3b2", font=("Segoe UI", 9), anchor="w"
                ).grid(row=label_row, column=column, sticky="w", padx=(0, 6))
                spinbox.grid(
                    row=spinbox_row, column=column, sticky="ew", padx=(0, 6)
                )
                spinbox.bind("<KeyRelease>", self._apply_crop_dimensions)
                spinbox.bind("<Return>", self._apply_crop_dimensions)
                spinbox.bind("<FocusOut>", self._apply_crop_dimensions)
        self.crop_apply_btn = tk.Button(
            self.crop_options_panel, text="Apply", command=self.apply_crop,
            state=tk.DISABLED, bg="#4f7cff", fg="#ffffff",
            activebackground="#3d63d6", activeforeground="#ffffff",
            relief="flat", bd=0, padx=8, pady=7, cursor="hand2"
        )
        self.crop_apply_btn.pack(fill="x", pady=(0, 8))
        self.crop_cancel_btn = tk.Button(
            self.crop_options_panel, text="Cancel",
            command=self._cancel_crop_and_exit, bg="#1c212b", fg="#e8eaf0",
            activebackground="#2a3140", activeforeground="#ffffff",
            relief="flat", bd=0, padx=8, pady=7, cursor="hand2"
        )
        self.crop_cancel_btn.pack(fill="x")

        self.canvas = tk.Canvas(
            content, bg="#0f1218", highlightthickness=0, cursor="crosshair"
        )
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Motion>", self._on_canvas_motion)
        self.canvas.bind("<KeyPress>", self._text_keypress)
        self.canvas.bind("<Leave>", self._hide_cursor_stroke_preview)
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<Control-MouseWheel>", self._on_ctrl_wheel)
        self.canvas.bind("<Shift-MouseWheel>", self._on_shift_wheel)
        # Linux wheel events, in addition to the Windows MouseWheel event.
        self.canvas.bind("<Shift-Button-4>", lambda e: self._change_active_size(1))
        self.canvas.bind("<Shift-Button-5>", lambda e: self._change_active_size(-1))
        # Middle mouse button drag pans the displayed image.
        self.canvas.bind("<ButtonPress-2>", self._pan_start)
        self.canvas.bind("<B2-Motion>", self._pan_move)
        self.canvas.bind("<ButtonRelease-2>", self._pan_end)

        win.bind("<Control-z>", self.undo)
        win.bind("<Control-y>", self.redo)
        win.bind("<Control-s>", self.save)
        win.bind("<KeyPress-c>", self.copy_to_clipboard)
        win.bind("<KeyPress-C>", self.copy_to_clipboard)
        win.bind("<KeyPress-b>", self._toggle_borderless_shortcut)
        win.bind("<KeyPress-B>", self._toggle_borderless_shortcut)
        win.bind("<Return>", self.apply_crop)
        win.bind("<Escape>", self.close_and_copy)
        win.bind("<Shift-KeyPress-e>", self.erase_annotation_at_cursor)
        win.bind("<Shift-KeyPress-E>", self.erase_annotation_at_cursor)
        for key, label, shortcut in self.TOOLS:
            win.bind(f"<KeyPress-{shortcut.lower()}>", lambda e, k=key: self.select_tool(k))
            win.bind(f"<KeyPress-{shortcut.upper()}>", lambda e, k=key: self.select_tool(k))
        # Number keys 1-9 set the stroke size directly (in pixels).
        for size in range(1, 10):
            win.bind(
                f"<KeyPress-{size}>",
                lambda e, s=size: self.set_stroke_size(s)
            )
        win.bind("<Left>", lambda e: self.rotate(False))
        win.bind("<Right>", lambda e: self.rotate(True))
        win.protocol("WM_DELETE_WINDOW", self.close)

    def _toggle_stroke_overlay(self):
        self._draw_stroke_overlay()

    def _draw_stroke_overlay(self):
        if not hasattr(self, "canvas"):
            return
        self.canvas.delete("stroke_overlay")
        if not self.show_stroke_overlay.get() or self.borderless_mode:
            return
        size = self.thickness.get() * (self.HIGHLIGHT_FACTOR if self.tool.get() == "highlighter" else 1)
        if self.tool.get() == "eraser":
            fill = "#d1d5db"
        elif self.tool.get() == "highlighter":
            fill = self.HIGHLIGHT_COLOR
        else:
            fill = self.color
        diameter = max(3, min(64, size * self.scale))
        inset = max(12, diameter / 2 + 7)
        x, y = inset, self.canvas.winfo_height() - inset
        # Tk stipple gives the preview a translucent appearance without a separate window.
        self.canvas.create_oval(
            x - diameter / 2, y - diameter / 2,
            x + diameter / 2, y + diameter / 2,
            fill=fill, outline="#ffffff", width=1, stipple="gray50",
            tags="stroke_overlay"
        )

    def _hide_cursor_stroke_preview(self, _event=None):
        self.cursor_preview_pos = None
        if hasattr(self, "canvas"):
            self.canvas.delete("cursor_stroke_preview")

    def _on_canvas_motion(self, event):
        if self.drag_start is not None:
            return
        self.cursor_preview_pos = (event.x, event.y)
        self._draw_cursor_stroke_preview()

    def _draw_cursor_stroke_preview(self):
        if not hasattr(self, "canvas"):
            return
        self.canvas.delete("cursor_stroke_preview")
        if self.borderless_mode or self.drag_start is not None:
            return
        if self.tool.get() not in ("pen", "highlighter") or self.cursor_preview_pos is None:
            return
        cx, cy = self.cursor_preview_pos
        # Match the rendered drawing width, including the highlighter multiplier.
        factor = self.HIGHLIGHT_FACTOR if self.tool.get() == "highlighter" else 1
        diameter = max(1, self.thickness.get() * factor * self.scale)
        color = self.color
        # Tk stipple approximates a 10% opacity fill while keeping the cursor visible.
        self.canvas.create_oval(
            cx - diameter / 2, cy - diameter / 2,
            cx + diameter / 2, cy + diameter / 2,
            fill=color, outline=color, width=1, stipple="gray12",
            tags="cursor_stroke_preview"
        )

    def select_tool(self, key):
        if key == "crop" and self.tool.get() != "crop":
            self.crop_return_tool = self.tool.get()
        self.tool.set(key)
        if key == "crop":
            self._activate_crop()
        return "break"

    def _update_tool_buttons(self):
        for key, btn in self.tool_buttons.items():
            active = self.tool.get() == key
            btn.configure(
                bg="#4f7cff" if active else "#1c212b",
                fg="#ffffff" if active else "#e8eaf0",
                activebackground="#3d63d6" if active else "#2a3140",
                highlightbackground="#8fa8ff" if active else "#1c212b",
                highlightcolor="#8fa8ff" if active else "#1c212b",
                relief="flat"
            )

    def _update_color_buttons(self):
        for color, btn in self.color_buttons.items():
            selected = color.lower() == self.color.lower()
            btn.configure(
                relief="solid" if selected else "flat",
                bd=2 if selected else 1,
                highlightbackground="#ffffff" if selected else "#4b5363",
                highlightcolor="#ffffff" if selected else "#4b5363"
            )

    def _update_thickness_preview(self):
        if not hasattr(self, "stroke_preview"):
            return
        self.stroke_preview.delete("all")
        size = max(2, min(22, self.thickness.get()))
        cx = cy = 13
        self.stroke_preview.create_oval(
            cx - size / 2, cy - size / 2, cx + size / 2, cy + size / 2,
            fill=self.color, outline=""
        )
        if hasattr(self, "thickness_scale"):
            self._draw_stroke_slider()
        if hasattr(self, "stroke_tip"):
            self.stroke_tip.set_text(f"Stroke size: {self.thickness.get()} px")
        if hasattr(self, "canvas"):
            self._draw_stroke_overlay()
            self._draw_cursor_stroke_preview()

    def _draw_stroke_slider(self):
        c = self.thickness_scale
        c.delete("all")
        x0, x1, y = 12, 178, 14
        c.create_line(x0, y, x1, y, fill="#2a303c", width=6, capstyle="round")
        ratio = (self.thickness.get() - 1) / 39
        knob_x = x0 + ratio * (x1 - x0)
        c.create_line(x0, y, knob_x, y, fill="#4f7cff", width=6, capstyle="round")
        c.create_image(knob_x, y, image=self.stroke_slider_thumb)

    def set_stroke_size(self, size):
        """Set stroke thickness directly from the 1-9 keyboard shortcuts."""
        self.thickness.set(size)
        self._update_thickness_preview()
        return "break"

    def _set_stroke_from_x(self, x):
        ratio = max(0.0, min(1.0, (x - 12) / 166))
        self.thickness.set(max(1, min(40, int(round(1 + ratio * 39)))) )
        self._update_thickness_preview()

    def _stroke_slider_click(self, event):
        self._set_stroke_from_x(event.x)

    def _stroke_slider_hover(self, event):
        ratio = max(0.0, min(1.0, (event.x - 12) / 166))
        size = max(1, min(40, int(round(1 + ratio * 39))))
        self.stroke_tip.set_text(f"Stroke size: {size} px")

    def toggle_borderless(self):
        self.borderless_mode = not self.borderless_mode
        self._update_resolution_display()
        self.win.overrideredirect(self.borderless_mode)
        self.win.attributes("-topmost", self.borderless_mode)
        self.float_btn.configure(
            bg="#4f7cff" if self.borderless_mode else "#1c212b",
            fg="#ffffff"
        )
        if self.borderless_mode:
            self.win.minsize(100, 100)
            self.toolbar.pack_forget()
            self.content.configure(
                highlightthickness=1,
                highlightbackground="#ffffff",
                highlightcolor="#ffffff",
            )
            self._update_tool_sidebars()
            self.canvas.delete("stroke_overlay")
            self._show_corner_grips()
            self.status("Borderless + pinned · click image to restore")
        else:
            self.win.minsize(420, 420)
            self.content.configure(highlightthickness=0)
            self._hide_corner_grips()
            self.toolbar.pack(side="top", fill="x", before=self.content)
            self._update_tool_sidebars()
            self.status("Normal window restored")
            self.win.update_idletasks()
            self.win.lift()
            self._draw_stroke_overlay()

    def _toggle_borderless_shortcut(self, event=None):
        if self.text_edit is None:
            self.toggle_borderless()
        return "break"

    def _show_corner_grips(self):
        self._hide_corner_grips()
        grip = tk.Frame(
            self.win, bg="#4b5363", width=15, height=15, cursor="fleur",
            highlightthickness=1, highlightbackground="#ffffff",
            highlightcolor="#ffffff"
        )
        grip.place(x=0, y=0, anchor="nw", width=15, height=15, relx=0, rely=0)
        grip.bind("<ButtonPress-1>", lambda e: self._corner_press(e, "nw"))
        grip.bind("<B1-Motion>", self._corner_motion)
        ToolTip(grip, "Drag to move · Shift+drag to resize")
        self.corner_grips.append(grip)

    def _hide_corner_grips(self):
        for grip in self.corner_grips:
            try:
                grip.destroy()
            except tk.TclError:
                pass
        self.corner_grips.clear()

    def _corner_press(self, event, corner):
        self.corner_drag = (
            event.x_root, event.y_root, self.win.winfo_x(), self.win.winfo_y(),
            self.win.winfo_width(), self.win.winfo_height(), corner,
            bool(event.state & 0x0001)
        )

    def _corner_motion(self, event):
        if not self.corner_drag:
            return
        sx, sy, wx, wy, ww, wh, corner, resizing = self.corner_drag
        dx, dy = event.x_root - sx, event.y_root - sy
        if resizing:
            nw = max(100, ww + (dx if "e" in corner else -dx))
            nh = max(100, wh + (dy if "s" in corner else -dy))
            nx = wx + ww - nw if "w" in corner else wx
            ny = wy + wh - nh if "n" in corner else wy
            self.win.geometry(f"{nw}x{nh}+{nx}+{ny}")
        else:
            self.win.geometry(f"+{wx + dx}+{wy + dy}")

    def _on_ctrl_wheel(self, event):
        # Keep the image point under the pointer stationary through the animation.
        factor = 1.12 if event.delta > 0 else 1 / 1.12
        target = max(0.15, min(5.0, self.zoom_target * factor))
        if target == self.zoom_target:
            return "break"

        current_scale = max(1e-9, self.scale)
        anchor_x, anchor_y = event.x, event.y
        image_x = (anchor_x - self.ox) / current_scale
        image_y = (anchor_y - self.oy) / current_scale
        self.zoom_anchor = (anchor_x, anchor_y, image_x, image_y)
        self.zoom_target = target
        if self.zoom_animation_job is None:
            self.zoom_last_frame = time.monotonic()
            self.zoom_animation_job = self.win.after(16, self._animate_zoom)
        return "break"

    def _animate_zoom(self):
        self.zoom_animation_job = None
        now = time.monotonic()
        elapsed = min(0.05, max(0.001, now - self.zoom_last_frame))
        self.zoom_last_frame = now

        current_log = math.log(self.zoom_factor)
        target_log = math.log(self.zoom_target)
        alpha = 1.0 - math.exp(-elapsed / 0.045)
        next_log = current_log + (target_log - current_log) * alpha
        if abs(target_log - next_log) < 0.001:
            self.zoom_factor = self.zoom_target
        else:
            self.zoom_factor = math.exp(next_log)

        cw = max(self.canvas.winfo_width(), 50)
        ch = max(self.canvas.winfo_height(), 50)
        W, H = self.base.size
        fit_scale = min(1.0, (cw - 20) / W, (ch - 20) / H)
        self.scale = max(0.05, fit_scale * self.zoom_factor)
        anchor_x, anchor_y, image_x, image_y = self.zoom_anchor
        self.ox = anchor_x - image_x * self.scale
        self.oy = anchor_y - image_y * self.scale
        self.refresh()
        if self.tool.get() == "crop" and self.crop_box is not None:
            self._update_crop_from_canvas_box()
        if self.zoom_factor != self.zoom_target:
            self.zoom_animation_job = self.win.after(16, self._animate_zoom)

    def _change_stroke_size(self, amount):
        self.set_stroke_size(max(1, min(40, self.thickness.get() + amount)))
        return "break"

    def _change_active_size(self, direction):
        if self.text_edit is not None:
            self._set_text_size(max(1, min(500, self.text_font_size + direction)))
            return "break"
        return self._change_stroke_size(direction)

    def _on_shift_wheel(self, event):
        # While text is active, Shift+wheel adjusts its font size; otherwise the brush.
        direction = 1 if event.delta > 0 else -1
        return self._change_active_size(direction)

    def _pan_start(self, event):
        self.pan_last = (event.x, event.y)
        self.canvas.configure(cursor="fleur")
        return "break"

    def _pan_move(self, event):
        if self.pan_last is None:
            return "break"

        dx = event.x - self.pan_last[0]
        dy = event.y - self.pan_last[1]
        self.pan_last = (event.x, event.y)

        # Keep at least 10% of the displayed image visible along each axis.
        # This allows up to 90% of the image to be panned beyond the canvas,
        # while preventing the image from disappearing completely.
        canvas_w = max(1, self.canvas.winfo_width())
        canvas_h = max(1, self.canvas.winfo_height())
        image_w = max(1, int(self.base.width * self.scale))
        image_h = max(1, int(self.base.height * self.scale))

        min_ox = -0.9 * image_w
        max_ox = canvas_w - 0.1 * image_w
        min_oy = -0.9 * image_h
        max_oy = canvas_h - 0.1 * image_h

        new_ox = min(max(self.ox + dx, min_ox), max_ox)
        new_oy = min(max(self.oy + dy, min_oy), max_oy)

        if self.tool.get() == "crop" and self.crop_canvas_box is not None:
            cx0, cy0, cx1, cy1 = self.crop_canvas_box
            new_ox = min(max(new_ox, cx1 - image_w), cx0)
            new_oy = min(max(new_oy, cy1 - image_h), cy0)

        actual_dx = new_ox - self.ox
        actual_dy = new_oy - self.oy

        self.ox = new_ox
        self.oy = new_oy
        crop_stays_fixed = self.tool.get() == "crop" and self.crop_box is not None
        if crop_stays_fixed:
            self._update_crop_from_canvas_box()
        if actual_dx or actual_dy:
            if self.zoom_animation_job is not None:
                anchor_x, anchor_y, _, _ = self.zoom_anchor
                current_scale = max(1e-9, self.scale)
                self.zoom_anchor = (
                    anchor_x, anchor_y,
                    (anchor_x - self.ox) / current_scale,
                    (anchor_y - self.oy) / current_scale,
                )
            if self.scale > 1.0:
                cw = max(1, self.canvas.winfo_width())
                ch = max(1, self.canvas.winfo_height())
                left, top, right, bottom = self.photo_bounds or (0, 0, 0, 0)
                image_right = self.ox + int(self.base.width * self.scale)
                image_bottom = self.oy + int(self.base.height * self.scale)
                visible_left, visible_top = max(0, self.ox), max(0, self.oy)
                visible_right = min(cw, image_right)
                visible_bottom = min(ch, image_bottom)
                if (
                    self.photo_bounds is None
                    or (visible_right > visible_left and
                        (visible_left < left + actual_dx or visible_right > right + actual_dx))
                    or (visible_bottom > visible_top and
                        (visible_top < top + actual_dy or visible_bottom > bottom + actual_dy))
                ):
                    self.refresh()
                    return

            if self.photo_bounds is not None:
                left, top, right, bottom = self.photo_bounds
                self.photo_bounds = (
                    left + actual_dx, top + actual_dy,
                    right + actual_dx, bottom + actual_dy,
                )
            # Keep the canvas backdrop and resolution readout fixed while
            # panning the image and its annotations.
            for item_id in self.canvas.find_all():
                tags = self.canvas.gettags(item_id)
                if (
                    "canvas_background" not in tags
                    and "resolution" not in tags
                    and not (crop_stays_fixed and "crop" in tags)
                ):
                    self.canvas.move(item_id, actual_dx, actual_dy)
            if crop_stays_fixed:
                self._draw_crop_box()
        return "break"

    def _pan_end(self, event=None):
        self.pan_last = None
        self.canvas.configure(cursor="crosshair")
        return "break"

    def status(self, text):
        # Intentionally silent: the editor has no status/message label.
        return

    def _tool_changed(self):
        if self.text_edit is not None and self.tool.get() != "text":
            self._commit_live_text()
        self._update_tool_buttons()
        active_tool = self.tool.get()
        if active_tool != "crop":
            self.cancel_crop()
        if active_tool in ("text", "crop"):
            self.stroke_controls_section.pack_forget()
        else:
            self.stroke_controls_section.pack(side="left", before=self.actions_frame)
        self._update_tool_sidebars()
        if not self.color_touched:  # yellow for the highlighter, red otherwise
            self._apply_color(self.HIGHLIGHT_COLOR if active_tool == "highlighter" else self.DEFAULT_COLOR)
        if hasattr(self, "canvas"):
            self._draw_stroke_overlay()
            self._draw_cursor_stroke_preview()
            self._update_resolution_display()
        if active_tool == "crop":
            self._activate_crop()

    def _update_tool_sidebars(self):
        self.text_options_panel.place_forget()
        self.crop_options_panel.place_forget()
        if self.borderless_mode:
            return
        active_tool = self.tool.get()
        if active_tool == "text":
            self.text_options_panel.place(x=0, y=0, relheight=1)
            self.text_options_panel.lift()
        elif active_tool == "crop":
            self.crop_options_panel.place(x=0, y=0, relheight=1)
            self.crop_options_panel.lift()

    def _apply_color(self, c):
        self.color = c
        self.color_preview.config(bg=c) if hasattr(self, "color_preview") else None
        self._update_color_buttons()
        self._update_thickness_preview()

    def set_color(self, c):
        self.color_touched = True
        self._apply_color(c)

    def choose_color(self):
        _, hex_color = colorchooser.askcolor(color=self.color, parent=self.win)
        if hex_color:
            self.set_color(hex_color)

    # --------------------------- display ----------------------------
    def _on_resize(self, event=None):
        if self.resize_job:
            self.win.after_cancel(self.resize_job)
        self.resize_job = self.win.after(100, self.refresh)

    def refresh(self):
        self.resize_job = None
        cw = max(self.canvas.winfo_width(), 50)
        ch = max(self.canvas.winfo_height(), 50)
        W, H = self.base.size
        fit_scale = min(1.0, (cw - 20) / W, (ch - 20) / H)
        self.scale = max(0.05, fit_scale * self.zoom_factor)
        dw, dh = max(1, int(W * self.scale)), max(1, int(H * self.scale))
        if not self.has_rendered_image:
            # Center the screenshot once when the editor first appears.
            self.ox = (cw - dw) // 2
            self.oy = (ch - dh) // 2
            self.has_rendered_image = True
        else:
            # Keep the user's last pan position across redraws (including edits,
            # undo/redo, and window resizes). Only clamp
            # when needed to preserve the rule that at least 10% stays visible.
            self.ox = min(max(self.ox, -0.9 * dw), cw - 0.1 * dw)
            self.oy = min(max(self.oy, -0.9 * dh), ch - 0.1 * dh)
        image_x, image_y = self.ox, self.oy
        if self.scale == 1.0:
            disp = self.base
        elif self.scale > 1.0:
            # Only resample the visible viewport; avoid allocating a huge
            # full-resolution zoomed image for every wheel event.
            margin_x, margin_y = cw // 4, ch // 4
            x0 = max(0, min(dw, math.floor(-margin_x - self.ox)))
            y0 = max(0, min(dh, math.floor(-margin_y - self.oy)))
            x1 = max(x0, min(dw, math.ceil(cw + margin_x - self.ox)))
            y1 = max(y0, min(dh, math.ceil(ch + margin_y - self.oy)))
            box = (x0 * W / dw, y0 * H / dh, x1 * W / dw, y1 * H / dh)
            disp = self.base.resize(
                (max(1, x1 - x0), max(1, y1 - y0)),
                Image.Resampling.BICUBIC,
                box=box,
            )
            image_x += x0
            image_y += y0
        else:
            disp = self.base.resize(
                (dw, dh), Image.Resampling.BICUBIC, reducing_gap=2.0
            )
        self.photo = ImageTk.PhotoImage(disp)
        self.canvas.delete("all")
        cache_key = (cw, ch)
        background_photo = self.glass_background_cache.get(cache_key)
        if background_photo is None:
            glass_bg = self._make_glass_background(cw, ch)
            background_photo = ImageTk.PhotoImage(glass_bg)
            self.glass_background_cache = {cache_key: background_photo}
        self.canvas_bg_photo = background_photo
        self.canvas.create_image(
            0, 0, image=self.canvas_bg_photo, anchor="nw", tags="canvas_background"
        )
        self.canvas.create_image(image_x, image_y, image=self.photo, anchor="nw")
        self.photo_bounds = (
            image_x, image_y, image_x + disp.width, image_y + disp.height
        )
        self._draw_crop_box()
        self._draw_stroke_overlay()
        self._draw_cursor_stroke_preview()
        if self.text_edit is not None:
            self._update_live_text()
        self._update_resolution_display()

    def _update_resolution_display(self):
        self.canvas.delete("resolution")
        if self.borderless_mode:
            return
        width, height = self.base.size
        x = 6
        if self.tool.get() == "text":
            x = self.text_options_panel.winfo_reqwidth() + 8
        elif self.tool.get() == "crop":
            x = self.crop_options_panel.winfo_reqwidth() + 8
        self.canvas.create_text(
            x, max(0, self.canvas.winfo_height() - 5),
            text=f"{width}x{height}", anchor="sw", fill="#737d8b",
            font=("Segoe UI", 8), tags="resolution"
        )

    @staticmethod
    def _make_glass_background(width, height):
        """Create a subtle, frosted Liquid-Glass-inspired canvas backdrop."""
        width, height = max(1, width), max(1, height)
        # Deep blue-grey base with a restrained vertical light gradient.
        top = (24, 28, 37)
        bottom = (13, 15, 20)
        gradient = Image.new("RGB", (1, height))
        gradient_px = gradient.load()
        denom = max(1, height - 1)
        for y in range(height):
            t = y / denom
            # Slightly eased gradient keeps the center calm behind screenshots.
            t = t * t * (3 - 2 * t)
            gradient_px[0, y] = tuple(
                int(top[i] * (1 - t) + bottom[i] * t) for i in range(3)
            )
        base = gradient.resize((width, height)).convert("RGBA")

        # Soft, blurred highlights create the impression of light passing
        # through layered glass without competing with the image being edited.
        glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(glow)
        draw.ellipse((-width * .18, -height * .48, width * .55, height * .58),
                     fill=(104, 157, 205, 34))
        draw.ellipse((width * .48, height * .42, width * 1.22, height * 1.35),
                     fill=(76, 111, 163, 27))
        draw.polygon([(0, height * .72), (width * .42, height * .42),
                      (width * .78, height * .52), (width * .22, height)],
                     fill=(143, 181, 214, 10))
        glow = glow.filter(ImageFilter.GaussianBlur(max(18, int(min(width, height) * .09))))
        base = Image.alpha_composite(base, glow)

        # Very faint diagonal sheen and edge highlights add a glass-like finish.
        sheen = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sheen)
        sd.line((0, 1, width, 1), fill=(220, 237, 255, 18), width=1)
        sd.line((0, height - 2, width, height - 2), fill=(220, 237, 255, 8), width=1)
        base = Image.alpha_composite(base, sheen)
        return base.convert("RGB")

    def _to_img(self, ex, ey):
        W, H = self.base.size
        x = (ex - self.ox) / self.scale
        y = (ey - self.oy) / self.scale
        return min(max(x, 0), W), min(max(y, 0), H)

    def _to_canvas(self, p):
        return p[0] * self.scale + self.ox, p[1] * self.scale + self.oy

    @staticmethod
    def _lighten(hex_color, amount=0.55):
        r, g, b = hex_to_rgb(hex_color)
        r, g, b = (int(v + (255 - v) * amount) for v in (r, g, b))
        return f"#{r:02x}{g:02x}{b:02x}"

    # ---------------------------- mouse -----------------------------
    def on_press(self, e):
        if self.borderless_mode:
            self.toggle_borderless()
            return
        self.canvas.delete("tmp")
        self.canvas.delete("cursor_stroke_preview")
        self.cursor_preview_pos = None
        p = self._to_img(e.x, e.y)
        if self.text_edit is not None:
            edit = self.text_edit
            # Use the rendered text layer dimensions for hit-testing in both
            # typing and floating states, so the transition is based on the
            # actual visible textbox rather than an approximate Tk font box.
            layer = self._make_text_layer(
                edit["value"], self.text_font_size, self.text_color,
                self.text_background_color
            )
            bx0, by0 = edit["canvas_x"] - 3, edit["canvas_y"] - 3
            bx1 = edit["canvas_x"] + layer.width * self.scale + 3
            by1 = edit["canvas_y"] + layer.height * self.scale + 3
            inside_text = bx0 <= e.x <= bx1 and by0 <= e.y <= by1

            if not edit.get("floating"):
                if not inside_text:
                    # First click outside ends typing and reveals the move
                    # border/handle, but keeps the text editable/repositionable.
                    edit["floating"] = True
                    self._update_live_text()
                return

            # Once the move border is visible, clicking the text or its move
            # handle starts repositioning. A second click outside confirms it.
            icon_box = (bx1 - 3, by0 - 5, bx1 + 25, by0 + 22)
            if (icon_box[0] <= e.x <= icon_box[2] and icon_box[1] <= e.y <= icon_box[3]) or inside_text:
                edit["moving"] = True
                edit["move_offset"] = (e.x - edit["canvas_x"], e.y - edit["canvas_y"])
                return

            self._commit_live_text()
            return
        if self.tool.get() == "text":
            self.drag_start = None
            self._start_live_text(p, e.x, e.y)
            return
        self.drag_start = p
        self.points = [p]
        self.shift_line = False

    def on_drag(self, e):
        if self.text_edit is not None and self.text_edit.get("moving"):
            edit = self.text_edit
            ox, oy = edit["move_offset"]
            edit["position"] = self._to_img(e.x - ox, e.y - oy)
            self._update_live_text()
            return
        if self.drag_start is None:
            return
        tool = self.tool.get()
        p = self._to_img(e.x, e.y)
        s = self.scale
        t = self.thickness.get()

        if tool in ("pen", "highlighter", "eraser"):
            if tool in ("pen", "highlighter") and (e.state & 0x0001):
                self.shift_line = True
            if self.shift_line and tool in ("pen", "highlighter"):
                self.canvas.delete("tmp")
                color = self.color if tool == "pen" else self._lighten(self.color)
                width = t * s * (self.HIGHLIGHT_FACTOR if tool == "highlighter" else 1)
                self.canvas.create_line(
                    *self._to_canvas(self.drag_start), *self._to_canvas(p),
                    fill=color, width=max(1, width), capstyle="round", tags="tmp",
                )
                return
            prev = self.points[-1]
            self.points.append(p)
            if tool == "pen":
                color, width = self.color, t * s
            elif tool == "eraser":
                color, width = "#ffffff", t * s
            else:  # translucent final highlighter; use a lighter live preview
                color, width = self._lighten(self.color), t * self.HIGHLIGHT_FACTOR * s
            self.canvas.create_line(
                *self._to_canvas(prev), *self._to_canvas(p),
                fill=color, width=max(1, width), capstyle="round", tags="tmp",
            )
            return

        self.canvas.delete("tmp")
        if tool in ("line", "arrow", "rect", "ellipse"):
            self._draw_shape_preview(tool, [self.drag_start, p])
        elif tool == "crop":
            x0, y0 = self._to_canvas(self.drag_start)
            x1, y1 = self._to_canvas(p)
            self.crop_preview_size = self._crop_size(self.drag_start, p)
            self.canvas.create_rectangle(x0, y0, x1, y1, outline="white", dash=(5, 4), width=2, tags="tmp")
            left, top, right, bottom = self._crop_bounds(self.drag_start, p)
            width, height = right - left, bottom - top
            self.crop_width_var.set(str(width))
            self.crop_height_var.set(str(height))
            self.crop_x_var.set(str(left))
            self.crop_y_var.set(str(top))
            self.crop_x_spinbox.configure(to=self.base.width - width)
            self.crop_y_spinbox.configure(to=self.base.height - height)

    def on_release(self, e):
        if self.text_edit is not None and self.text_edit.get("moving"):
            self.text_edit["moving"] = False
            self._update_live_text()
            return
        if self.drag_start is None:
            return
        tool = self.tool.get()
        p0 = self.drag_start
        p1 = self._to_img(e.x, e.y)
        self.drag_start = None
        self.canvas.delete("tmp")

        if tool == "crop":
            if abs(p1[0] - p0[0]) >= 4 and abs(p1[1] - p0[1]) >= 4:
                self._set_crop_box(p0, p1)
            return
        if tool in ("pen", "highlighter", "eraser"):
            pts = [p0, p1] if self.shift_line and tool in ("pen", "highlighter") else self.points
        else:
            if abs(p1[0] - p0[0]) < 2 and abs(p1[1] - p0[1]) < 2:
                self._draw_cursor_stroke_preview()
                return  # a click, not a drag
            pts = [p0, p1]
        self.push_history()
        self.apply_shape(tool, pts)
        self.after_change()
        self.cursor_preview_pos = (e.x, e.y)
        self._draw_cursor_stroke_preview()

    # ------------------------------ text -----------------------------
    def _show_help(self):
        """Show a scrollable guide to editor shortcuts and tool behaviour."""
        help_win = tk.Toplevel(self.win)
        help_win.title("ScreenOCR Editor Help")
        help_win.transient(self.win)
        help_win.geometry("700x760")
        help_win.minsize(560, 480)
        help_win.configure(bg="#0f1218")

        heading = tk.Label(
            help_win, text="Editor shortcuts & tool guide",
            bg="#0f1218", fg="#f2f4f8",
            font=("Segoe UI", 15, "bold"), anchor="w"
        )
        heading.pack(fill="x", padx=18, pady=(16, 10))

        body = tk.Frame(help_win, bg="#0f1218")
        body.pack(fill="both", expand=True, padx=18, pady=(0, 12))

        scrollbar = tk.Scrollbar(body)
        scrollbar.pack(side="right", fill="y")
        guide = tk.Text(
            body, wrap="word", yscrollcommand=scrollbar.set,
            bg="#11141a", fg="#e8eaf0", insertbackground="#ffffff",
            relief="flat", padx=14, pady=12,
            font=("Segoe UI", 10), spacing1=2, spacing3=5,
            selectbackground="#2f4a99", state="normal"
        )
        guide.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=guide.yview)

        guide.tag_configure("section", font=("Segoe UI", 11, "bold"),
                            foreground="#8fa8ff", spacing1=14, spacing3=8,
                            lmargin1=2, lmargin2=2)
        guide.tag_configure("shortcut", font=("Segoe UI", 10, "bold"),
                            foreground="#e6c06a", spacing1=5)
        guide.tag_configure("description", font=("Segoe UI", 10),
                            foreground="#c9ced8", lmargin1=14,
                            lmargin2=14, spacing1=1, spacing3=7)

        sections = [
            ("Tools", [
                ("Pen (P)", "Draw freehand using the selected color and stroke size."),
                ("Highlighter (H)", "Draw translucent, thicker strokes. Its width is four times the selected stroke size."),
                ("Line (L)", "Click and drag to draw a straight line."),
                ("Arrow (A)", "Click and drag to draw an arrow pointing toward the end of the drag."),
                ("Rectangle (R)", "Click and drag to draw a rectangle."),
                ("Ellipse (O)", "Click and drag to draw an ellipse."),
                ("Text (T)", "Click the image and type. Enter inserts a new line. Click outside once to show the selection border and move handle. Drag the text or handle to reposition it; click outside again or switch tools to confirm. Press Escape to close the editor and copy the image."),
                ("Eraser (E)", "Draw over the image to erase back to the original screenshot. Stroke size controls the eraser width."),
                ("Shift + E", "Remove the entire line, highlight, shape, or text annotation touched by the eraser cursor. If the cursor overlaps multiple annotations, all touched annotations are removed."),
                ("Crop (X)", "Click and drag to select a crop area, then press Enter or click Apply Crop. Press Escape to close the editor and copy the image."),
            ]),
            ("Drawing and appearance", [
                ("Colors", "Click a visible color swatch to use it. Use ＋ to choose any custom color."),
                ("Stroke slider", "Drag or click the Stroke slider to set brush/eraser thickness from 1 to 40 pixels."),
                ("Number keys 1–9", "Set the stroke/eraser size directly to the number pressed."),
                ("Shift + mouse wheel", "With an active text box, increase or decrease its font size (1–500 px). Otherwise, change the brush/eraser stroke size."),
                ("Text settings (▾)", "Set an exact text font size, choose text color, toggle the background behind text, and choose its background color. New text defaults to 18 px."),
            ]),
            ("View and navigation", [
                ("Ctrl + mouse wheel", "Zoom in or out of the screenshot."),
                ("Middle mouse drag", "Pan the screenshot around the editor. Up to 90% may move beyond the visible canvas, while at least 10% remains visible in each direction."),
                ("Borderless / pin button (B)", "Press B to toggle the borderless, always-on-top view. Use the top-left grip to move the window; hold Shift while dragging it to resize."),
            ]),
            ("Editing and files", [
                ("Text selection", "While editing text, use Shift + Left/Right/Up/Down, Ctrl + Shift + Left/Right, Shift + Home/End, or Ctrl + A. Text selection is keyboard-only."),
                ("Ctrl + C / X / V", "Copy, cut, or paste selected text while editing. Outside text editing, C copies the screenshot."),
                ("Ctrl + Backspace / Delete", "Delete the previous or next word while editing text."),
                ("Ctrl + Z", "Undo the last edit."),
                ("Ctrl + Y", "Redo the last undone edit."),
                ("Ctrl + S", "Save the screenshot."),
                ("C", "Copy the current screenshot to the clipboard."),
                ("Left / Right arrow", "Rotate the screenshot left / right."),
                ("Apply Crop", "Commit the selected crop area."),
                ("Three-dot menu (⋮)", "Contains Save, Undo, Redo, Rotate, Open Folder, Copy to Clipboard, Open in Paint, overlay visibility, Delete image, and this Help guide."),
            ]),
        ]

        for section_title, entries in sections:
            guide.insert("end", section_title + "\n", "section")
            for shortcut, description in entries:
                guide.insert("end", shortcut + "\n", "shortcut")
                guide.insert("end", description + "\n", "description")

        guide.configure(state="disabled")
        footer = tk.Frame(help_win, bg="#0f1218")
        footer.pack(fill="x", padx=18, pady=(0, 16))
        tk.Button(
            footer, text="Close", command=help_win.destroy,
            bg="#4f7cff", fg="#ffffff", activebackground="#3d63d6",
            activeforeground="#ffffff", relief="flat", bd=0,
            padx=18, pady=7, cursor="hand2"
        ).pack(side="right")

        help_win.bind("<Escape>", lambda _event: help_win.destroy())
        help_win.grab_set()
        help_win.focus_set()

    def _set_text_size(self, size):
        try:
            size = int(size)
        except (TypeError, ValueError):
            return
        if not 1 <= size <= 500:
            messagebox.showwarning("Font size", "Enter a font size from 1 to 500 px.", parent=self.win)
            return
        self.text_font_size = size
        self.text_size_var.set(str(size))
        if self.text_edit is not None:
            self._update_live_text()

    def _apply_text_size_entry(self, event=None):
        try:
            size = int(self.text_size_var.get())
        except ValueError:
            self.text_size_var.set(str(self.text_font_size))
            return "break"
        self._set_text_size(size)
        self.text_size_var.set(str(self.text_font_size))
        return "break"

    def _set_text_color(self, color):
        self.text_color = color
        self._update_text_palette_buttons()
        self._update_live_text()

    def _set_text_background_color(self, color):
        self.text_background_color = color
        self._update_text_palette_buttons()
        self._update_live_text()

    def _update_text_palette_buttons(self):
        for color, button in self.text_color_buttons.items():
            selected = color.lower() == self.text_color.lower()
            button.configure(
                image=(
                    self.selected_color_swatch_image
                    if selected else self.color_swatch_image
                ),
                relief="flat",
                bd=0,
                highlightthickness=1,
                highlightbackground="#4b5363",
                highlightcolor="#4b5363"
            )
        for color, button in self.text_background_buttons.items():
            selected = color == self.text_background_color
            if color is None:
                image = (
                    self.no_background_selected_icon
                    if selected else self.no_background_icon
                )
            else:
                image = (
                    self.selected_color_swatch_image
                    if selected else self.color_swatch_image
                )
            button.configure(
                image=image,
                relief="flat",
                bd=0,
                highlightthickness=1,
                highlightbackground="#4b5363",
                highlightcolor="#4b5363"
            )

    def _get_text_font(self, font_size):
        from PIL import ImageFont
        for font_path in (r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf"):
            try:
                return ImageFont.truetype(font_path, int(font_size))
            except OSError:
                pass
        return ImageFont.load_default()

    def _make_text_layer(self, value, font_size, color, background_color=None, selection=None):
        """Render text on fixed font-metric baselines for preview and final output."""
        font = self._get_text_font(font_size)
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        line_box = probe.textbbox((0, 0), "hp", font=font, anchor="ls")
        baseline_offset = -line_box[1]
        line_height = max(1, line_box[3] - line_box[1])
        lines = (value or " ").split("\n")
        pad_x = max(4, int(font_size) // 4) if background_color else 0
        pad_top = 3 if background_color else 0
        pad_bottom = 1 if background_color else 0
        margin = max(2, int(font_size) // 3)
        boxes = [probe.textbbox((0, 0), line or " ", font=font, anchor="ls") for line in lines]
        width = max(1, max(box[2] for box in boxes) + margin + pad_x * 2 + 3)
        height_padding = 0 if background_color else 3
        height = max(
            1, len(lines) * line_height + pad_top + pad_bottom + height_padding
        )
        layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        if background_color:
            text_left = pad_x + margin + min(box[0] for box in boxes)
            text_right = pad_x + margin + max(box[2] for box in boxes) - 1
            draw.rectangle(
                (max(0, text_left - 2), 0, min(width - 1, text_right + 2), height - 1),
                fill=background_color
            )
        if selection is not None:
            selection_start, selection_end = selection
            space_width = max(1, math.ceil(font.getlength(" ")))
            line_offset = 0
            for index, line in enumerate(lines):
                line_end = line_offset + len(line)
                selected_start = max(selection_start, line_offset)
                selected_end = min(selection_end, line_end)
                includes_newline = (
                    index < len(lines) - 1
                    and selection_start <= line_end < selection_end
                )
                if selected_start < selected_end or includes_newline:
                    local_start = max(0, selected_start - line_offset)
                    local_end = max(0, selected_end - line_offset)
                    x_start = pad_x + margin + font.getlength(line[:local_start])
                    x_end = pad_x + margin + font.getlength(line[:local_end])
                    if includes_newline:
                        x_end = max(x_end, x_start + space_width)
                    left = math.floor(x_start)
                    right = max(left, math.ceil(x_end) - 1)
                    top = pad_top + index * line_height
                    draw.rectangle(
                        (left, top, right, top + line_height - 1),
                        fill="#365fbc"
                    )
                line_offset = line_end + 1
        for index, line in enumerate(lines):
            baseline = pad_top + baseline_offset + index * line_height
            draw.text((pad_x + margin, baseline), line, fill=color, font=font, anchor="ls")
        return layer

    def _start_live_text(self, position, canvas_x, canvas_y):
        self.text_edit = {
            "position": position, "value": "", "canvas_x": canvas_x,
            "canvas_y": canvas_y, "text_id": None, "preview_photo": None,
            "caret_id": None, "cursor": 0, "selection_anchor": None,
            "preferred_column": None, "floating": False, "moving": False,
            "border_id": None, "move_icon_id": None, "move_offset": (0, 0),
        }
        self.canvas.focus_set()
        self._update_live_text()

    def _update_live_text(self):
        if self.text_edit is None:
            return
        edit = self.text_edit
        selection = self._text_selection_range(edit)
        layer = self._make_text_layer(
            edit["value"], self.text_font_size, self.text_color,
            self.text_background_color,
            selection=selection
        )
        if self.scale != 1.0:
            preview = layer.resize((max(1, round(layer.width * self.scale)),
                                    max(1, round(layer.height * self.scale))), Image.Resampling.LANCZOS)
        else:
            preview = layer
        edit["preview_photo"] = ImageTk.PhotoImage(preview)
        x, y = self._to_canvas(edit["position"])
        edit["canvas_x"], edit["canvas_y"] = x, y
        if edit["text_id"] is not None:
            self.canvas.delete(edit["text_id"])
        edit["text_id"] = self.canvas.create_image(x, y, image=edit["preview_photo"], anchor="nw", tags=("live_text",))

        # Compute the caret with the exact same PIL font and anchor as the raster.
        font = self._get_text_font(self.text_font_size)
        before = edit["value"][:edit["cursor"]]
        lines = before.split("\n")
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        line_index = len(lines) - 1
        prefix = lines[-1]
        prefix_width = font.getlength(prefix)
        line_box = probe.textbbox((0, 0), "hp", font=font, anchor="ls")
        line_height = max(1, line_box[3] - line_box[1])
        margin = max(2, int(self.text_font_size) // 3)
        has_background = self.text_background_color is not None
        pad_x = max(4, int(self.text_font_size) // 4) if has_background else 0
        pad_top = 3 if has_background else 0
        caret_x = x + ((pad_x + margin + prefix_width) * self.scale)
        caret_top = y + (pad_top + line_index * line_height) * self.scale
        caret_bottom = caret_top + line_height * self.scale
        if edit["caret_id"] is not None:
            self.canvas.delete(edit["caret_id"])
        edit["caret_id"] = None
        if not edit.get("floating"):
            edit["caret_id"] = self.canvas.create_line(
                caret_x, caret_top, caret_x, caret_bottom,
                fill=self.text_color, width=1, tags=("live_text_caret",)
            )
        self._draw_text_selection()

    def _draw_text_selection(self):
        edit = self.text_edit
        if edit is None:
            return
        for key in ("border_id", "move_icon_id"):
            if edit.get(key) is not None:
                self.canvas.delete(edit[key])
                edit[key] = None
        x, y = edit["canvas_x"], edit["canvas_y"]
        layer = self._make_text_layer(
            edit["value"], self.text_font_size, self.text_color,
            self.text_background_color
        )
        w, h = layer.width * self.scale, layer.height * self.scale
        edit["bounds"] = (x - 3, y - 3, x + w + 3, y + h + 3)
        border_color = "#4f7cff" if edit.get("floating") else "#9aa3b2"
        edit["border_id"] = self.canvas.create_rectangle(
            *edit["bounds"], outline=border_color, width=1,
            tags=("text_selection",)
        )
        if not edit.get("floating"):
            self.canvas.tag_raise("text_selection")
            return
        ix, iy = x + w + 5, y - 5
        edit["move_icon_id"] = self.canvas.create_text(ix, iy, text="✥", fill="white",
                                                       font=("Segoe UI", 12, "bold"), anchor="nw",
                                                       tags=("text_move_icon",))
        self.canvas.tag_raise("text_selection")
        self.canvas.tag_raise("text_move_icon")

    @staticmethod
    def _text_selection_range(edit):
        anchor = edit.get("selection_anchor")
        cursor = edit["cursor"]
        if anchor is None or anchor == cursor:
            return None
        return min(anchor, cursor), max(anchor, cursor)

    @staticmethod
    def _text_word_boundary(value, cursor, direction):
        if direction < 0:
            while cursor > 0 and value[cursor - 1].isspace():
                cursor -= 1
            while cursor > 0 and not value[cursor - 1].isspace():
                cursor -= 1
        else:
            while cursor < len(value) and not value[cursor].isspace():
                cursor += 1
            while cursor < len(value) and value[cursor].isspace():
                cursor += 1
        return cursor

    @staticmethod
    def _text_vertical_cursor(value, cursor, direction, preferred_column=None):
        line_start = value.rfind("\n", 0, cursor) + 1
        line_end = value.find("\n", cursor)
        if line_end < 0:
            line_end = len(value)
        column = preferred_column if preferred_column is not None else cursor - line_start

        if direction < 0:
            if line_start == 0:
                return cursor, column
            previous_end = line_start - 1
            previous_start = value.rfind("\n", 0, previous_end) + 1
            return min(previous_start + column, previous_end), column

        if line_end == len(value):
            return cursor, column
        next_start = line_end + 1
        next_end = value.find("\n", next_start)
        if next_end < 0:
            next_end = len(value)
        return min(next_start + column, next_end), column

    @staticmethod
    def _move_text_cursor(edit, target, extend):
        if extend:
            if edit.get("selection_anchor") is None:
                edit["selection_anchor"] = edit["cursor"]
        else:
            edit["selection_anchor"] = None
        edit["cursor"] = max(0, min(len(edit["value"]), target))
        edit["preferred_column"] = None

    @staticmethod
    def _replace_text_range(edit, start, end, replacement):
        value = edit["value"]
        start = max(0, min(len(value), start))
        end = max(start, min(len(value), end))
        edit["value"] = value[:start] + replacement + value[end:]
        edit["cursor"] = start + len(replacement)
        edit["selection_anchor"] = None
        edit["preferred_column"] = None

    def _replace_text_selection(self, edit, replacement):
        selection = self._text_selection_range(edit)
        start, end = selection or (edit["cursor"], edit["cursor"])
        self._replace_text_range(edit, start, end, replacement)

    def _copy_text_selection(self, edit):
        selection = self._text_selection_range(edit)
        if selection is None:
            return False
        start, end = selection
        try:
            self.win.clipboard_clear()
            self.win.clipboard_append(edit["value"][start:end])
        except tk.TclError as exc:
            print(f"Text clipboard copy failed: {exc!r}")
            self.status("Text clipboard copy failed")
            return False
        return True

    def _text_keypress(self, event):
        if self.text_edit is None:
            return
        edit = self.text_edit
        value = edit["value"]
        cursor = edit["cursor"]
        key = event.keysym.lower()
        control = bool(event.state & 0x0004)
        shift = bool(event.state & 0x0001)
        selection = self._text_selection_range(edit)

        if key == "escape":
            return self.close_and_copy(event)

        if control and key == "a":
            edit["selection_anchor"] = 0
            edit["cursor"] = len(value)
            edit["preferred_column"] = None
            self._update_live_text()
            return "break"
        if control and key == "c":
            self._copy_text_selection(edit)
            return "break"
        if control and key == "x":
            if self._copy_text_selection(edit):
                self._replace_text_selection(edit, "")
                self._update_live_text()
            return "break"
        if control and key == "v":
            try:
                pasted = self.win.clipboard_get()
            except tk.TclError as exc:
                print(f"Text clipboard paste failed: {exc!r}")
                self.status("Clipboard does not contain text")
                return "break"
            pasted = pasted.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
            self._replace_text_selection(edit, pasted)
            self._update_live_text()
            return "break"

        if key == "return":
            self._replace_text_selection(edit, "\n")
            self._update_live_text()
            return "break"

        if key == "backspace":
            if selection is not None:
                self._replace_text_selection(edit, "")
            elif cursor > 0:
                start = self._text_word_boundary(value, cursor, -1) if control else cursor - 1
                self._replace_text_range(edit, start, cursor, "")
            self._update_live_text()
            return "break"
        if key == "delete":
            if selection is not None:
                self._replace_text_selection(edit, "")
            elif cursor < len(value):
                end = self._text_word_boundary(value, cursor, 1) if control else cursor + 1
                self._replace_text_range(edit, cursor, end, "")
            self._update_live_text()
            return "break"

        if key in ("left", "right"):
            direction = -1 if key == "left" else 1
            if selection is not None and not shift:
                target = selection[0] if direction < 0 else selection[1]
            elif control:
                target = self._text_word_boundary(value, cursor, direction)
            else:
                target = cursor + direction
            self._move_text_cursor(edit, target, shift)
            self._update_live_text()
            return "break"
        if key in ("home", "end"):
            if control:
                target = 0 if key == "home" else len(value)
            elif key == "home":
                target = value.rfind("\n", 0, cursor) + 1
            else:
                line_end = value.find("\n", cursor)
                target = len(value) if line_end < 0 else line_end
            self._move_text_cursor(edit, target, shift)
            self._update_live_text()
            return "break"
        if key in ("up", "down"):
            direction = -1 if key == "up" else 1
            target, preferred_column = self._text_vertical_cursor(
                value, cursor, direction, edit.get("preferred_column")
            )
            self._move_text_cursor(edit, target, shift)
            edit["preferred_column"] = preferred_column
            self._update_live_text()
            return "break"

        if key in ("shift_l", "shift_r", "control_l", "control_r", "alt_l", "alt_r"):
            return "break"
        if event.char and event.char.isprintable():
            self._replace_text_selection(edit, event.char)
            self._update_live_text()
        return "break"

    def _commit_live_text(self):
        if self.text_edit is None:
            return
        edit = self.text_edit
        value = edit["value"]
        self.canvas.delete("live_text")
        self.canvas.delete("live_text_caret")
        self.canvas.delete("text_selection")
        self.canvas.delete("text_move_icon")
        self.text_edit = None
        if not value.strip():
            return
        self.push_history()
        # Use the original image-space click coordinate; the exact raster used
        # in the preview is also used for the final composite.
        self._render_text(
            value, edit["position"], self.text_font_size, self.text_color,
            self.text_background_color
        )
        self.after_change()
        self.canvas.focus_set()

    def _render_text(self, value, position, font_size, color, background_color=None):
        """Composite the same raster shown in the live preview onto the screenshot."""
        layer = self._make_text_layer(value, font_size, color, background_color)
        x, y = int(round(position[0])), int(round(position[1]))
        self._add_annotation(layer, (x, y))

    def _add_annotation(self, layer, position):
        """Store an annotation as its own cropped RGBA layer and composite it."""
        x, y = int(round(position[0])), int(round(position[1]))
        l, t = max(0, x), max(0, y)
        r, b = min(self.base.width, x + layer.width), min(self.base.height, y + layer.height)
        if r <= l or b <= t:
            return
        patch = layer.crop((l - x, t - y, r - x, b - y))
        if patch.getbbox() is None:
            return
        self.annotations.append({"box": (l, t, r, b), "layer": patch})
        self.base.alpha_composite(patch, (l, t))

    def _rebuild_from_annotations(self):
        self.base = self.original.copy()
        for item in self.annotations:
            self.base.alpha_composite(item["layer"], item["box"][:2])

    def erase_annotation_at_cursor(self, event=None):
        """Shift+E removes every whole annotation touched by the eraser cursor."""
        if self.text_edit is not None:
            self._commit_live_text()
        if not self.annotations or self.cursor_preview_pos is None:
            return "break"
        cx, cy = self._to_img(*self.cursor_preview_pos)
        radius = max(1.0, self.thickness.get() / 2)
        hit_indices = []
        for i, item in enumerate(self.annotations):
            l, t, r, b = item["box"]
            x0, y0 = max(l, int(cx - radius)), max(t, int(cy - radius))
            x1, y1 = min(r, int(cx + radius) + 1), min(b, int(cy + radius) + 1)
            if x1 <= x0 or y1 <= y0:
                continue
            alpha = item["layer"].getchannel("A").crop((x0-l, y0-t, x1-l, y1-t))
            mask = Image.new("L", (x1-x0, y1-y0), 0)
            md = ImageDraw.Draw(mask)
            md.ellipse((cx-radius-x0, cy-radius-y0, cx+radius-x0, cy+radius-y0), fill=255)
            if ImageChops.multiply(alpha, mask).getbbox():
                hit_indices.append(i)
        if hit_indices:
            self.push_history()
            for i in reversed(hit_indices):
                self.annotations.pop(i)
            self._rebuild_from_annotations()
            self.after_change()
        return "break"

    # --------------------------- drawing ----------------------------
    def _paint(self, bbox, rgb, alpha, draw_fn):
        """Create an anti-aliased shape layer inside bbox."""
        W, H = self.base.size
        l, t, r, b = bbox
        l, t, r, b = max(0, l), max(0, t), min(W, r), min(H, b)
        if r <= l or b <= t:
            return None, (l, t)
        w, h = r - l, b - t
        area = w * h
        ss = 3 if area <= 1_500_000 else 2 if area <= 6_000_000 else 1  # supersampling
        mask = Image.new("L", (w * ss, h * ss), 0)
        d = ImageDraw.Draw(mask)
        draw_fn(d, lambda pt: ((pt[0] - l) * ss, (pt[1] - t) * ss), ss)
        if ss > 1:
            mask = mask.resize((w, h), Image.LANCZOS)
        if alpha < 255:
            mask = mask.point(lambda v: v * alpha // 255)
        layer = Image.new("RGBA", (w, h), tuple(rgb) + (0,))
        layer.putalpha(mask)
        return layer, (l, t)

    def _draw_shape_preview(self, tool, pts):
        rgb = hex_to_rgb(self.color)
        layer, position = self._make_shape_layer(tool, pts, rgb)
        if layer is None:
            return
        preview_size = (
            max(1, int(round(layer.width * self.scale))),
            max(1, int(round(layer.height * self.scale))),
        )
        if preview_size != layer.size:
            layer = layer.resize(preview_size, Image.Resampling.BICUBIC)
        self.tmp_shape_photo = ImageTk.PhotoImage(layer, master=self.win)
        x, y = self._to_canvas(position)
        self.canvas.create_image(
            x, y, image=self.tmp_shape_photo, anchor="nw", tags="tmp"
        )

    def _make_shape_layer(self, tool, pts, rgb=None):
        t = self.thickness.get()
        if tool == "highlighter":
            width, alpha = t * self.HIGHLIGHT_FACTOR, self.HIGHLIGHT_ALPHA
        else:
            width, alpha = t, 255
        if rgb is None:
            rgb = hex_to_rgb(self.color)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        pad = int(width * (4 if tool == "arrow" else 1)) + 6
        bbox = (
            int(min(xs)) - pad, int(min(ys)) - pad,
            int(max(xs)) + pad + 1, int(max(ys)) + pad + 1
        )

        def draw(d, tx, ss):
            ww = max(1, int(round(width * ss)))
            P = [tx(p) for p in pts]
            if tool in ("pen", "highlighter", "eraser"):
                self._stroke(d, P, ww)
            elif tool == "line":
                self._stroke(d, [P[0], P[-1]], ww)
            elif tool == "arrow":
                self._arrow(d, P[0], P[-1], ww)
            elif tool in ("rect", "ellipse"):
                (x0, y0), (x1, y1) = P[0], P[-1]
                box = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
                if tool == "rect":
                    d.rectangle(box, outline=255, width=ww)
                else:
                    d.ellipse(box, outline=255, width=ww)

        return self._paint(bbox, rgb, alpha, draw)

    @staticmethod
    def _stroke(d, P, ww):
        r = ww / 2
        if len(P) == 1:
            x, y = P[0]
            d.ellipse((x - r, y - r, x + r, y + r), fill=255)
            return
        d.line(P, fill=255, width=ww, joint="curve")
        for x, y in (P[0], P[-1]):  # round end caps
            d.ellipse((x - r, y - r, x + r, y + r), fill=255)

    @staticmethod
    def _arrow(d, a, b, ww):
        (x0, y0), (x1, y1) = a, b
        length = math.hypot(x1 - x0, y1 - y0)
        if length < 1:
            return
        ang = math.atan2(y1 - y0, x1 - x0)
        head = min(ww * 4, max(length * 0.8, ww))
        spread = math.radians(28)
        sx, sy = x1 - math.cos(ang) * head * 0.6, y1 - math.sin(ang) * head * 0.6
        d.line([(x0, y0), (sx, sy)], fill=255, width=ww)
        r = ww / 2
        d.ellipse((x0 - r, y0 - r, x0 + r, y0 + r), fill=255)
        left = (x1 - head * math.cos(ang - spread), y1 - head * math.sin(ang - spread))
        right = (x1 - head * math.cos(ang + spread), y1 - head * math.sin(ang + spread))
        d.polygon([(x1, y1), left, right], fill=255)

    def apply_shape(self, tool, pts):
        if tool == "eraser":
            self.erase_shape(pts)
            return
        layer, position = self._make_shape_layer(tool, pts)
        if layer is not None:
            self._add_annotation(layer, position)

    def erase_shape(self, pts):
        """Restore original screenshot pixels along a round-capped eraser stroke."""
        radius = max(1, self.thickness.get() / 2)
        pad = int(radius) + 2
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        bbox = (max(0, int(min(xs)) - pad), max(0, int(min(ys)) - pad),
                min(self.base.width, int(max(xs)) + pad + 1),
                min(self.base.height, int(max(ys)) + pad + 1))
        l, t, r, b = bbox
        if r <= l or b <= t:
            return
        mask = Image.new("L", (r-l, b-t), 0)
        d = ImageDraw.Draw(mask)
        local = [(int(x-l), int(y-t)) for x, y in pts]
        width = max(1, int(self.thickness.get()))
        if len(local) == 1:
            x, y = local[0]; rr = width / 2
            d.ellipse((x-rr, y-rr, x+rr, y+rr), fill=255)
        else:
            d.line(local, fill=255, width=width, joint="curve")
            rr = width / 2
            for x, y in (local[0], local[-1]):
                d.ellipse((x-rr, y-rr, x+rr, y+rr), fill=255)
        # Keep the independently tracked layers in sync with pixel erasing.
        updated = []
        for item in self.annotations:
            il, it, ir, ib = item["box"]
            x0, y0, x1, y1 = max(l, il), max(t, it), min(r, ir), min(b, ib)
            if x1 > x0 and y1 > y0:
                layer = item["layer"].copy()
                alpha = layer.getchannel("A")
                erase_part = mask.crop((x0-l, y0-t, x1-l, y1-t))
                alpha_part = alpha.crop((x0-il, y0-it, x1-il, y1-it))
                alpha_part = ImageChops.subtract(alpha_part, erase_part)
                alpha.paste(alpha_part, (x0-il, y0-it))
                layer.putalpha(alpha)
                if alpha.getbbox():
                    updated.append({"box": item["box"], "layer": layer})
            else:
                updated.append(item)
        self.annotations = updated
        original_patch = self.original.crop(bbox)
        self.base.paste(original_patch, (l, t), mask)

    # ----------------------- crop / rotate / undo -------------------
    @staticmethod
    def _crop_bounds(p0, p1):
        left, right = sorted((int(p0[0]), int(p1[0])))
        top, bottom = sorted((int(p0[1]), int(p1[1])))
        return left, top, right, bottom

    def _crop_size(self, p0, p1):
        left, top, right, bottom = self._crop_bounds(p0, p1)
        return right - left, bottom - top

    def _activate_crop(self):
        if not hasattr(self, "canvas") or self.crop_box is not None:
            return
        self._set_crop_box((0, 0), self.base.size)

    def _set_crop_box(self, p0, p1):
        l, t, r, b = self._crop_bounds(p0, p1)
        if r - l < 4 or b - t < 4:
            self.cancel_crop()
            return
        self.crop_box = (l, t, r, b)
        self.crop_preview_size = (r - l, b - t)
        cx0, cy0 = self._to_canvas((l, t))
        cx1, cy1 = self._to_canvas((r, b))
        self.crop_canvas_box = (cx0, cy0, cx1, cy1)
        self.crop_width_spinbox.configure(to=self.base.width, state=tk.NORMAL)
        self.crop_height_spinbox.configure(to=self.base.height, state=tk.NORMAL)
        self.crop_x_spinbox.configure(state=tk.NORMAL)
        self.crop_y_spinbox.configure(state=tk.NORMAL)
        self._set_crop_dimension_fields()
        self.crop_apply_btn.configure(state=tk.NORMAL)
        self._draw_crop_box()
        self._update_resolution_display()
        self.status("Apply the crop or cancel to keep the full image")

    def _apply_crop_dimensions(self, event=None):
        if self.crop_box is None:
            return
        left, top, right, bottom = self.crop_box
        width = self._normalize_crop_value(
            self.crop_width_var.get(), 1, self.base.width, right - left
        )
        height = self._normalize_crop_value(
            self.crop_height_var.get(), 1, self.base.height, bottom - top
        )
        left = self._normalize_crop_value(
            self.crop_x_var.get(), 0, self.base.width - width, left
        )
        top = self._normalize_crop_value(
            self.crop_y_var.get(), 0, self.base.height - height, top
        )
        self.crop_box = (left, top, left + width, top + height)
        self.crop_preview_size = (width, height)
        cx0, cy0 = self._to_canvas((left, top))
        cx1, cy1 = self._to_canvas((left + width, top + height))
        self.crop_canvas_box = (cx0, cy0, cx1, cy1)
        self.crop_width_spinbox.configure(to=self.base.width)
        self.crop_height_spinbox.configure(to=self.base.height)
        self.crop_x_spinbox.configure(to=self.base.width - width)
        self.crop_y_spinbox.configure(to=self.base.height - height)
        if self.crop_width_var.get() != str(width):
            self.crop_width_var.set(str(width))
        if self.crop_height_var.get() != str(height):
            self.crop_height_var.set(str(height))
        if self.crop_x_var.get() != str(left):
            self.crop_x_var.set(str(left))
        if self.crop_y_var.get() != str(top):
            self.crop_y_var.set(str(top))
        self._draw_crop_box()
        self._update_resolution_display()
        return "break" if event and event.keysym == "Return" else None

    @staticmethod
    def _normalize_crop_value(value, minimum, maximum, fallback):
        try:
            numeric_value = float(value)
        except ValueError:
            return fallback
        if not math.isfinite(numeric_value):
            return fallback
        return max(minimum, min(maximum, int(round(numeric_value))))

    def _update_crop_from_canvas_box(self):
        if self.crop_canvas_box is None:
            return
        cx0, cy0, cx1, cy1 = self.crop_canvas_box
        p0 = self._to_img(cx0, cy0)
        p1 = self._to_img(cx1, cy1)
        l, t, r, b = self._crop_bounds(p0, p1)
        if r - l < 1 or b - t < 1:
            return
        self.crop_box = (l, t, r, b)
        self.crop_preview_size = (r - l, b - t)
        self._set_crop_dimension_fields()

    def _set_crop_dimension_fields(self):
        if self.crop_box is None:
            width, height = self.base.size
            left = top = 0
        else:
            left, top, right, bottom = self.crop_box
            width, height = right - left, bottom - top
        self.crop_x_spinbox.configure(to=self.base.width - width)
        self.crop_y_spinbox.configure(to=self.base.height - height)
        self.crop_width_var.set(str(width))
        self.crop_height_var.set(str(height))
        self.crop_x_var.set(str(left))
        self.crop_y_var.set(str(top))

    def _draw_crop_box(self):
        self.canvas.delete("crop")
        if not self.crop_box:
            return
        if self.crop_canvas_box is not None:
            x0, y0, x1, y1 = self.crop_canvas_box
        else:
            l, t, r, b = self.crop_box
            x0, y0 = self._to_canvas((l, t))
            x1, y1 = self._to_canvas((r, b))
        self.canvas.create_rectangle(x0, y0, x1, y1, outline="black", width=3, tags="crop")
        self.canvas.create_rectangle(x0, y0, x1, y1, outline="white", dash=(5, 4), width=1, tags="crop")

    def cancel_crop(self, event=None):
        self.crop_box = None
        self.crop_canvas_box = None
        self.crop_preview_size = None
        self.canvas.delete("crop")
        self.crop_width_spinbox.configure(to=self.base.width)
        self.crop_height_spinbox.configure(to=self.base.height)
        self._set_crop_dimension_fields()
        self.crop_width_spinbox.configure(state=tk.DISABLED)
        self.crop_height_spinbox.configure(state=tk.DISABLED)
        self.crop_x_spinbox.configure(state=tk.DISABLED)
        self.crop_y_spinbox.configure(state=tk.DISABLED)
        self.crop_apply_btn.configure(state=tk.DISABLED)
        self._update_resolution_display()

    def _cancel_crop_and_exit(self):
        self.cancel_crop()
        if self.tool.get() == "crop":
            self.tool.set(self.crop_return_tool)

    def apply_crop(self, event=None):
        if not self.crop_box:
            return
        self.push_history()
        l, t, r, b = self.crop_box
        cropped = []
        for item in self.annotations:
            il, it, ir, ib = item["box"]
            nl, nt, nr, nb = max(il, l), max(it, t), min(ir, r), min(ib, b)
            if nr > nl and nb > nt:
                patch = item["layer"].crop((nl-il, nt-it, nr-il, nb-it))
                cropped.append({"box": (nl-l, nt-t, nr-l, nb-t), "layer": patch})
        self.annotations = cropped
        self.original = self.original.crop(self.crop_box)
        self._rebuild_from_annotations()
        self.cancel_crop()
        self.after_change()

    def rotate(self, clockwise):
        self.push_history()
        self.cancel_crop()
        method = Image.Transpose.ROTATE_270 if clockwise else Image.Transpose.ROTATE_90
        W, H = self.base.size
        transformed = []
        for item in self.annotations:
            l, t = item["box"][:2]
            full = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            full.alpha_composite(item["layer"], (l, t))
            full = full.transpose(method)
            bbox = full.getbbox()
            if bbox:
                transformed.append({"box": bbox, "layer": full.crop(bbox)})
        self.annotations = transformed
        self.original = self.original.transpose(method)
        self._rebuild_from_annotations()
        self.after_change()

    def push_history(self):
        self.undo_stack.append(self.base.copy())
        self.original_undo_stack.append(self.original.copy())
        self.annotation_undo_stack.append([{ "box": a["box"], "layer": a["layer"].copy() } for a in self.annotations])
        if len(self.undo_stack) > self.MAX_UNDO:
            self.undo_stack.pop(0)
            self.original_undo_stack.pop(0)
            self.annotation_undo_stack.pop(0)
        self.redo_stack.clear()
        self.original_redo_stack.clear()
        self.annotation_redo_stack.clear()

    def undo(self, event=None):
        if not self.undo_stack:
            return
        self.redo_stack.append(self.base)
        self.original_redo_stack.append(self.original)
        self.annotation_redo_stack.append([{ "box": a["box"], "layer": a["layer"].copy() } for a in self.annotations])
        self.base = self.undo_stack.pop()
        self.original = self.original_undo_stack.pop()
        self.annotations = self.annotation_undo_stack.pop()
        self.cancel_crop()
        self.after_change()

    def redo(self, event=None):
        if not self.redo_stack:
            return
        self.undo_stack.append(self.base)
        self.original_undo_stack.append(self.original)
        self.annotation_undo_stack.append([{ "box": a["box"], "layer": a["layer"].copy() } for a in self.annotations])
        self.base = self.redo_stack.pop()
        self.original = self.original_redo_stack.pop()
        self.annotations = self.annotation_redo_stack.pop()
        self.cancel_crop()
        self.after_change()

    # ------------------- clipboard sync / save / close --------------
    def after_change(self):
        self.refresh()
        self.more_menu.entryconfigure(1, state="normal" if self.undo_stack else "disabled")
        self.more_menu.entryconfigure(2, state="normal" if self.redo_stack else "disabled")
        if self.copy_job:
            self.win.after_cancel(self.copy_job)
        self.copy_job = self.win.after(150, self._copy_now)  # small debounce

    def _copy_now(self):
        self.copy_job = None
        try:
            copy_image_to_clipboard(self.base)
            # Clipboard copy is intentionally silent to keep the UI uncluttered.
        except Exception as exc:
            print(f"Clipboard copy failed: {exc!r}")
            self.status("Clipboard copy failed")

    def copy_to_clipboard(self, event=None):
        try:
            if self.copy_job:
                self.win.after_cancel(self.copy_job)
                self.copy_job = None
            copy_image_to_clipboard(self.base)
            # Clipboard copy is intentionally silent to keep the UI uncluttered.
        except Exception as exc:
            self.status("Clipboard copy failed")
            print(f"Clipboard copy failed: {exc!r}")
        return "break"

    def close_and_copy(self, event=None):
        self.copy_to_clipboard()
        self.close()
        return "break"

    def open_folder(self):
        try:
            os.startfile(os.path.dirname(os.path.abspath(self.path)))
        except Exception as exc:
            self.status("Could not open folder")
            print(f"Open folder failed: {exc!r}")

    def open_in_paint(self):
        try:
            self.save()
            subprocess.Popen(["mspaint.exe", self.path])
        except Exception as exc:
            self.status("Could not open Paint")
            print(f"Open in Paint failed: {exc!r}")

    def delete_image(self):
        if not messagebox.askyesno("Delete screenshot",
                                   "Permanently delete this screenshot file?", parent=self.win):
            return
        try:
            os.remove(self.path)
            self.status("Image file deleted")
        except Exception as exc:
            self.status("Delete failed")
            print(f"Delete image failed: {exc!r}")

    def save(self, event=None):
        """Overwrite the original screenshot file with the edited image."""
        try:
            self.base.convert("RGB").save(self.path)
            self.status(f"Saved {os.path.basename(self.path)}")
        except Exception as exc:
            print(f"Save failed: {exc!r}")
            self.status("Save failed")

    def close(self):
        self._hide_corner_grips()
        if self.zoom_animation_job:
            self.win.after_cancel(self.zoom_animation_job)
            self.zoom_animation_job = None
        if self.copy_job:  # don't lose a pending clipboard update
            self.win.after_cancel(self.copy_job)
            self._copy_now()
        self.win.destroy()


# ------------------------------ Windows OCR (F2) ----------------------------
async def _recognize(img):
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError(
            "No Windows OCR engine available. Add a language in "
            "Settings > Time & language > Language & region."
        )

    # Upscaling small captures helps accuracy, but stay under the engine's size limit
    limit = OcrEngine.max_image_dimension
    if max(img.width, img.height) * 2 <= limit:
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="PNG")

    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    writer.write_bytes(buf.getvalue())
    await writer.store_async()
    await writer.flush_async()
    writer.detach_stream()
    stream.seek(0)

    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    result = await engine.recognize_async(bitmap)
    return result.text


def ocr_region(left, top, width, height):
    try:
        img = grab_image(left, top, width, height)
        text = asyncio.run(_recognize(img)).strip()
    except Exception as exc:
        print(f"OCR failed: {exc!r}")
        notify("ScreenOCR error", str(exc)[:200])
        return

    if text:
        pyperclip.copy(text)
        print(f"Copied {len(text)} characters to clipboard:\n{text}\n")
        notify("Copied to clipboard", text[:120])
    else:
        print("No text found in the selected area.\n")
        notify("ScreenOCR", "No text found in the selected area.")


# ------------------------------ selection overlay ---------------------------
class Selector:
    """Full-screen dim overlay that follows the mouse while the hotkey is held."""

    def __init__(self, root):
        self.root = root
        self.win = None
        self.canvas = None
        self.rect = None
        self.start = None
        self.mode = None
        self.origin = (0, 0)

    @property
    def active(self):
        return self.win is not None

    def begin(self, mode, start):
        if self.active:
            return
        with mss.mss() as sct:
            m = sct.monitors[0]  # all monitors combined
        self.origin = (m["left"], m["top"])
        self.start = start
        self.mode = mode

        self.win = tk.Toplevel(self.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        try:
            self.win.attributes("-alpha", 0.25)
        except tk.TclError:
            pass
        self.win.configure(bg="black")
        self.win.geometry(f"{m['width']}x{m['height']}+{m['left']}+{m['top']}")
        self.canvas = tk.Canvas(self.win, bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.win.update_idletasks()
        self._make_click_through(passthrough=mode != "shot")

        color = "#00ff88" if mode == "ocr" else "#4da6ff"  # green = text, blue = screenshot
        sx, sy = self._to_canvas(*start)
        self.rect = self.canvas.create_rectangle(sx, sy, sx, sy, outline=color, width=2)
        self._tick()
        self.win.update_idletasks()

    def _make_click_through(self, passthrough=True):
        """Configure the overlay to optionally pass mouse input to the app below."""
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
            GWL_EXSTYLE = -20
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            # LAYERED | TOOLWINDOW | NOACTIVATE; TRANSPARENT makes mouse input pass through.
            style |= 0x00080000 | 0x00000080 | 0x08000000
            if passthrough:
                style |= 0x00000020
            else:
                style &= ~0x00000020
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        except Exception:
            pass

    def _to_canvas(self, x, y):
        return x - self.origin[0], y - self.origin[1]

    def _tick(self):
        if not self.active:
            return
        cx, cy = self._to_canvas(*cursor_pos())
        sx, sy = self._to_canvas(*self.start)
        self.canvas.coords(self.rect, sx, sy, cx, cy)
        self.root.after(15, self._tick)

    def finish(self, end):
        global last_shot_region
        if not self.active:
            return
        x1, y1 = self.start
        x2, y2 = end
        left, top = min(x1, x2), min(y1, y2)
        width, height = abs(x2 - x1), abs(y2 - y1)
        mode = self.mode
        if mode == "ocr":
            action = ocr_region
        else:
            def action(l, t, w, h):
                save_screenshot(l, t, w, h, preview=True)
        self.close()
        if width > 5 and height > 5:
            if mode == "shot":
                last_shot_region = (left, top, width, height)
            # short delay so the overlay is gone before we capture
            self.root.after(150, lambda: action(left, top, width, height))

    def close(self):
        if self.win:
            self.win.destroy()
        self.win = self.canvas = self.rect = self.start = self.mode = None


# ------------------------------- tray icon ----------------------------------
def make_icon_image(active):
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    bg = (79, 124, 255, 255) if active else (84, 90, 104, 255)
    d.rounded_rectangle((2, 2, 61, 61), radius=12, fill=bg)
    d.rectangle((14, 16, 50, 48), outline="white", width=4)
    for x, y in ((14, 16), (50, 16), (14, 48), (50, 48)):
        d.rectangle((x - 5, y - 5, x + 5, y + 5), fill="white")
    return img


def refresh_tray():
    """Update icon color, tooltip and menu labels to match the current state."""
    if icon is None:
        return
    active = (not all_paused) and (shot_enabled or ocr_enabled)
    icon.icon = make_icon_image(active)
    if all_paused:
        state = "all paused"
    else:
        state = (
            f"Screenshot {'on' if shot_enabled else 'off'}, "
            f"OCR {'on' if ocr_enabled else 'off'}"
        )
    icon.title = f"ScreenOCR - {state}"
    icon.update_menu()


def on_toggle_all(tray_icon, item):
    # Only flips the master switch: the individual F1/F2 switches keep their state,
    # so resuming brings back exactly what was on/off before.
    global all_paused
    all_paused = not all_paused
    refresh_tray()


def on_toggle_shot(tray_icon, item):
    global shot_enabled
    shot_enabled = not shot_enabled
    refresh_tray()


def on_toggle_ocr(tray_icon, item):
    global ocr_enabled
    ocr_enabled = not ocr_enabled
    refresh_tray()


def on_quit(tray_icon, item):
    events.put(("quit",))


# ------------------------------ single instance -----------------------------
_mutex_handle = None  # keep a reference so the mutex lives as long as the app


def ensure_single_instance():
    """Exit right away if another copy of ScreenOCR is already running."""
    global _mutex_handle
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    _mutex_handle = kernel32.CreateMutexW(None, False, "Local\\ScreenOCR_SingleInstance")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(
            0,
            "ScreenOCR is already running. Look for its icon in the system tray.",
            "ScreenOCR",
            0x40,  # information icon
        )
        sys.exit(1)


# ----------------------------------- main -----------------------------------
def main():
    global listener, icon, tk_root

    ensure_single_instance()

    root = tk.Tk()
    root.withdraw()
    tk_root = root
    selector = Selector(root)

    listener = keyboard.Listener(win32_event_filter=keyboard_filter)
    listener.start()

    menu = pystray.Menu(
        # default=True -> this runs when you left-click the tray icon
        pystray.MenuItem(
            lambda item: "Resume all" if all_paused else "Pause all",
            on_toggle_all,
            default=True,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            lambda item: "Pause Screenshot (F1, F3)" if shot_enabled else "Resume Screenshot (F1, F3)",
            on_toggle_shot,
            enabled=lambda item: not all_paused,
        ),
        pystray.MenuItem(
            lambda item: "Pause Screenshot OCR (F2)" if ocr_enabled else "Resume Screenshot OCR (F2)",
            on_toggle_ocr,
            enabled=lambda item: not all_paused,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )
    icon = pystray.Icon(
        "ScreenOCR", make_icon_image(True), "ScreenOCR - Screenshot on, OCR on", menu
    )
    icon.run_detached()

    def poll():
        try:
            while True:
                ev = events.get_nowait()
                kind = ev[0]
                if kind == "press":
                    selector.begin(ev[1], ev[2])
                elif kind == "release":
                    selector.finish(ev[1])
                elif kind == "cancel":
                    selector.close()
                elif kind == "repeat":
                    repeat_last_screenshot(root)
                elif kind == "quit":
                    selector.close()
                    listener.stop()
                    icon.stop()
                    root.quit()
                    return
        except queue.Empty:
            pass
        root.after(15, poll)

    print("ScreenOCR running (see tray icon). F1 = screenshot, F2 = copy text (hold, move mouse, release), F3 = repeat last screenshot area.")
    root.after(15, poll)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            listener.stop()
            icon.stop()
        except Exception:
            pass


if __name__ == "__main__":
    main()