# Open QwikCap on Windows

Use a 64-bit Windows 10 or 11 computer.

## Install

1. Download `QwikCap-Windows-x64-Setup.exe` from the [latest release](https://github.com/pranavdabeast24/QwikCap-Neuro/releases).
2. Double-click it. It installs for your account only, so no administrator rights are needed.
3. If Windows shows "Windows protected your PC", click **More info**, then **Run anyway**.
   The installer is not yet signed, so an institution may require IT approval.
4. Open QwikCap from the Start menu.

To uninstall, use **Settings › Apps**. Your REDCap setup and correction log stay in `%LOCALAPPDATA%\QwikCap`.

## Portable copy

`QwikCap-Windows-x64.zip` runs without installing.
Right-click it, choose **Extract All**, open the `QwikCap` folder and double-click `QwikCap.exe`.
Keep the whole folder together; the app needs the `_internal` folder beside it.

## Scanned forms

The Windows app includes [Tesseract OCR](https://github.com/tesseract-ocr/tesseract) (Apache License 2.0) for reading scanned pages.
You do not need to install it separately.
To use a different Tesseract, set `FORMBRIDGE_TESSERACT` to the full path of its `tesseract.exe`.

## Document camera

Plug a USB document camera into the computer, then choose **Capture from camera**.
It needs no driver. QwikCap offers only cameras on a USB cable, and picks a document camera first.

If the camera does not open, close other apps that use it (Teams, Zoom, the Camera app), and turn on
**Settings › Privacy & security › Camera › Let desktop apps access your camera**.
See [Capture forms from a camera](CAMERA_CAPTURE.md) for the patient-by-patient steps.

## If the app does not open

If device policy blocks the app, ask your IT team.
If Excel has an export open, close it before replacing that file.

Read [developer setup](GETTING_STARTED.md) to run the source and [Build the app](BUILDING.md) to package it.
