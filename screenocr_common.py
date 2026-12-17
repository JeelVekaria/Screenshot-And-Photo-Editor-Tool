"""Shared configuration and utilities for the ScreenOCR application."""

import io
import json
import os
import sys
import time
from pathlib import Path

import win32clipboard
from PIL import Image


def _load_env_file():
    if getattr(sys, "frozen", False):
        env_file = Path(sys.executable).resolve().with_name(".env")
    else:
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

DEFAULT_SHORTCUTS = {
    "tool_pen": "P",
    "tool_highlighter": "H",
    "tool_line": "L",
    "tool_arrow": "A",
    "tool_rect": "R",
    "tool_ellipse": "O",
    "tool_text": "T",
    "tool_eraser": "E",
    "tool_crop": "X",
    "fit_image": "Q",
    "capture_screenshot": "F1",
    "capture_ocr": "F2",
    "repeat_screenshot": "F3",
}

DEFAULT_TOOLBAR_ORDER = (
    "pen",
    "highlighter",
    "line",
    "arrow",
    "rect",
    "ellipse",
    "text",
    "eraser",
    "crop",
)
DEFAULT_EDITOR_PREFERENCES = {
    "number_keys_adjust_stroke": True,
    "notification_duration_seconds": 3,
    "toolbar_order": list(DEFAULT_TOOLBAR_ORDER),
    "visible_toolbar_tools": list(DEFAULT_TOOLBAR_ORDER),
}


def _shortcut_settings_path():
    app_data = os.environ.get("LOCALAPPDATA")
    if app_data:
        root = Path(app_data)
    else:
        root = Path.home() / "AppData" / "Local"
    return root / "ScreenOCR" / "shortcuts.json"


def _editor_preferences_path():
    app_data = os.environ.get("LOCALAPPDATA")
    if app_data:
        root = Path(app_data)
    else:
        root = Path.home() / "AppData" / "Local"
    return root / "ScreenOCR" / "preferences.json"


def validate_shortcuts(shortcuts):
    if not isinstance(shortcuts, dict) or set(shortcuts) != set(DEFAULT_SHORTCUTS):
        raise ValueError("Shortcut settings must contain all supported actions.")

    normalized = {}
    for action, value in shortcuts.items():
        if not isinstance(value, str):
            raise ValueError(f"Shortcut for {action} must be a key name.")
        key = value.strip().upper()
        is_editor_shortcut = action.startswith("tool_") or action == "fit_image"
        is_letter = len(key) == 1 and "A" <= key <= "Z"
        is_function_key = (
            key.startswith("F")
            and key[1:].isdigit()
            and 1 <= int(key[1:]) <= 12
        )
        if not is_letter and not (not is_editor_shortcut and is_function_key):
            raise ValueError(
                f"Use a letter for editor shortcuts and a letter or F1-F12 for capture keys. Invalid key: {value}"
            )
        if is_editor_shortcut and key in {"B", "C"}:
            raise ValueError(f"{key} is reserved for an existing editor shortcut.")
        if not is_editor_shortcut and key in {"B", "C", "E"}:
            raise ValueError(f"{key} is reserved for an existing editor shortcut.")
        normalized[action] = key

    if len(set(normalized.values())) != len(normalized):
        raise ValueError("Each action must have a different shortcut key.")
    return normalized


def validate_editor_preferences(preferences):
    if (
        not isinstance(preferences, dict)
        or set(preferences) != set(DEFAULT_EDITOR_PREFERENCES)
    ):
        raise ValueError("Editor preferences must contain all supported settings.")

    number_keys = preferences["number_keys_adjust_stroke"]
    if not isinstance(number_keys, bool):
        raise ValueError("The number-key setting must be enabled or disabled.")

    duration = preferences["notification_duration_seconds"]
    if type(duration) is not int or not 1 <= duration <= 60:
        raise ValueError("Notification duration must be between 1 and 60 seconds.")

    order = preferences["toolbar_order"]
    if (
        not isinstance(order, list)
        or len(order) != len(DEFAULT_TOOLBAR_ORDER)
        or not all(isinstance(tool, str) for tool in order)
        or set(order) != set(DEFAULT_TOOLBAR_ORDER)
    ):
        raise ValueError("Toolbar order must contain each tool exactly once.")

    visible = preferences["visible_toolbar_tools"]
    if (
        not isinstance(visible, list)
        or not visible
        or not all(isinstance(tool, str) for tool in visible)
        or len(set(visible)) != len(visible)
        or not set(visible).issubset(DEFAULT_TOOLBAR_ORDER)
    ):
        raise ValueError("At least one valid toolbar tool must remain visible.")

    return {
        "number_keys_adjust_stroke": number_keys,
        "notification_duration_seconds": duration,
        "toolbar_order": list(order),
        "visible_toolbar_tools": list(visible),
    }


def shortcut_to_vk(shortcut):
    if len(shortcut) == 1:
        return ord(shortcut)
    return 0x70 + int(shortcut[1:]) - 1


def load_shortcuts():
    settings_path = _shortcut_settings_path()
    if not settings_path.is_file():
        return DEFAULT_SHORTCUTS.copy()
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read shortcut settings from {settings_path}: {exc}") from exc
    legacy_actions = set(DEFAULT_SHORTCUTS) - {"fit_image"}
    if isinstance(settings, dict) and set(settings) == legacy_actions:
        fit_shortcut = DEFAULT_SHORTCUTS["fit_image"]
        if all(isinstance(value, str) for value in settings.values()):
            used_shortcuts = {value.strip().upper() for value in settings.values()}
            if fit_shortcut in used_shortcuts:
                fit_shortcut = next(
                    key for key in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                    if key not in used_shortcuts and key not in {"B", "C"}
                )
        settings["fit_image"] = fit_shortcut
    try:
        return validate_shortcuts(settings)
    except ValueError as exc:
        raise RuntimeError(f"Invalid shortcut settings in {settings_path}: {exc}") from exc


def save_shortcuts(shortcuts):
    normalized = validate_shortcuts(shortcuts)
    settings_path = _shortcut_settings_path()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = settings_path.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(normalized, indent=2) + "\n", encoding="utf-8"
    )
    temporary_path.replace(settings_path)
    SHORTCUTS.update(normalized)


def load_editor_preferences():
    settings_path = _editor_preferences_path()
    if not settings_path.is_file():
        return {
            **DEFAULT_EDITOR_PREFERENCES,
            "toolbar_order": list(DEFAULT_TOOLBAR_ORDER),
            "visible_toolbar_tools": list(DEFAULT_TOOLBAR_ORDER),
        }
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Could not read editor preferences from {settings_path}: {exc}"
        ) from exc
    try:
        return validate_editor_preferences(settings)
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid editor preferences in {settings_path}: {exc}"
        ) from exc


def save_editor_preferences(preferences):
    normalized = validate_editor_preferences(preferences)
    settings_path = _editor_preferences_path()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = settings_path.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(normalized, indent=2) + "\n", encoding="utf-8"
    )
    temporary_path.replace(settings_path)
    EDITOR_PREFERENCES.clear()
    EDITOR_PREFERENCES.update(normalized)


SHORTCUTS = load_shortcuts()
SHORTCUT_REMAP_STATE = {"active": False}
EDITOR_PREFERENCES = load_editor_preferences()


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
