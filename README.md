# ScreenOCR Screenshot Tool

A Windows system-tray app for taking screenshots, reading text from the screen, and annotating images.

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

Choose stroke colors from the toolbar swatches or the **+** button. The stroke-color controls are hidden while Eraser is selected; the size slider remains available for eraser width. Adjust stroke size with the slider or (when enabled) number keys **1–9**. Use **Shift + Scroll** to change text size while editing text, or stroke size otherwise.

The three-dot menu includes Save, Undo, Redo, Rotate, Open Folder, Open in Paint, and **Remap Shortcut Keys**. This dialog lets you remap shortcuts, enable or disable number-key stroke sizing, set the notification preview duration (1–60 seconds), and choose which tool icons appear on the toolbar and their order. A hidden tool's shortcut is disabled. Settings are saved locally for future launches. Global capture shortcuts are intercepted system-wide. Use **Ctrl+Z** to undo and **Ctrl+Y** to redo.

The remapping dialog covers editor tools and the global screenshot, OCR, and repeat actions. Tool shortcuts accept letters; global shortcuts accept letters or F1–F12. Keys must be unique. **Reset defaults** restores the default shortcuts and preferences.

## Screenshots



## Video



## Tray controls

Click the tray icon to pause or resume all features. Right-click it for individual Screenshot and OCR controls or to quit the app.
