# Build the desktop app

Build on macOS for a Mac app, or Windows for a Windows app.
Set up the [Python source environment](GETTING_STARTED.md) first.
Run commands from the repository root.
On macOS, the Swift compiler and Apple developer tools must already be installed.

## Build on macOS

```sh
.venv/bin/python -m pip install -r requirements-build.txt
.venv/bin/python build_desktop.py --work-dir work/desktop-build --dist-dir dist/macos
```

The app is `dist/macos/QwikCap.app`.
Mac development builds use ad hoc signing and are not notarized.

## Build on Windows

Run these commands in PowerShell.

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.venv\Scripts\python.exe build_desktop.py --work-dir work\desktop-build --dist-dir dist\windows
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

A build only makes the downloads. There are no automated tests, so open each new app and try it before you share it.
The Mac build makes `QwikCap-Mac-arm64.dmg`.
The Windows build installs Tesseract, ships it inside the app (`--tesseract`), and makes `QwikCap-Windows-x64-Setup.exe` with [Inno Setup](https://jrsoftware.org/isinfo.php) (`packaging/windows-installer.iss`) plus a portable ZIP.

## Check the build limits

The builder preserves existing output. Choose a new `--dist-dir` for another build.
It does not install build tools or dependencies.
To ship OCR with a local Windows build, pass `--tesseract "C:\Program Files\Tesseract-OCR"`.
Mac builds are ad hoc signed and not notarized. Windows builds are unsigned.

Read [Testing](TESTING.md) for earlier results and recorded platform limits.
