"""Limits on identity codes (e-mail / SMS codes and access codes).

Each code already expires after 10 minutes and allows 5 wrong tries. On top of that, per signer:
* a new code can be sent at most once a minute and 5 times an hour (stops endless re-sends that
  would reset the tries, and SMS / e-mail flooding);
* after 10 wrong codes in total the signer is locked out for 30 minutes, and the sender is told.
State is a small dict stored on the recipient (agreements) or in the document options (API).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from ..models import _aware, utcnow

RESEND_GAP = timedelta(seconds=60)
MAX_SENDS_PER_HOUR = 5
MAX_FAILURES = 10
LOCK_FOR = timedelta(minutes=30)


def _ts(v):
    try:
        return _aware(datetime.fromisoformat(v))
    except (TypeError, ValueError):
        return None


def locked_for(state: dict | None) -> int:
    """Seconds left on a lock-out (0 when not locked)."""
    until = _ts((state or {}).get("locked_until"))
    left = (until - utcnow()).total_seconds() if until else 0
    return int(left) if left > 0 else 0


def send_wait(state: dict | None) -> int:
    """Seconds to wait before another code may be sent (0 = may send now)."""
    state = state or {}
    lock = locked_for(state)
    if lock:
        return lock
    now = utcnow()
    sends = [t for t in (_ts(v) for v in state.get("sends", [])) if t and now - t < timedelta(hours=1)]
    if sends and now - max(sends) < RESEND_GAP:
        return int((RESEND_GAP - (now - max(sends))).total_seconds()) + 1
    if len(sends) >= MAX_SENDS_PER_HOUR:
        return int((min(sends) + timedelta(hours=1) - now).total_seconds()) + 1
    return 0


def record_send(state: dict | None) -> dict:
    state = dict(state or {})
    now = utcnow()
    sends = [v for v in state.get("sends", []) if (t := _ts(v)) and now - t < timedelta(hours=1)]
    state["sends"] = sends + [now.isoformat()]
    return state


def record_result(state: dict | None, ok: bool) -> tuple[dict, bool]:
    """Returns (new state, just_locked)."""
    state = dict(state or {})
    if ok:
        state["failures"], state["locked_until"] = 0, None
        return state, False
    state["failures"] = int(state.get("failures", 0)) + 1
    if state["failures"] >= MAX_FAILURES:
        state["locked_until"], state["failures"] = (utcnow() + LOCK_FOR).isoformat(), 0
        return state, True
    return state, False


def wait_text(seconds: int) -> str:
    return f"{max(1, round(seconds / 60))} minute(s)" if seconds >= 90 else f"{seconds} seconds"
