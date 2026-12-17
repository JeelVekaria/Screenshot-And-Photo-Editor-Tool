"""Shared configuration and utilities for the ScreenOCR application."""

import io
import os
import time
from pathlib import Path

import win32clipboard
from PIL import Image


def _load_env_file():
    env_file = Path(__file__).with_name(".env")
    if not env_file.is_file():
        return
    with env_file.open(encoding="utf-8") as settings:
        for line_number, line in enumerate(settings, start=1):
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            key, separator, value = entry.partition("=")
            key = key.strip()
            if not separator or not key:
                raise ValueError(f"Invalid setting in {env_file} on line {line_number}")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key, os.path.expandvars(value))


_load_env_file()
_DEFAULT_SAVE_DIR = Path.home() / "Pictures" / "Screenshots_ScreenOCR"
SAVE_DIR = os.path.expandvars(
    os.environ.get("SCREENOCR_SAVE_DIR") or str(_DEFAULT_SAVE_DIR)
)
SHOW_STROKE_OVERLAY = False


def hex_to_rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def copy_image_to_clipboard(img):
    """Put a PIL image on the Windows clipboard as a DIB."""
    out = io.BytesIO()
    img.convert("RGB").save(out, "BMP")
    dib = out.getvalue()[14:]

    for _ in range(10):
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
