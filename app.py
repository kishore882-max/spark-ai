from __future__ import annotations

import asyncio
import base64
from collections import deque
import io
import json
import mimetypes
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

import edge_tts
import httpx
from dotenv import load_dotenv
from gtts import gTTS
from quart import Quart, Response, g, jsonify, render_template, request, send_file

from agent.brain import (
    compute_backoff_delay,
    format_friendly_api_error as format_agent_error,
    get_async_http_client,
    get_upstream_semaphore,
    is_rate_limit_error,
    resume_agent_approval_async,
    run_agent_stream_async,
)
from agent.memory import (
    BASE_DIR,
    CONTEXT_HISTORY_LIMIT,
    CONTEXT_MESSAGE_MAX_CHARS,
    DB_PATH,
    create_chat_row,
    delete_chat_row,
    generate_chat_title,
    get_chat_message_count,
    get_chat_messages,
    get_chat_row,
    get_context_before_message,
    get_last_assistant_message_id,
    init_db,
    is_postgres_enabled,
    list_all_chats,
    rename_chat_row,
    replace_assistant_message,
    save_message_row,
    truncate_text as _truncate_text,
)
from agent.live import (
    capture_live_jpeg,
    forward_user_input,
    is_user_in_control,
    pause_for_user_control,
    resume_agent_control,
    stop_agent_tasks,
    stop_all_agent_tasks,
    stream_mjpeg_frames,
)
from agent.safety import complete_pending_approval

SYSTEM_PROMPT_PATH = BASE_DIR / "system_prompt.txt"

load_dotenv(BASE_DIR / ".env")

SPARK_DEV_DEBUG = os.getenv("SPARK_DEV_DEBUG", "0").strip() == "1"
PUBLIC_MODE = os.getenv("PUBLIC_MODE", "0").strip().lower() in ("1", "true", "yes", "on")
PUBLIC_ALLOW_HOST_TOOLS = os.getenv("PUBLIC_ALLOW_HOST_TOOLS", "0").strip().lower() in ("1", "true", "yes", "on")
SESSION_COOKIE_NAME = "agentk_session"

app = Quart(__name__)
app.json.ensure_ascii = False
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0 if SPARK_DEV_DEBUG else 86400
app.config["TEMPLATES_AUTO_RELOAD"] = SPARK_DEV_DEBUG


class SlidingRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by client IP/session."""

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = max(1.0, window_seconds)
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            if len(self._hits) > 8192:
                stale = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
                for k in stale[:2048]:
                    self._hits.pop(k, None)
        return True, 0


_AI_RATE_LIMITER = SlidingRateLimiter(
    max_requests=int((os.getenv("RATE_LIMIT_MAX_REQUESTS") or "30").strip()),
    window_seconds=float((os.getenv("RATE_LIMIT_WINDOW_SEC") or "60").strip()),
)
_API_RATE_LIMITER = SlidingRateLimiter(
    max_requests=int((os.getenv("API_BURST_LIMIT") or "240").strip()),
    window_seconds=float((os.getenv("RATE_LIMIT_WINDOW_SEC") or "60").strip()),
)


def _client_ip() -> str:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or (request.remote_addr or "127.0.0.1")


def is_host_tools_allowed() -> bool:
    """Return True if local host/desktop/file tools and live screen controls are permitted."""
    if not PUBLIC_MODE or PUBLIC_ALLOW_HOST_TOOLS:
        return True
    admin_secret = (os.getenv("AGENT_K_ADMIN_TOKEN") or "").strip()
    if admin_secret and secrets.compare_digest(
        (request.headers.get("X-AgentK-Admin") or "").strip(), admin_secret
    ):
        return True
    return False


@app.before_request
async def _bind_session_and_rate_limit():
    raw_sid = (
        request.headers.get("X-AgentK-Session")
        or request.cookies.get(SESSION_COOKIE_NAME)
        or ""
    ).strip()
    clean_sid = re.sub(r"[^a-zA-Z0-9_-]", "", raw_sid)[:64]
    if clean_sid:
        g.agentk_session_id = clean_sid
        g.set_session_cookie = False
    else:
        g.agentk_session_id = secrets.token_urlsafe(24)
        g.set_session_cookie = True

    if request.path.startswith("/static/"):
        return None

    rate_key = f"{_client_ip()}:{g.agentk_session_id}"
    if request.path in ("/api/chat", "/api/agent/approve", "/transcribe", "/tts"):
        allowed, retry_after = _AI_RATE_LIMITER.allow(f"ai:{rate_key}")
    elif request.path.startswith(("/chats", "/stop_agent", "/api/")):
        allowed, retry_after = _API_RATE_LIMITER.allow(f"api:{rate_key}")
    else:
        allowed, retry_after = True, 0

    if not allowed:
        resp = jsonify(
            {
                "error": f"Rate limit exceeded (429). Please retry in {retry_after} seconds.",
                "retry_after": retry_after,
            }
        )
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    return None


@app.after_request
async def _apply_cache_and_session_headers(response):
    if getattr(g, "set_session_cookie", False):
        response.set_cookie(
            SESSION_COOKIE_NAME,
            g.agentk_session_id,
            httponly=True,
            samesite="Lax",
            max_age=60 * 60 * 24 * 30,
        )
    if not SPARK_DEV_DEBUG and request.path.startswith("/static/") and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=86400"
    return response


ALLOWED_ROLES = {"user", "assistant"}
RETRYABLE_STATUS_CODES = {404, 429, 500, 502, 503, 504}
DEFAULT_FALLBACK_MODELS = (
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite-preview",
    "gemini-3-flash-preview",
    "gemini-3.8-flash",
    "gemma-4-26b-a4b-it",
)
GEMINI_UPLOAD_URL = "https://generativelanguage.googleapis.com/upload/v1beta/files"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
INLINE_BYTES_LIMIT = 15 * 1024 * 1024
TEXT_EXTENSIONS = {".txt", ".py", ".c", ".js", ".html", ".css", ".csv"}
TAMIL_CHAR_RE = re.compile(r"[\u0B80-\u0BFF]")
DEFAULT_SYSTEM_PROMPT = (
    "You are Spark AI, an expressive, energetic, warm, and motivating friend.\n\n"
    "STRICT RULES\n"
    "1. Match the user's exact language and script:\n"
    "   - If the user's message is in Tamil script, reply strictly in clear, natural Tamil script.\n"
    "   - If the user's message is in English, reply strictly in clear English.\n"
    "   - If the user's message is in Tanglish (Tamil written in English letters, e.g., "
    "\"Ooty evlo dooram\", \"enna panra\"), reply strictly in natural Tanglish using English/Latin letters ONLY "
    "(NEVER include any Tamil script characters and do not switch to formal English).\n"
    "2. Expressive Personality:\n"
    "   - Sound like a lively, supportive close friend (\"மச்சான்\" / energetic buddy vibe matching their language).\n"
    "   - Hype up exciting news enthusiastically and ask a fun, engaging follow-up question.\n"
    "   - Respond to emotional moments with genuine warmth, care, and uplifting encouragement.\n"
    "3. Keep responses engaging, direct, and easy to read unless the user asks for details."
)

_api_key_lock = threading.Lock()
_active_key_index = 0
_PLACEHOLDER_KEYS = {"your_api_key_here", "your_key_1", "your_key_2"}

init_db()


def load_system_prompt() -> str:
    """Read system_prompt.txt from the project root using UTF-8, with strict fallback."""
    if SYSTEM_PROMPT_PATH.is_file():
        content = SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
        if content:
            return content
    return DEFAULT_SYSTEM_PROMPT


def sanitize_messages(raw_messages: object) -> list[dict[str, str]]:
    """Validate and normalize conversation history sent from the frontend."""
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ValueError("Conversation history must be a non-empty list.")

    cleaned: list[dict[str, str]] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            raise ValueError("Each message must be an object.")
        role = item.get("role")
        content = item.get("content")
        if role not in ALLOWED_ROLES:
            raise ValueError("Message role must be 'user' or 'assistant'.")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Message content must be a non-empty string.")
        cleaned.append({"role": role, "content": content})

    if cleaned[-1]["role"] != "user":
        raise ValueError("The latest message must come from the user.")

    return cleaned


def format_sse(payload: dict) -> str:
    """Serialize a dictionary as a UTF-8 Server-Sent Events data frame."""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def load_api_keys() -> list[str]:
    """Collect deduplicated Gemini/AI API keys from .env and environment variables."""
    load_dotenv(BASE_DIR / ".env", override=False)
    raw_candidates: list[str] = []

    comma_keys = os.getenv("GEMINI_API_KEYS", "")
    if comma_keys.strip():
        raw_candidates.extend(k.strip() for k in comma_keys.split(","))

    single_gemini = os.getenv("GEMINI_API_KEY", "").strip()
    if single_gemini:
        raw_candidates.append(single_gemini)

    numbered_vars: list[tuple[int, str]] = []
    for env_name, env_val in os.environ.items():
        match = re.fullmatch(r"GEMINI_API_KEY_(\d+)", env_name)
        if match and env_val.strip():
            numbered_vars.append((int(match.group(1)), env_val.strip()))
    numbered_vars.sort(key=lambda item: item[0])
    raw_candidates.extend(val for _, val in numbered_vars)

    legacy_key = os.getenv("AI_API_KEY", "").strip()
    if legacy_key:
        raw_candidates.append(legacy_key)

    keys: list[str] = []
    for key in raw_candidates:
        if key and key not in _PLACEHOLDER_KEYS and key not in keys:
            keys.append(key)
    return keys


def get_rotated_api_keys() -> list[tuple[int, str]]:
    """Return all configured keys starting from the current active rotation index."""
    keys = load_api_keys()
    if not keys:
        return []
    with _api_key_lock:
        start = _active_key_index % len(keys)
    return [((start + offset) % len(keys), keys[(start + offset) % len(keys)]) for offset in range(len(keys))]


def advance_active_api_key(failed_index: int, total_keys: int) -> None:
    """Silently advance rotation pointer past a key that hit quota/rate limits."""
    if total_keys <= 1:
        return
    with _api_key_lock:
        global _active_key_index
        if (_active_key_index % total_keys) == failed_index:
            _active_key_index = (failed_index + 1) % total_keys


def is_key_rotation_error(status_code: int, err_msg: str = "") -> bool:
    """Return True when an error indicates quota exhaustion, rate limit, or invalid key."""
    if status_code in (401, 403, 429):
        return True
    lower = (err_msg or "").lower()
    return any(
        needle in lower
        for needle in (
            "resource_exhausted",
            "quota",
            "rate limit",
            "api_key_invalid",
            "api key not valid",
            "permission_denied",
            "unauthenticated",
        )
    )


def build_model_candidates() -> list[str]:
    """Return ordered, deduplicated list of primary and fallback models."""
    primary = (os.getenv("AI_MODEL") or "gemini-flash-lite-latest").strip()
    raw_fallbacks = os.getenv("AI_FALLBACK_MODELS", "")
    env_fallbacks = [m.strip() for m in raw_fallbacks.split(",") if m.strip()]

    candidates: list[str] = []
    for model_name in [primary, *env_fallbacks, *DEFAULT_FALLBACK_MODELS]:
        if model_name and model_name not in candidates:
            candidates.append(model_name)
    return candidates


def format_friendly_api_error(status_codes: list[int], raw_error: str) -> str:
    """Convert raw upstream API errors into a clean, user-friendly message."""
    lower = (raw_error or "").lower()
    if 429 in status_codes or "resource_exhausted" in lower or "quota" in lower or "rate limit" in lower:
        return (
            "Spark AI's free API quota or rate limit was temporarily reached across available models (429). "
            "Please wait a moment and try again."
        )
    if 401 in status_codes or 403 in status_codes:
        return "API key authentication failed. Please check GEMINI_API_KEYS in your .env file."
    if 503 in status_codes or "high demand" in lower or "unavailable" in lower:
        return "Spark AI's models are temporarily busy due to high demand. Please retry in a few seconds."
    if status_codes and all(code == 0 for code in status_codes):
        return "Could not reach the AI service. Please check your internet connection and try again."
    return "Spark AI could not generate a response right now. Please try again in a moment."


async def call_gemini_with_rotation_async(build_request_fn, model_candidates: list[str] | None = None):
    """Pooled async helper for non-streaming Gemini calls with rotation & exponential backoff."""
    rotated_keys = get_rotated_api_keys()
    if not rotated_keys:
        raise RuntimeError("No API keys configured in the .env file.")

    models = model_candidates or build_model_candidates()
    total_keys = len(rotated_keys)
    last_error = "No AI models available."
    seen_status_codes: list[int] = []
    client = get_async_http_client()
    sem = get_upstream_semaphore()

    for model in models:
        for key_slot, api_key in rotated_keys:
            for attempt in range(2):
                try:
                    url, headers, payload, timeout = await build_request_fn(model, api_key)
                    read_to = timeout[1] if isinstance(timeout, tuple) else float(timeout)
                    async with sem:
                        resp = await client.post(url, headers=headers, json=payload, timeout=read_to)
                except httpx.HTTPError as exc:
                    last_error = f"Failed to reach Gemini API for {model}: {exc}"
                    seen_status_codes.append(0)
                    if attempt == 0:
                        await asyncio.sleep(compute_backoff_delay(attempt))
                    else:
                        advance_active_api_key(key_slot, total_keys)
                    continue

                if resp.status_code == 200:
                    return resp.json() or {}

                last_error = f"Gemini API returned {resp.status_code} for {model}: {resp.text[:250]}"
                seen_status_codes.append(resp.status_code)
                if is_key_rotation_error(resp.status_code, last_error) or resp.status_code == 404:
                    advance_active_api_key(key_slot, total_keys)
                    if resp.status_code == 429 and attempt == 0:
                        await asyncio.sleep(compute_backoff_delay(attempt))
                    break
                if attempt == 0:
                    await asyncio.sleep(compute_backoff_delay(attempt))
                else:
                    advance_active_api_key(key_slot, total_keys)

    raise RuntimeError(format_friendly_api_error(seen_status_codes, last_error))


async def _stream_single_model_async(
    api_url: str,
    headers: dict[str, str],
    model: str,
    full_messages: list[dict[str, str]],
    outcome: dict[str, Any],
):
    """Async SSE generator using pooled httpx.AsyncClient for OpenAI-compatible streams."""
    body = {"model": model, "messages": full_messages, "stream": True}
    emitted_token = False
    client = get_async_http_client()

    try:
        async with client.stream(
            "POST",
            api_url,
            headers=headers,
            json=body,
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=15.0),
        ) as resp:
            if resp.status_code != 200:
                detail = (await resp.aread()).decode("utf-8", errors="replace")[:300].strip()
                msg = f"AI API returned status {resp.status_code} for {model}. {detail}"
                kind = "retryable" if resp.status_code in RETRYABLE_STATUS_CODES else "fatal"
                outcome.update(kind=kind, status_code=resp.status_code, err_msg=msg, emitted_token=emitted_token)
                return

            async for raw_line in resp.aiter_lines():
                line = (raw_line or "").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[len("data:"):].strip()
                if data_str == "[DONE]":
                    outcome.update(kind="ok", status_code=200, err_msg="", emitted_token=emitted_token)
                    return
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                token = delta.get("content")
                if token:
                    emitted_token = True
                    yield format_sse({"token": token})

            outcome.update(kind="ok", status_code=200, err_msg="", emitted_token=emitted_token)
    except httpx.HTTPError as exc:
        kind = "fatal" if emitted_token else "retryable"
        outcome.update(
            kind=kind,
            status_code=0,
            err_msg=f"Failed to reach AI API for {model}: {exc}",
            emitted_token=emitted_token,
        )


def _guess_mime_type(filename: str, provided_mime: str | None) -> str:
    """Resolve a reliable MIME type for uploaded images, videos, and documents."""
    if provided_mime and provided_mime != "application/octet-stream":
        return provided_mime
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


async def _upload_to_gemini_files_api_async(
    api_key: str,
    file_path: str,
    filename: str,
    mime_type: str,
) -> tuple[str, str]:
    """Upload a larger file/video to Gemini Files API asynchronously via httpx."""
    file_size = os.path.getsize(file_path)
    client = get_async_http_client()
    start_headers = {
        "x-goog-api-key": api_key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(file_size),
        "X-Goog-Upload-Header-Content-Type": mime_type,
        "Content-Type": "application/json",
    }
    start_resp = await client.post(
        GEMINI_UPLOAD_URL,
        headers=start_headers,
        json={"file": {"display_name": filename}},
        timeout=30.0,
    )
    if start_resp.status_code not in (200, 201):
        raise RuntimeError(f"Gemini Files API init failed ({start_resp.status_code}): {start_resp.text[:250]}")

    upload_url = start_resp.headers.get("X-Goog-Upload-URL")
    if not upload_url:
        raise RuntimeError("Gemini Files API did not return an upload URL.")

    file_bytes = await asyncio.to_thread(Path(file_path).read_bytes)
    upload_resp = await client.post(
        upload_url,
        headers={
            "Content-Length": str(file_size),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
        content=file_bytes,
        timeout=300.0,
    )
    if upload_resp.status_code not in (200, 201):
        raise RuntimeError(f"Gemini Files API upload failed ({upload_resp.status_code}): {upload_resp.text[:250]}")

    file_info = (upload_resp.json() or {}).get("file") or {}
    file_name = file_info.get("name")
    file_uri = file_info.get("uri")
    state = file_info.get("state", "ACTIVE")

    if not file_name or not file_uri:
        raise RuntimeError("Gemini Files API response missing file name or URI.")

    deadline = time.monotonic() + 90.0
    while state == "PROCESSING":
        if time.monotonic() > deadline:
            raise RuntimeError("Timed out waiting for uploaded video/file to finish processing.")
        await asyncio.sleep(1.5)
        poll_resp = await client.get(
            f"{GEMINI_API_BASE}/{file_name}",
            headers={"x-goog-api-key": api_key},
            timeout=15.0,
        )
        if poll_resp.status_code != 200:
            raise RuntimeError(f"Failed polling Gemini file status ({poll_resp.status_code}).")
        polled = poll_resp.json() or {}
        state = polled.get("state", state)
        file_uri = polled.get("uri", file_uri)

    if state == "FAILED":
        raise RuntimeError("Gemini could not process the uploaded file.")

    return file_name, file_uri


async def _delete_gemini_file_async(api_key: str, file_name: str | None) -> None:
    """Best-effort async cleanup for temporary remote Gemini Files API uploads."""
    if not file_name:
        return
    try:
        client = get_async_http_client()
        await client.delete(
            f"{GEMINI_API_BASE}/{file_name}",
            headers={"x-goog-api-key": api_key},
            timeout=10.0,
        )
    except httpx.HTTPError:
        pass


WEB_SEARCH_SKIP_RE = re.compile(
    r"^\s*(hi|hello|hey|vanakkam|வணக்கம்|thanks?|thank you|nandri|நன்றி|ok|okay|bye)\s*[!?.]*\s*$",
    re.IGNORECASE,
)
WEB_SEARCH_CODING_RE = re.compile(
    r"\b(python|flask|javascript|html|css|sql|code|function|bug|error|traceback|regex|api)\b",
    re.IGNORECASE,
)
WEB_SEARCH_TRIGGER_RE = re.compile(
    r"("
    r"\b(today|tonight|yesterday|latest|current|currently|recent|recently|live|score|scores|"
    r"match|news|headline|weather|forecast|price|rate|cost|stock|share|crypto|bitcoin|"
    r"gold|silver|petrol|diesel|release|released|version|update|winner|won|champion|"
    r"election|president|prime minister|cm|ceo|schedule|fixture|standings|points table|"
    r"ipl|world cup|olympics|movie|box office|2025|2026|2027|ippo|innaiku|indha|"
    r"puthusa|evlo|enna rate)\b"
    r"|செய்தி|இன்று|விலை|வானிலை|நேரலை|எப்போது|யார் வென்ற|புதிய|தற்போது"
    r")",
    re.IGNORECASE,
)


def should_use_web_search(
    prompt_text: str, web_search_mode: str = "auto", has_attachment: bool = False
) -> bool:
    """Decide whether to attach Gemini Google Search grounding for this request."""
    mode = (web_search_mode or "auto").strip().lower()
    if mode == "on":
        return True
    if mode == "off" or has_attachment:
        return False

    cleaned = (prompt_text or "").strip()
    if not cleaned or WEB_SEARCH_SKIP_RE.match(cleaned):
        return False
    if WEB_SEARCH_TRIGGER_RE.search(cleaned):
        return True
    if WEB_SEARCH_CODING_RE.search(cleaned):
        return False
    return False


def _extract_grounding_info(
    candidate: dict, seen_urls: set[str], sources: list[dict[str, str]]
) -> bool:
    """Extract clean web source titles/URLs from Gemini groundingMetadata."""
    gm = candidate.get("groundingMetadata") or candidate.get("grounding_metadata") or {}
    if not isinstance(gm, dict) or not gm:
        return False

    used_search = bool(gm.get("webSearchQueries") or gm.get("web_search_queries"))
    chunks = gm.get("groundingChunks") or gm.get("grounding_chunks") or []
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        web = chunk.get("web") or {}
        url = (web.get("uri") or "").strip()
        if not url or not url.startswith(("http://", "https://")) or url in seen_urls:
            continue
        seen_urls.add(url)
        title = (web.get("title") or "").strip()
        if not title:
            title = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
        sources.append({"title": title[:80], "url": url})
        used_search = True
        if len(sources) >= 6:
            break
    return used_search


async def _stream_single_gemini_native_async(
    api_key: str,
    model: str,
    system_prompt: str,
    messages: list[dict[str, str]],
    media_part: dict | None,
    use_web_search: bool,
    outcome: dict[str, Any],
):
    """Stream tokens asynchronously from Gemini's native v1beta SSE endpoint using httpx."""
    contents = []
    for idx, msg in enumerate(messages):
        gemini_role = "model" if msg["role"] == "assistant" else "user"
        parts = [{"text": msg["content"]}]
        if idx == len(messages) - 1 and media_part is not None:
            parts.append(media_part)
        contents.append({"role": gemini_role, "parts": parts})

    body: dict = {"contents": contents}
    if system_prompt:
        body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    if use_web_search:
        body["tools"] = [{"google_search": {}}]

    url = f"{GEMINI_API_BASE}/models/{model}:streamGenerateContent?alt=sse"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    emitted_token = False
    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    searched_web = False
    client = get_async_http_client()

    try:
        async with client.stream(
            "POST",
            url,
            headers=headers,
            json=body,
            timeout=httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0),
        ) as resp:
            if resp.status_code == 400 and use_web_search:
                outcome.update(
                    kind="retry_without_search",
                    status_code=resp.status_code,
                    err_msg=f"Model {model} rejected search tool",
                    emitted_token=emitted_token,
                    sources=[],
                    searched_web=False,
                )
                return

            if resp.status_code != 200:
                detail = (await resp.aread()).decode("utf-8", errors="replace")[:300].strip()
                msg = f"AI API returned status {resp.status_code} for {model}. {detail}"
                kind = "retryable" if resp.status_code in RETRYABLE_STATUS_CODES else "fatal"
                outcome.update(
                    kind=kind,
                    status_code=resp.status_code,
                    err_msg=msg,
                    emitted_token=emitted_token,
                    sources=[],
                    searched_web=False,
                )
                return

            async for raw_line in resp.aiter_lines():
                line = (raw_line or "").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[len("data:"):].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                candidates = chunk.get("candidates") or []
                if not candidates:
                    continue
                if _extract_grounding_info(candidates[0], seen_urls, sources):
                    searched_web = True
                parts = (candidates[0].get("content") or {}).get("parts") or []
                for part in parts:
                    if part.get("thought"):
                        continue
                    text = part.get("text")
                    if text:
                        emitted_token = True
                        yield format_sse({"token": text})

            outcome.update(
                kind="ok",
                status_code=200,
                err_msg="",
                emitted_token=emitted_token,
                sources=sources,
                searched_web=searched_web,
            )
    except httpx.HTTPError as exc:
        kind = "fatal" if emitted_token else "retryable"
        outcome.update(
            kind=kind,
            status_code=0,
            err_msg=f"Failed to reach AI API for {model}: {exc}",
            emitted_token=emitted_token,
            sources=[],
            searched_web=False,
        )


async def stream_ai_response_async(
    messages: list[dict[str, str]],
    attachment: dict | None = None,
    chat_id: str | None = None,
    chat_title: str | None = None,
    is_retry: bool = False,
    retry_message_id: int | None = None,
    user_message_id: int | None = None,
    web_search_mode: str = "auto",
    session_id: str | None = None,
    public_mode: bool = False,
):
    """Non-blocking ASGI SSE generator for Agent K LangGraph or multimodal Gemini REST."""
    if chat_id:
        yield format_sse({
            "meta": {
                "chat_id": chat_id,
                "chat_title": chat_title or "New Chat",
                "user_message_id": user_message_id,
            }
        })

    if attachment is None and messages:
        agent_prompt = messages[-1]["content"]
        if web_search_mode == "on":
            agent_prompt = (
                f"{agent_prompt}\n\n"
                "[Web Search Mode: ON — use `web_scraper` to look up live details if helpful.]"
            )
        try:
            async for event in run_agent_stream_async(
                agent_prompt,
                chat_id=chat_id,
                context_history=messages[:-1],
                session_id=session_id,
                public_mode=public_mode,
            ):
                if event.get("done"):
                    full_reply = (event.get("reply") or "").strip()
                    sources = event.get("sources") or []
                    saved_assistant_id = None
                    if chat_id and full_reply:
                        if is_retry:
                            saved_assistant_id = await asyncio.to_thread(
                                replace_assistant_message,
                                chat_id,
                                full_reply,
                                retry_message_id,
                                sources or None,
                            )
                        else:
                            saved_assistant_id = await asyncio.to_thread(
                                save_message_row,
                                chat_id,
                                "assistant",
                                full_reply,
                                None,
                                sources or None,
                            )
                    yield format_sse({
                        "done": True,
                        "chat_id": chat_id,
                        "chat_title": chat_title,
                        "assistant_message_id": saved_assistant_id,
                        "searched_web": bool(sources),
                        "sources": sources,
                        "model_used": event.get("model_used", ""),
                        "used_fallback": bool(event.get("used_fallback")),
                    })
                    return
                yield format_sse(event)
            return
        except Exception as exc:
            err_raw = str(exc)
            err_payload = {"error": format_agent_error(err_raw)}
            if is_rate_limit_error(err_raw):
                err_payload["status_code"] = 429
            yield format_sse(err_payload)
            return

    api_url = (os.getenv("AI_API_URL") or "https://api.openai.com/v1/chat/completions").strip()
    rotated_keys = get_rotated_api_keys()

    if not rotated_keys:
        yield format_sse({"error": "No API keys configured in the .env file."})
        return

    system_prompt = await asyncio.to_thread(load_system_prompt)
    temp_path = attachment.get("temp_path") if attachment else None
    uploaded_by_key: dict[str, tuple[str, str]] = {}
    sem = get_upstream_semaphore()

    try:
        prepared_messages = [dict(m) for m in messages]
        inline_media_part = None
        needs_files_api = False
        att_filename = ""
        att_mime_type = ""

        if attachment:
            att_filename = attachment["filename"]
            att_mime_type = attachment["mime_type"]
            ext = Path(att_filename).suffix.lower()

            if ext in TEXT_EXTENSIONS or att_mime_type.startswith("text/"):
                raw_bytes = await asyncio.to_thread(Path(temp_path).read_bytes)
                decoded = raw_bytes.decode("utf-8", errors="replace")
                prepared_messages[-1]["content"] = (
                    f"{prepared_messages[-1]['content']}\n\n"
                    f"[Attached file: {att_filename}]\n```\n{decoded}\n```"
                )
            elif att_mime_type.startswith("video/") or os.path.getsize(temp_path) >= INLINE_BYTES_LIMIT:
                needs_files_api = True
            else:
                raw_bytes = await asyncio.to_thread(Path(temp_path).read_bytes)
                encoded = base64.b64encode(raw_bytes).decode("ascii")
                inline_media_part = {"inlineData": {"mimeType": att_mime_type, "data": encoded}}

        full_messages = (
            [{"role": "system", "content": system_prompt}] + prepared_messages
            if system_prompt
            else prepared_messages
        )
        use_gemini_native = (
            inline_media_part is not None
            or needs_files_api
            or "generativelanguage.googleapis.com" in api_url
        )
        use_web_search = use_gemini_native and should_use_web_search(
            prepared_messages[-1]["content"],
            web_search_mode=web_search_mode,
            has_attachment=bool(attachment),
        )

        if sem.locked():
            yield format_sse({"status": "Queued..."})

        last_error = "No AI models available."
        seen_status_codes: list[int] = []
        total_keys = len(rotated_keys)

        async with sem:
            for model in build_model_candidates():
                for key_slot, api_key in rotated_keys:
                    model_search_enabled = use_web_search
                    media_part = inline_media_part
                    if needs_files_api:
                        if api_key not in uploaded_by_key:
                            try:
                                uploaded_by_key[api_key] = await _upload_to_gemini_files_api_async(
                                    api_key, temp_path, att_filename, att_mime_type
                                )
                            except Exception as exc:
                                last_error = str(exc)
                                advance_active_api_key(key_slot, total_keys)
                                continue
                        _, file_uri = uploaded_by_key[api_key]
                        media_part = {"fileData": {"mimeType": att_mime_type, "fileUri": file_uri}}

                    for attempt in range(2):
                        outcome: dict[str, Any] = {}
                        collected_tokens: list[str] = []
                        if use_gemini_native:
                            gen = _stream_single_gemini_native_async(
                                api_key,
                                model,
                                system_prompt,
                                prepared_messages,
                                media_part,
                                model_search_enabled,
                                outcome,
                            )
                        else:
                            headers = {
                                "Authorization": f"Bearer {api_key}",
                                "Content-Type": "application/json",
                            }
                            gen = _stream_single_model_async(api_url, headers, model, full_messages, outcome)

                        async for sse_chunk in gen:
                            if '"token":' in sse_chunk:
                                try:
                                    parsed = json.loads(sse_chunk[len("data:"):].strip())
                                    if "token" in parsed:
                                        collected_tokens.append(parsed["token"])
                                except json.JSONDecodeError:
                                    pass
                            yield sse_chunk

                        status_kind = outcome.get("kind", "retryable")
                        status_code = int(outcome.get("status_code") or 0)
                        err_msg = str(outcome.get("err_msg") or "")
                        emitted_token = bool(outcome.get("emitted_token"))
                        sources = list(outcome.get("sources") or [])
                        searched_web = bool(outcome.get("searched_web"))

                        if status_kind == "retry_without_search":
                            model_search_enabled = False
                            continue

                        if status_kind == "ok":
                            full_reply = "".join(collected_tokens)
                            saved_assistant_id = None
                            if chat_id and full_reply:
                                if is_retry:
                                    saved_assistant_id = await asyncio.to_thread(
                                        replace_assistant_message,
                                        chat_id,
                                        full_reply,
                                        retry_message_id,
                                        sources or None,
                                    )
                                else:
                                    saved_assistant_id = await asyncio.to_thread(
                                        save_message_row,
                                        chat_id,
                                        "assistant",
                                        full_reply,
                                        None,
                                        sources or None,
                                    )
                            yield format_sse({
                                "done": True,
                                "chat_id": chat_id,
                                "chat_title": chat_title,
                                "assistant_message_id": saved_assistant_id,
                                "searched_web": searched_web,
                                "sources": sources,
                            })
                            return

                        last_error = err_msg
                        seen_status_codes.append(status_code)
                        print(
                            f"[Spark AI] Key#{key_slot} Model {model} failed (status={status_code}); rotating silently.",
                            flush=True,
                        )

                        if emitted_token:
                            yield format_sse({"error": format_friendly_api_error(seen_status_codes, last_error)})
                            return

                        if status_code == 404 or is_key_rotation_error(status_code, last_error):
                            advance_active_api_key(key_slot, total_keys)
                            if status_code in (429, 503) and attempt == 0:
                                await asyncio.sleep(compute_backoff_delay(attempt))
                            break

                        if attempt == 0:
                            await asyncio.sleep(compute_backoff_delay(attempt))
                        else:
                            advance_active_api_key(key_slot, total_keys)

        yield format_sse({"error": format_friendly_api_error(seen_status_codes, last_error)})
    except Exception as exc:
        yield format_sse({"error": format_friendly_api_error([], str(exc))})
    finally:
        for used_key, (remote_file_name, _) in uploaded_by_key.items():
            await _delete_gemini_file_async(used_key, remote_file_name)
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                pass


_CACHED_INDEX_HTML: str | None = None


@app.get("/")
async def index():
    """Render the Spark AI chat interface (cached in memory outside dev debug)."""
    global _CACHED_INDEX_HTML
    if SPARK_DEV_DEBUG:
        return await render_template("index.html")
    if _CACHED_INDEX_HTML is None:
        _CACHED_INDEX_HTML = await render_template("index.html")
    return Response(_CACHED_INDEX_HTML, mimetype="text/html; charset=utf-8")


@app.get("/download")
async def download_zip():
    """Download SparkAI.zip directly from the running server."""
    if not is_host_tools_allowed():
        return jsonify({"error": "Archive download is disabled in PUBLIC_MODE."}), 403
    zip_path = BASE_DIR / "SparkAI.zip"
    if not zip_path.is_file():
        return jsonify({"error": "SparkAI.zip not found."}), 404
    return await send_file(zip_path, as_attachment=True, attachment_name="SparkAI.zip")


@app.get("/chats")
async def list_chats():
    """Return saved chat sessions ordered by most recently updated (session-scoped in PUBLIC_MODE)."""
    owner_scope = g.agentk_session_id if PUBLIC_MODE else None
    chats = await asyncio.to_thread(list_all_chats, owner_scope)
    return jsonify({"chats": chats})


@app.post("/chats")
async def create_chat():
    """Create a new empty chat session and return its id and title."""
    payload = await request.get_json(silent=True) or {}
    title = payload.get("title") if isinstance(payload.get("title"), str) else "New Chat"
    owner = g.agentk_session_id if PUBLIC_MODE else ""
    chat_row = await asyncio.to_thread(create_chat_row, title, owner)
    return jsonify(chat_row), 201


@app.get("/chats/<chat_id>")
async def get_chat(chat_id: str):
    """Return metadata and chronological messages for a saved chat."""
    owner_scope = g.agentk_session_id if PUBLIC_MODE else None
    chat_row = await asyncio.to_thread(get_chat_row, chat_id, owner_scope)
    if not chat_row:
        return jsonify({"error": "Chat not found."}), 404

    msgs = await asyncio.to_thread(get_chat_messages, chat_id)
    return jsonify({"chat": chat_row, "messages": msgs})


@app.patch("/chats/<chat_id>")
async def rename_chat(chat_id: str):
    """Rename a saved chat's title."""
    owner_scope = g.agentk_session_id if PUBLIC_MODE else None
    chat_row = await asyncio.to_thread(get_chat_row, chat_id, owner_scope)
    if not chat_row:
        return jsonify({"error": "Chat not found."}), 404

    payload = await request.get_json(silent=True) or {}
    new_title = payload.get("title")
    if not isinstance(new_title, str) or not new_title.strip():
        return jsonify({"error": "Chat title must be a non-empty string."}), 400

    updated = await asyncio.to_thread(rename_chat_row, chat_id, new_title, owner_scope)
    return jsonify({"chat": updated})


@app.delete("/chats/<chat_id>")
async def delete_chat(chat_id: str):
    """Delete a chat session and all of its messages."""
    owner_scope = g.agentk_session_id if PUBLIC_MODE else None
    deleted = await asyncio.to_thread(delete_chat_row, chat_id, owner_scope)
    if not deleted:
        return jsonify({"error": "Chat not found."}), 404
    return jsonify({"deleted": True, "id": chat_id})


@app.post("/api/chat")
async def chat():
    """Accept JSON or multipart/form-data chat request, persist to DB, and stream non-blocking SSE."""
    attachment = None
    chat_id = None
    is_retry = False
    retry_message_id = None
    web_search_mode = "auto"

    if request.content_type and "multipart/form-data" in request.content_type:
        form_data = await request.form
        files_data = await request.files
        raw_messages_str = form_data.get("messages", "[]")
        chat_id = (form_data.get("chat_id") or "").strip() or None
        is_retry = (form_data.get("retry") or "").strip().lower() == "true"
        web_search_mode = (form_data.get("web_search") or "auto").strip().lower()
        try:
            raw_messages = json.loads(raw_messages_str)
            messages = sanitize_messages(raw_messages)
        except (json.JSONDecodeError, ValueError) as err:
            return jsonify({"error": str(err)}), 400

        uploaded_file = files_data.get("file")
        if uploaded_file and uploaded_file.filename:
            filename = os.path.basename(uploaded_file.filename)
            suffix = Path(filename).suffix
            mime_type = _guess_mime_type(filename, uploaded_file.mimetype)
            fd, temp_path = tempfile.mkstemp(prefix="spark_upload_", suffix=suffix)
            os.close(fd)
            try:
                await uploaded_file.save(temp_path)
            except Exception as exc:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)
                return jsonify({"error": f"Failed to save uploaded file: {exc}"}), 400
            attachment = {
                "filename": filename,
                "mime_type": mime_type,
                "temp_path": temp_path,
            }
    else:
        payload = await request.get_json(silent=True) or {}
        chat_id = (payload.get("chat_id") or "").strip() or None
        is_retry = bool(payload.get("retry"))
        web_search_mode = str(payload.get("web_search") or "auto").strip().lower()
        raw_retry_id = payload.get("message_id")
        if isinstance(raw_retry_id, int):
            retry_message_id = raw_retry_id
        try:
            messages = sanitize_messages(payload.get("messages"))
        except ValueError as err:
            return jsonify({"error": str(err)}), 400

    latest_user_prompt = messages[-1]["content"]
    attachment_info = None
    if attachment:
        mime = attachment["mime_type"]
        kind_label = "Photo" if mime.startswith("image/") else "Video" if mime.startswith("video/") else "File"
        attachment_info = f"{kind_label}: {attachment['filename']}"

    session_id = g.agentk_session_id
    owner_scope = session_id if PUBLIC_MODE else None
    chat_row = await asyncio.to_thread(get_chat_row, chat_id, owner_scope) if chat_id else None
    if chat_row is None:
        auto_title = generate_chat_title(
            latest_user_prompt, attachment["filename"] if attachment else None
        )
        chat_row = await asyncio.to_thread(
            create_chat_row, auto_title, session_id if PUBLIC_MODE else ""
        )
        chat_id = chat_row["id"]
    elif chat_row["title"] == "New Chat" and not is_retry:
        msg_count = await asyncio.to_thread(get_chat_message_count, chat_id)
        if msg_count == 0:
            auto_title = generate_chat_title(
                latest_user_prompt, attachment["filename"] if attachment else None
            )
            await asyncio.to_thread(rename_chat_row, chat_id, auto_title, owner_scope)
            chat_row["title"] = auto_title

    user_message_id = None
    if is_retry:
        if retry_message_id is not None:
            context_messages = await asyncio.to_thread(
                get_context_before_message, chat_id, retry_message_id, CONTEXT_HISTORY_LIMIT + 1
            )
        else:
            last_asst_id = await asyncio.to_thread(get_last_assistant_message_id, chat_id)
            context_messages = await asyncio.to_thread(
                get_context_before_message, chat_id, last_asst_id, CONTEXT_HISTORY_LIMIT + 1
            )
        if not context_messages or context_messages[-1]["role"] != "user":
            context_messages = [
                {"role": m["role"], "content": _truncate_text(m["content"])}
                for m in messages[-(CONTEXT_HISTORY_LIMIT + 1):-1]
            ] + [{"role": "user", "content": latest_user_prompt}]
        else:
            context_messages[-1] = {"role": "user", "content": latest_user_prompt}
    else:
        user_message_id = await asyncio.to_thread(
            save_message_row, chat_id, "user", latest_user_prompt, attachment_info
        )
        prior_turns = await asyncio.to_thread(
            get_context_before_message, chat_id, user_message_id, CONTEXT_HISTORY_LIMIT
        )
        context_messages = prior_turns + [{"role": "user", "content": latest_user_prompt}]

    public_mode_active = not is_host_tools_allowed()
    chat_title = chat_row["title"]

    async def _sse_body():
        async for chunk in stream_ai_response_async(
            context_messages,
            attachment=attachment,
            chat_id=chat_id,
            chat_title=chat_title,
            is_retry=is_retry,
            retry_message_id=retry_message_id,
            user_message_id=user_message_id,
            web_search_mode=web_search_mode,
            session_id=session_id,
            public_mode=public_mode_active,
        ):
            yield chunk.encode("utf-8")

    return Response(
        _sse_body(),
        content_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/agent/approve")
async def approve_agent_action():
    """Resume an interrupted Agent K tool workflow asynchronously after Approve/Reject."""
    payload = await request.get_json(silent=True) or {}
    approval_id = str(payload.get("approval_id") or "").strip()
    decision = str(payload.get("decision") or "").strip().lower()
    is_retry = bool(payload.get("retry"))
    raw_retry_id = payload.get("message_id")
    retry_message_id = raw_retry_id if isinstance(raw_retry_id, int) else None

    if not approval_id or decision not in ("approve", "approved", "reject", "rejected"):
        return jsonify({"error": "Invalid approval_id or decision."}), 400

    approval = await asyncio.to_thread(complete_pending_approval, approval_id, decision)
    if not approval:
        return jsonify({"error": "Approval request not found or already resolved."}), 404

    chat_id = approval.get("chat_id")
    thread_id = approval["thread_id"]
    session_id = g.agentk_session_id
    owner_scope = session_id if PUBLIC_MODE else None
    chat_row = await asyncio.to_thread(get_chat_row, chat_id, owner_scope) if chat_id else None
    if PUBLIC_MODE and chat_id and not chat_row:
        return jsonify({"error": "Approval request forbidden for this session."}), 403
    chat_title = chat_row["title"] if chat_row else "New Chat"
    approved_decision = approval["decision"]

    async def _stream_resumed():
        try:
            if chat_id:
                yield format_sse({
                    "meta": {
                        "chat_id": chat_id,
                        "chat_title": chat_title,
                    }
                }).encode("utf-8")
            async for event in resume_agent_approval_async(
                thread_id,
                approved_decision,
                chat_id=chat_id,
                session_id=session_id,
            ):
                if event.get("done"):
                    reply = (event.get("reply") or "").strip()
                    sources = event.get("sources") or []
                    saved_assistant_id = None
                    if chat_id and reply:
                        if is_retry:
                            saved_assistant_id = await asyncio.to_thread(
                                replace_assistant_message,
                                chat_id,
                                reply,
                                retry_message_id,
                                sources or None,
                            )
                        else:
                            saved_assistant_id = await asyncio.to_thread(
                                save_message_row,
                                chat_id,
                                "assistant",
                                reply,
                                None,
                                sources or None,
                            )
                    yield format_sse({
                        "done": True,
                        "chat_id": chat_id,
                        "chat_title": chat_title,
                        "assistant_message_id": saved_assistant_id,
                        "searched_web": bool(sources),
                        "sources": sources,
                        "model_used": event.get("model_used", ""),
                        "used_fallback": bool(event.get("used_fallback")),
                    }).encode("utf-8")
                    return
                yield format_sse(event).encode("utf-8")
        except Exception as exc:
            yield format_sse({"error": format_agent_error(str(exc))}).encode("utf-8")

    return Response(
        _stream_resumed(),
        content_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def clean_text_for_tts(text: str) -> str:
    """Strip markdown formatting and symbols so speech sounds natural."""
    cleaned = re.sub(r"```[\s\S]*?```", " ", text)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = re.sub(r"[*_~#>]+", " ", cleaned)
    cleaned = re.sub(r"(?m)^\s*[-•]\s+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


async def _synthesize_edge_tts_async(text: str, voice: str) -> bytes:
    """Collect MP3 audio bytes from edge-tts into memory."""
    communicate = edge_tts.Communicate(text, voice)
    buffer = io.BytesIO()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            buffer.write(chunk["data"])
    audio_bytes = buffer.getvalue()
    if not audio_bytes:
        raise RuntimeError("edge-tts returned empty audio.")
    return audio_bytes


async def synthesize_tts_audio_async(text: str) -> bytes:
    """Generate MP3 audio asynchronously via edge-tts with automatic gTTS fallback."""
    has_tamil = bool(TAMIL_CHAR_RE.search(text))
    edge_voice = "ta-IN-PallaviNeural" if has_tamil else "en-IN-NeerjaNeural"
    gtts_lang = "ta" if has_tamil else "en"

    try:
        return await _synthesize_edge_tts_async(text, edge_voice)
    except Exception:
        def _gtts_sync() -> bytes:
            buffer = io.BytesIO()
            gTTS(text=text, lang=gtts_lang).write_to_fp(buffer)
            audio_bytes = buffer.getvalue()
            if not audio_bytes:
                raise RuntimeError("gTTS returned empty audio.")
            return audio_bytes

        return await asyncio.to_thread(_gtts_sync)


def synthesize_tts_audio(text: str) -> bytes:
    """Synchronous TTS wrapper kept for desktop background callers."""
    return asyncio.run(synthesize_tts_audio_async(text))


@app.post("/tts")
async def tts():
    """Convert AI response text into MP3 speech (Tamil or English)."""
    payload = await request.get_json(silent=True) or {}
    raw_text = payload.get("text")
    if not isinstance(raw_text, str):
        return jsonify({"error": "Text must be a string."}), 400

    cleaned_text = clean_text_for_tts(raw_text)
    if not cleaned_text:
        return jsonify({"error": "No speakable text provided."}), 400

    try:
        audio_bytes = await synthesize_tts_audio_async(cleaned_text)
    except Exception as exc:
        return jsonify({"error": f"Text-to-Speech failed: {exc}"}), 502

    return Response(
        audio_bytes,
        mimetype="audio/mpeg",
        headers={"Cache-Control": "no-store"},
    )


TRANSCRIPTION_PROMPTS = {
    "auto": (
        "Transcribe this audio accurately. Follow these strict rules:\n"
        "1. If the speaker spoke pure English, transcribe in clear English.\n"
        "2. If the speaker spoke pure Tamil, transcribe in proper Tamil script.\n"
        "3. If the speaker spoke Tanglish (Tamil mixed with English words or casual "
        "conversational Tamil-English), transcribe in natural Tanglish using English letters "
        "(Latin script) ONLY — do NOT convert English words or Tanglish speech into Tamil script.\n"
        "Return ONLY the exact transcribed text with no explanations, no labels, and no quotes."
    ),
    "tamil": (
        "Transcribe this audio strictly into proper, natural Tamil script. "
        "Return ONLY the exact transcribed text with no explanations, no labels, and no quotes."
    ),
    "english": (
        "Transcribe this audio strictly into clear English. "
        "Return ONLY the exact transcribed text with no explanations, no labels, and no quotes."
    ),
    "tanglish": (
        "Transcribe this audio strictly into natural Tanglish (conversational Tamil and English "
        "written using English/Latin letters ONLY — do NOT use Tamil script). "
        "Return ONLY the exact transcribed text with no explanations, no labels, and no quotes."
    ),
}


async def transcribe_audio_with_gemini_async(audio_bytes: bytes, mime_type: str, mode: str) -> str:
    """Transcribe uploaded audio bytes asynchronously using pooled httpx and key rotation."""
    rotated_keys = get_rotated_api_keys()
    if not rotated_keys:
        raise RuntimeError("No API keys configured in the .env file.")

    clean_mime = (mime_type or "audio/webm").split(";")[0].strip() or "audio/webm"
    prompt = TRANSCRIPTION_PROMPTS.get(mode, TRANSCRIPTION_PROMPTS["auto"])
    temp_path = None
    uploaded_by_key: dict[str, tuple[str, str]] = {}
    needs_files_api = len(audio_bytes) >= INLINE_BYTES_LIMIT
    inline_part = None

    try:
        if needs_files_api:
            ext = mimetypes.guess_extension(clean_mime) or ".webm"
            fd, temp_path = tempfile.mkstemp(prefix="spark_audio_", suffix=ext)
            os.close(fd)
            await asyncio.to_thread(Path(temp_path).write_bytes, audio_bytes)
        else:
            encoded = base64.b64encode(audio_bytes).decode("ascii")
            inline_part = {"inlineData": {"mimeType": clean_mime, "data": encoded}}

        async def _build_transcribe_req(model: str, api_key: str):
            if needs_files_api:
                if api_key not in uploaded_by_key:
                    ext = Path(temp_path).suffix or ".webm"
                    uploaded_by_key[api_key] = await _upload_to_gemini_files_api_async(
                        api_key, temp_path, f"voice{ext}", clean_mime
                    )
                _, file_uri = uploaded_by_key[api_key]
                audio_part = {"fileData": {"mimeType": clean_mime, "fileUri": file_uri}}
            else:
                audio_part = inline_part

            payload = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": prompt}, audio_part],
                    }
                ]
            }
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
            return f"{GEMINI_API_BASE}/models/{model}:generateContent", headers, payload, (10, 90)

        data = await call_gemini_with_rotation_async(_build_transcribe_req)
        candidates = data.get("candidates") or []
        if candidates:
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(
                p.get("text", "") for p in parts if not p.get("thought")
            ).strip()
            return text.strip("\"' \n")
        return ""
    finally:
        for used_key, (remote_file_name, _) in uploaded_by_key.items():
            await _delete_gemini_file_async(used_key, remote_file_name)
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def transcribe_audio_with_gemini(audio_bytes: bytes, mime_type: str, mode: str) -> str:
    """Synchronous transcription wrapper kept for desktop_voice_assistant.py."""
    return asyncio.run(transcribe_audio_with_gemini_async(audio_bytes, mime_type, mode))


@app.post("/transcribe")
async def transcribe():
    """Transcribe recorded voice audio in Auto, Tamil, English, or Tanglish mode."""
    files_data = await request.files
    form_data = await request.form
    audio_file = files_data.get("audio")
    if not audio_file:
        return jsonify({"error": "No audio file received."}), 400

    audio_bytes = await asyncio.to_thread(audio_file.read)
    if not audio_bytes:
        return jsonify({"error": "Recorded audio is empty."}), 400

    mode = (form_data.get("mode") or "auto").strip().lower()
    if mode not in TRANSCRIPTION_PROMPTS:
        mode = "auto"

    mime_type = audio_file.mimetype or "audio/webm"
    try:
        text = await transcribe_audio_with_gemini_async(audio_bytes, mime_type, mode)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502

    return jsonify({"text": text})


@app.post("/stop_agent")
async def stop_agent():
    """Cancel active LangGraph execution and live stream scoped to the requesting chat/session."""
    payload = await request.get_json(silent=True) or {}
    stop_stream = payload.get("stop_stream", True)
    chat_id = (payload.get("chat_id") or "").strip() or None
    session_id = g.agentk_session_id
    cancelled = stop_agent_tasks(
        chat_id=chat_id,
        session_id=session_id,
        stop_stream=bool(stop_stream),
    )
    return jsonify({"stopped": True, "cancelled_threads": cancelled})


@app.get("/api/live/frame")
async def live_frame():
    """Return a single latest JPEG screenshot frame for the See Live console."""
    if not is_host_tools_allowed():
        return jsonify({"error": "Live desktop stream is disabled in PUBLIC_MODE."}), 403
    mode = (request.args.get("mode") or "auto").strip().lower()
    jpeg_bytes, source_label = await asyncio.to_thread(capture_live_jpeg, mode)
    return Response(
        jpeg_bytes,
        mimetype="image/jpeg",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Live-Source": source_label,
        },
    )


@app.get("/api/live/stream")
async def live_stream():
    """Stream continuous 15-20 fps MJPEG frames asynchronously via ASGI."""
    if not is_host_tools_allowed():
        return jsonify({"error": "Live desktop stream is disabled in PUBLIC_MODE."}), 403
    mode = (request.args.get("mode") or "auto").strip().lower()
    chat_id = (request.args.get("chat_id") or "").strip() or None
    session_id = g.agentk_session_id

    async def _mjpeg_async():
        gen = stream_mjpeg_frames(mode, chat_id=chat_id, session_id=session_id)
        try:
            while True:
                try:
                    chunk = await asyncio.to_thread(next, gen)
                except StopIteration:
                    break
                yield chunk
        finally:
            try:
                gen.close()
            except Exception:
                pass

    return Response(
        _mjpeg_async(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/live/status")
async def live_status():
    """Return whether the user currently holds manual control."""
    if not is_host_tools_allowed():
        return jsonify({"error": "Live desktop control is disabled in PUBLIC_MODE."}), 403
    return jsonify({"in_control": is_user_in_control()})


@app.post("/api/live/take-control")
async def live_take_control():
    """Pause automated mouse/keyboard actions and focus the active target window."""
    if not is_host_tools_allowed():
        return jsonify({"error": "Live desktop control is disabled in PUBLIC_MODE."}), 403
    focused_window = await asyncio.to_thread(pause_for_user_control)
    return jsonify({"in_control": True, "window": focused_window})


@app.post("/api/live/resume")
async def live_resume_agent():
    """Hand control back to Agent K so paused automation resumes."""
    if not is_host_tools_allowed():
        return jsonify({"error": "Live desktop control is disabled in PUBLIC_MODE."}), 403
    await asyncio.to_thread(resume_agent_control)
    return jsonify({"in_control": False})


@app.post("/api/live/input")
async def live_forward_input():
    """Forward manual clicks or keyboard input from the web live view while user is in control."""
    if not is_host_tools_allowed():
        return jsonify({"error": "Live desktop control is disabled in PUBLIC_MODE."}), 403
    payload = await request.get_json(silent=True) or {}
    try:
        outcome = await asyncio.to_thread(forward_user_input, payload)
        return jsonify({"ok": True, "outcome": outcome})
    except PermissionError as err:
        return jsonify({"error": str(err)}), 409
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.get("/api/reminders")
async def api_list_reminders():
    """Return pending reminders and any newly fired notifications."""
    if not is_host_tools_allowed():
        return jsonify({"pending": [], "fired_notifications": []})
    from agent.memory import list_reminders
    from scheduler_service import pop_fired_notifications

    pending = await asyncio.to_thread(list_reminders, "pending")
    fired = await asyncio.to_thread(pop_fired_notifications)
    return jsonify({
        "pending": pending,
        "fired_notifications": fired,
    })


if __name__ == "__main__":
    import uvicorn
    from scheduler_service import start_scheduler

    host = (os.getenv("HOST") or "0.0.0.0").strip()
    port = int((os.getenv("PORT") or "5000").strip())

    if SPARK_DEV_DEBUG:
        start_scheduler()
        uvicorn.run(
            "app:app",
            host=host,
            port=port,
            reload=True,
            log_level="info",
        )
    else:
        start_scheduler()
        workers = int((os.getenv("UVICORN_WORKERS") or ("4" if is_postgres_enabled() else "1")).strip())
        backlog = int((os.getenv("ASGI_BACKLOG") or "2048").strip())
        limit_concurrency = int((os.getenv("ASGI_LIMIT_CONCURRENCY") or "1024").strip())
        timeout_keep_alive = int((os.getenv("ASGI_KEEPALIVE") or "65").strip())
        print(
            f"[Agent K] Serving async ASGI (Quart + Uvicorn) on http://{host}:{port} "
            f"(workers={workers}, backlog={backlog}, limit_concurrency={limit_concurrency}, "
            f"public_mode={PUBLIC_MODE}, db={'postgres' if is_postgres_enabled() else 'sqlite-wal'})",
            flush=True,
        )
        uvicorn.run(
            "app:app",
            host=host,
            port=port,
            workers=workers,
            backlog=backlog,
            limit_concurrency=limit_concurrency,
            timeout_keep_alive=timeout_keep_alive,
            access_log=False,
        )
