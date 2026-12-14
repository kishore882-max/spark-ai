"""LangGraph ReAct brain, Gemini key router, and local Ollama fallback for Agent K."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
import queue
import random
import re
import threading
import time
import urllib.parse
import uuid
from typing import Annotated, Any, AsyncGenerator, Generator, TypedDict

from dotenv import load_dotenv
import httpx
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt
import requests

from agent.live import (
    AgentStoppedError,
    check_cancelled,
    emit_action_log,
    is_thread_cancelled,
    push_thread_event,
    register_thread_queue,
    reset_current_thread_id,
    reset_execution_mode,
    set_current_thread_id,
    set_execution_mode,
    unregister_thread_queue,
    wait_if_paused_for_control,
)
from agent.memory import (
    BASE_DIR,
    get_all_user_preferences,
    get_checkpoint_saver,
    init_db,
    log_tool_execution,
)
from agent.safety import create_pending_approval, is_sensitive_tool
from agent.tools import AGENT_TOOLS, TOOLS_BY_NAME

MAX_AGENT_STEPS = 6
OLLAMA_TAGS_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/tags"
OLLAMA_CHAT_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"
PREFERRED_OLLAMA_MODELS = ("gemma4:e4b", "llama3-gradient:8b", "gemma4:latest")

load_dotenv(BASE_DIR / ".env")

SYSTEM_PROMPT_PATH = BASE_DIR / "system_prompt.txt"
DEFAULT_SYSTEM_PROMPT = (
    "You are Agent K, a helpful bilingual AI assistant for Windows that communicates naturally "
    "in Tamil script, English, or Tanglish matching the user's style."
)

DEFAULT_FALLBACK_MODELS = [
    "gemini-3.1-flash-lite-preview",
    "gemini-3-flash-preview",
    "gemini-3.8-flash",
    "gemma-4-26b-a4b-it",
]

_KEY_LOCK = threading.Lock()
_ACTIVE_KEY_INDEX = 0


def load_api_keys() -> list[str]:
    """Load and deduplicate Gemini API keys from environment variables."""
    keys: list[str] = []
    multi_keys = os.getenv("GEMINI_API_KEYS", "")
    single_key = os.getenv("AI_API_KEY", "")

    for raw in multi_keys.split(","):
        cleaned = raw.strip()
        if cleaned and cleaned != "your-api-key-here" and cleaned not in keys:
            keys.append(cleaned)

    cleaned_single = single_key.strip()
    if cleaned_single and cleaned_single != "your-api-key-here" and cleaned_single not in keys:
        keys.append(cleaned_single)

    return keys


def get_rotated_api_keys() -> list[tuple[int, str]]:
    """Return configured keys ordered starting from the currently active key."""
    keys = load_api_keys()
    if not keys:
        return []
    with _KEY_LOCK:
        start = _ACTIVE_KEY_INDEX % len(keys)
    ordered: list[tuple[int, str]] = []
    for offset in range(len(keys)):
        idx = (start + offset) % len(keys)
        ordered.append((idx, keys[idx]))
    return ordered


def advance_active_api_key(failed_idx: int, total_keys: int) -> None:
    """Advance the sticky key pointer after a quota, rate-limit, or auth error."""
    global _ACTIVE_KEY_INDEX
    if total_keys <= 1:
        return
    with _KEY_LOCK:
        if (_ACTIVE_KEY_INDEX % total_keys) == (failed_idx % total_keys):
            _ACTIVE_KEY_INDEX = (failed_idx + 1) % total_keys


def build_model_candidates() -> list[str]:
    """Return the primary model followed by ordered fallback models."""
    primary = (os.getenv("AI_MODEL") or "gemini-flash-lite-latest").strip()
    env_fallbacks = os.getenv("AI_FALLBACK_MODELS", "")

    candidates: list[str] = [primary] if primary else []
    fallback_list = (
        [item.strip() for item in env_fallbacks.split(",") if item.strip()]
        if env_fallbacks.strip()
        else list(DEFAULT_FALLBACK_MODELS)
    )
    for item in fallback_list:
        if item and item not in candidates:
            candidates.append(item)
    return candidates or ["gemini-flash-lite-latest"]


def is_key_rotation_error(status_code: int | None, err_text: str) -> bool:
    """Return True if an error justifies trying the next API key."""
    if status_code in (401, 403, 429, 500, 502, 503, 504):
        return True
    lower = (err_text or "").lower()
    keywords = (
        "resource_exhausted",
        "resource exhausted",
        "quota",
        "rate limit",
        "429",
        "api key",
        "api_key",
        "permission denied",
        "unauthorized",
        "overloaded",
        "unavailable",
        "high demand",
    )
    return any(k in lower for k in keywords)


def is_model_retry_error(status_code: int | None, err_text: str) -> bool:
    """Return True when the model itself is overloaded or unsupported and fallback should run."""
    if status_code in (400, 404, 429, 500, 502, 503, 504):
        return True
    lower = (err_text or "").lower()
    return any(
        k in lower
        for k in (
            "not found",
            "does not exist",
            "high demand",
            "overloaded",
            "try again",
            "function calling",
            "tools are not supported",
            "developer instruction is not enabled",
        )
    )


def is_rate_limit_error(raw_error: str) -> bool:
    """Return True if an upstream error indicates Gemini quota or HTTP 429 throttling."""
    lower = (raw_error or "").lower()
    return any(k in lower for k in ("resource_exhausted", "quota", "rate limit", "too many requests", "429"))


def format_friendly_api_error(raw_error: str) -> str:
    """Translate raw Gemini/network errors into short user-friendly messages."""
    lower = (raw_error or "").lower()
    if is_rate_limit_error(lower):
        return "API quota limit reached (429). Please wait a few seconds and retry."
    if any(k in lower for k in ("api_key", "api key", "permission", "unauthorized", "401", "403")):
        return "API key rejected. Please verify GEMINI_API_KEYS in .env."
    if any(k in lower for k in ("timed out", "timeout", "connection", "offline")):
        return "Could not reach cloud Gemini or local Ollama."
    return "Unable to complete response right now. Please try again."


def extract_text_from_content(content: Any) -> str:
    """Extract clean plain text from string or structured LangChain message blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        cleaned = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        return cleaned
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                block_type = str(item.get("type") or "").lower()
                if block_type == "thinking":
                    continue
                if block_type == "text" or "text" in item:
                    text_val = item.get("text")
                    if isinstance(text_val, str):
                        parts.append(text_val)
        return re.sub(r"<think>.*?</think>", "", "".join(parts), flags=re.DOTALL).strip()
    return str(content).strip()


def load_agent_system_prompt() -> str:
    """Load system_prompt.txt and enrich it with Agent K instructions and saved preferences."""
    try:
        base_prompt = SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        base_prompt = DEFAULT_SYSTEM_PROMPT

    now = datetime.now()
    current_date = now.strftime("%A, %B %d, %Y")
    current_time = now.strftime("%I:%M %p")

    prefs = get_all_user_preferences()
    pref_block = ""
    if prefs:
        pref_lines = "\n".join(f"- {k}: {v}" for k, v in prefs.items())
        pref_block = f"\n\nSaved User Preferences (from persistent memory):\n{pref_lines}"

    agent_rules = (
        "\n\nYou are Agent K, an autonomous Windows desktop assistant powered by tools.\n"
        "Available tools:\n"
        "- `file_manager`: List, read, search, write, mkdir, delete, or move files on Windows.\n"
        "- `web_scraper`: Search DuckDuckGo or fetch & parse web page contents headlessly via BeautifulSoup4.\n"
        "- `get_weather_forecast`: Get hourly temperature forecast (Celsius) for a city and date (YYYY-MM-DD) via geopy + Open-Meteo.\n"
        "- `browser_controller`: Control Agent K's persistent signed-in Chrome browser via Playwright (open URLs, search inside sites like YouTube/Gmail, read pages, click buttons, fill forms, submit).\n"
        "- `desktop_controller`: Control Windows desktop GUI via PyAutoGUI (`screenshot`, `screen_info`, `type`, `hotkey`, `click`, `move`, `volume`).\n"
        "- `screen_vision`: Capture live Windows screen via `mss` + Gemini vision to read text, IDE/VS Code errors, and find screen coordinates.\n"
        "- `code_project_manager`: Scaffold Python/C/web projects, write/read files, compile/run code, and run Git (`init`, `add`, `commit`, `push`).\n"
        "- `doc_studio`: Read/summarize PDFs (`read_pdf`) and create `.pptx` presentations (`create_ppt`) or study notes (`create_notes`) on Desktop/Documents.\n"
        "- `scheduler_tool`: Set, list, or cancel proactive background reminders (`set`, `list`, `cancel`).\n"
        "- `adb_bridge`: Check connected Android phone battery, list/pull files, or run ADB commands (`devices`, `battery`, `list_files`, `pull`, `shell`).\n"
        "- `run_terminal`: Execute PowerShell commands inside the workspace.\n"
        "- `app_launcher`: Open Windows apps (VS Code, Chrome, Explorer, Calculator, Notepad, etc.) or URLs.\n"
        "- `memory_tool`: Save or recall persistent user preferences in SQLite.\n"
        "\nOperational rules (CRITICAL FOR INTENT & ACCURACY):\n"
        "1. Parse the user's exact intent carefully in English, Tamil script, or Tanglish. For normal conversation, coding Q&A, greetings, or explanations, reply directly without calling tools.\n"
        "2. NEVER open a random or wrong website. Always target the EXACT site or app requested:\n"
        "   - 'YouTube' -> `https://www.youtube.com` | 'Gmail' -> `https://mail.google.com` | 'GitHub' -> `https://github.com` | 'IRCTC' -> `https://www.irctc.co.in` | 'LeetCode' -> `https://leetcode.com`\n"
        "   - Search inside a site (e.g., 'play Leo BGM on YouTube', 'YouTube la Leo BGM podu', 'search Python docs'): pass `action='search'` with the EXACT target site `url` (e.g. `https://www.youtube.com` or `https://www.google.com`) and the EXACT `query` (e.g. `'Leo BGM'`, `'Python docs'`). For 'play <song/video> on YouTube', first call `browser_controller(action='search', url='https://www.youtube.com', query='<exact query>')`, then click the matching video title or `'first video'`.\n"
        "   - Plain 'Open Chrome' -> `browser_controller(action='open', url='https://www.google.com')`.\n"
        "3. Desktop vs Browser routing: When the user asks to open a desktop app (Notepad, Calculator, VS Code, Terminal, Explorer, Paint) or type/press hotkeys on the desktop (e.g., 'open Notepad and type hello', 'Notepad open panni ... type pannu'), call `app_launcher` + `desktop_controller` directly — NEVER open a web browser for desktop app commands.\n"
        "4. When the user requests a critical action (deleting files, clicking Send on Gmail, submitting forms), issue the tool call directly so the approval gate can confirm with the user; do not refuse in plain text.\n"
        "5. Never fabricate command output, browser actions, or file contents—report only observed tool results.\n"
        f"\n[System Context: Today's date is {current_date}, local time is {current_time}. Use this only if time-sensitive.]"
    )
    return base_prompt + pref_block + agent_rules


def _list_ollama_models() -> list[str]:
    """Query local Ollama for installed models, returning ordered candidates."""
    try:
        resp = requests.get(OLLAMA_TAGS_URL, timeout=2.5)
        if not resp.ok:
            return []
        raw_models = [
            m.get("name", "")
            for m in resp.json().get("models", [])
            if isinstance(m, dict) and m.get("name")
        ]
        ordered: list[str] = []
        for pref in PREFERRED_OLLAMA_MODELS:
            if pref in raw_models and pref not in ordered:
                ordered.append(pref)
        for name in raw_models:
            if name not in ordered:
                ordered.append(name)
        return ordered
    except Exception:
        return []


def _to_ollama_messages(messages: list[AnyMessage]) -> list[dict[str, str]]:
    """Convert LangChain message objects into standard Ollama chat dicts."""
    converted: list[dict[str, str]] = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            converted.append({"role": "system", "content": extract_text_from_content(msg.content)})
        elif isinstance(msg, HumanMessage):
            converted.append({"role": "user", "content": extract_text_from_content(msg.content)})
        elif isinstance(msg, AIMessage):
            text = extract_text_from_content(msg.content)
            if not text and getattr(msg, "tool_calls", None):
                calls = ", ".join(tc.get("name", "") for tc in msg.tool_calls)
                text = f"[Planned tool call: {calls}]"
            if text:
                converted.append({"role": "assistant", "content": text})
        elif isinstance(msg, ToolMessage):
            converted.append(
                {
                    "role": "user",
                    "content": f"[Tool output from {msg.name or 'tool'}]:\n{extract_text_from_content(msg.content)}",
                }
            )
    return converted


def _invoke_ollama_fallback(messages: list[AnyMessage]) -> tuple[AIMessage, str]:
    """Invoke a local Ollama model cleanly when offline or all Gemini keys fail."""
    models = _list_ollama_models()
    if not models:
        raise RuntimeError("Offline or Gemini unavailable, and no local Ollama models are running.")

    ollama_msgs = _to_ollama_messages(messages)
    last_err = "Ollama request failed"
    for model_name in models[:3]:
        try:
            resp = requests.post(
                OLLAMA_CHAT_URL,
                json={"model": model_name, "messages": ollama_msgs, "stream": False},
                timeout=90,
            )
            if not resp.ok:
                last_err = f"Ollama HTTP {resp.status_code}: {resp.text[:200]}"
                continue
            data = resp.json()
            reply = extract_text_from_content(data.get("message", {}).get("content", ""))
            if reply:
                return AIMessage(content=reply), f"ollama/{model_name}"
        except Exception as exc:
            last_err = str(exc)

    raise RuntimeError(last_err)


PUBLIC_SAFE_TOOLS = [t for t in AGENT_TOOLS if t.name in {"web_scraper", "get_weather_forecast", "memory_tool"}]
PUBLIC_SAFE_TOOL_NAMES = {t.name for t in PUBLIC_SAFE_TOOLS}


_ASYNC_CLIENT_LOCK = threading.Lock()
_SHARED_ASYNC_CLIENTS: dict[int, httpx.AsyncClient] = {}
_UPSTREAM_SEMS: dict[int, asyncio.Semaphore] = {}
UPSTREAM_CONCURRENCY_LIMIT = max(1, int((os.getenv("UPSTREAM_CONCURRENCY_LIMIT") or "32").strip()))


def get_async_http_client() -> httpx.AsyncClient:
    """Return a shared pooled httpx.AsyncClient bound to the current asyncio loop."""
    loop = asyncio.get_running_loop()
    key = id(loop)
    client = _SHARED_ASYNC_CLIENTS.get(key)
    if client is not None and not client.is_closed:
        return client
    with _ASYNC_CLIENT_LOCK:
        client = _SHARED_ASYNC_CLIENTS.get(key)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=300, max_keepalive_connections=100),
                timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=15.0),
            )
            _SHARED_ASYNC_CLIENTS[key] = client
        return client


def get_upstream_semaphore() -> asyncio.Semaphore:
    """Return a bounded asyncio.Semaphore throttling concurrent upstream Gemini calls per loop."""
    loop = asyncio.get_running_loop()
    key = id(loop)
    sem = _UPSTREAM_SEMS.get(key)
    if sem is None:
        sem = asyncio.Semaphore(UPSTREAM_CONCURRENCY_LIMIT)
        _UPSTREAM_SEMS[key] = sem
    return sem


def compute_backoff_delay(attempt: int, base: float = 0.4, cap: float = 4.0) -> float:
    """Compute exponential backoff with uniform jitter for 429/503 retries."""
    return min(cap, base * (2 ** attempt)) + random.uniform(0.05, 0.25)


async def _invoke_ollama_fallback_async(messages: list[AnyMessage]) -> tuple[AIMessage, str]:
    """Invoke local Ollama asynchronously via shared pooled httpx.AsyncClient."""
    models = _list_ollama_models()
    if not models:
        raise RuntimeError("No local Ollama models found.")

    ollama_msgs = _to_ollama_messages(messages)
    client = get_async_http_client()
    last_err = "Ollama request failed"
    for model_name in models[:3]:
        try:
            resp = await client.post(
                OLLAMA_CHAT_URL,
                json={"model": model_name, "messages": ollama_msgs, "stream": False},
                timeout=90.0,
            )
            if resp.status_code >= 400:
                last_err = f"Ollama HTTP {resp.status_code}: {resp.text[:200]}"
                continue
            data = resp.json()
            reply = extract_text_from_content(data.get("message", {}).get("content", ""))
            if reply:
                return AIMessage(content=reply), f"ollama/{model_name}"
        except Exception as exc:
            last_err = str(exc)

    raise RuntimeError(last_err)


def _invoke_gemini_with_rotation(
    messages: list[AnyMessage],
    bind_tools: bool = True,
    allowed_tools: list[Any] | None = None,
) -> tuple[AIMessage, str, bool]:
    """Invoke ChatGoogleGenerativeAI with key rotation, exponential backoff, and Ollama fallback."""
    candidates = build_model_candidates()
    rotated_keys = get_rotated_api_keys()
    last_error = "No Gemini API key configured."
    tools_to_bind = allowed_tools if allowed_tools is not None else AGENT_TOOLS

    if rotated_keys:
        for model_name in candidates:
            supports_tools = bind_tools and bool(tools_to_bind) and not model_name.lower().startswith("gemma")
            model_had_non_key_failure = False

            for key_idx, api_key in rotated_keys:
                for attempt in range(2):
                    try:
                        llm = ChatGoogleGenerativeAI(
                            model=model_name,
                            google_api_key=api_key,
                            temperature=0.6,
                            timeout=18,
                        )
                        runnable = llm.bind_tools(tools_to_bind) if supports_tools else llm
                        response = runnable.invoke(messages)
                        if isinstance(response, AIMessage):
                            return response, model_name, False
                        return AIMessage(content=extract_text_from_content(response)), model_name, False
                    except Exception as exc:
                        err_text = str(exc)
                        last_error = err_text
                        if is_key_rotation_error(None, err_text):
                            advance_active_api_key(key_idx, len(rotated_keys))
                            if attempt == 0 and is_rate_limit_error(err_text):
                                time.sleep(compute_backoff_delay(attempt, base=0.25, cap=1.5))
                            break
                        if is_model_retry_error(None, err_text):
                            if attempt == 0:
                                time.sleep(compute_backoff_delay(attempt, base=0.25, cap=1.5))
                                continue
                            model_had_non_key_failure = True
                            break
                        model_had_non_key_failure = True
                        break

            if model_had_non_key_failure:
                continue

    # Offline / all Gemini keys exhausted fallback -> Local Ollama
    try:
        ollama_msg, ollama_model = _invoke_ollama_fallback(messages)
        return ollama_msg, ollama_model, True
    except Exception as ollama_exc:
        raise RuntimeError(f"Gemini error: {last_error} | Fallback error: {ollama_exc}") from ollama_exc


def _extract_urls_from_text(text: str) -> list[dict[str, str]]:
    """Extract unique HTTP(S) URLs from web_scraper results for UI source chips."""
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in re.findall(r"https?://[^\s\)\]>\"']+", text or ""):
        url = match.rstrip(".,;:")
        if url in seen:
            continue
        seen.add(url)
        domain = urllib.parse.urlparse(url).netloc.replace("www.", "") or url
        found.append({"title": domain, "url": url})
        if len(found) >= 5:
            break
    return found


class AgentState(TypedDict):
    """LangGraph workflow state persisted per turn thread in SQLite."""

    messages: Annotated[list[AnyMessage], add_messages]
    chat_id: str | None
    thread_id: str
    pending_approval: dict[str, Any] | None
    approval_decision: str | None
    final_text: str
    model_used: str
    used_fallback: bool
    sources: list[dict[str, str]]
    turn_steps: int
    execution_mode: str
    public_mode: bool


def planner_agent(state: AgentState) -> dict[str, Any]:
    """Reason over conversation history and decide tool calls or final answer."""
    thread_id = state.get("thread_id", "")
    check_cancelled(thread_id)
    steps = int(state.get("turn_steps") or 0)
    messages = state.get("messages", [])
    is_public = bool(state.get("public_mode"))

    # Safety cap prevents runaway loops by asking LLM for final answer without tools.
    allow_tools = steps < MAX_AGENT_STEPS
    ai_msg, model_used, used_fallback = _invoke_gemini_with_rotation(
        messages,
        bind_tools=allow_tools,
        allowed_tools=PUBLIC_SAFE_TOOLS if is_public else AGENT_TOOLS,
    )
    check_cancelled(thread_id)

    update: dict[str, Any] = {
        "messages": [ai_msg],
        "model_used": model_used,
        "used_fallback": bool(state.get("used_fallback")) or used_fallback,
        "turn_steps": steps + 1,
    }
    if not getattr(ai_msg, "tool_calls", None):
        update["final_text"] = extract_text_from_content(ai_msg.content)
    return update


def route_after_planner(state: AgentState) -> str:
    """Route to human_approval_gate if tools were requested, otherwise final_responder."""
    messages = state.get("messages") or []
    last_msg = messages[-1] if messages else None
    if (
        isinstance(last_msg, AIMessage)
        and getattr(last_msg, "tool_calls", None)
        and int(state.get("turn_steps") or 0) <= MAX_AGENT_STEPS
    ):
        return "human_approval_gate"
    return "final_responder"


def human_approval_gate(state: AgentState) -> dict[str, Any]:
    """Pause execution for HITL confirmation whenever a sensitive tool is called."""
    messages = state.get("messages") or []
    last_msg = messages[-1] if messages else None
    tool_calls = getattr(last_msg, "tool_calls", None) if isinstance(last_msg, AIMessage) else None

    sensitive_calls = [
        tc for tc in (tool_calls or []) if is_sensitive_tool(tc.get("name", ""), tc.get("args", {}))
    ]
    if not sensitive_calls:
        return {"pending_approval": None, "approval_decision": "approved"}

    first_call = sensitive_calls[0]
    tool_name = str(first_call.get("name") or "")
    tool_args = dict(first_call.get("args") or {})
    if len(sensitive_calls) > 1:
        tool_args["additional_actions"] = [
            {"tool_name": c.get("name"), "args": c.get("args")} for c in sensitive_calls[1:]
        ]

    approval_payload = create_pending_approval(
        chat_id=state.get("chat_id"),
        thread_id=state.get("thread_id", ""),
        tool_name=tool_name,
        args=tool_args,
    )
    resume_value = interrupt(approval_payload)

    decision = "rejected"
    if isinstance(resume_value, dict):
        raw = str(resume_value.get("decision") or "").strip().lower()
        if raw in ("approve", "approved"):
            decision = "approved"
    elif isinstance(resume_value, str) and resume_value.strip().lower() in ("approve", "approved"):
        decision = "approved"

    return {
        "pending_approval": approval_payload,
        "approval_decision": decision,
    }


LIVE_SCREEN_TOOLS = {"browser_controller", "desktop_controller", "app_launcher"}


def _friendly_tool_status(tool_name: str, args: dict[str, Any] | None = None) -> tuple[str, str]:
    """Return (surface, human-friendly status message) for Action Card UI without raw JSON."""
    args = args or {}
    if tool_name == "browser_controller":
        act = str(args.get("action") or "open").lower()
        target = args.get("url") or args.get("query") or args.get("selector_or_text") or ""
        if act == "open":
            return "browser", f"Opening Chrome -> {target}"
        if act == "search":
            return "browser", f"Searching in Chrome for '{args.get('query', '')}'"
        if act == "read_page":
            return "browser", "Reading Chrome page content..."
        return "browser", f"Automating Chrome ({act.replace('_', ' ')})..."
    if tool_name == "desktop_controller":
        act = str(args.get("action") or "screen_info").lower()
        if act == "screenshot":
            return "desktop", "Capturing desktop screen..."
        if act == "volume":
            return "desktop", f"Adjusting system volume..."
        return "desktop", f"Controlling Windows desktop ({act})..."
    if tool_name == "app_launcher":
        return "desktop", f"Launching {args.get('target', 'application')}..."
    if tool_name == "web_scraper":
        return "browser", f"Searching the web for '{args.get('query_or_url', '')}'..."
    if tool_name == "get_weather_forecast":
        return "browser", f"Checking weather for {args.get('location', 'location')}..."
    if tool_name == "file_manager":
        return "desktop", f"Running file {args.get('action', 'operation')}..."
    if tool_name == "run_terminal":
        return "desktop", "Running PowerShell command..."
    return "desktop", f"Running {tool_name}..."


def tool_executor(state: AgentState) -> dict[str, Any]:
    """Execute safe or user-approved tool calls, stream live logs, and record tool logs in SQLite."""
    messages = state.get("messages") or []
    last_msg = messages[-1] if messages else None
    tool_calls = getattr(last_msg, "tool_calls", None) if isinstance(last_msg, AIMessage) else []

    chat_id = state.get("chat_id")
    thread_id = state.get("thread_id", "")
    approval_decision = state.get("approval_decision") or "approved"
    is_public = bool(state.get("public_mode"))

    tool_messages: list[ToolMessage] = []
    sources = list(state.get("sources") or [])
    token = set_current_thread_id(thread_id)
    exec_token = set_execution_mode(state.get("execution_mode") or "web_chat")

    try:
        for tc in tool_calls or []:
            wait_if_paused_for_control(thread_id)
            name = str(tc.get("name") or "")
            args = dict(tc.get("args") or {})
            call_id = str(tc.get("id") or uuid.uuid4())

            if is_public and name not in PUBLIC_SAFE_TOOL_NAMES:
                blocked_msg = f"Tool '{name}' is disabled in PUBLIC_MODE."
                log_tool_execution(chat_id, thread_id, name, args, blocked_msg, "blocked")
                tool_messages.append(ToolMessage(content=blocked_msg, tool_call_id=call_id, name=name))
                continue

            if is_sensitive_tool(name, args) and approval_decision != "approved":
                msg = (
                    f"User rejected '{name}'. Do NOT run or retry this sensitive action unless the user "
                    "explicitly asks again. Politely acknowledge the rejection and continue or offer help."
                )
                emit_action_log(name, f"Cancelled by user: {name}", level="warn", thread_id=thread_id)
                log_tool_execution(chat_id, thread_id, name, args, msg, "rejected")
                tool_messages.append(ToolMessage(content=msg, tool_call_id=call_id, name=name))
                continue

            surface, friendly_status = _friendly_tool_status(name, args)
            evt_payload: dict[str, Any] = {
                "status": friendly_status,
                "thread_id": thread_id,
            }
            if name in LIVE_SCREEN_TOOLS:
                evt_payload["action_card"] = {
                    "surface": surface,
                    "tool": name,
                    "status": friendly_status,
                }
            push_thread_event(thread_id, evt_payload)
            if name in ("file_manager", "web_scraper", "run_terminal", "memory_tool"):
                emit_action_log(name, friendly_status, thread_id=thread_id)

            tool_fn = TOOLS_BY_NAME.get(name)
            if tool_fn is None:
                err_msg = f"Unknown tool: {name}"
                emit_action_log(name, err_msg, level="error", thread_id=thread_id)
                log_tool_execution(chat_id, thread_id, name, args, err_msg, "error")
                tool_messages.append(ToolMessage(content=err_msg, tool_call_id=call_id, name=name))
                continue

            try:
                output = tool_fn.invoke(args)
                output_text = str(output)
                status = "error" if output_text.startswith(("Error:", "Refused:", "Failed")) else "success"
                summary_line = output_text.splitlines()[0][:120] if output_text else "Completed"
                emit_action_log(
                    name,
                    f"Done: {summary_line}",
                    level="error" if status == "error" else "done",
                    thread_id=thread_id,
                )
                log_tool_execution(chat_id, thread_id, name, args, output_text, status)
                if name == "web_scraper":
                    for src in _extract_urls_from_text(output_text):
                        if all(existing.get("url") != src["url"] for existing in sources):
                            sources.append(src)
                tool_messages.append(
                    ToolMessage(content=output_text[:6000], tool_call_id=call_id, name=name)
                )
            except AgentStoppedError:
                raise
            except Exception as exc:
                err_msg = f"Tool '{name}' failed: {exc}"
                emit_action_log(name, err_msg, level="error", thread_id=thread_id)
                log_tool_execution(chat_id, thread_id, name, args, err_msg, "error")
                tool_messages.append(ToolMessage(content=err_msg, tool_call_id=call_id, name=name))
    finally:
        reset_execution_mode(exec_token)
        reset_current_thread_id(token)

    return {
        "messages": tool_messages,
        "pending_approval": None,
        "approval_decision": None,
        "sources": sources,
    }


def final_responder(state: AgentState) -> dict[str, Any]:
    """Ensure a clean final user-facing answer exists at the end of the workflow."""
    text = (state.get("final_text") or "").strip()
    if text:
        return {"final_text": text}

    messages = state.get("messages") or []
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
            extracted = extract_text_from_content(msg.content)
            if extracted:
                return {"final_text": extracted}

    ai_msg, model_used, used_fallback = _invoke_gemini_with_rotation(messages, bind_tools=False)
    return {
        "messages": [ai_msg],
        "final_text": extract_text_from_content(ai_msg.content),
        "model_used": model_used,
        "used_fallback": bool(state.get("used_fallback")) or used_fallback,
    }


_GRAPH_LOCK = threading.Lock()
_COMPILED_GRAPH = None


def get_agent_graph():
    """Compile and cache the LangGraph StateGraph with SQLite checkpoint persistence."""
    global _COMPILED_GRAPH
    with _GRAPH_LOCK:
        if _COMPILED_GRAPH is not None:
            return _COMPILED_GRAPH

        init_db()
        builder = StateGraph(AgentState)
        builder.add_node("planner_agent", planner_agent)
        builder.add_node("human_approval_gate", human_approval_gate)
        builder.add_node("tool_executor", tool_executor)
        builder.add_node("final_responder", final_responder)

        builder.add_edge(START, "planner_agent")
        builder.add_conditional_edges(
            "planner_agent",
            route_after_planner,
            {
                "human_approval_gate": "human_approval_gate",
                "final_responder": "final_responder",
            },
        )
        builder.add_edge("human_approval_gate", "tool_executor")
        builder.add_edge("tool_executor", "planner_agent")
        builder.add_edge("final_responder", END)

        _COMPILED_GRAPH = builder.compile(checkpointer=get_checkpoint_saver())
        return _COMPILED_GRAPH


def _build_initial_messages(
    user_message: str,
    context_history: list[dict[str, str]] | None = None,
) -> list[AnyMessage]:
    """Assemble SystemMessage, recent DB history, and current HumanMessage."""
    msgs: list[AnyMessage] = [SystemMessage(content=load_agent_system_prompt())]
    for turn in context_history or []:
        content = (turn.get("content") or "").strip()
        if not content:
            continue
        if turn.get("role") == "user":
            msgs.append(HumanMessage(content=content))
        else:
            msgs.append(AIMessage(content=content))
    msgs.append(HumanMessage(content=user_message))
    return msgs


def _stream_graph_execution(
    graph_input: Any,
    thread_id: str,
    chat_id: str | None,
    session_id: str | None = None,
) -> Generator[dict[str, Any], None, None]:
    """Drive graph.stream(updates) in a worker thread so live action logs stream instantaneously."""
    graph = get_agent_graph()
    config = {"configurable": {"thread_id": thread_id}}
    event_q: queue.Queue[dict[str, Any]] = queue.Queue()
    register_thread_queue(thread_id, event_q, chat_id=chat_id, session_id=session_id)

    yield {"status": "Thinking...", "thread_id": thread_id}

    final_state: dict[str, Any] = {}
    worker_error: list[BaseException] = []
    interrupted_flag: list[bool] = [False]

    cancelled_flag: list[bool] = [False]

    def _run_graph() -> None:
        try:
            for chunk in graph.stream(graph_input, config=config, stream_mode="updates"):
                if is_thread_cancelled(thread_id):
                    cancelled_flag[0] = True
                    return
                if not isinstance(chunk, dict):
                    continue

                if "__interrupt__" in chunk:
                    interrupts = chunk.get("__interrupt__") or ()
                    payload = None
                    if interrupts:
                        first = interrupts[0]
                        payload = getattr(first, "value", first)
                    interrupted_flag[0] = True
                    event_q.put(
                        {
                            "_graph_event": {
                                "status": "Waiting for approval...",
                                "approval_required": payload,
                                "thread_id": thread_id,
                                "chat_id": chat_id,
                            }
                        }
                    )
                    return

                if "planner_agent" in chunk:
                    node_out = chunk["planner_agent"] or {}
                    final_state.update(node_out)
                    msgs = node_out.get("messages") or []
                    last_ai = msgs[-1] if msgs else None
                    if isinstance(last_ai, AIMessage) and getattr(last_ai, "tool_calls", None):
                        first_tc = last_ai.tool_calls[0]
                        has_sensitive = any(
                            is_sensitive_tool(tc.get("name", ""), tc.get("args", {}))
                            for tc in last_ai.tool_calls
                        )
                        if not has_sensitive:
                            tname = first_tc.get("name", "")
                            surface, friendly = _friendly_tool_status(tname, first_tc.get("args", {}))
                            ge_payload: dict[str, Any] = {"status": friendly, "thread_id": thread_id}
                            if tname in LIVE_SCREEN_TOOLS:
                                ge_payload["action_card"] = {
                                    "surface": surface,
                                    "tool": tname,
                                    "status": friendly,
                                }
                            event_q.put({"_graph_event": ge_payload})

                if "tool_executor" in chunk:
                    node_out = chunk["tool_executor"] or {}
                    final_state.update(node_out)
                    event_q.put({"_graph_event": {"status": "Thinking...", "thread_id": thread_id}})

                if "final_responder" in chunk:
                    node_out = chunk["final_responder"] or {}
                    final_state.update(node_out)
        except AgentStoppedError:
            cancelled_flag[0] = True
        except BaseException as exc:
            worker_error.append(exc)
        finally:
            event_q.put({"_sentinel": True})

    worker = threading.Thread(target=_run_graph, name=f"AgentK-{thread_id[:8]}", daemon=True)
    worker.start()

    try:
        while True:
            item = event_q.get()
            if "_sentinel" in item:
                break
            if "_graph_event" in item:
                ge = item["_graph_event"]
                yield ge
                if ge.get("approval_required") or ge.get("stopped"):
                    return
            else:
                yield item
                if item.get("stopped"):
                    cancelled_flag[0] = True
                    return
    finally:
        unregister_thread_queue(thread_id)

    if cancelled_flag[0] or is_thread_cancelled(thread_id):
        yield {"status": "", "stopped": True, "thread_id": thread_id}
        return

    if worker_error:
        if isinstance(worker_error[0], AgentStoppedError):
            yield {"status": "", "stopped": True, "thread_id": thread_id}
            return
        raise worker_error[0]

    if interrupted_flag[0]:
        return

    # Read checkpoint state so fields carried across prior steps (sources, model_used) are intact.
    snapshot = graph.get_state(config)
    values = dict(getattr(snapshot, "values", {}) or {})
    final_text = (values.get("final_text") or final_state.get("final_text") or "").strip()
    if not final_text:
        final_text = "I completed the task, but have nothing extra to add."

    model_used = values.get("model_used") or final_state.get("model_used") or ""
    used_fallback = bool(values.get("used_fallback") or final_state.get("used_fallback"))
    sources = list(values.get("sources") or final_state.get("sources") or [])

    yield {"status": "", "thread_id": thread_id}

    chunk_size = 24
    for idx in range(0, len(final_text), chunk_size):
        yield {"token": final_text[idx : idx + chunk_size]}
        time.sleep(0.01)

    yield {
        "done": True,
        "reply": final_text,
        "model_used": model_used,
        "used_fallback": used_fallback,
        "sources": sources,
        "thread_id": thread_id,
    }


def run_agent_stream(
    user_message: str,
    chat_id: str | None,
    context_history: list[dict[str, str]] | None = None,
    thread_id: str | None = None,
    execution_mode: str = "web_chat",
    session_id: str | None = None,
    public_mode: bool = False,
) -> Generator[dict[str, Any], None, None]:
    """Run a new Agent K LangGraph turn and yield structured stream events."""
    init_db()
    effective_thread = thread_id or f"chat-{chat_id or 'anon'}-{uuid.uuid4().hex[:8]}"
    initial_state: AgentState = {
        "messages": _build_initial_messages(user_message, context_history),
        "chat_id": chat_id,
        "thread_id": effective_thread,
        "pending_approval": None,
        "approval_decision": None,
        "final_text": "",
        "model_used": "",
        "used_fallback": False,
        "sources": [],
        "turn_steps": 0,
        "execution_mode": execution_mode,
        "public_mode": public_mode,
    }
    yield from _stream_graph_execution(initial_state, effective_thread, chat_id, session_id=session_id)


def resume_agent_approval(
    thread_id: str,
    decision: str,
    chat_id: str | None = None,
    session_id: str | None = None,
) -> Generator[dict[str, Any], None, None]:
    """Resume an interrupted LangGraph thread after user Approve/Reject decision."""
    normalized = "approved" if decision in ("approve", "approved") else "rejected"
    status_label = "Running approved action..." if normalized == "approved" else "Handling rejection..."
    yield {"status": status_label, "thread_id": thread_id}
    yield from _stream_graph_execution(
        Command(resume={"decision": normalized}),
        thread_id=thread_id,
        chat_id=chat_id,
        session_id=session_id,
    )


async def _stream_graph_execution_async(
    graph_input: Any,
    thread_id: str,
    chat_id: str | None,
    session_id: str | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Non-blocking ASGI wrapper over LangGraph execution guarded by upstream Semaphore."""
    sem = get_upstream_semaphore()
    if sem.locked():
        yield {"status": "Queued...", "thread_id": thread_id}

    while True:
        try:
            await asyncio.wait_for(sem.acquire(), timeout=8.0)
            break
        except asyncio.TimeoutError:
            if is_thread_cancelled(thread_id):
                yield {"status": "", "stopped": True, "thread_id": thread_id}
                return
            yield {"status": "Queued...", "thread_id": thread_id}

    try:
        graph = get_agent_graph()
        config = {"configurable": {"thread_id": thread_id}}
        loop = asyncio.get_running_loop()
        async_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        class _BridgeQueue:
            def put(self, item: dict[str, Any]) -> None:
                loop.call_soon_threadsafe(async_q.put_nowait, item)

        register_thread_queue(thread_id, _BridgeQueue(), chat_id=chat_id, session_id=session_id)  # type: ignore[arg-type]
        yield {"status": "Thinking...", "thread_id": thread_id}

        final_state: dict[str, Any] = {}
        worker_error: list[BaseException] = []
        interrupted_flag: list[bool] = [False]
        cancelled_flag: list[bool] = [False]

        def _run_graph() -> None:
            try:
                for chunk in graph.stream(graph_input, config=config, stream_mode="updates"):
                    if is_thread_cancelled(thread_id):
                        cancelled_flag[0] = True
                        return
                    if not isinstance(chunk, dict):
                        continue
                    if "__interrupt__" in chunk:
                        interrupts = chunk.get("__interrupt__") or ()
                        payload = None
                        if interrupts:
                            first = interrupts[0]
                            payload = getattr(first, "value", first)
                        interrupted_flag[0] = True
                        loop.call_soon_threadsafe(
                            async_q.put_nowait,
                            {
                                "_graph_event": {
                                    "status": "Waiting for approval...",
                                    "approval_required": payload,
                                    "thread_id": thread_id,
                                    "chat_id": chat_id,
                                }
                            },
                        )
                        return
                    if "planner_agent" in chunk:
                        node_out = chunk["planner_agent"] or {}
                        final_state.update(node_out)
                        msgs = node_out.get("messages") or []
                        last_ai = msgs[-1] if msgs else None
                        if isinstance(last_ai, AIMessage) and getattr(last_ai, "tool_calls", None):
                            first_tc = last_ai.tool_calls[0]
                            has_sensitive = any(
                                is_sensitive_tool(tc.get("name", ""), tc.get("args", {}))
                                for tc in last_ai.tool_calls
                            )
                            if not has_sensitive:
                                tname = first_tc.get("name", "")
                                surface, friendly = _friendly_tool_status(tname, first_tc.get("args", {}))
                                ge_payload: dict[str, Any] = {"status": friendly, "thread_id": thread_id}
                                if tname in LIVE_SCREEN_TOOLS:
                                    ge_payload["action_card"] = {
                                        "surface": surface,
                                        "tool": tname,
                                        "status": friendly,
                                    }
                                loop.call_soon_threadsafe(async_q.put_nowait, {"_graph_event": ge_payload})
                    if "tool_executor" in chunk:
                        node_out = chunk["tool_executor"] or {}
                        final_state.update(node_out)
                        loop.call_soon_threadsafe(
                            async_q.put_nowait,
                            {"_graph_event": {"status": "Thinking...", "thread_id": thread_id}},
                        )
                    if "final_responder" in chunk:
                        node_out = chunk["final_responder"] or {}
                        final_state.update(node_out)
            except AgentStoppedError:
                cancelled_flag[0] = True
            except BaseException as exc:
                worker_error.append(exc)
            finally:
                loop.call_soon_threadsafe(async_q.put_nowait, {"_sentinel": True})

        worker_task = asyncio.create_task(asyncio.to_thread(_run_graph))
        try:
            while True:
                item = await async_q.get()
                if "_sentinel" in item:
                    break
                if "_graph_event" in item:
                    ge = item["_graph_event"]
                    yield ge
                    if ge.get("approval_required") or ge.get("stopped"):
                        return
                else:
                    yield item
                    if item.get("stopped"):
                        cancelled_flag[0] = True
                        return
        finally:
            unregister_thread_queue(thread_id)
            await asyncio.shield(worker_task)

        if cancelled_flag[0] or is_thread_cancelled(thread_id):
            yield {"status": "", "stopped": True, "thread_id": thread_id}
            return

        if worker_error:
            if isinstance(worker_error[0], AgentStoppedError):
                yield {"status": "", "stopped": True, "thread_id": thread_id}
                return
            raise worker_error[0]

        if interrupted_flag[0]:
            return

        snapshot = await asyncio.to_thread(graph.get_state, config)
        values = dict(getattr(snapshot, "values", {}) or {})
        final_text = (values.get("final_text") or final_state.get("final_text") or "").strip()
        if not final_text:
            final_text = "I completed the task, but have nothing extra to add."

        model_used = values.get("model_used") or final_state.get("model_used") or ""
        used_fallback = bool(values.get("used_fallback") or final_state.get("used_fallback"))
        sources = list(values.get("sources") or final_state.get("sources") or [])

        yield {"status": "", "thread_id": thread_id}

        chunk_size = 32
        for idx in range(0, len(final_text), chunk_size):
            yield {"token": final_text[idx : idx + chunk_size]}
            await asyncio.sleep(0)

        yield {
            "done": True,
            "reply": final_text,
            "model_used": model_used,
            "used_fallback": used_fallback,
            "sources": sources,
            "thread_id": thread_id,
        }
    finally:
        sem.release()


async def run_agent_stream_async(
    user_message: str,
    chat_id: str | None,
    context_history: list[dict[str, str]] | None = None,
    thread_id: str | None = None,
    execution_mode: str = "web_chat",
    session_id: str | None = None,
    public_mode: bool = False,
) -> AsyncGenerator[dict[str, Any], None]:
    """Run an async non-blocking Agent K LangGraph turn and yield structured stream events."""
    await asyncio.to_thread(init_db)
    effective_thread = thread_id or f"chat-{chat_id or 'anon'}-{uuid.uuid4().hex[:8]}"
    initial_state: AgentState = {
        "messages": await asyncio.to_thread(_build_initial_messages, user_message, context_history),
        "chat_id": chat_id,
        "thread_id": effective_thread,
        "pending_approval": None,
        "approval_decision": None,
        "final_text": "",
        "model_used": "",
        "used_fallback": False,
        "sources": [],
        "turn_steps": 0,
        "execution_mode": execution_mode,
        "public_mode": public_mode,
    }
    async for event in _stream_graph_execution_async(
        initial_state, effective_thread, chat_id, session_id=session_id
    ):
        yield event


async def resume_agent_approval_async(
    thread_id: str,
    decision: str,
    chat_id: str | None = None,
    session_id: str | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Resume an interrupted LangGraph thread asynchronously after user Approve/Reject decision."""
    normalized = "approved" if decision in ("approve", "approved") else "rejected"
    status_label = "Running approved action..." if normalized == "approved" else "Handling rejection..."
    yield {"status": status_label, "thread_id": thread_id}
    async for event in _stream_graph_execution_async(
        Command(resume={"decision": normalized}),
        thread_id=thread_id,
        chat_id=chat_id,
        session_id=session_id,
    ):
        yield event
