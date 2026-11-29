# Build the desktop app

Build on macOS for a Mac app, or Windows for a Windows app.
Set up the [Python source environment](GETTING_STARTED.md) first.
Run commands from the repository root.
On macOS, the Swift compiler and Apple developer tools must already be installed.

## Build on macOS

```sh
.venv/bin/python -m pip install -r requirements-build.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python build_desktop.py --work-dir work/desktop-build --dist-dir dist/macos
.venv/bin/python verify_desktop_bundle.py dist/macos/QwikCap.app --output verification/bundle
.venv/bin/python tools/verify_custom_masks.py --bundle dist/macos/QwikCap.app --output verification/custom-masks-bundle
.venv/bin/python tools/verify_sih_clinic.py --bundle dist/macos/QwikCap.app --output verification/sih-clinic-bundle
.venv/bin/python tools/verify_pace_auto.py --bundle dist/macos/QwikCap.app --output verification/pace-auto-bundle
```

The app is `dist/macos/QwikCap.app`.
Mac development builds use ad hoc signing and are not notarized.

## Build on Windows

Run these commands in PowerShell.

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.venv\Scripts\python.exe -m unittest discover -s tests -v
.venv\Scripts\python.exe build_desktop.py --work-dir work\desktop-build --dist-dir dist\windows
.venv\Scripts\python.exe verify_desktop_bundle.py dist\windows\QwikCap --output verification\bundle
.venv\Scripts\python.exe tools\verify_custom_masks.py --bundle dist\windows\QwikCap --output verification\custom-masks-bundle
.venv\Scripts\python.exe tools\verify_sih_clinic.py --bundle dist\windows\QwikCap --output verification\sih-clinic-bundle
.venv\Scripts\python.exe tools\verify_pace_auto.py --bundle dist\windows\QwikCap --output verification\pace-auto-bundle
```

The executable is `dist\windows\QwikCap\QwikCap.exe`.
Keep its complete application folder, including `_internal` and the companion worker.

## Build on GitHub

`.github/workflows/desktop-build.yml` builds both apps on GitHub's machines.
Run it from the Actions tab (**Run workflow**) for a test build; the files appear under the run's artifacts.
Push a tag such as `v1.2.0-prototype` to publish them as a pre-release:

```sh
git tag v1.2.0-prototype
git push origin v1.2.0-prototype
```

Each build runs the tests and checks the packaged app with fictional forms.
The Mac build makes `QwikCap-Mac-arm64.dmg`.
The Windows build installs Tesseract, ships it inside the app (`--tesseract`), and makes `QwikCap-Windows-x64-Setup.exe` with [Inno Setup](https://jrsoftware.org/isinfo.php) (`packaging/windows-installer.iss`) plus a portable ZIP.

## Check the build limits

The builder preserves existing output. Choose a new `--dist-dir` for another build.
It does not install build tools or dependencies.
To ship OCR with a local Windows build, pass `--tesseract "C:\Program Files\Tesseract-OCR"`.
Mac builds are ad hoc signed and not notarized. Windows builds are unsigned.

Read [Testing](TESTING.md) for coverage and recorded platform limits.
The automated checks do not prove the complete mouse-driven workflow.
