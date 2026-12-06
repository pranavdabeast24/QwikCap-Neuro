"""Private temporary folders for camera images, removed even after a crash.

Camera photos, prepared pages and captured PDFs may show patient information. They are only
ever written into folders made here: owner-only (0700) folders in the user's own temporary
folder, holding owner-only (0600) files. On Windows the user's temporary folder
(``%LOCALAPPDATA%\\Temp``) is already limited to that account, and files are written in
binary mode. Each folder carries a marker with the id of the
process that made it. Folders are removed when the camera closes, again when the app exits,
and, if the app crashed, the next time QwikCap starts (``sweep_stale_private_dirs``).
"""
from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time

PREFIXES = ("qwikcap-camera-", "qwikcap-phone-", "qwikcap-capture-")
MARKER = ".qwikcap-owner"
UNMARKED_GRACE_SECONDS = 120
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)   # Windows: without it, os.open writes text and rewrites line endings
_made: set[Path] = set()
_lock = threading.Lock()


def _base() -> Path:
    return Path(tempfile.gettempdir()).resolve()


def make_private_dir(prefix: str) -> Path:
    if prefix not in PREFIXES:
        raise ValueError("Unknown private folder prefix.")
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=_base()))
    try:
        os.chmod(folder, 0o700)
        write_private_file(folder, MARKER, str(os.getpid()).encode("ascii"))
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    with _lock:
        _made.add(folder)
    return folder


def write_private_file(folder: Path | str, name: str, data: bytes) -> Path:
    if not name or name in (".", "..") or "/" in name or "\\" in name or os.sep in name or "\0" in name:
        raise ValueError("A private file needs a plain file name.")
    path = Path(folder) / name
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


def _is_ours(path: Path) -> bool:
    """A real directory directly inside the temporary folder, named with one of our prefixes."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode) or not path.name.startswith(PREFIXES):
        return False
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return False
    try:
        return path.parent.resolve() == _base()
    except OSError:
        return False


def remove_private_dir(path: Path | str | None) -> None:
    if path is None:
        return
    path = Path(path)
    with _lock:
        _made.discard(path)
    try:
        if _is_ours(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def _owner_running(path: Path) -> bool | None:
    """True or False from the marker; None when there is no readable marker."""
    marker = path / MARKER
    try:
        if not stat.S_ISREG(os.lstat(marker).st_mode):
            return None
        descriptor = os.open(marker, os.O_RDONLY | _NOFOLLOW | _BINARY)
        with os.fdopen(descriptor, "rb") as handle:
            pid = int(handle.read(32).decode("ascii").strip())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if pid == os.getpid():
        return True
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_process_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _windows_process_running(pid: int) -> bool:
    """Whether a Windows process id is still running. Unsure answers count as running."""
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() != 87   # ERROR_INVALID_PARAMETER: no such process
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259   # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return True


def sweep_stale_private_dirs() -> int:
    """Remove camera folders left behind by a QwikCap that is no longer running. Never raises."""
    removed = 0
    try:
        base = _base()
        entries = list(os.scandir(base))
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.name.startswith(PREFIXES):
                continue
            path = base / entry.name
            if not _is_ours(path):
                continue
            running = _owner_running(path)
            if running is None:
                stale = time.time() - os.lstat(path).st_mtime > UNMARKED_GRACE_SECONDS
            else:
                stale = not running
            if stale:
                shutil.rmtree(path, ignore_errors=True)
                removed += not path.exists()
        except Exception:
            continue
    return removed


def sweep_in_background() -> None:
    threading.Thread(target=sweep_stale_private_dirs, name="QwikCapSweep", daemon=True).start()


@atexit.register
def _remove_all():
    with _lock:
        folders = list(_made)
        _made.clear()
    for folder in folders:
        try:
            if _is_ours(folder):
                shutil.rmtree(folder, ignore_errors=True)
        except Exception:
            pass
