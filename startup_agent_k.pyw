"""Zero-window background launcher for Agent K's silent Hey Agent K daemon."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
import traceback

PROJECT_DIR = Path(__file__).resolve().parent
VOICE_SCRIPT = PROJECT_DIR / "desktop_voice_assistant.py"
VOICE_LOG_PATH = PROJECT_DIR / "voice_debug.log"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _log(msg: str, exc: BaseException | None = None) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(VOICE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [startup_agent_k] {msg}\n")
            if exc is not None:
                f.write(traceback.format_exc() + "\n")
    except Exception:
        pass


def find_pythonw() -> str:
    """Locate venv pythonw.exe (or fallback system pythonw.exe) for silent execution."""
    venv_pyw = PROJECT_DIR / "venv" / "Scripts" / "pythonw.exe"
    if venv_pyw.is_file():
        return str(venv_pyw)
    cur_pyw = Path(sys.executable).with_name("pythonw.exe")
    if cur_pyw.is_file():
        return str(cur_pyw)
    return sys.executable


def main() -> int:
    try:
        if not VOICE_SCRIPT.is_file():
            _log(f"Missing voice assistant script: {VOICE_SCRIPT}")
            return 1

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        runner = find_pythonw()
        subprocess.Popen(
            [runner, str(VOICE_SCRIPT)],
            cwd=str(PROJECT_DIR),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        _log(f"Spawned desktop_voice_assistant.py via {runner}")
        return 0
    except Exception as exc:
        _log("Failed to launch desktop_voice_assistant.py", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
