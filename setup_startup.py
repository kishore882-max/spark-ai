"""Install, check, or remove silent Windows boot auto-start for Agent K Voice Assistant."""

from __future__ import annotations

import argparse
from pathlib import Path
import winreg

PROJECT_DIR = Path(__file__).resolve().parent
PYTHONW_EXE = PROJECT_DIR / "venv" / "Scripts" / "pythonw.exe"
STARTUP_SCRIPT = PROJECT_DIR / "startup_agent_k.pyw"
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "AgentKVoiceAssistant"


def build_command() -> str:
    pyw = PYTHONW_EXE if PYTHONW_EXE.is_file() else Path("pythonw.exe")
    return f'"{pyw}" "{STARTUP_SCRIPT}"'


def install_startup() -> str:
    cmd = build_command()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, cmd)
    return cmd


def uninstall_startup() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
        return True
    except FileNotFoundError:
        return False


def get_startup_status() -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, VALUE_NAME)
            return str(val)
    except FileNotFoundError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure Agent K silent Windows Startup.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--install", action="store_true", help="Enable boot auto-start (default)")
    group.add_argument("--uninstall", action="store_true", help="Remove boot auto-start")
    group.add_argument("--status", action="store_true", help="Inspect current Windows Startup status")
    args = parser.parse_args()

    if args.uninstall:
        removed = uninstall_startup()
        print("Removed Agent K Windows Startup entry." if removed else "No startup entry found.")
        return 0
    if args.status:
        current = get_startup_status()
        print(f"Installed: {current}" if current else "Not installed.")
        return 0

    cmd = install_startup()
    print(f"Installed silent Windows Startup: {cmd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
