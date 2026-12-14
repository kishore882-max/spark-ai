"""Real-time action log bus and live JPEG screen capture for Agent K's See Live console."""

from __future__ import annotations

import contextvars
from datetime import datetime
import io
import queue
import threading
import time
from typing import Any, Callable, Iterator

from PIL import Image, ImageDraw

_BUS_LOCK = threading.Lock()
_THREAD_QUEUES: dict[str, queue.Queue[dict[str, Any]]] = {}
_THREAD_SCOPES: dict[str, tuple[str | None, str | None]] = {}
_CANCELLED_THREADS: set[str] = set()
_ACTIVE_SURFACE: dict[str, str] = {"mode": "auto", "window_hint": ""}
_BROWSER_CAPTURE_FN: Callable[[], bytes | None] | None = None
_BROWSER_FOCUS_FN: Callable[[], str] | None = None
_BROWSER_INPUT_FN: Callable[[dict[str, Any]], str] | None = None
_BROWSER_SCREENCAST_FN: Callable[[bool], None] | None = None

# Set when Agent K is free to act; cleared when the user clicks "Take Control".
_CONTROL_EVENT = threading.Event()
_CONTROL_EVENT.set()

# High-FPS live frame broadcast state shared between CDP screencast, mss capture, and MJPEG clients.
_FRAME_COND = threading.Condition()
_LATEST_FRAME: bytes | None = None
_LATEST_SOURCE: str = "Standby"
_FRAME_SEQ: int = 0
_FRAME_TS: float = 0.0
_SUBSCRIBER_COUNT: int = 0
_STREAM_STOP_GENS: dict[str, int] = {}
_DESKTOP_THREAD: threading.Thread | None = None

_CURRENT_THREAD_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "agent_k_thread_id", default=""
)
_CURRENT_EXECUTION_MODE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "agent_k_execution_mode", default="web_chat"
)


def set_execution_mode(mode: str) -> contextvars.Token[str]:
    """Bind execution origin ('web_chat' or 'desktop_overlay') into contextvars."""
    clean = "desktop_overlay" if mode == "desktop_overlay" else "web_chat"
    return _CURRENT_EXECUTION_MODE.set(clean)


def get_execution_mode() -> str:
    """Return active execution mode ('web_chat' or 'desktop_overlay')."""
    return _CURRENT_EXECUTION_MODE.get("web_chat")


def reset_execution_mode(token: contextvars.Token[str]) -> None:
    """Restore previous execution mode contextvar token."""
    _CURRENT_EXECUTION_MODE.reset(token)


class AgentStoppedError(Exception):
    """Raised when the user explicitly halts Agent K via the Stop button."""


def is_thread_cancelled(thread_id: str | None = None) -> bool:
    """Return True if the specified or active thread has been cancelled by Stop."""
    tid = thread_id or _CURRENT_THREAD_ID.get("")
    if not tid:
        return False
    with _BUS_LOCK:
        return tid in _CANCELLED_THREADS


def check_cancelled(thread_id: str | None = None) -> None:
    """Raise AgentStoppedError immediately if Stop was requested for this turn."""
    if is_thread_cancelled(thread_id):
        raise AgentStoppedError("Stopped by user.")


def _build_stream_scopes(chat_id: str | None = None, session_id: str | None = None) -> list[str]:
    """Build ordered stream cancellation keys scoped to chat_id/session_id plus global stop."""
    scopes = ["__global__"]
    if session_id:
        scopes.append(f"sess:{session_id}")
    if chat_id:
        scopes.append(f"chat:{chat_id}")
    if not session_id and not chat_id:
        scopes.append("default")
    return scopes


def stop_agent_tasks(
    chat_id: str | None = None,
    session_id: str | None = None,
    stop_stream: bool = True,
) -> list[str]:
    """Cancel active LangGraph tasks and MJPEG streams scoped to a chat_id or session_id."""
    clean_chat = (chat_id or "").strip() or None
    clean_sess = (session_id or "").strip() or None
    is_scoped = bool(clean_chat or clean_sess)

    with _BUS_LOCK:
        if is_scoped:
            active_tids = [
                tid
                for tid in list(_THREAD_QUEUES.keys())
                if (clean_chat and _THREAD_SCOPES.get(tid, (None, None))[0] == clean_chat)
                or (clean_sess and _THREAD_SCOPES.get(tid, (None, None))[1] == clean_sess)
            ]
        else:
            active_tids = list(_THREAD_QUEUES.keys())
        remaining_after = len(_THREAD_QUEUES) - len(active_tids)
        _CANCELLED_THREADS.update(active_tids)
        surface = _ACTIVE_SURFACE["mode"]
        screencast_fn = _BROWSER_SCREENCAST_FN

    _CONTROL_EVENT.set()

    for tid in active_tids:
        push_thread_event(
            tid,
            {
                "status": "",
                "stopped": True,
                "action_card": {
                    "surface": surface,
                    "status": "Stopped by user",
                    "stopped": True,
                },
            },
        )

    if stop_stream:
        if screencast_fn is not None and (not is_scoped or remaining_after == 0):
            try:
                screencast_fn(False)
            except Exception:
                pass
        with _FRAME_COND:
            if not is_scoped:
                _STREAM_STOP_GENS["__global__"] = _STREAM_STOP_GENS.get("__global__", 0) + 1
            else:
                if clean_chat:
                    k = f"chat:{clean_chat}"
                    _STREAM_STOP_GENS[k] = _STREAM_STOP_GENS.get(k, 0) + 1
                if clean_sess and not clean_chat:
                    k = f"sess:{clean_sess}"
                    _STREAM_STOP_GENS[k] = _STREAM_STOP_GENS.get(k, 0) + 1
            _FRAME_COND.notify_all()

    return active_tids


def stop_all_agent_tasks(stop_stream: bool = True) -> list[str]:
    """Backwards-compatible alias for unscoped stop (or delegate to stop_agent_tasks)."""
    return stop_agent_tasks(chat_id=None, session_id=None, stop_stream=stop_stream)


def set_current_thread_id(thread_id: str) -> contextvars.Token[str]:
    """Bind the active LangGraph thread_id into contextvars for nested tool logging."""
    return _CURRENT_THREAD_ID.set(thread_id)


def get_current_thread_id() -> str:
    """Return the active LangGraph thread_id bound on the current thread."""
    return _CURRENT_THREAD_ID.get("")


def reset_current_thread_id(token: contextvars.Token[str]) -> None:
    """Restore previous thread_id contextvar token."""
    _CURRENT_THREAD_ID.reset(token)


def register_thread_queue(
    thread_id: str,
    event_queue: queue.Queue[dict[str, Any]],
    chat_id: str | None = None,
    session_id: str | None = None,
) -> None:
    """Register an SSE event queue and owning scope for a running LangGraph turn."""
    with _BUS_LOCK:
        _CANCELLED_THREADS.discard(thread_id)
        _THREAD_QUEUES[thread_id] = event_queue
        _THREAD_SCOPES[thread_id] = (
            (chat_id or "").strip() or None,
            (session_id or "").strip() or None,
        )


def unregister_thread_queue(thread_id: str) -> None:
    """Remove an SSE event queue once the turn stream finishes."""
    with _BUS_LOCK:
        _THREAD_QUEUES.pop(thread_id, None)
        _THREAD_SCOPES.pop(thread_id, None)


def register_browser_hooks(
    capture_fn: Callable[[], bytes | None],
    focus_fn: Callable[[], str] | None = None,
    input_fn: Callable[[dict[str, Any]], str] | None = None,
    screencast_fn: Callable[[bool], None] | None = None,
) -> None:
    """Register Playwright screenshot, focus, input, and CDP screencast hooks."""
    global _BROWSER_CAPTURE_FN, _BROWSER_FOCUS_FN, _BROWSER_INPUT_FN, _BROWSER_SCREENCAST_FN
    with _BUS_LOCK:
        _BROWSER_CAPTURE_FN = capture_fn
        _BROWSER_FOCUS_FN = focus_fn
        _BROWSER_INPUT_FN = input_fn
        _BROWSER_SCREENCAST_FN = screencast_fn


def set_active_surface(mode: str, window_hint: str = "") -> None:
    """Hint whether the See Live feed should prefer Chrome browser or Windows desktop."""
    clean = (mode or "auto").strip().lower()
    with _BUS_LOCK:
        if clean in ("browser", "desktop", "auto"):
            _ACTIVE_SURFACE["mode"] = clean
        if window_hint:
            _ACTIVE_SURFACE["window_hint"] = window_hint.strip()


def get_active_surface() -> str:
    """Return the latest active automation surface."""
    with _BUS_LOCK:
        return _ACTIVE_SURFACE["mode"]


def is_user_in_control() -> bool:
    """Return True when the user has taken manual control of mouse/keyboard."""
    return not _CONTROL_EVENT.is_set()


def pause_for_user_control() -> str:
    """Pause automated PyAutoGUI/Playwright actions and focus the target window."""
    _CONTROL_EVENT.clear()
    with _BUS_LOCK:
        active_tids = list(_THREAD_QUEUES.keys())
        surface = _ACTIVE_SURFACE["mode"]
    for tid in active_tids:
        push_thread_event(
            tid,
            {
                "status": "User in control",
                "action_card": {
                    "surface": surface,
                    "status": "User in control — automation paused",
                    "paused_by_user": True,
                },
            },
        )
    return bring_target_to_foreground()


def resume_agent_control() -> None:
    """Hand control back to Agent K so paused automation continues immediately."""
    _CONTROL_EVENT.set()
    with _BUS_LOCK:
        active_tids = list(_THREAD_QUEUES.keys())
        surface = _ACTIVE_SURFACE["mode"]
    for tid in active_tids:
        push_thread_event(
            tid,
            {
                "status": "Resuming Agent K...",
                "action_card": {
                    "surface": surface,
                    "status": "Resuming Agent K...",
                    "paused_by_user": False,
                },
            },
        )


def wait_if_paused_for_control(thread_id: str | None = None, timeout: float = 300.0) -> bool:
    """Block cleanly while the user has taken manual control, aborting immediately on Stop."""
    check_cancelled(thread_id)
    if _CONTROL_EVENT.is_set():
        return True
    tid = thread_id or _CURRENT_THREAD_ID.get("")
    if tid:
        push_thread_event(
            tid,
            {
                "status": "User in control",
                "action_card": {
                    "surface": get_active_surface(),
                    "status": "User in control — automation paused",
                    "paused_by_user": True,
                },
            },
        )
    resumed = _CONTROL_EVENT.wait(timeout=timeout)
    check_cancelled(tid)
    return resumed


def bring_target_to_foreground() -> str:
    """Bring the active Chrome browser or launched Windows app window to the foreground."""
    with _BUS_LOCK:
        mode = _ACTIVE_SURFACE["mode"]
        hint = _ACTIVE_SURFACE["window_hint"]
        focus_fn = _BROWSER_FOCUS_FN

    activated_title = ""
    if mode in ("browser", "auto") and focus_fn is not None:
        try:
            activated_title = focus_fn() or ""
        except Exception:
            activated_title = ""

    search_terms: list[str] = []
    if activated_title:
        search_terms.append(activated_title)
    if hint:
        search_terms.append(hint)
    if mode == "browser":
        search_terms.append("Chrome")

    try:
        import pygetwindow as gw

        windows = gw.getAllWindows()
        for term in search_terms:
            needle = term.lower()
            for win in windows:
                title = (win.title or "").strip()
                if title and needle in title.lower():
                    try:
                        if win.isMinimized:
                            win.restore()
                        win.activate()
                        return title
                    except Exception:
                        continue
    except Exception:
        pass
    return activated_title or hint or "Windows Desktop"


def forward_user_input(payload: dict[str, Any]) -> str:
    """Forward manual mouse/keyboard input from the See Live viewer when in control."""
    if not is_user_in_control():
        raise PermissionError("Click 'Take Control' before sending manual input.")

    with _BUS_LOCK:
        mode = _ACTIVE_SURFACE["mode"]
        input_fn = _BROWSER_INPUT_FN

    if mode in ("browser", "auto") and input_fn is not None:
        res = input_fn(payload)
        if res:
            return res

    import pyautogui

    screen_w, screen_h = pyautogui.size()
    kind = str(payload.get("type") or "").lower()
    if kind == "click":
        nx = float(payload.get("nx", 0.5))
        ny = float(payload.get("ny", 0.5))
        px = max(0, min(screen_w - 1, int(nx * screen_w)))
        py = max(0, min(screen_h - 1, int(ny * screen_h)))
        pyautogui.click(px, py)
        return f"Clicked desktop ({px}, {py})"
    if kind == "type":
        txt = str(payload.get("text") or "")
        if txt:
            if txt.isascii():
                pyautogui.write(txt, interval=0.015)
            else:
                import pyperclip

                pyperclip.copy(txt)
                pyautogui.hotkey("ctrl", "v")
        return "Typed into desktop"
    if kind == "key":
        key = str(payload.get("key") or "enter").lower()
        pyautogui.press(key)
        return f"Pressed {key}"
    return "Unsupported input event"


def push_thread_event(thread_id: str, payload: dict[str, Any]) -> None:
    """Push any real-time event onto the registered queue for `thread_id`."""
    if not thread_id:
        return
    with _BUS_LOCK:
        q = _THREAD_QUEUES.get(thread_id)
    if q is not None:
        q.put(payload)


def emit_action_log(
    tool_name: str,
    message: str,
    level: str = "info",
    thread_id: str | None = None,
) -> None:
    """Emit a human-readable execution log entry immediately to the UI terminal."""
    tid = thread_id or _CURRENT_THREAD_ID.get("")
    if not tid:
        return
    timestamp = datetime.now().strftime("%H:%M:%S")
    push_thread_event(
        tid,
        {
            "action_log": {
                "time": timestamp,
                "tool": tool_name,
                "level": level,
                "message": message,
            }
        },
    )


def _encode_image_jpeg(img: Image.Image, max_width: int = 1280, quality: int = 62) -> bytes:
    """Resize and JPEG-compress a Pillow image rapidly for smooth 15-20 fps streaming."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    if img.width > max_width:
        ratio = max_width / float(img.width)
        new_height = max(1, int(img.height * ratio))
        img = img.resize((max_width, new_height), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _placeholder_frame(message: str) -> bytes:
    """Render a clean dark status frame when no live screen capture is active yet."""
    img = Image.new("RGB", (800, 450), color=(17, 24, 39))
    draw = ImageDraw.Draw(img)
    draw.text((36, 195), "Agent K - Live Stream", fill=(249, 115, 22))
    draw.text((36, 230), message[:90], fill=(203, 213, 225))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def publish_live_frame(jpeg_bytes: bytes, source_label: str = "Chrome Browser") -> None:
    """Publish a newly captured JPEG frame to all active MJPEG stream consumers."""
    global _LATEST_FRAME, _LATEST_SOURCE, _FRAME_SEQ, _FRAME_TS
    if not jpeg_bytes:
        return
    with _FRAME_COND:
        _LATEST_FRAME = jpeg_bytes
        _LATEST_SOURCE = source_label
        _FRAME_SEQ += 1
        _FRAME_TS = time.monotonic()
        _FRAME_COND.notify_all()


def _grab_mss_desktop_jpeg() -> bytes | None:
    """Capture primary desktop monitor rapidly using mss + Pillow."""
    try:
        import mss

        with mss.mss() as sct:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(monitor)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            return _encode_image_jpeg(img, max_width=1280, quality=62)
    except Exception:
        return None


def _desktop_capture_loop() -> None:
    """Background 15-20 fps desktop producer running only while stream viewers are connected."""
    global _DESKTOP_THREAD
    try:
        while True:
            with _FRAME_COND:
                if _SUBSCRIBER_COUNT <= 0:
                    break
                surface = get_active_surface()
                recent_browser_frame = (
                    surface in ("browser", "auto")
                    and _LATEST_SOURCE == "Chrome Browser"
                    and (time.monotonic() - _FRAME_TS) < 1.2
                )
            if not recent_browser_frame:
                frame = _grab_mss_desktop_jpeg()
                if frame:
                    publish_live_frame(frame, "Windows Desktop")
            time.sleep(0.055)
    finally:
        with _FRAME_COND:
            _DESKTOP_THREAD = None


def _ensure_background_producers(active: bool) -> None:
    """Start or stop browser CDP screencast and desktop mss capture threads cleanly."""
    global _DESKTOP_THREAD
    with _BUS_LOCK:
        screencast_fn = _BROWSER_SCREENCAST_FN
    if screencast_fn is not None:
        try:
            screencast_fn(active)
        except Exception:
            pass

    if active:
        with _FRAME_COND:
            if _DESKTOP_THREAD is None or not _DESKTOP_THREAD.is_alive():
                _DESKTOP_THREAD = threading.Thread(
                    target=_desktop_capture_loop, name="AgentK-MSS", daemon=True
                )
                _DESKTOP_THREAD.start()


def capture_live_jpeg(preferred_mode: str = "auto") -> tuple[bytes, str]:
    """Capture or return a fresh single JPEG frame from Playwright Chrome or mss desktop."""
    mode = (preferred_mode or "auto").strip().lower()
    if mode == "auto":
        mode = get_active_surface()

    if mode in ("browser", "auto"):
        with _FRAME_COND:
            if _LATEST_FRAME and _LATEST_SOURCE == "Chrome Browser" and (time.monotonic() - _FRAME_TS) < 0.8:
                return _LATEST_FRAME, _LATEST_SOURCE
        with _BUS_LOCK:
            browser_fn = _BROWSER_CAPTURE_FN
        if browser_fn is not None:
            try:
                raw_bytes = browser_fn()
                if raw_bytes:
                    publish_live_frame(raw_bytes, "Chrome Browser")
                    return raw_bytes, "Chrome Browser"
            except Exception:
                pass

    frame = _grab_mss_desktop_jpeg()
    if frame:
        publish_live_frame(frame, "Windows Desktop")
        return frame, "Windows Desktop"

    return (
        _placeholder_frame("Waiting for active Chrome window or unlocked desktop display..."),
        "Standby",
    )


def stream_mjpeg_frames(
    preferred_mode: str = "auto",
    chat_id: str | None = None,
    session_id: str | None = None,
) -> Iterator[bytes]:
    """Yield continuous 15-20 fps MJPEG frames cleanly without blocking or timing out."""
    global _SUBSCRIBER_COUNT
    scopes = _build_stream_scopes(chat_id=chat_id, session_id=session_id)
    with _FRAME_COND:
        _SUBSCRIBER_COUNT += 1
        start_gens = {s: _STREAM_STOP_GENS.get(s, 0) for s in scopes}
        last_seq = -1
        last_emit_ts = 0.0

    _ensure_background_producers(True)

    # Seed initial frame immediately so first render is instant.
    init_frame, _ = capture_live_jpeg(preferred_mode)
    yield (
        b"--frame\r\n"
        b"Content-Type: image/jpeg\r\n"
        b"Content-Length: "
        + str(len(init_frame)).encode("ascii")
        + b"\r\n\r\n"
        + init_frame
        + b"\r\n"
    )
    last_emit_ts = time.monotonic()

    try:
        while True:
            frame_to_send: bytes | None = None
            with _FRAME_COND:
                if any(_STREAM_STOP_GENS.get(s, 0) != start_gens[s] for s in scopes):
                    break
                if _FRAME_SEQ == last_seq:
                    _FRAME_COND.wait(timeout=0.08)
                if any(_STREAM_STOP_GENS.get(s, 0) != start_gens[s] for s in scopes):
                    break
                now = time.monotonic()
                if _LATEST_FRAME is not None and (_FRAME_SEQ != last_seq or (now - last_emit_ts) >= 0.45):
                    frame_to_send = _LATEST_FRAME
                    last_seq = _FRAME_SEQ
                    last_emit_ts = now

            if frame_to_send is not None:
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: "
                    + str(len(frame_to_send)).encode("ascii")
                    + b"\r\n\r\n"
                    + frame_to_send
                    + b"\r\n"
                )
    finally:
        with _FRAME_COND:
            _SUBSCRIBER_COUNT = max(0, _SUBSCRIBER_COUNT - 1)
            no_viewers = _SUBSCRIBER_COUNT == 0
        if no_viewers:
            _ensure_background_producers(False)
