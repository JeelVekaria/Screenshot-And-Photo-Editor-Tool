"""
ScreenOCR (Windows) - system tray app

Hold a key where you want the selection to START, move the mouse to where it should END,
then release the key. No mouse clicking needed.

Default shortcuts (remappable from the editor's three-dot menu):
    F1  ->  screenshot of the rectangle: saved as a PNG in SAVE_DIR AND copied to the clipboard.
            A preview pops up bottom-right (X or swipe right to dismiss, click to open the editor).
            The editor (pen, highlighter, shapes, crop, rotate) copies to the clipboard on every change.
    F2  ->  text in the rectangle is read with Windows' built-in OCR and copied to the clipboard
    F3  ->  instantly repeats the last screenshot (same position and size), saved + copied
            to the clipboard the same way. Just tap it, no holding. Paused with F1.
            A thin blue border flashes around the area for 0.2 s so you can see where it is.

While the key is held, Esc cancels the selection.
A paused feature's shortcut behaves normally in other apps.

Tray icon (bottom-right, maybe under the ^ arrow):
    left-click                 > Pause all / Resume all (resumes exactly the state you had before)
    right-click                > Pause/Resume Screenshot (F1), Pause/Resume Screenshot OCR (F2),
                                 Pause all / Resume all, Quit

Setup (one line):
    pip install pynput mss pillow pyperclip pystray pywin32 winrt-runtime winrt-Windows.Foundation winrt-Windows.Foundation.Collections winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging winrt-Windows.Storage.Streams

Configuration:
    Copy .env.example to .env and edit SCREENOCR_SAVE_DIR if needed.
    Without .env, screenshots are saved to the current user's Pictures folder.

Run:
    python screenshot_tool.py
"""

import asyncio
import ctypes
import io
import math
import os
import queue
import sys
import time
import tkinter as tk
from datetime import datetime

import mss
import pyperclip
import pystray
from PIL import Image, ImageDraw, ImageTk
from pynput import keyboard

from winrt.windows.graphics.imaging import BitmapDecoder
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

from image_editor import ImageEditor, ToolTip
from screenocr_common import (
    EDITOR_PREFERENCES,
    SAVE_DIR,
    SHORTCUTS,
    SHORTCUT_REMAP_STATE,
    copy_image_to_clipboard,
    shortcut_to_vk,
)

# Make coordinates match real pixels on scaled (HiDPI) displays
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

VK_ESCAPE = 0x1B
KEYDOWN_MSGS = (0x0100, 0x0104)  # WM_KEYDOWN, WM_SYSKEYDOWN
KEYUP_MSGS = (0x0101, 0x0105)    # WM_KEYUP, WM_SYSKEYUP

events = queue.Queue()
shot_enabled = True   # individual switch: screenshot and repeat
ocr_enabled = True    # individual switch: text OCR
all_paused = False    # master switch (tray left-click); individual switches are kept as-is
held_vk = None        # which hotkey is currently held, if any
repeat_down = False   # repeat shortcut is down (to ignore key auto-repeat)
last_shot_region = None  # (left, top, width, height) of the latest screenshot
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


# ---------------------------- keyboard hook ---------------------------------
def keyboard_filter(msg, data):
    """Handle global capture keys without triggering shortcuts in the foreground app."""
    global held_vk, repeat_down
    if SHORTCUT_REMAP_STATE["active"]:
        return True
    vk = data.vkCode
    hotkeys = {
        shortcut_to_vk(SHORTCUTS["capture_screenshot"]): "shot",
        shortcut_to_vk(SHORTCUTS["capture_ocr"]): "ocr",
    }
    repeat_vk = shortcut_to_vk(SHORTCUTS["repeat_screenshot"])

    if vk in hotkeys:
        if held_vk is not None and held_vk != vk:
            # the other hotkey is mid-selection: ignore this one completely
            listener.suppress_event()
        elif msg in KEYDOWN_MSGS:
            if held_vk == vk:  # auto-repeat of the held key
                listener.suppress_event()
            elif mode_enabled(hotkeys[vk]):
                held_vk = vk
                events.put(("press", hotkeys[vk], cursor_pos()))
                listener.suppress_event()
        elif msg in KEYUP_MSGS and held_vk == vk:
            held_vk = None
            events.put(("release", cursor_pos()))
            listener.suppress_event()
    elif vk == repeat_vk:
        if msg in KEYUP_MSGS:
            if repeat_down:
                repeat_down = False
                listener.suppress_event()
        elif msg in KEYDOWN_MSGS:
            if repeat_down or held_vk is not None:  # auto-repeat, or mid-selection
                listener.suppress_event()
            elif mode_enabled("shot"):
                repeat_down = True
                events.put(("repeat",))
                listener.suppress_event()
    elif vk == VK_ESCAPE and held_vk is not None and msg in KEYDOWN_MSGS:
        events.put(("cancel",))
    return True


# ------------------------------ screenshot ----------------------------------
def save_screenshot(left, top, width, height, preview=False, captured_image=None):
    """Capture, save to SAVE_DIR and copy to the clipboard.
    preview=True also shows the Snipping Tool-style popup."""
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
    """Re-take the previous screenshot area (same position and size)."""
    if last_shot_region is None:
        notify(
            "ScreenOCR",
            f"No previous screenshot area yet. Take one with "
            f"{SHORTCUTS['capture_screenshot']} first."
        )
        return
    flash_region(root, *last_shot_region)
    save_screenshot(*last_shot_region)


# --------------------- screenshot preview popup + editor (F1) ----------------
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
        self.timeout_id = None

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
        folder = tk.Canvas(
            header, width=22, height=22, bg=bg, highlightthickness=0,
            cursor="hand2"
        )
        folder.pack(side="right", padx=(0, 4))
        folder.create_polygon(
            3, 6, 9, 6, 11, 8, 19, 8, 19, 17, 3, 17,
            fill="#d9a441", outline="#f0c66c", width=1
        )
        folder.create_rectangle(
            3, 9, 19, 17, fill="#d9a441", outline="#f0c66c", width=1
        )
        folder.bind("<Button-1>", self.open_folder)
        folder.bind("<Enter>", lambda e: folder.configure(bg="#2a303c"))
        folder.bind("<Leave>", lambda e: folder.configure(bg=bg))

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
        timeout_ms = EDITOR_PREFERENCES["notification_duration_seconds"] * 1000
        self.timeout_id = self.win.after(timeout_ms, self._on_timeout)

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

    def _on_timeout(self):
        self.timeout_id = None
        self.dismiss()

    def open_folder(self, _event=None):
        try:
            os.startfile(os.path.dirname(os.path.abspath(self.path)))
        except OSError as exc:
            print(f"Could not open screenshot folder: {exc!r}")
        return "break"

    def _cancel_timeout(self):
        if self.timeout_id is not None:
            try:
                self.win.after_cancel(self.timeout_id)
            except tk.TclError:
                pass
            self.timeout_id = None

    # --- closing ---
    def dismiss(self):
        """Slide to the edge of this monitor, then close without entering another."""
        if self.closed:
            return
        self._cancel_timeout()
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
        self._cancel_timeout()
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
            lambda item: (
                f"Pause Screenshot ({SHORTCUTS['capture_screenshot']}, "
                f"{SHORTCUTS['repeat_screenshot']})"
                if shot_enabled else
                f"Resume Screenshot ({SHORTCUTS['capture_screenshot']}, "
                f"{SHORTCUTS['repeat_screenshot']})"
            ),
            on_toggle_shot,
            enabled=lambda item: not all_paused,
        ),
        pystray.MenuItem(
            lambda item: (
                f"Pause Screenshot OCR ({SHORTCUTS['capture_ocr']})"
                if ocr_enabled else
                f"Resume Screenshot OCR ({SHORTCUTS['capture_ocr']})"
            ),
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

    print(
        "ScreenOCR running (see tray icon). "
        f"{SHORTCUTS['capture_screenshot']} = screenshot, "
        f"{SHORTCUTS['capture_ocr']} = copy text (hold, move mouse, release), "
        f"{SHORTCUTS['repeat_screenshot']} = repeat last screenshot area."
    )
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
