"""Retry rules for e-mails and SMS (Settings › Mail server › Delivery & retries, super admin).

1. Immediate retries: when sending fails for a temporary reason (network, busy server), the
   message is tried again within seconds, `quick_retries` times, waiting `quick_delay` seconds
   and doubling each time (3 s, 6 s, 12 s …).
2. Background retries: the worker then tries again every `retry_every` seconds, up to
   `max_attempts` attempts in total, for at most `retry_minutes` minutes after the message was
   created (default: every 2 minutes, within 20 minutes). Addresses the server refused for good (bounces) are never retried.
"""
from __future__ import annotations

import json
from datetime import timedelta

from ..models import Setting, utcnow

DEFAULTS = {"quick_retries": 2, "quick_delay": 3, "retry_every": 120, "max_attempts": 10, "retry_minutes": 20,
            "sms_retry_minutes": 20}
LIMITS = {"quick_retries": (0, 5), "quick_delay": (1, 60), "retry_every": (20, 86400), "max_attempts": (1, 100),
          "retry_minutes": (5, 10080), "sms_retry_minutes": (5, 4320)}


def config() -> dict:
    try:
        saved = json.loads(Setting.get("delivery_retry") or "{}")
    except ValueError:
        saved = {}
    # settings saved by an earlier version were in hours
    for old, new in (("retry_hours", "retry_minutes"), ("sms_retry_hours", "sms_retry_minutes")):
        if old in saved and new not in saved:
            try:
                saved[new] = int(saved[old]) * 60
            except (TypeError, ValueError):
                pass
    out = dict(DEFAULTS)
    for k, (lo, hi) in LIMITS.items():
        try:
            if k in saved:
                out[k] = max(lo, min(hi, int(saved[k])))
        except (TypeError, ValueError):
            pass
    return out


def save(values: dict) -> dict:
    values = dict(values)
    if values.get("retry_every_minutes") not in (None, ""):  # the settings form asks in minutes
        try:
            values["retry_every"] = int(float(values["retry_every_minutes"]) * 60)
        except (TypeError, ValueError):
            pass
    clean = {}
    for k, (lo, hi) in LIMITS.items():
        try:
            clean[k] = max(lo, min(hi, int(values.get(k, DEFAULTS[k]))))
        except (TypeError, ValueError):
            clean[k] = DEFAULTS[k]
    Setting.put("delivery_retry", json.dumps(clean))
    return clean


def quick_waits(cfg: dict | None = None) -> list[int]:
    """Seconds to wait before each immediate retry, e.g. [3, 6]."""
    cfg = cfg or config()
    return [cfg["quick_delay"] * (2 ** i) for i in range(cfg["quick_retries"])]


def due_filter(model, *, sms: bool = False):
    """SQL conditions for messages the worker should try again now."""
    cfg = config()
    now = utcnow()
    minutes = cfg["sms_retry_minutes"] if sms else cfg["retry_minutes"]
    stale_sending = (model.status == "sending") & (
        (model.last_attempt_at.is_(None)) | (model.last_attempt_at < now - timedelta(minutes=5)))
    return [
        (model.status.in_(["queued", "failed"])) | stale_sending,
        model.created_at > now - timedelta(minutes=minutes),
        model.created_at < now - timedelta(seconds=20),
        (model.attempts.is_(None)) | (model.attempts < cfg["max_attempts"]),
        (model.last_attempt_at.is_(None)) | (model.last_attempt_at < now - timedelta(seconds=cfg["retry_every"])),
    ]


def _span(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def describe(cfg: dict | None = None) -> str:
    cfg = cfg or config()
    waits = quick_waits(cfg)
    quick = ", ".join(f"{w} s" for w in waits) if waits else "none"
    return (f"Immediate retries after {quick}; then every {_span(cfg['retry_every'])}, up to {cfg['max_attempts']} "
            f"attempts within {_span(cfg['retry_minutes'] * 60)} (SMS: {_span(cfg['sms_retry_minutes'] * 60)}).")
