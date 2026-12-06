"""Tiny background executor for deposits and webhooks.

Each Gunicorn worker owns a thread pool. Jobs are idempotent and their state
lives in the database, so `flask retry-deposits` can resume anything that was
interrupted by a restart. Swap for Celery/RQ if volumes grow.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from flask import Flask, current_app

_executor: ThreadPoolExecutor | None = None
# E-mails and SMS get their own threads so they never wait behind slow jobs (sealing a large
# PDF, deposits, Drive uploads): a message goes out as soon as it is created.
_messages: ThreadPoolExecutor | None = None


def init_app(app: Flask) -> None:
    global _executor, _messages
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=app.config["BACKGROUND_WORKERS"], thread_name_prefix="job")
    if _messages is None:
        _messages = ThreadPoolExecutor(max_workers=app.config.get("MESSAGE_WORKERS", 3), thread_name_prefix="mail")


def submit_message(fn, *args, **kwargs) -> None:
    """Run a message delivery right away on the dedicated message threads."""
    submit(fn, *args, _pool="messages", **kwargs)


def submit(fn, *args, _pool: str = "jobs", **kwargs) -> None:
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            try:
                fn(*args, **kwargs)
            except Exception:  # noqa: BLE001
                app.logger.exception("background job %s failed", getattr(fn, "__name__", fn))
            finally:
                from ..extensions import db

                db.session.remove()

    pool = _messages if _pool == "messages" else _executor
    if app.config.get("BACKGROUND_INLINE") or pool is None:
        fn(*args, **kwargs)
    else:
        pool.submit(run)
