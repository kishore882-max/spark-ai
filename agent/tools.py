"""Windows, File, Terminal, App Launcher, and Web Scraper tools for Agent K."""

from __future__ import annotations

import base64
from concurrent.futures import Future
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
from typing import Any, Literal
import urllib.parse

from bs4 import BeautifulSoup
from geopy.geocoders import Nominatim
from langchain_core.tools import tool
from pydantic import BaseModel, Field
import requests

from agent.ecosystem_tools import (
    adb_bridge,
    code_project_manager,
    doc_studio,
    scheduler_tool,
    screen_vision,
)
from agent.live import (
    AgentStoppedError,
    check_cancelled,
    emit_action_log,
    get_current_thread_id,
    get_execution_mode,
    publish_live_frame,
    register_browser_hooks,
    set_active_surface,
    wait_if_paused_for_control,
)
from agent.memory import BASE_DIR, get_all_user_preferences, set_user_preference
from agent.safety import is_blocked_command, resolve_safe_path

APP_ALIASES: dict[str, list[str]] = {
    "vscode": ["code"],
    "vs code": ["code"],
    "code": ["code"],
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "chrome",
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "msedge",
    ],
    "terminal": ["wt.exe", "powershell.exe"],
    "powershell": ["powershell.exe"],
    "cmd": ["cmd.exe"],
    "explorer": ["explorer.exe"],
    "file explorer": ["explorer.exe"],
    "calculator": ["calc.exe"],
    "calc": ["calc.exe"],
    "notepad": ["notepad.exe"],
    "paint": ["mspaint.exe"],
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}


@tool
def run_terminal(command: str, timeout: int = 30) -> str:
    """Execute a safe Windows PowerShell command inside the workspace and capture output.

    Args:
        command: PowerShell command to execute.
        timeout: Maximum execution time in seconds (1 to 60).
    """
    blocked_reason = is_blocked_command(command)
    if blocked_reason:
        return f"Refused: {blocked_reason}"

    safe_timeout = max(1, min(int(timeout or 30), 60))
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=safe_timeout,
        )
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        combined = []
        combined.append(f"Exit code: {result.returncode}")
        if stdout:
            combined.append(f"STDOUT:\n{stdout[:5000]}")
        if stderr:
            combined.append(f"STDERR:\n{stderr[:2000]}")
        return "\n".join(combined)
    except subprocess.TimeoutExpired:
        return f"Command timed out after {safe_timeout} seconds."
    except Exception as exc:
        return f"Failed to execute command: {exc}"


@tool
def file_manager(
    action: Literal["list", "read", "search", "write", "mkdir", "delete", "move"],
    path: str = ".",
    content: str = "",
    query: str = "",
) -> str:
    """Manage files and folders safely on Windows (list, read, search, write, mkdir, delete, move).

    Args:
        action: Operation to perform ('list', 'read', 'search', 'write', 'mkdir', 'delete', 'move').
        path: File or folder path (relative to workspace or inside Desktop/Documents/Downloads).
        content: Text content for 'write', or destination path for 'move'.
        query: Filename or text substring to search for when action='search'.
    """
    act = (action or "list").strip().lower()
    allow_protected_read = act in ("list", "search")

    try:
        target = resolve_safe_path(path, allow_protected=allow_protected_read)
    except PermissionError as err:
        return str(err)

    try:
        if act == "list":
            if not target.exists():
                return f"Path not found: {target}"
            if target.is_file():
                return f"File: {target.name} ({target.stat().st_size} bytes)"
            entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            lines = []
            for entry in entries[:100]:
                kind = "[DIR]" if entry.is_dir() else f"[{entry.stat().st_size} B]"
                lines.append(f"{kind} {entry.name}")
            return "\n".join(lines) if lines else "(Empty folder)"

        if act == "read":
            if not target.is_file():
                return f"File not found: {target}"
            text = target.read_text(encoding="utf-8", errors="replace")
            if len(text) > 8000:
                return text[:8000] + "\n... [truncated]"
            return text

        if act == "search":
            if not target.exists():
                return f"Search root not found: {target}"
            needle = (query or "").strip().lower()
            if not needle:
                return "Please provide a search query."
            matches: list[str] = []
            for root_dir, dirnames, filenames in os.walk(target):
                dirnames[:] = [d for d in dirnames if d not in {"venv", ".venv", ".git", "__pycache__", ".spark_app_profile"}]
                for fname in filenames:
                    fpath = Path(root_dir) / fname
                    if needle in fname.lower():
                        matches.append(str(fpath))
                    if len(matches) >= 30:
                        break
                if len(matches) >= 30:
                    break
            return "\n".join(matches) if matches else f"No files matching '{query}' found."

        if act == "mkdir":
            target.mkdir(parents=True, exist_ok=True)
            return f"Folder created: {target}"

        if act == "write":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Successfully wrote {len(content)} characters to {target}"

        if act == "delete":
            if not target.exists():
                return f"Path does not exist: {target}"
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            return f"Deleted: {target}"

        if act == "move":
            if not target.exists():
                return f"Source path not found: {target}"
            dest = resolve_safe_path(content, allow_protected=False)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(target), str(dest))
            return f"Moved {target} -> {dest}"

        return f"Unsupported file action: {action}"
    except Exception as exc:
        return f"File operation error: {exc}"


@tool
def app_launcher(target: str) -> str:
    """Launch a Windows desktop application (e.g., vscode, chrome, terminal, explorer, calculator, notepad) or open an http/https URL.

    Args:
        target: Application name or URL to open.
    """
    cleaned = (target or "").strip()
    if not cleaned:
        return "Please specify an application name or URL."

    if cleaned.lower().startswith(("http://", "https://")):
        set_active_surface("desktop")
        emit_action_log("app_launcher", f"Opening URL in default browser: {cleaned}")
        try:
            os.startfile(cleaned)
            return f"Opened URL in default browser: {cleaned}"
        except Exception as exc:
            return f"Could not open URL: {exc}"

    key = cleaned.lower()
    candidates = APP_ALIASES.get(key)
    if not candidates:
        return (
            f"Unknown app '{cleaned}'. Supported apps: "
            + ", ".join(sorted(APP_ALIASES.keys()))
        )

    for candidate in candidates:
        exe = candidate if os.path.isabs(candidate) and os.path.isfile(candidate) else shutil.which(candidate)
        if exe:
            set_active_surface("browser" if key == "chrome" else "desktop", window_hint=cleaned)
            emit_action_log("app_launcher", f"Launching desktop app: {cleaned}")
            try:
                subprocess.Popen([exe], shell=False)
                return f"Launched {cleaned} ({exe})."
            except Exception as exc:
                return f"Failed to launch {cleaned}: {exc}"

    return f"Could not find executable for '{cleaned}' on this PC."


@tool
def web_scraper(query_or_url: str, mode: Literal["search", "url"] = "search") -> str:
    """Search the web or fetch and parse a webpage's text content using BeautifulSoup4.

    Args:
        query_or_url: Search query or full http/https URL.
        mode: 'search' to search DuckDuckGo, or 'url' to fetch and parse a specific webpage.
    """
    raw = (query_or_url or "").strip()
    if not raw:
        return "Please provide a search query or URL."

    is_url = mode == "url" or raw.lower().startswith(("http://", "https://"))
    try:
        if is_url:
            resp = requests.get(raw, headers=HEADERS, timeout=12)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            for tag in soup(["script", "style", "noscript", "svg"]):
                tag.decompose()
            title = (soup.title.string or "").strip() if soup.title and soup.title.string else raw
            paragraphs = [
                " ".join(el.get_text(" ", strip=True).split())
                for el in soup.find_all(["h1", "h2", "h3", "p", "li"])
            ]
            body_text = "\n".join(p for p in paragraphs if len(p) > 20)[:4500]
            return f"Page Title: {title}\nURL: {raw}\n\n{body_text}"

        search_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(raw)}"
        resp = requests.get(search_url, headers=HEADERS, timeout=12)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        results: list[str] = []
        for item in soup.select(".result")[:5]:
            title_el = item.select_one(".result__a")
            snippet_el = item.select_one(".result__snippet")
            if not title_el:
                continue
            title = title_el.get_text(" ", strip=True)
            href = title_el.get("href", "").strip()
            if "uddg=" in href:
                parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                href = parsed_qs.get("uddg", [href])[0]
            snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""
            results.append(f"- {title}\n  URL: {href}\n  {snippet}")
        return "\n".join(results) if results else f"No web results found for '{raw}'."
    except Exception as exc:
        return f"Web scraper error: {exc}"


@tool
def memory_tool(action: Literal["save", "list"], key: str = "", value: str = "") -> str:
    """Save or inspect persistent cross-chat user preferences and facts in SQLite.

    Args:
        action: 'save' to store a preference/fact, or 'list' to view saved preferences.
        key: Short preference name (e.g., 'favorite_cricketer', 'college_year').
        value: Value to remember when action='save'.
    """
    act = (action or "list").strip().lower()
    if act == "save":
        if not key.strip() or not value.strip():
            return "Both key and value are required to save a preference."
        set_user_preference(key, value)
        return f"Saved preference '{key.strip()}' = '{value.strip()}'."
    prefs = get_all_user_preferences()
    if not prefs:
        return "No saved preferences yet."
    return "\n".join(f"- {k}: {v}" for k, v in prefs.items())


_KEY_ALIASES = {
    "win": "winleft",
    "windows": "winleft",
    "super": "winleft",
    "control": "ctrl",
    "del": "delete",
    "esc": "escape",
    "return": "enter",
    "pgup": "pageup",
    "pgdn": "pagedown",
}


def _get_pyautogui():
    """Import and configure PyAutoGUI lazily with failsafe protection."""
    import pyautogui

    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.08
    return pyautogui


@tool
def desktop_controller(
    action: Literal[
        "type",
        "hotkey",
        "click",
        "move",
        "screenshot",
        "volume",
        "screen_info",
    ],
    text: str = "",
    keys: str = "",
    x: int | None = None,
    y: int | None = None,
    button: Literal["left", "right", "middle"] = "left",
    clicks: int = 1,
    volume_action: str = "",
    path: str = "",
) -> str:
    """Control Windows desktop GUI via PyAutoGUI: type text, press hotkeys, click coordinates, take screenshots, and adjust volume.

    Args:
        action: One of 'type', 'hotkey', 'click', 'move', 'screenshot', 'volume', 'screen_info'.
        text: Text string to type when action='type'.
        keys: Hotkey combination like 'enter', 'ctrl+c', 'win+r', 'alt+tab' when action='hotkey'.
        x: Horizontal pixel coordinate when action='click' or 'move'.
        y: Vertical pixel coordinate when action='click' or 'move'.
        button: Mouse button ('left', 'right', 'middle') when action='click'.
        clicks: Number of clicks (1-3) when action='click'.
        volume_action: Volume adjustment for action='volume': 'up', 'down', 'mute', or 'up:5'/'down:5'.
        path: Optional file path for saving screenshot (defaults inside workspace screenshots/).
    """
    act = (action or "").strip().lower()
    set_active_surface("desktop")
    try:
        pag = _get_pyautogui()
        screen_w, screen_h = pag.size()

        if act == "screen_info":
            emit_action_log("desktop_controller", "Checking screen resolution and cursor position")
            pos = pag.position()
            return f"Screen size: {screen_w}x{screen_h} | Mouse position: ({pos.x}, {pos.y})"

        if act == "screenshot":
            emit_action_log("desktop_controller", "Capturing desktop screenshot")
            default_rel = f"screenshots/screenshot_{int(time.time())}.png"
            target = resolve_safe_path(path or default_rel, allow_protected=False)
            if target.suffix.lower() not in (".png", ".jpg", ".jpeg"):
                target = target.with_suffix(".png")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                img = pag.screenshot()
            except OSError as exc:
                return f"Screenshot unavailable (Windows desktop may be locked or inactive): {exc}"
            img.save(str(target))
            return f"Screenshot saved to {target} (resolution: {screen_w}x{screen_h})"

        if act == "type":
            if not text:
                return "Please provide non-empty text to type."
            wait_if_paused_for_control()
            emit_action_log("desktop_controller", f"Typing text ({len(text)} characters)")
            if text.isascii():
                pag.write(text, interval=0.02)
            else:
                import pyperclip

                pyperclip.copy(text)
                pag.hotkey("ctrl", "v")
            return f"Typed {len(text)} characters."

        if act == "hotkey":
            raw_keys = (keys or text or "").strip().lower()
            parts = [_KEY_ALIASES.get(k.strip(), k.strip()) for k in raw_keys.split("+") if k.strip()]
            if not parts:
                return "Please specify keys (e.g., 'enter', 'ctrl+c', 'win+r')."
            wait_if_paused_for_control()
            emit_action_log("desktop_controller", f"Pressing shortcut: {'+'.join(parts)}")
            if len(parts) == 1:
                pag.press(parts[0])
            else:
                pag.hotkey(*parts)
            return f"Pressed hotkey: {'+'.join(parts)}"

        if act in ("click", "move"):
            if x is None or y is None:
                return f"Both x and y coordinates are required for desktop {act}."
            px, py = int(x), int(y)
            if not (0 <= px < screen_w and 0 <= py < screen_h):
                return f"Coordinates ({px}, {py}) are outside screen bounds ({screen_w}x{screen_h})."
            wait_if_paused_for_control()
            if act == "move":
                pag.moveTo(px, py, duration=0.2)
                return f"Moved mouse cursor to ({px}, {py})."
            safe_clicks = max(1, min(int(clicks or 1), 3))
            pag.click(x=px, y=py, button=button, clicks=safe_clicks)
            return f"Clicked {button} button ({safe_clicks}x) at ({px}, {py})."

        if act == "volume":
            raw_vol = (volume_action or text or "mute").strip().lower()
            cmd_name, _, step_str = raw_vol.partition(":")
            steps = 1
            if step_str.isdigit():
                steps = max(1, min(int(step_str), 20))
            key_map = {"up": "volumeup", "down": "volumedown", "mute": "volumemute"}
            media_key = key_map.get(cmd_name.strip())
            if not media_key:
                return "Unsupported volume_action. Use 'up', 'down', 'mute', or 'up:5'/'down:5'."
            wait_if_paused_for_control()
            if media_key == "volumemute":
                pag.press(media_key)
                return "Toggled system mute."
            pag.press(media_key, presses=steps, interval=0.05)
            return f"Adjusted system volume {cmd_name} by {steps} step(s)."

        return f"Unsupported desktop_controller action: {action}"
    except AgentStoppedError:
        raise
    except Exception as exc:
        return f"Desktop controller error: {exc}"


def get_browser_user_data_dir() -> Path:
    """Return persistent Chrome profile path so logins like Gmail and YouTube stay signed in."""
    custom = os.getenv("AGENT_K_CHROME_USER_DATA", "").strip()
    if custom:
        path = Path(custom).expanduser()
    else:
        local_app = os.getenv("LOCALAPPDATA")
        root = Path(local_app) if local_app else Path.home()
        path = root / "AgentK" / "ChromeUserData"
    path.mkdir(parents=True, exist_ok=True)
    return path


class _PlaywrightWorker:
    """Single-thread Playwright worker owning Chrome, CDP 15-20 FPS screencast, and Skip Ad."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[Any, Future]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pw = None
        self._context = None
        self._page = None
        self._cdp = None
        self._screencast_wanted = False
        self._screencast_active = False
        self._last_ad_check = 0.0

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run_loop, name="AgentK-Playwright", daemon=True)
            self._thread.start()

    def set_screencast_active(self, wanted: bool) -> None:
        """Enable or disable CDP Page.startScreencast smoothly on the owner thread."""
        self._screencast_wanted = bool(wanted)

    def _handle_cdp_frame(self, ev: dict[str, Any]) -> None:
        """Publish CDP JPEG frame immediately and acknowledge so Chrome keeps streaming."""
        data = ev.get("data")
        if data:
            try:
                publish_live_frame(base64.b64decode(data), "Chrome Browser")
            except Exception:
                pass
        session_id = ev.get("sessionId")
        if session_id is not None and self._cdp is not None:
            try:
                self._cdp.send("Page.screencastFrameAck", {"sessionId": session_id})
            except Exception:
                pass

    def _sync_screencast_and_ad_skip(self) -> None:
        """Maintain CDP screencast, pump Playwright event loop, and skip YouTube ads."""
        if self._page is None or self._page.is_closed():
            self._screencast_active = False
            self._cdp = None
            return

        if self._screencast_wanted and not self._screencast_active:
            try:
                if self._cdp is None:
                    self._cdp = self._context.new_cdp_session(self._page)
                    self._cdp.on("Page.screencastFrame", self._handle_cdp_frame)
                self._cdp.send(
                    "Page.startScreencast",
                    {
                        "format": "jpeg",
                        "quality": 65,
                        "maxWidth": 1280,
                        "maxHeight": 720,
                        "everyNthFrame": 1,
                    },
                )
                self._screencast_active = True
            except Exception:
                self._cdp = None
                self._screencast_active = False
        elif not self._screencast_wanted and self._screencast_active:
            try:
                if self._cdp is not None:
                    self._cdp.send("Page.stopScreencast")
            except Exception:
                pass
            self._screencast_active = False

        # Auto-click YouTube Skip Ad buttons cleanly every ~1.5s if present.
        now = time.monotonic()
        if now - self._last_ad_check >= 1.5:
            self._last_ad_check = now
            try:
                if "youtube.com" in (self._page.url or "").lower():
                    self._page.evaluate(
                        """() => {
                            const sel = '.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern, button[aria-label*="Skip Ad" i], button[aria-label*="Skip ads" i]';
                            const btn = document.querySelector(sel);
                            if (btn && btn.offsetParent !== null) {
                                btn.click();
                            }
                        }"""
                    )
            except Exception:
                pass

        if self._screencast_active:
            try:
                self._page.wait_for_timeout(35)
            except Exception:
                pass

    def _run_loop(self) -> None:
        while True:
            try:
                timeout = 0.04 if self._page is not None else 0.5
                fn, fut = self._queue.get(timeout=timeout)
                try:
                    res = fn()
                    fut.set_result(res)
                except Exception as exc:
                    fut.set_exception(exc)
            except queue.Empty:
                pass
            self._sync_screencast_and_ad_skip()

    def submit(self, fn, timeout: float = 45.0):
        """Run a Playwright callable inside the dedicated owner thread."""
        self._ensure_thread()
        fut: Future = Future()
        self._queue.put((fn, fut))
        return fut.result(timeout=timeout)

    def _ensure_page(self):
        """Ensure persistent Chrome BrowserContext and active tab are open without throttling."""
        from playwright.sync_api import sync_playwright

        if self._pw is None:
            self._pw = sync_playwright().start()

        context_alive = False
        if self._context is not None:
            try:
                _ = self._context.pages
                context_alive = True
            except Exception:
                self._context = None
                self._page = None
                self._cdp = None
                self._screencast_active = False

        if not context_alive:
            user_data_dir = str(get_browser_user_data_dir())
            headless = os.getenv("AGENT_K_BROWSER_HEADLESS", "0").strip() == "1"
            launch_kwargs: dict[str, Any] = {
                "user_data_dir": user_data_dir,
                "headless": headless,
                "args": [
                    "--start-maximized",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--disable-features=CalculateNativeWinOcclusion",
                ],
            }
            if not headless:
                launch_kwargs["no_viewport"] = True
            try:
                self._context = self._pw.chromium.launch_persistent_context(
                    channel="chrome", **launch_kwargs
                )
            except Exception:
                chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
                if os.path.isfile(chrome_exe):
                    launch_kwargs["executable_path"] = chrome_exe
                self._context = self._pw.chromium.launch_persistent_context(**launch_kwargs)
            self._page = None
            self._cdp = None
            self._screencast_active = False

        if self._page is None or self._page.is_closed():
            pages = self._context.pages
            self._page = pages[0] if pages else self._context.new_page()
            self._cdp = None
            self._screencast_active = False

        return self._page

    def capture_screenshot_jpeg(self) -> bytes | None:
        """Capture lightweight JPEG frame only if a Playwright page is already open."""
        if self._thread is None or not self._thread.is_alive() or self._page is None:
            return None

        def _snap() -> bytes | None:
            if self._page is None or self._page.is_closed():
                return None
            return self._page.screenshot(type="jpeg", quality=60, timeout=1800)

        try:
            return self.submit(_snap, timeout=2.5)
        except Exception:
            return None

    def focus_page(self) -> str:
        """Bring the live Chrome window/tab to foreground and return its title."""
        if self._thread is None or not self._thread.is_alive() or self._page is None:
            return ""

        def _focus() -> str:
            if self._page is None or self._page.is_closed():
                return ""
            self._page.bring_to_front()
            return self._page.title() or "Chrome"

        try:
            return self.submit(_focus, timeout=2.5)
        except Exception:
            return ""

    def forward_input(self, payload: dict[str, Any]) -> str:
        """Forward manual user click or key/text input onto the open Chrome page."""
        if self._thread is None or not self._thread.is_alive() or self._page is None:
            return ""

        def _act() -> str:
            if self._page is None or self._page.is_closed():
                return ""
            kind = str(payload.get("type") or "").lower()
            if kind == "click":
                vp = self._page.viewport_size or self._page.evaluate(
                    "() => ({width: window.innerWidth, height: window.innerHeight})"
                )
                w = float(vp.get("width") or 1280)
                h = float(vp.get("height") or 720)
                px = max(1, min(w - 1, float(payload.get("nx", 0.5)) * w))
                py = max(1, min(h - 1, float(payload.get("ny", 0.5)) * h))
                self._page.mouse.click(px, py)
                return f"Clicked Chrome ({int(px)}, {int(py)})"
            if kind == "type":
                txt = str(payload.get("text") or "")
                if txt:
                    self._page.keyboard.type(txt)
                return "Typed in Chrome"
            if kind == "key":
                key = str(payload.get("key") or "Enter")
                self._page.keyboard.press(key)
                return f"Pressed {key} in Chrome"
            return ""

        try:
            return self.submit(_act, timeout=4.0)
        except Exception:
            return ""


_BROWSER_WORKER = _PlaywrightWorker()
register_browser_hooks(
    _BROWSER_WORKER.capture_screenshot_jpeg,
    _BROWSER_WORKER.focus_page,
    _BROWSER_WORKER.forward_input,
    _BROWSER_WORKER.set_screencast_active,
)


SITE_ALIASES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "yt": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "mail": "https://mail.google.com",
    "github": "https://github.com",
    "irctc": "https://www.irctc.co.in",
    "leetcode": "https://leetcode.com",
    "google": "https://www.google.com",
    "whatsapp": "https://web.whatsapp.com",
    "chatgpt": "https://chatgpt.com",
    "instagram": "https://www.instagram.com",
    "linkedin": "https://www.linkedin.com",
    "amazon": "https://www.amazon.in",
    "flipkart": "https://www.flipkart.com",
    "spotify": "https://open.spotify.com",
    "netflix": "https://www.netflix.com",
    "drive": "https://drive.google.com",
    "google drive": "https://drive.google.com",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
    "wikipedia": "https://en.wikipedia.org",
    "stackoverflow": "https://stackoverflow.com",
}


def _normalize_url(raw_url: str) -> str:
    """Resolve official site names or domains cleanly without inventing unrelated sites."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    lower = cleaned.lower().strip("/")
    if lower in SITE_ALIASES:
        return SITE_ALIASES[lower]
    if lower.startswith(("http://", "https://", "about:", "file://", "data:")):
        return cleaned
    if "." in cleaned and " " not in cleaned:
        return f"https://{cleaned}"
    return ""


def _build_direct_search_url(site_hint: str, search_text: str) -> str:
    """Construct exact search URLs for popular sites so search never relies on fragile guessing."""
    hint = (site_hint or "").lower()
    encoded = urllib.parse.quote_plus(search_text)
    if "youtube" in hint or hint.strip() == "yt":
        return f"https://www.youtube.com/results?search_query={encoded}"
    if "github" in hint:
        return f"https://github.com/search?q={encoded}"
    if "leetcode" in hint:
        return f"https://leetcode.com/problemset/?search={encoded}"
    if "amazon" in hint:
        return f"https://www.amazon.in/s?k={encoded}"
    if "flipkart" in hint:
        return f"https://www.flipkart.com/search?q={encoded}"
    if "wikipedia" in hint:
        return f"https://en.wikipedia.org/w/index.php?search={encoded}"
    if "google" in hint and "mail" not in hint:
        return f"https://www.google.com/search?q={encoded}"
    return ""


def _locate_interactive(page, target: str, kind: Literal["click", "fill"]):
    """Resolve a human label, placeholder, aria-label, or CSS selector cleanly."""
    clean = (target or "").strip()
    if not clean:
        return None

    lower_clean = clean.lower()
    if kind == "click" and "youtube.com" in (page.url or "").lower() and any(
        phrase in lower_clean for phrase in ("first video", "1st video", "first result", "first link", "play first")
    ):
        yt_first = page.locator("ytd-video-renderer a#video-title, ytd-rich-item-renderer a#video-title").first
        if yt_first.count() > 0:
            return yt_first

    looks_css = clean.startswith(("#", ".", "[", "/")) or any(
        sep in clean for sep in (" > ", "=", "input[", "button[", "div[", "textarea[")
    )
    if looks_css:
        loc = page.locator(clean).first
        if loc.count() > 0:
            return loc

    candidates = (
        [
            page.get_by_role("button", name=clean, exact=False).first,
            page.get_by_role("link", name=clean, exact=False).first,
            page.locator(f'[aria-label*="{clean}" i]').first,
            page.get_by_text(clean, exact=False).first,
            page.locator(clean).first,
        ]
        if kind == "click"
        else [
            page.get_by_label(clean, exact=False).first,
            page.get_by_placeholder(clean, exact=False).first,
            page.locator(f'[aria-label*="{clean}" i]').first,
            page.locator(f'[name*="{clean}" i]').first,
            page.locator(clean).first,
        ]
    )
    for loc in candidates:
        try:
            if loc.count() > 0:
                return loc
        except Exception:
            continue
    return None


def _summarize_page(page) -> str:
    """Extract compact visible page title, URL, headings, and clickable/fillable hints."""
    title = page.title() or "(untitled)"
    cur_url = page.url or ""
    snippet = ""
    interactive_lines: list[str] = []
    try:
        snippet = page.evaluate(
            """() => {
                const txt = (document.body && document.body.innerText) ? document.body.innerText : '';
                return txt.replace(/\\n{3,}/g, '\\n\\n').trim().slice(0, 2200);
            }"""
        )
        controls = page.evaluate(
            """() => {
                const items = [];
                const els = document.querySelectorAll('button, a[href], input, textarea, [role="button"], [role="textbox"]');
                for (const el of els) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    const label = (
                        el.getAttribute('aria-label') ||
                        el.getAttribute('placeholder') ||
                        el.innerText ||
                        el.getAttribute('name') ||
                        ''
                    ).trim().replace(/\\s+/g, ' ').slice(0, 60);
                    if (!label) continue;
                    items.push(el.tagName.toLowerCase() + ': ' + label);
                    if (items.length >= 18) break;
                }
                return items;
            }"""
        )
        interactive_lines = controls or []
    except Exception:
        pass

    parts = [f"Title: {title}", f"URL: {cur_url}"]
    if interactive_lines:
        parts.append("Visible Controls:\n- " + "\n- ".join(interactive_lines))
    if snippet:
        parts.append(f"Visible Text:\n{snippet}")
    return "\n\n".join(parts)


def _launch_real_windows_chrome(target_url: str = "") -> str:
    """Launch or focus the user's real installed Windows Chrome profile (Desktop Voice mode)."""
    chrome_exe = None
    for candidate in APP_ALIASES.get("chrome", []):
        found = (
            candidate
            if os.path.isabs(candidate) and os.path.isfile(candidate)
            else shutil.which(candidate)
        )
        if found:
            chrome_exe = found
            break

    clean_url = (target_url or "").strip()
    try:
        if chrome_exe:
            cmd = [chrome_exe]
            if clean_url:
                cmd.append(clean_url)
            subprocess.Popen(cmd, shell=False)
        elif clean_url:
            os.startfile(clean_url)
        else:
            return "Could not find Google Chrome executable on this PC."

        try:
            import pygetwindow as gw

            for win in gw.getAllWindows():
                if "chrome" in (win.title or "").lower():
                    if win.isMinimized:
                        win.restore()
                    win.activate()
                    break
        except Exception:
            pass

        if clean_url:
            return f"Opened {clean_url} in your Windows Chrome browser."
        return "Opened and focused your Windows Chrome browser."
    except Exception as exc:
        return f"Could not open Windows Chrome browser: {exc}"


@tool
def browser_controller(
    action: Literal[
        "open",
        "search",
        "click",
        "fill",
        "submit",
        "press_key",
        "scroll",
        "read_page",
    ],
    url: str = "",
    query: str = "",
    selector_or_text: str = "",
    value: str = "",
) -> str:
    """Control persistent Chrome browser via Playwright (preserving logins like Gmail/YouTube): open URLs, search inside sites, click buttons, and fill forms.

    Args:
        action: 'open', 'search', 'click', 'fill', 'submit', 'press_key', 'scroll', or 'read_page'.
        url: URL to open when action='open' (or optional site URL before action='search').
        query: Search query string when action='search'.
        selector_or_text: Visible button text, aria-label, placeholder, field label, or CSS selector for 'click'/'fill'/'submit'.
        value: Text value to type when action='fill', key name for 'press_key' (e.g. 'Enter'), or direction ('down'/'up') for 'scroll'.
    """
    act = (action or "read_page").strip().lower()
    tid = get_current_thread_id()
    set_active_surface("browser", window_hint="Chrome")
    wait_if_paused_for_control(tid)

    if get_execution_mode() == "desktop_overlay":
        if act == "search":
            search_text = (query or value).strip()
            if not search_text:
                return _launch_real_windows_chrome(_normalize_url(url or "google"))
            direct = _build_direct_search_url(url or selector_or_text or "google", search_text)
            return _launch_real_windows_chrome(
                direct or f"https://www.google.com/search?q={urllib.parse.quote_plus(search_text)}"
            )
        target_url = _normalize_url(url or value)
        return _launch_real_windows_chrome(target_url)

    def _run() -> str:
        emit_action_log("browser_controller", "Starting persistent Chrome session...", thread_id=tid)
        page = _BROWSER_WORKER._ensure_page()
        try:
            page.bring_to_front()
        except Exception:
            pass

        if act == "open":
            target_url = _normalize_url(url or value)
            if not target_url:
                return f"Could not resolve valid URL for '{url or value}'. Provide a full URL or known site name."
            emit_action_log("browser_controller", f"Navigating to {target_url}", thread_id=tid)
            page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(800)
            return _summarize_page(page)

        if act == "read_page":
            if url:
                target_url = _normalize_url(url)
                if not target_url:
                    return f"Could not resolve valid URL for '{url}'."
                emit_action_log("browser_controller", f"Opening {target_url} to read screen", thread_id=tid)
                page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(600)
            emit_action_log("browser_controller", f"Reading page: {page.title() or page.url}", thread_id=tid)
            return _summarize_page(page)

        if act == "search":
            search_text = (query or value).strip()
            if not search_text:
                return "Please provide a search query."

            direct_search_url = _build_direct_search_url(url or selector_or_text or page.url, search_text)
            if direct_search_url and (url or "google" in page.url or "youtube" in page.url):
                emit_action_log("browser_controller", f"Searching directly: {direct_search_url}", thread_id=tid)
                page.goto(direct_search_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(1200)
                return _summarize_page(page)

            if url:
                target_url = _normalize_url(url)
                if not target_url:
                    return f"Could not resolve valid URL for '{url}'."
                emit_action_log("browser_controller", f"Opening {target_url}", thread_id=tid)
                page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(1000)
            emit_action_log("browser_controller", f"Searching page for '{search_text}'", thread_id=tid)

            box = _locate_interactive(page, selector_or_text, "fill") if selector_or_text else None
            if box is None:
                for sel in (
                    'input[name="search_query"]',
                    'input[aria-label*="Search" i]',
                    'input[type="search"]',
                    'textarea[name="q"]',
                    'input[name="q"]',
                    'input[placeholder*="Search" i]',
                ):
                    cand = page.locator(sel).first
                    try:
                        if cand.count() > 0 and cand.is_visible():
                            box = cand
                            break
                    except Exception:
                        continue
            if box is None:
                return f"Could not find a visible search bar on {page.url}."
            box.click(timeout=5000)
            box.fill(search_text, timeout=5000)
            box.press("Enter", timeout=5000)
            page.wait_for_timeout(1500)
            return _summarize_page(page)

        if act == "fill":
            if not selector_or_text:
                return "Please provide selector_or_text identifying the input field."
            emit_action_log("browser_controller", f"Typing into '{selector_or_text}'", thread_id=tid)
            field = _locate_interactive(page, selector_or_text, "fill")
            if field is None:
                return f"Could not find input field matching '{selector_or_text}'."
            field.scroll_into_view_if_needed(timeout=5000)
            field.click(timeout=5000)
            field.fill(value, timeout=5000)
            return f"Filled '{selector_or_text}' with {len(value)} character(s) on {page.url}."

        if act == "click":
            target = (selector_or_text or value).strip()
            if not target:
                return "Please provide selector_or_text identifying what to click."
            emit_action_log("browser_controller", f"Clicking '{target}'", thread_id=tid)
            btn = _locate_interactive(page, target, "click")
            if btn is None:
                return f"Could not find clickable element matching '{target}'."
            btn.scroll_into_view_if_needed(timeout=5000)
            btn.click(timeout=7000)
            page.wait_for_timeout(1000)
            return f"Clicked '{target}'. Now at: {page.title()} ({page.url})"

        if act == "submit":
            emit_action_log("browser_controller", f"Submitting form ({selector_or_text or 'active'})", thread_id=tid)
            if selector_or_text:
                btn = _locate_interactive(page, selector_or_text, "click")
                if btn is not None:
                    btn.click(timeout=7000)
                    page.wait_for_timeout(1200)
                    return f"Submitted via '{selector_or_text}'. Now at: {page.title()} ({page.url})"
            submit_btn = page.locator('button[type="submit"], input[type="submit"]').first
            if submit_btn.count() > 0:
                submit_btn.click(timeout=7000)
            else:
                page.keyboard.press("Enter")
            page.wait_for_timeout(1200)
            return f"Form submitted. Now at: {page.title()} ({page.url})"

        if act == "press_key":
            key_name = (value or selector_or_text or "Enter").strip()
            emit_action_log("browser_controller", f"Pressing key '{key_name}' in browser", thread_id=tid)
            page.keyboard.press(key_name)
            page.wait_for_timeout(600)
            return f"Pressed key '{key_name}' on {page.url}."

        if act == "scroll":
            direction = (value or selector_or_text or "down").strip().lower()
            emit_action_log("browser_controller", f"Scrolling page {direction}", thread_id=tid)
            delta = -600 if direction == "up" else 600
            if direction == "top":
                page.evaluate("window.scrollTo(0, 0)")
            elif direction == "bottom":
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            else:
                page.evaluate(f"window.scrollBy(0, {delta})")
            return f"Scrolled {direction} on {page.url}."

        return f"Unsupported browser_controller action: {action}"

    try:
        check_cancelled(tid)
        return _BROWSER_WORKER.submit(_run, timeout=45.0)
    except AgentStoppedError:
        raise
    except Exception as exc:
        return f"Browser controller error: {exc}"


_WEATHER_GEOLOCATOR = Nominatim(user_agent="agent-k-weather", timeout=10)


class WeatherSearchInput(BaseModel):
    location: str = Field(description="The city and optional country/state, e.g., Berlin or San Francisco")
    date: str = Field(
        default="",
        description="Forecast date in YYYY-MM-DD format; defaults to today if omitted",
    )


@tool("get_weather_forecast", args_schema=WeatherSearchInput)
def get_weather_forecast(location: str, date: str = "") -> str:
    """Retrieve hourly temperature forecast (Celsius) using Nominatim geocoding and Open-Meteo API."""
    clean_location = (location or "").strip()
    if not clean_location:
        return json.dumps({"error": "Location cannot be empty."})

    raw_date = (date or "").strip()[:10]
    try:
        target_date = datetime.strptime(raw_date, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        target_date = datetime.now().strftime("%Y-%m-%d")

    try:
        geo = _WEATHER_GEOLOCATOR.geocode(clean_location)
        if not geo:
            return json.dumps({"error": f"Location not found: {clean_location}"})
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": geo.latitude,
                "longitude": geo.longitude,
                "hourly": "temperature_2m",
                "start_date": target_date,
                "end_date": target_date,
            },
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        hourly = data.get("hourly") or {}
        times = hourly.get("time") or []
        temps = hourly.get("temperature_2m") or []
        hourly_map = dict(zip(times, temps))
        valid_temps = [t for t in temps if isinstance(t, (int, float))]
        payload = {
            "location": geo.address,
            "date": target_date,
            "unit": "C",
            "min_temp_c": min(valid_temps) if valid_temps else None,
            "max_temp_c": max(valid_temps) if valid_temps else None,
            "hourly_temperature_2m": hourly_map,
        }
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


AGENT_TOOLS = [
    run_terminal,
    file_manager,
    app_launcher,
    web_scraper,
    get_weather_forecast,
    memory_tool,
    desktop_controller,
    browser_controller,
    screen_vision,
    code_project_manager,
    doc_studio,
    scheduler_tool,
    adb_bridge,
]
TOOLS_BY_NAME = {t.name: t for t in AGENT_TOOLS}
