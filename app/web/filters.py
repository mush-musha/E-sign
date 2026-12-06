"""Jinja filters for the console."""
from datetime import datetime, timezone

from . import bp

STATUS_LABELS = {
    "received": ("Received", "neutral"),
    "awaiting_signature": ("Awaiting signature", "info"),
    "processing": ("Processing", "info"),
    "signed": ("Signed", "good"),
    "deposited": ("Deposited", "good"),
    "failed": ("Failed", "bad"),
    "deposit_failed": ("Deposit failed", "warn"),
    "out_for_signature": ("Out for signature", "info"),
    "declined": ("Declined", "bad"),
    "expired": ("Expired", "warn"),
    "cancelled": ("Recalled", "neutral"),
    "draft": ("Draft", "neutral"),
    "scheduled": ("Scheduled", "info"),
}


@bp.app_template_filter("dt")
def fmt_dt(value, fmt="%d %b %Y, %H:%M"):
    if not value:
        return "—"
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(fmt) + (" UTC" if "%H" in fmt else "")


@bp.app_template_filter("num")
def fmt_num(value):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.1f}".replace(",", " ")
    return f"{value:,}".replace(",", " ")


@bp.app_template_filter("status_label")
def status_label(value):
    return STATUS_LABELS.get(value, (value.replace("_", " ").capitalize(), "neutral"))[0]


@bp.app_template_filter("status_tone")
def status_tone(value):
    return STATUS_LABELS.get(value, ("", "neutral"))[1]


@bp.app_template_filter("short")
def short(value, n=8):
    return (value or "")[:n]


@bp.app_template_filter("filesize")
def filesize(value):
    if not value:
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"
