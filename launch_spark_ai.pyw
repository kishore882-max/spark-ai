"""Standalone zero-IDE Windows Desktop Launcher for Spark AI."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

PROJECT_DIR = Path(__file__).resolve().parent
APP_URL = "http://127.0.0.1:5000"
LOG_PATH = PROJECT_DIR / "spark_server.log"
PROFILE_DIR = PROJECT_DIR / ".spark_app_profile"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def is_server_ready(timeout: float = 0.6) -> bool:
    """Return True if the Spark AI Flask server is responding on port 5000."""
    try:
        with urllib.request.urlopen(APP_URL, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def find_browser_executable() -> str | None:
    """Locate Chrome or Edge executable on Windows for dedicated --app window mode."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path

    for name in ("chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def start_backend_server() -> tuple[subprocess.Popen, object]:
    """Start app.py silently in the background with debug/reloader disabled."""
    python_exe = Path(sys.executable)
    pythonw_exe = python_exe.with_name("pythonw.exe")
    runner = str(pythonw_exe if pythonw_exe.is_file() else python_exe)

    env = os.environ.copy()
    env["SPARK_NO_DEBUG"] = "1"
    env["PYTHONUTF8"] = "1"

    log_handle = open(LOG_PATH, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [runner, str(PROJECT_DIR / "app.py")],
        cwd=str(PROJECT_DIR),
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )
    return proc, log_handle


def wait_for_server(proc: subprocess.Popen | None, max_wait: float = 15.0) -> bool:
    """Poll http://127.0.0.1:5000 until ready or timeout."""
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        if is_server_ready():
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.15)
    return False


def stop_backend_server(proc: subprocess.Popen | None, log_handle: object | None) -> None:
    """Cleanly terminate the background server spawned by this launcher."""
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    creationflags=CREATE_NO_WINDOW,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except Exception:
                pass
    if log_handle is not None:
        try:
            log_handle.close()
        except Exception:
            pass


def main() -> int:
    server_proc: subprocess.Popen | None = None
    log_handle = None

    try:
        if not is_server_ready():
            server_proc, log_handle = start_backend_server()
            if not wait_for_server(server_proc, max_wait=15.0):
                return 1

        browser = find_browser_executable()
        if browser:
            PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            browser_proc = subprocess.Popen(
                [
                    browser,
                    f"--app={APP_URL}",
                    f"--user-data-dir={PROFILE_DIR}",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
                cwd=str(PROJECT_DIR),
            )
            browser_proc.wait()
        else:
            import webbrowser
            webbrowser.open(APP_URL)
            if server_proc is not None:
                server_proc.wait()
        return 0
    finally:
        stop_backend_server(server_proc, log_handle)


if __name__ == "__main__":
    raise SystemExit(main())
