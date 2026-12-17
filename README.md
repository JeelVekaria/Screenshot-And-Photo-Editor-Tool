# Screenshot + Photo Editor Tool

A Windows system-tray app for taking screenshots, reading text from the screen, and annotating images. 

Use of Copilot was involved before pushing out commits.

## Motivation

I wanted a screenshotting tool that's more personalized and customizable. Windows' built-in screenshot tool (Win + Shift + S) is simple but lacks several useful features, often requiring external tools to fill the gaps. My screenshot tool addresses these limitations by introducing features such as:
- Adding text on screenshot
- Extracting text from screenshot
- Rotating screenshots
- Cropping to specific dimensions
- Pin windows on top
- Borderless window
- Recapture screenshot from same position as previous screenshot
- Single key activation, F1 (can remap to other keys)
- Remap shortcuts and activation keys
- Minimal delay between key activation and screenshot taking place
- Display screenshot resolution
- Very customizable, can show/hide tools & remap keys

## Video demos

### Screen capture and annotation (F1 key)

Select an area of the screen, capture it, and open the editor to annotate the image. 

https://github.com/user-attachments/assets/ec6fffd2-a8b3-467d-9236-36c23aca9f80

### Capture text with OCR (F2 key)

Select text on screen and copy the text recognized by Windows OCR. This does NOT save a screenshot, it simply copies the selected text to clipboard.

https://github.com/user-attachments/assets/28c6539e-81ff-4a36-8bae-65755d7b85e7

### Repeat a capture (F3 key)

Take the previous screenshot again at the same screen location and size from the last F1 key.

https://github.com/user-attachments/assets/c0b7db11-7833-4092-b5c6-abddd8c3e942

## Quick start

1. Install Python on Windows.
2. Open PowerShell in this project folder and install the dependencies:

   ```powershell
   python -m pip install pynput mss pillow pyperclip pystray pywin32 winrt-runtime winrt-Windows.Foundation winrt-Windows.Foundation.Collections winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging winrt-Windows.Storage.Streams
   ```

3. Optional: copy `.env.example` to `.env` and edit `SCREENOCR_SAVE_DIR` to choose where screenshots are saved. Without `.env`, screenshots go to your `Pictures\Screenshots_ScreenOCR` folder.

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

4. Start the app:

   ```powershell
   python screenshot_tool.py
   ```

The app runs in the system tray.

## Build a Windows executable

After installing the application dependencies above, install PyInstaller and run the build script from PowerShell:

```powershell
python -m pip install pyinstaller
.\build_exe.ps1
```

The executable is created at `dist\ScreenOCR.exe`. Run it directly; it does not require Python to be installed on the target computer. The build also copies `.env.example` beside the executable. To customize the screenshot save folder, copy it to `dist\.env` and edit `SCREENOCR_SAVE_DIR`. The build does not package your local `.env`.

## Use it

These are the default global shortcuts; change them from the editor's three-dot menu with **Remap Shortcut Keys**.

- **F1:** Hold, drag across the screen, then release to capture the selected area. The screenshot is saved and copied to the clipboard. A preview appears for 3 seconds by default; click it to edit or use its folder icon to open the save location.
- **F2:** Hold, drag across text, then release to recognize it with Windows OCR and copy the result.
- **F3:** Repeat the last F1 capture area.
- **Escape:** Cancel a selection while holding F1 or F2.

Click the screenshot preview to open the editor. Edits are copied to the clipboard automatically.

## Editor tools

Select a tool from the toolbar or press its shortcut (upper- and lowercase work):

- **Pen (P):** Draw freehand with the selected color and stroke size.
- **Highlighter (H):** Draw translucent, broad strokes.
- **Line (L):** Draw a straight line between two points.
- **Arrow (A):** Draw an arrow pointing toward the end of the drag.
- **Rectangle (R):** Draw a rectangle.
- **Ellipse (O):** Draw an ellipse.
- **Text (T):** Click the image and type. Set font size, text color, and optional background in the Text panel. Drag the text to reposition it.
- **Eraser (E):** Erase annotations back to the original screenshot. Hold **Shift+E** to remove entire annotations touched by the cursor; the Eraser button turns red while held.
- **Crop (X):** Start with the full image selected, then drag to select a crop area. Set its Width, Height, X, and Y in the Crop panel. Middle-mouse drag moves the image beneath the fixed crop border; zooming out stops before the image can leave the crop area. Click **Apply** to crop or **Cancel** to keep the full image.

Press **Q** to center the image and fit it inside the editor window. This shortcut can be remapped from **Remap Shortcut Keys** and does not add a toolbar button.

Choose stroke colors from the toolbar swatches or the **+** button. The stroke-color controls are hidden while Eraser is selected; the size slider remains available for eraser width. Adjust stroke size with the slider or (when enabled) number keys **1–9**. Use **Shift + Scroll** to change text size while editing text, or stroke size otherwise.

The three-dot menu includes Save, Undo, Redo, Rotate, Open Folder, Open in Paint, and **Remap Shortcut Keys**. This dialog lets you remap shortcuts, enable or disable number-key stroke sizing, set the notification preview duration (1–60 seconds), and choose which tool icons appear on the toolbar and their order. A hidden tool's shortcut is disabled. Settings are saved locally for future launches. Global capture shortcuts are intercepted system-wide. Use **Ctrl+Z** to undo and **Ctrl+Y** to redo.

The remapping dialog covers editor tools, the Fit image action, and the global screenshot, OCR, and repeat actions. Editor shortcuts accept letters; global shortcuts accept letters or F1–F12. Keys must be unique. **Reset defaults** restores the default shortcuts and preferences.

## Screenshots

### Editor

The main editor window after opening a screenshot:

![ScreenOCR editor window](./docs/window.png)

Example of a screenshot annotated with drawing tools:

![Annotated screenshot in the editor](./docs/window_edited.png)

### Toolbar and menus

The toolbar icons correspond to the drawing, shape, text, eraser, and crop tools:

![ScreenOCR toolbar tools](./docs/toolbar.png)

The three-dot menu contains file, editing, and shortcut settings:

![Editor menu options](./docs/menu_options.png)

### Shortcut settings

The shortcut remapping dialog also includes number-key sizing, notification duration, and toolbar visibility and ordering. This screenshot predates the Fit image shortcut entry, which is available in the current dialog.

![Shortcut remapping and preferences dialog](./docs/remap_keys.png)

### Editing examples

Crop selection before applying:

![Image with crop selection](./docs/cropping_before.png)

Result after applying the crop:

![Image after cropping](./docs/cropping_after.png)

Example of adding text to an image:

![Text tool editing an image](./docs/adding_text.png)

### Pinned screenshots

Multiple borderless, always-on-top editor windows can be kept visible while working in another application:

![Multiple pinned screenshots above another application](./docs/pinned_screenshots.png)

## Tray controls

Click the tray icon to pause or resume all features. Right-click it for individual Screenshot and OCR controls or to quit the app.
