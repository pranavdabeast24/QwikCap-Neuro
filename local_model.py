"""Runs the optional handwriting model on this computer.

The desktop app starts llama.cpp's ``llama-server`` with the Qwen3-VL model when both are installed
(see tools/setup-handwriting-*). It listens only on this computer (127.0.0.1), on a random port, with
a random key, and stops with the app. Without it QwikCap works as before, with its first reading only.
"""
from __future__ import annotations

import atexit
import base64
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

MODEL = "Qwen3VL-4B-Instruct-Q8_0.gguf"
PROJECTOR = "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
URL, KEY = "QWIKCAP_MODEL_URL", "QWIKCAP_MODEL_KEY"   # how the reading process finds the running model
START_SECONDS = 120
READ_SECONDS = 30
SYSTEM = ("You transcribe handwriting from cropped pictures of clinic forms. Printed text is the question. "
          "Reply with only the handwriting asked for, copied exactly as written. If there is no handwriting there, "
          "reply BLANK. Never guess, correct or explain.")
_local = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never through a network proxy
_process: subprocess.Popen | None = None
_lock = threading.Lock()


def folder() -> Path:
    import redcap_setup
    return redcap_setup.settings_dir().parent / "handwriting"


def _server() -> Path | None:
    name = "llama-server.exe" if os.name == "nt" else "llama-server"
    return next(iter(sorted((folder() / "engine").rglob(name))), None)


def installed() -> bool:
    return bool(_server()) and all((folder() / name).is_file() for name in (MODEL, PROJECTOR))


def _call(path: str, body: dict | None, timeout: float) -> dict:
    request = urllib.request.Request(os.environ[URL] + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + os.environ.get(KEY, "")})
    with _local.open(request, timeout=timeout) as response:
        return json.loads(response.read(1_000_000))


def _stop_left_over() -> None:
    """Stop a model server that an earlier QwikCap left running after a crash."""
    note = folder() / "server.pid"
    try:
        number = int(note.read_text())
        note.unlink()
        if os.name == "nt":
            listing = subprocess.run(["tasklist", "/FI", f"PID eq {number}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                     timeout=10, creationflags=subprocess.CREATE_NO_WINDOW).stdout
        else:
            listing = subprocess.run(["ps", "-p", str(number), "-o", "command="], capture_output=True, text=True, timeout=10).stdout
        if "llama-server" in listing and (os.name == "nt" or MODEL in listing):   # never another program's server
            os.kill(number, 15)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def start() -> bool:
    """Start the model and wait until it answers. Run off the main thread; never raises."""
    global _process
    with _lock:
        try:
            if _process is not None and _process.poll() is None:
                return True
            if not installed():
                return False
            _stop_left_over()
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            key, server = secrets.token_urlsafe(24), _server()
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            _process = subprocess.Popen(
                [str(server), "-m", str(folder() / MODEL), "--mmproj", str(folder() / PROJECTOR), "--host", "127.0.0.1",
                 "--port", str(port), "-ngl", "99", "-c", "16384", "-np", "4", "--no-webui"],
                cwd=server.parent, env={**os.environ, "LLAMA_API_KEY": key}, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
            atexit.register(stop)
            (folder() / "server.pid").write_text(str(_process.pid))
            os.environ[KEY], address = key, f"http://127.0.0.1:{port}"
            until = time.monotonic() + START_SECONDS
            while time.monotonic() < until and _process.poll() is None:
                try:
                    with _local.open(address + "/health", timeout=2) as response:
                        if response.status == 200:
                            os.environ[URL] = address   # reading processes started from now on use it
                            return True
                except (OSError, urllib.error.URLError):
                    pass
                time.sleep(.3)
        except (OSError, subprocess.SubprocessError):
            pass
        stop()
        return False


def stop() -> None:
    global _process
    os.environ.pop(URL, None)
    process, _process = _process, None
    if process is None:
        return
    try:
        process.terminate()
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
    except OSError:
        pass
    try:
        (folder() / "server.pid").unlink(missing_ok=True)
    except OSError:
        pass


def available() -> bool:
    return bool(os.environ.get(URL))


def read(picture, ask: str) -> str:
    """The model's reading of one picture, or "" when it cannot answer. Never raises."""
    try:
        buffer = io.BytesIO()
        picture.convert("RGB").save(buffer, "PNG")
        image = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
        answer = _call("/v1/chat/completions", {"temperature": 0, "max_tokens": 160, "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}}, {"type": "text", "text": ask}]},
        ]}, READ_SECONDS)
        choice = answer["choices"][0]
        return str(choice["message"]["content"]).strip() if choice.get("finish_reason") == "stop" else ""
    except (OSError, ValueError, KeyError, IndexError, TypeError, urllib.error.URLError):
        return ""
