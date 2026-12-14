"""Silent background Voice Assistant ("Hey Agent K" / Alt+K) with glowing blue Voice Pill."""

from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime
import io
import math
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from typing import Any
import uuid
import wave
import winsound

from dotenv import load_dotenv
import numpy as np
import sounddevice as sd
import speech_recognition as sr

BASE_DIR = Path(__file__).resolve().parent
VOICE_LOG_PATH = BASE_DIR / "voice_debug.log"


def log_voice_debug(message: str, exc: BaseException | None = None) -> None:
    """Append timestamped debug lines and exceptions to voice_debug.log safely."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"[{ts}] {message}\n"]
    if exc is not None:
        lines.append(traceback.format_exc() + "\n")
    try:
        with open(VOICE_LOG_PATH, "a", encoding="utf-8") as f:
            f.writelines(lines)
            f.flush()
    except Exception:
        pass


try:
    load_dotenv(BASE_DIR / ".env")
    from agent.memory import init_db
    from scheduler_service import start_scheduler, stop_scheduler
except Exception as boot_exc:
    log_voice_debug("Fatal import error during desktop_voice_assistant startup", boot_exc)
    raise

TAMIL_CHAR_RE = re.compile(r"[\u0B80-\u0BFF]")
APP_URL = "http://127.0.0.1:5000"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# Ordered longest-first so "hey agent k open youtube" strips the full phrase cleanly.
FUZZY_WAKE_PHRASES = (
    "hey agent kay",
    "hey agent ke",
    "hey agent k",
    "hey agent",
    "agent kay",
    "agent ke",
    "agent k",
    "a agent",
    "nanba",
    "நண்பா",
)

DASHBOARD_INTENT_RE = re.compile(
    r"\b(open|launch|show|go\s+to)\s+(the\s+)?(agent\s*k\s+)?(dashboard|web\s*ui|web\s*app)\b",
    re.IGNORECASE,
)


def acquire_single_instance_mutex(name: str = "Local\\AgentKVoiceAssistantMutex") -> int | None:
    """Acquire a Windows named mutex so only one invisible wake-word daemon runs."""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return None
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:
        return -1


def extract_post_wake_command(transcript: str) -> tuple[bool, str]:
    """Perform flexible lowercase phonetic wake-word matching and extract trailing command."""
    text = (transcript or "").strip()
    if not text:
        return False, ""
    lower = text.lower()
    for phrase in FUZZY_WAKE_PHRASES:
        idx = lower.find(phrase)
        if idx != -1:
            trailing = text[idx + len(phrase) :].strip(" ,.:;!?-")
            return True, trailing
    return False, ""


def is_dashboard_command(command: str) -> bool:
    """Return True only when the user explicitly asks to open the Agent K Web Dashboard."""
    return bool(DASHBOARD_INTENT_RE.search((command or "").strip()))


class SoundDeviceMicrophone(sr.AudioSource):
    """sr.AudioSource adapter backed by sounddevice (no PyAudio C compiler needed)."""

    def __init__(self, sample_rate: int = 16000, chunk_size: int = 1024) -> None:
        self.device_index = None
        self.format = 8  # paInt16
        self.SAMPLE_RATE = sample_rate
        self.SAMPLE_WIDTH = 2
        self.CHUNK = chunk_size
        self.stream: _SoundDeviceStreamWrapper | None = None

    def __enter__(self) -> SoundDeviceMicrophone:
        raw_stream = sd.RawInputStream(
            samplerate=self.SAMPLE_RATE,
            blocksize=self.CHUNK,
            channels=1,
            dtype="int16",
        )
        raw_stream.start()
        self.stream = _SoundDeviceStreamWrapper(raw_stream)
        return self

    def __exit__(self, exc_type, exc_value, traceback_obj) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None


class _SoundDeviceStreamWrapper:
    """Adapts sounddevice.RawInputStream.read(frames) -> bytes expected by SpeechRecognition."""

    def __init__(self, raw_stream: sd.RawInputStream) -> None:
        self._raw = raw_stream

    def read(self, size: int) -> bytes:
        data, _ = self._raw.read(size)
        return bytes(data)

    def close(self) -> None:
        try:
            self._raw.stop()
            self._raw.close()
        except Exception:
            pass


def _build_chime_wav_bytes() -> bytes:
    """Synthesize a crisp two-tone Gemini-style chime WAV in memory."""
    sr_hz = 22050
    t1 = np.linspace(0, 0.085, int(sr_hz * 0.085), endpoint=False)
    t2 = np.linspace(0, 0.14, int(sr_hz * 0.14), endpoint=False)
    env1 = np.sin(np.pi * t1 / 0.085)
    env2 = np.exp(-10.0 * t2) * np.minimum(1.0, t2 / 0.01)
    tone1 = 0.28 * np.sin(2 * np.pi * 659.25 * t1) * env1
    tone2 = 0.30 * np.sin(2 * np.pi * 880.00 * t2) * env2
    pcm = (np.concatenate([tone1, tone2]) * 32767.0).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr_hz)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


_CHIME_WAV = _build_chime_wav_bytes()


def play_wake_chime() -> None:
    """Play chime asynchronously on wake-word or Alt+K trigger."""
    try:
        winsound.PlaySound(_CHIME_WAV, winsound.SND_MEMORY | winsound.SND_ASYNC)
    except Exception:
        pass


def synthesize_speech_bytes(text: str) -> bytes:
    """Synthesize Tamil/English speech via Edge-TTS with gTTS fallback."""
    import edge_tts
    from gtts import gTTS

    clean = re.sub(r"[*_`#>\[\]()]+", " ", (text or "")).strip()[:1000]
    if not clean:
        return b""
    voice = "ta-IN-PallaviNeural" if TAMIL_CHAR_RE.search(clean) else "en-IN-NeerjaExpressiveNeural"
    try:
        async def _gen() -> bytes:
            comm = edge_tts.Communicate(clean, voice)
            chunks: list[bytes] = []
            async for part in comm.stream():
                if part.get("type") == "audio":
                    chunks.append(part["data"])
            return b"".join(chunks)

        audio = asyncio.run(_gen())
        if audio:
            return audio
    except Exception:
        pass

    try:
        lang = "ta" if TAMIL_CHAR_RE.search(clean) else "en"
        buf = io.BytesIO()
        gTTS(text=clean, lang=lang).write_to_fp(buf)
        return buf.getvalue()
    except Exception:
        return b""


def play_mp3_bytes_blocking(mp3_bytes: bytes) -> None:
    """Play MP3 reply silently using Windows native winmm MCI."""
    if not mp3_bytes:
        return
    fd, tmp_path = tempfile.mkstemp(prefix="agentk_tts_", suffix=".mp3")
    os.close(fd)
    alias = f"agentk_{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "wb") as f:
            f.write(mp3_bytes)
        winmm = ctypes.windll.winmm
        winmm.mciSendStringW(f'open "{tmp_path}" type mpegvideo alias {alias}', None, 0, None)
        winmm.mciSendStringW(f"play {alias} wait", None, 0, None)
        winmm.mciSendStringW(f"close {alias}", None, 0, None)
    except Exception:
        pass
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def open_agent_k_dashboard() -> str:
    """Start Flask app.py silently if not running and open 127.0.0.1:5000 in Chrome."""
    def _port_open() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", 5000), timeout=0.4):
                return True
        except OSError:
            return False

    if not _port_open():
        venv_pyw = BASE_DIR / "venv" / "Scripts" / "pythonw.exe"
        py_exe = Path(sys.executable)
        runner = str(
            venv_pyw
            if venv_pyw.is_file()
            else (py_exe.with_name("pythonw.exe") if py_exe.with_name("pythonw.exe").is_file() else py_exe)
        )
        env = os.environ.copy()
        env["SPARK_NO_DEBUG"] = "1"
        env["PYTHONUTF8"] = "1"
        subprocess.Popen(
            [runner, str(BASE_DIR / "app.py")],
            cwd=str(BASE_DIR),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        for _ in range(30):
            if _port_open():
                break
            time.sleep(0.25)

    from agent.tools import _launch_real_windows_chrome

    return _launch_real_windows_chrome(APP_URL)


class FloatingVoiceHUD:
    """Thread-safe bottom-center glowing blue Voice Pill (#0b0f19 + #3b82f6 / #00f0ff)."""

    BG_COLOR = "#0b0f19"
    GLOW_OUTER = "#1d4ed8"
    GLOW_INNER = "#00f0ff"
    ACCENT_BLUE = "#3b82f6"

    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Agent K")
        self.root.overrideredirect(True)
        self.root.wm_attributes("-topmost", True)
        try:
            self.root.wm_attributes("-alpha", 0.94)
        except Exception:
            pass
        self.root.configure(bg=self.BG_COLOR)

        self.width = 480
        self.height = 84
        self._position_bottom_center()

        outer_glow = tk.Frame(self.root, bg=self.GLOW_OUTER, padx=1, pady=1)
        outer_glow.pack(fill="both", expand=True)
        inner_glow = tk.Frame(outer_glow, bg=self.GLOW_INNER, padx=1, pady=1)
        inner_glow.pack(fill="both", expand=True)
        core = tk.Frame(inner_glow, bg=self.BG_COLOR, padx=14, pady=8)
        core.pack(fill="both", expand=True)

        top_row = tk.Frame(core, bg=self.BG_COLOR)
        top_row.pack(fill="x")

        self.wave_canvas = tk.Canvas(
            top_row, width=64, height=26, bg=self.BG_COLOR, highlightthickness=0
        )
        self.wave_canvas.pack(side="left", padx=(0, 10))

        self.status_var = tk.StringVar(value="Agent K")
        self.status_lbl = tk.Label(
            top_row,
            textvariable=self.status_var,
            fg=self.GLOW_INNER,
            bg=self.BG_COLOR,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.status_lbl.pack(side="left", fill="x", expand=True)

        self.action_frame = tk.Frame(top_row, bg=self.BG_COLOR)
        self.action_frame.pack(side="right")

        self.close_btn = tk.Button(
            top_row,
            text="✕",
            command=self.hide,
            bg="#111827",
            fg="#64748b",
            bd=0,
            padx=6,
            pady=1,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.close_btn.pack(side="right", padx=(4, 0))

        self.text_var = tk.StringVar(value="Listening...")
        self.text_lbl = tk.Label(
            core,
            textvariable=self.text_var,
            fg="#e2e8f0",
            bg=self.BG_COLOR,
            font=("Segoe UI", 10),
            anchor="w",
            justify="left",
            wraplength=440,
        )
        self.text_lbl.pack(fill="x", pady=(4, 0))

        self._phase = 0.0
        self._mode = "idle"
        self._dismiss_job: str | None = None
        self._bars: list[int] = []
        bar_colors = [
            "#3b82f6",
            "#38bdf8",
            "#00f0ff",
            "#60a5fa",
            "#00f0ff",
            "#38bdf8",
            "#3b82f6",
            "#60a5fa",
        ]
        for idx, col in enumerate(bar_colors):
            x = 3 + idx * 7
            bar_id = self.wave_canvas.create_rectangle(x, 10, x + 4, 16, fill=col, width=0)
            self._bars.append(bar_id)

        self.root.withdraw()
        self.root.after(45, self._animate_wave)

    def _position_bottom_center(self) -> None:
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - self.width) // 2)
        y = max(0, sh - self.height - 56)
        self.root.geometry(f"{self.width}x{self.height}+{x}+{y}")

    def _force_topmost(self) -> None:
        """Ensure the floating pill sits above Chrome and all active desktop windows."""
        self.root.wm_attributes("-topmost", True)
        self.root.deiconify()
        self.root.lift()
        try:
            hwnd = self.root.winfo_id()
            ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
        except Exception:
            pass

    def _clear_approval_buttons(self) -> None:
        for child in self.action_frame.winfo_children():
            child.destroy()

    def show_voice_hud(
        self,
        status: str = "Agent K",
        subtitle: str = "Listening...",
        mode: str = "listening",
        auto_hide_ms: int = 0,
    ) -> None:
        """Main-thread method displaying/updating the glowing Voice Pill."""
        if self._dismiss_job is not None:
            try:
                self.root.after_cancel(self._dismiss_job)
            except Exception:
                pass
            self._dismiss_job = None
        self._clear_approval_buttons()
        self._mode = mode
        self.status_var.set(status)
        self.text_var.set((subtitle or "")[:145])
        self._position_bottom_center()
        self._force_topmost()
        if auto_hide_ms > 0:
            self._dismiss_job = self.root.after(auto_hide_ms, self.hide)

    def show_state(self, status: str, subtitle: str, mode: str = "listening", auto_hide_ms: int = 0) -> None:
        """Thread-safe popup trigger via root.after(0, show_voice_hud, ...)."""
        try:
            self.root.after(0, self.show_voice_hud, status, subtitle, mode, auto_hide_ms)
        except Exception:
            pass

    def _render_approval_ui(self, approval: dict[str, Any], decision_cb) -> None:
        self._clear_approval_buttons()
        self._mode = "paused"
        self.status_var.set("Confirm Action")
        self.text_var.set(str(approval.get("reason") or "Confirm critical action?"))
        tk.Button(
            self.action_frame,
            text="Approve",
            bg="#2563eb",
            fg="#ffffff",
            bd=0,
            padx=8,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            command=lambda: (self._clear_approval_buttons(), decision_cb("approve")),
        ).pack(side="left", padx=2)
        tk.Button(
            self.action_frame,
            text="Reject",
            bg="#dc2626",
            fg="#ffffff",
            bd=0,
            padx=8,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            command=lambda: (self._clear_approval_buttons(), decision_cb("reject")),
        ).pack(side="left", padx=2)
        self._position_bottom_center()
        self._force_topmost()

    def show_approval(self, approval: dict[str, Any], decision_cb) -> None:
        try:
            self.root.after(0, self._render_approval_ui, approval, decision_cb)
        except Exception:
            pass

    def hide(self) -> None:
        self._mode = "idle"
        self._clear_approval_buttons()
        self.root.withdraw()

    def hide_async(self) -> None:
        try:
            self.root.after(0, self.hide)
        except Exception:
            pass

    def _animate_wave(self) -> None:
        if self.root.state() != "withdrawn":
            self._phase += 0.34
            amp = {"listening": 10.5, "thinking": 6.5, "speaking": 11.0, "paused": 2.0}.get(
                self._mode, 2.0
            )
            for idx, bar_id in enumerate(self._bars):
                x = 3 + idx * 7
                h = 4 + abs(math.sin(self._phase + idx * 0.6)) * amp * 2
                y0 = max(2, 13 - h / 2)
                y1 = min(24, 13 + h / 2)
                self.wave_canvas.coords(bar_id, x, y0, x + 4, y1)
        self.root.after(45, self._animate_wave)


class DesktopVoiceAssistant:
    """Silent, logged wake-word ('Hey Agent K' / 'Nanba') + Alt+K desktop voice daemon."""

    def __init__(self, enable_mic: bool = True, enable_hotkey: bool = True) -> None:
        init_db()
        self.hud = FloatingVoiceHUD()
        self.enable_mic = enable_mic
        self.enable_hotkey = enable_hotkey
        self._stop_event = threading.Event()
        self._hotkey_event = threading.Event()
        self._exec_lock = threading.Lock()
        self._recognizer = sr.Recognizer()
        self._recognizer.dynamic_energy_threshold = True
        self._recognizer.pause_threshold = 0.65
        self._recognizer.non_speaking_duration = 0.35
        self._voice_history: list[dict[str, str]] = []

    def on_reminder_triggered(self, message: str) -> None:
        """Pop up the glowing blue HUD, speak the reminder aloud, and auto-hide in 2s."""
        play_wake_chime()
        spoken = f"Reminder: {message}"
        self.hud.show_state("Reminder", message, mode="speaking")
        play_mp3_bytes_blocking(synthesize_speech_bytes(spoken))
        self.hud.show_state("Reminder", message, mode="idle", auto_hide_ms=2000)

    def _on_hotkey_alt_k(self) -> None:
        """Global Alt+K trigger popping up the glowing Voice Pill immediately."""
        if self._exec_lock.locked():
            return
        log_voice_debug("Hotkey Alt+K pressed — activating Voice Pill")
        play_wake_chime()
        self.hud.show_state("Hey Agent K (Alt+K)", "Listening for command...", mode="listening")
        self._hotkey_event.set()

    def _transcribe_audio_data(self, audio_data: sr.AudioData, prefer_gemini: bool = False) -> str:
        """Transcribe SpeechRecognition AudioData via Gemini multimodal or Google Web Speech."""
        wav_bytes = audio_data.get_wav_data()
        if prefer_gemini:
            try:
                from app import transcribe_audio_with_gemini

                text = transcribe_audio_with_gemini(wav_bytes, "audio/wav", "auto")
                if text:
                    return text
            except Exception as exc:
                log_voice_debug(f"Gemini audio transcription fallback error: {exc}")

        try:
            return self._recognizer.recognize_google(audio_data, language="en-IN")
        except sr.UnknownValueError:
            return ""
        except Exception as exc:
            log_voice_debug(f"Google STT error: {exc}")
            return ""

    def process_voice_command(self, command_text: str) -> str:
        """Execute command via LangGraph (real Windows Chrome mode), speak reply, hide after 2s."""
        clean_cmd = (command_text or "").strip()
        if not clean_cmd:
            self.hud.hide_async()
            return ""

        log_voice_debug(f"Executing voice command: {clean_cmd!r}")
        with self._exec_lock:
            self.hud.show_state("Thinking...", clean_cmd, mode="thinking")
            reply_text = ""

            if is_dashboard_command(clean_cmd):
                reply_text = open_agent_k_dashboard()
            else:
                try:
                    from agent.brain import run_agent_stream

                    stream_gen = run_agent_stream(
                        clean_cmd,
                        chat_id=None,
                        context_history=self._voice_history[-6:],
                        execution_mode="desktop_overlay",
                    )
                    reply_text = self._consume_desktop_stream(stream_gen)
                except Exception as exc:
                    log_voice_debug("Command execution failed", exc)
                    reply_text = f"Sorry, I hit an issue: {exc}"

            if reply_text:
                self._voice_history.append({"role": "user", "content": clean_cmd})
                self._voice_history.append({"role": "assistant", "content": reply_text})
                self.hud.show_state("Speaking...", reply_text, mode="speaking")
                play_mp3_bytes_blocking(synthesize_speech_bytes(reply_text))
                self.hud.show_state("Done", reply_text, mode="idle", auto_hide_ms=2000)
            else:
                self.hud.hide_async()
            return reply_text

    def _consume_desktop_stream(self, stream_gen) -> str:
        from agent.brain import resume_agent_approval
        from agent.safety import complete_pending_approval

        final_reply = ""
        for event in stream_gen:
            if "status" in event and event["status"]:
                self.hud.show_state(event["status"], "", mode="thinking")

            if event.get("approval_required"):
                approval = event["approval_required"]
                decision_box: list[str] = []
                done_evt = threading.Event()

                def _decide(choice: str) -> None:
                    decision_box.append(choice)
                    done_evt.set()

                self.hud.show_approval(approval, _decide)
                done_evt.wait(timeout=60.0)
                chosen = decision_box[0] if decision_box else "reject"
                completed = complete_pending_approval(approval["approval_id"], chosen)
                if completed:
                    resumed = resume_agent_approval(
                        completed["thread_id"], completed["decision"], chat_id=None
                    )
                    return self._consume_desktop_stream(resumed)
                return "Action cancelled."

            if event.get("done"):
                final_reply = (event.get("reply") or "").strip()
        return final_reply

    def _handle_direct_listen(self, source: SoundDeviceMicrophone) -> None:
        """Listen for a spoken command right after Alt+K or standalone wake word."""
        self.hud.show_state("Hey Agent K", "Listening...", mode="listening")
        try:
            cmd_audio = self._recognizer.listen(source, timeout=6.0, phrase_time_limit=8)
        except sr.WaitTimeoutError:
            self.hud.show_state("No speech heard", "Hiding...", mode="idle", auto_hide_ms=1500)
            return
        except Exception as exc:
            log_voice_debug("Command listen error", exc)
            self.hud.hide_async()
            return

        self.hud.show_state("Processing...", "Understanding command...", mode="thinking")
        cmd = self._transcribe_audio_data(cmd_audio, prefer_gemini=True)
        if cmd:
            self.process_voice_command(cmd)
        else:
            self.hud.show_state("Didn't catch that", "Hiding...", mode="idle", auto_hide_ms=2000)

    def _mic_loop(self) -> None:
        """Dynamic-VAD background wake-word loop with full voice_debug.log diagnostics."""
        try:
            with SoundDeviceMicrophone() as source:
                self._recognizer.adjust_for_ambient_noise(source, duration=0.8)
                log_voice_debug(
                    f"Listening for wake word... (dynamic energy={self._recognizer.energy_threshold:.1f})"
                )

                while not self._stop_event.is_set():
                    if self._hotkey_event.is_set():
                        self._hotkey_event.clear()
                        self._handle_direct_listen(source)
                        continue

                    try:
                        audio = self._recognizer.listen(source, timeout=1.0, phrase_time_limit=3)
                    except sr.WaitTimeoutError:
                        continue
                    except Exception as exc:
                        log_voice_debug("Microphone read error in wake loop", exc)
                        time.sleep(0.5)
                        continue

                    if self._hotkey_event.is_set():
                        self._hotkey_event.clear()
                        self._handle_direct_listen(source)
                        continue

                    transcript = self._transcribe_audio_data(audio, prefer_gemini=False)
                    if transcript:
                        log_voice_debug(f"Heard speech: {transcript!r}")
                    matched, trailing = extract_post_wake_command(transcript)
                    if not matched:
                        # Check Tamil recognition if phonetic wake word "நண்பா" was spoken
                        if transcript:
                            try:
                                ta_text = self._recognizer.recognize_google(audio, language="ta-IN")
                                matched, trailing = extract_post_wake_command(ta_text)
                            except Exception:
                                pass

                    if not matched:
                        continue

                    log_voice_debug(f"Wake word matched! trailing={trailing!r}")
                    play_wake_chime()
                    if trailing:
                        self.process_voice_command(trailing)
                    else:
                        self._handle_direct_listen(source)
        except Exception as exc:
            log_voice_debug("Background listener crashed", exc)

    def _hotkey_only_loop(self) -> None:
        """Fallback listener if mic stream is disabled or manual Alt+K only."""
        while not self._stop_event.is_set():
            if self._hotkey_event.wait(timeout=0.5):
                self._hotkey_event.clear()
                try:
                    with SoundDeviceMicrophone() as source:
                        self._recognizer.adjust_for_ambient_noise(source, duration=0.3)
                        self._handle_direct_listen(source)
                except Exception as exc:
                    log_voice_debug("Hotkey mic capture error", exc)

    def run(self) -> None:
        """Start scheduler, Alt+K global hotkey, wake-word thread, and Tkinter HUD."""
        try:
            start_scheduler(notify_callback=self.on_reminder_triggered)
            if self.enable_hotkey:
                try:
                    import keyboard

                    keyboard.add_hotkey("alt+k", self._on_hotkey_alt_k)
                    log_voice_debug("Registered global hotkey Alt+K")
                except Exception as exc:
                    log_voice_debug("Failed to register global Alt+K hotkey", exc)

            if self.enable_mic:
                threading.Thread(target=self._mic_loop, name="AgentK-WakeMic", daemon=True).start()
            elif self.enable_hotkey:
                threading.Thread(
                    target=self._hotkey_only_loop, name="AgentK-HotkeyMic", daemon=True
                ).start()

            self.hud.root.mainloop()
        except Exception as exc:
            log_voice_debug("DesktopVoiceAssistant mainloop error", exc)
        finally:
            self.stop()

    def stop(self) -> None:
        self._stop_event.set()
        stop_scheduler()
        if self.enable_hotkey:
            try:
                import keyboard

                keyboard.unhook_all_hotkeys()
            except Exception:
                pass
        try:
            self.hud.root.after(0, self.hud.root.quit)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        mutex_handle = acquire_single_instance_mutex()
        if mutex_handle is None:
            log_voice_debug("Duplicate instance prevented by mutex; exiting cleanly.")
            raise SystemExit(0)
        log_voice_debug("Starting DesktopVoiceAssistant...")
        assistant = DesktopVoiceAssistant(enable_mic=True, enable_hotkey=True)
        assistant.run()
    except SystemExit:
        raise
    except Exception as fatal_exc:
        log_voice_debug("Unhandled exception in desktop_voice_assistant.py", fatal_exc)
        raise
