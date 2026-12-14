"""Persistent SQLite-backed APScheduler reminder service for Agent K."""

from __future__ import annotations

from datetime import datetime, timedelta
import re
import threading
from typing import Any, Callable
import uuid

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger

from agent.memory import (
    create_reminder_row,
    init_db,
    list_reminders,
    mark_reminder_status,
)

_SCHED_LOCK = threading.Lock()
_SCHEDULER: BackgroundScheduler | None = None
_NOTIFY_CALLBACK: Callable[[str], None] | None = None
_RECENT_FIRED: list[dict[str, str]] = []


def register_reminder_notifier(callback: Callable[[str], None] | None) -> None:
    """Register a desktop HUD / TTS callback invoked when a reminder fires."""
    global _NOTIFY_CALLBACK
    with _SCHED_LOCK:
        _NOTIFY_CALLBACK = callback


def pop_fired_notifications() -> list[dict[str, str]]:
    """Drain any recently fired reminder notifications for polling UIs."""
    with _SCHED_LOCK:
        items = list(_RECENT_FIRED)
        _RECENT_FIRED.clear()
        return items


def _on_reminder_due(reminder_id: str, message: str) -> None:
    """Execute when a scheduled reminder reaches its trigger timestamp."""
    mark_reminder_status(reminder_id, "fired")
    with _SCHED_LOCK:
        cb = _NOTIFY_CALLBACK
        _RECENT_FIRED.append(
            {
                "id": reminder_id,
                "message": message,
                "fired_at": datetime.now().strftime("%H:%M:%S"),
            }
        )
    if cb is not None:
        try:
            cb(message)
        except Exception:
            pass


def start_scheduler(notify_callback: Callable[[str], None] | None = None) -> BackgroundScheduler:
    """Initialize APScheduler once and restore all pending reminders from SQLite."""
    global _SCHEDULER, _NOTIFY_CALLBACK
    with _SCHED_LOCK:
        if notify_callback is not None:
            _NOTIFY_CALLBACK = notify_callback
        if _SCHEDULER is not None and _SCHEDULER.running:
            return _SCHEDULER

        init_db()
        sched = BackgroundScheduler(daemon=True)
        sched.start()
        _SCHEDULER = sched

        now = datetime.now()
        for row in list_reminders(status="pending"):
            try:
                run_dt = datetime.fromisoformat(row["run_at"])
            except Exception:
                continue
            if run_dt <= now:
                # Fire missed reminders within 15 minutes immediately, expire older stale ones.
                if (now - run_dt) <= timedelta(minutes=15):
                    sched.add_job(
                        _on_reminder_due,
                        trigger=DateTrigger(run_date=now + timedelta(seconds=1)),
                        args=[row["id"], row["message"]],
                        id=row["id"],
                        replace_existing=True,
                    )
                else:
                    mark_reminder_status(row["id"], "expired")
            else:
                sched.add_job(
                    _on_reminder_due,
                    trigger=DateTrigger(run_date=run_dt),
                    args=[row["id"], row["message"]],
                    id=row["id"],
                    replace_existing=True,
                )
        return sched


def stop_scheduler() -> None:
    """Shut down APScheduler cleanly on exit."""
    global _SCHEDULER
    with _SCHED_LOCK:
        if _SCHEDULER is not None and _SCHEDULER.running:
            try:
                _SCHEDULER.shutdown(wait=False)
            except Exception:
                pass
        _SCHEDULER = None


def parse_reminder_time(when: str) -> datetime:
    """Parse relative ('in 5 minutes'), clock ('at 5 PM', '17:30'), or ISO time strings."""
    raw = (when or "").strip()
    now = datetime.now()

    rel_match = re.search(
        r"\bin\s+(\d+)\s*(sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours)\b",
        raw,
        re.IGNORECASE,
    )
    if not rel_match:
        rel_match = re.match(
            r"^\s*(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)\s*$",
            raw,
            re.IGNORECASE,
        )
    if rel_match:
        qty = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        if unit.startswith("s"):
            return now + timedelta(seconds=max(1, qty))
        if unit.startswith("m"):
            return now + timedelta(minutes=max(1, qty))
        return now + timedelta(hours=max(1, qty))

    try:
        parsed_iso = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed_iso.tzinfo is not None:
            parsed_iso = parsed_iso.astimezone().replace(tzinfo=None)
        return parsed_iso
    except ValueError:
        pass

    clock_match = re.search(
        r"(?:\bat\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
        raw,
        re.IGNORECASE,
    )
    if clock_match:
        hour = int(clock_match.group(1))
        minute = int(clock_match.group(2) or 0)
        ampm = (clock_match.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Invalid clock time in '{when}'.")
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if "tomorrow" in raw.lower() or target <= now:
            target += timedelta(days=1)
        return target

    raise ValueError(
        f"Could not understand reminder time '{when}'. Try e.g. 'in 10 minutes', 'at 5 PM', or '17:30'."
    )


def schedule_reminder(message: str, when: str) -> dict[str, Any]:
    """Create, persist, and schedule a new background reminder."""
    clean_msg = (message or "").strip()
    if not clean_msg:
        raise ValueError("Reminder message cannot be empty.")

    run_dt = parse_reminder_time(when)
    reminder_id = str(uuid.uuid4())
    run_iso = run_dt.isoformat(timespec="seconds")

    sched = start_scheduler()
    row = create_reminder_row(reminder_id, clean_msg, run_iso)
    sched.add_job(
        _on_reminder_due,
        trigger=DateTrigger(run_date=run_dt),
        args=[reminder_id, clean_msg],
        id=reminder_id,
        replace_existing=True,
    )
    return row


def cancel_reminder(reminder_id: str) -> bool:
    """Cancel a pending reminder from APScheduler and mark cancelled in SQLite."""
    sched = start_scheduler()
    try:
        sched.remove_job(reminder_id)
    except Exception:
        pass
    mark_reminder_status(reminder_id, "cancelled")
    return True
