"""Safety classification, path sandboxing, and HITL approval helpers for Agent K."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import uuid
from typing import Any

from agent.memory import (
    BASE_DIR,
    _read_db,
    _sql,
    record_approval_decision,
    record_approval_request,
)

SAFE_FILE_ACTIONS = {"read", "list", "search", "mkdir", "write", "move"}
CRITICAL_FILE_ACTIONS = {"delete"}
SAFE_DESKTOP_ACTIONS = {"screenshot", "screen_info", "volume", "move"}
SAFE_BROWSER_ACTIONS = {"open", "search", "read_page", "scroll"}

CRITICAL_BROWSER_RE = re.compile(
    r"\b(send|submit|delete|remove|trash|pay|purchase|buy|checkout|place\s*order|order|"
    r"confirm|transfer|post|publish|tweet|reply|forward|unsubscribe|sign\s*out|"
    r"card\s*number|cvv|otp|upi|pin|password)\b",
    re.IGNORECASE,
)

CRITICAL_HOTKEY_RE = re.compile(
    r"\b(ctrl\+enter|ctrl\+shift\+enter|shift\+delete|shift\+del|delete)\b",
    re.IGNORECASE,
)

READONLY_SHELL_RE = re.compile(
    r"^\s*(echo|dir|ls|pwd|whoami|hostname|get-location|get-childitem|git\s+(status|log|branch)|python(\.exe)?\s+--version)\b",
    re.IGNORECASE,
)

BLOCKED_COMMAND_PATTERNS = (
    re.compile(r"\b(format|diskpart|bcdedit|cipher\s+/w)\b", re.IGNORECASE),
    re.compile(r"\breg\s+delete\b", re.IGNORECASE),
    re.compile(r"\bshutdown\b", re.IGNORECASE),
    re.compile(r"rm\s+-rf\s+(/|[a-z]:\\?\s*$)", re.IGNORECASE),
    re.compile(r"del\s+/[sqf]+\s+[a-z]:\\", re.IGNORECASE),
    re.compile(r"Remove-Item\s+.*-Recurse\s+.*[a-z]:\\Windows", re.IGNORECASE),
)

PROTECTED_FILENAMES = {".env", "spark_history.db", "spark_history.db-journal"}

_APPROVAL_LOCK = threading.Lock()
_PENDING_APPROVALS: dict[str, dict[str, Any]] = {}


def get_allowed_roots() -> list[Path]:
    """Return filesystem root directories where Agent K file operations are permitted."""
    home = Path.home()
    roots = [
        BASE_DIR.resolve(),
        (home / "Desktop").resolve(),
        (home / "Documents").resolve(),
        (home / "Downloads").resolve(),
    ]
    return [r for r in roots if r.exists()]


def resolve_safe_path(raw_path: str, allow_protected: bool = False) -> Path:
    """Resolve a path relative to project root and verify it stays inside allowed roots."""
    cleaned = (raw_path or ".").strip().strip('"').strip("'")
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = BASE_DIR / candidate
    resolved = candidate.resolve()

    allowed = get_allowed_roots()
    if not any(resolved == root or root in resolved.parents for root in allowed):
        raise PermissionError(
            f"Access denied: '{resolved}' is outside allowed workspace/user folders."
        )

    if not allow_protected and resolved.name.lower() in PROTECTED_FILENAMES:
        raise PermissionError(f"Access denied: '{resolved.name}' is a protected file.")

    return resolved


def is_blocked_command(command: str) -> str | None:
    """Return a refusal reason if a shell command matches dangerous patterns."""
    cmd = (command or "").strip()
    if not cmd:
        return "Empty command."
    for pattern in BLOCKED_COMMAND_PATTERNS:
        if pattern.search(cmd):
            return "Blocked potentially destructive system command."
    return None


def is_sensitive_tool(tool_name: str, args: dict[str, Any] | None = None) -> bool:
    """Only pause for critical actions: deleting files, sending emails/messages, submitting forms, or mutating commands."""
    args = args or {}

    if tool_name in (
        "app_launcher",
        "web_scraper",
        "get_weather_forecast",
        "memory_tool",
        "screen_vision",
        "doc_studio",
        "scheduler_tool",
    ):
        return False

    if tool_name == "code_project_manager":
        action = str(args.get("action") or "run").strip().lower()
        if action == "git":
            sub = str(args.get("command_or_args") or "").lower()
            return bool(re.search(r"\b(push|reset\s+--hard|clean\s+-f)\b", sub))
        return False

    if tool_name == "adb_bridge":
        action = str(args.get("action") or "devices").strip().lower()
        return action == "shell"

    if tool_name == "file_manager":
        action = str(args.get("action") or "read").strip().lower()
        return action in CRITICAL_FILE_ACTIONS

    if tool_name == "run_terminal":
        cmd = str(args.get("command") or "").strip()
        if not cmd:
            return False
        if READONLY_SHELL_RE.match(cmd) and not any(op in cmd for op in (">", "|", ";", "Remove-Item", "del ", "rm ")):
            return False
        return True

    if tool_name == "desktop_controller":
        action = str(args.get("action") or "screen_info").strip().lower()
        if action in SAFE_DESKTOP_ACTIONS:
            return False
        if action == "hotkey":
            keys = str(args.get("keys") or args.get("text") or "")
            return bool(CRITICAL_HOTKEY_RE.search(keys))
        if action == "type":
            txt = str(args.get("text") or "")
            return bool(CRITICAL_BROWSER_RE.search(txt))
        return False

    if tool_name == "browser_controller":
        action = str(args.get("action") or "read_page").strip().lower()
        if action in SAFE_BROWSER_ACTIONS:
            return False
        if action == "submit":
            return True
        target = str(args.get("selector_or_text") or "")
        val = str(args.get("value") or "")
        return bool(CRITICAL_BROWSER_RE.search(f"{target} {val}"))

    return False


def format_approval_details(tool_name: str, args: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Build clean human-readable key/value detail rows for the UI without exposing raw JSON."""
    args = args or {}
    details: list[dict[str, str]] = []
    if tool_name == "run_terminal":
        details.append({"label": "Command", "value": str(args.get("command") or "")})
        return details
    if tool_name == "file_manager":
        details.append({"label": "Operation", "value": str(args.get("action") or "delete").title()})
        details.append({"label": "Path", "value": str(args.get("path") or ".")})
        return details
    if tool_name == "browser_controller":
        act = str(args.get("action") or "action").replace("_", " ").title()
        details.append({"label": "Browser Step", "value": act})
        if args.get("selector_or_text"):
            details.append({"label": "Target", "value": str(args["selector_or_text"])})
        if args.get("value"):
            details.append({"label": "Input", "value": str(args["value"])[:120]})
        if args.get("url"):
            details.append({"label": "Page URL", "value": str(args["url"])})
        return details
    if tool_name == "desktop_controller":
        act = str(args.get("action") or "").title()
        details.append({"label": "Desktop Step", "value": act})
        if args.get("keys"):
            details.append({"label": "Shortcut", "value": str(args["keys"])})
        if args.get("text"):
            details.append({"label": "Text", "value": str(args["text"])[:120]})
        return details
    if tool_name == "code_project_manager":
        details.append({"label": "Git Action", "value": str(args.get("command_or_args") or "push")})
        details.append({"label": "Project", "value": str(args.get("project_path") or ".")})
        return details
    if tool_name == "adb_bridge":
        details.append({"label": "ADB Shell", "value": str(args.get("command") or "")})
        return details
    for k, v in args.items():
        if v not in ("", None):
            details.append({"label": str(k).replace("_", " ").title(), "value": str(v)[:140]})
    return details


def describe_tool_action(tool_name: str, args: dict[str, Any] | None = None) -> str:
    """Build a clear human-readable summary of a critical HITL request."""
    args = args or {}
    if tool_name == "run_terminal":
        return f"Run terminal command: {args.get('command', '')}"
    if tool_name == "app_launcher":
        return f"Open application: {args.get('target', '')}"
    if tool_name == "file_manager":
        action = str(args.get("action") or "read").lower()
        path = args.get("path", "")
        return f"Delete file/folder: {path}" if action == "delete" else f"File {action}: {path}"
    if tool_name == "desktop_controller":
        action = str(args.get("action") or "").lower()
        if action == "type":
            return f"Type sensitive text into active window"
        if action == "hotkey":
            return f"Press desktop shortcut: {args.get('keys', '')}"
        return f"Desktop action: {action}"
    if tool_name == "browser_controller":
        action = str(args.get("action") or "").lower()
        target = args.get("selector_or_text") or args.get("url") or ""
        if action == "click":
            return f"Click critical button: '{target}'"
        if action == "fill":
            return f"Enter sensitive field: '{target}'"
        if action == "submit":
            return f"Submit web form ({target or 'current page'})"
        if action == "press_key":
            return f"Send browser key '{args.get('value') or target}'"
        return f"Browser action ({action}): {target}"
    return f"Run {tool_name}"


def create_pending_approval(
    chat_id: str | None,
    thread_id: str,
    tool_name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Create, store, and return a pending HITL approval payload."""
    approval_id = str(uuid.uuid4())
    reason = describe_tool_action(tool_name, args)
    details = format_approval_details(tool_name, args)
    payload = {
        "approval_id": approval_id,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "tool_name": tool_name,
        "args": args,
        "reason": reason,
        "details": details,
    }
    with _APPROVAL_LOCK:
        _PENDING_APPROVALS[approval_id] = payload
    record_approval_request(approval_id, chat_id, thread_id, tool_name, args, reason)
    return payload


def get_pending_approval(approval_id: str) -> dict[str, Any] | None:
    """Look up a pending approval request from memory or SQLite."""
    with _APPROVAL_LOCK:
        cached = _PENDING_APPROVALS.get(approval_id)
        if cached:
            return dict(cached)

    with _read_db() as (conn, is_pg):
        row = conn.execute(
            _sql(
                """
                SELECT approval_id, chat_id, thread_id, tool_name, args_json, reason, decision
                FROM approval_history
                WHERE approval_id = ?
                """,
                is_pg,
            ),
            (approval_id,),
        ).fetchone()
    if not row or row["decision"] != "pending":
        return None
    try:
        args = json.loads(row["args_json"] or "{}")
    except json.JSONDecodeError:
        args = {}
    return {
        "approval_id": row["approval_id"],
        "chat_id": row["chat_id"],
        "thread_id": row["thread_id"],
        "tool_name": row["tool_name"],
        "args": args,
        "reason": row["reason"],
    }


def complete_pending_approval(approval_id: str, decision: str) -> dict[str, Any] | None:
    """Mark an approval request as approved or rejected and remove from pending cache."""
    item = get_pending_approval(approval_id)
    if not item:
        return None
    normalized = "approved" if decision in ("approve", "approved") else "rejected"
    record_approval_decision(approval_id, normalized)
    with _APPROVAL_LOCK:
        _PENDING_APPROVALS.pop(approval_id, None)
    item["decision"] = normalized
    return item
