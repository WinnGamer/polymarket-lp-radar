"""Bounded, event-only diagnostics. Never format arbitrary messages or exceptions."""

from __future__ import annotations

import logging
import os
import sys
import time
from contextlib import contextmanager
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from queue import SimpleQueue

# Only these labels and numeric measurements may enter the log queue.
# In particular, do not call getMessage(), formatException() or repr(update).
_EVENTS = {
    "startup",
    "commands_ready",
    "owner_ping_failed",
    "shutdown_failed",
    "manual_scan",
    "scan_failed",
    "snapshot_failed",
    "snapshot_saved",
    "snapshot_write_failed",
    "heartbeat_write_failed",
    "redis_unavailable",
    "alerts_paused",
    "board_post_failed",
    "board_scan_failed",
    "board_refresh",
    "panel_failed",
    "panel_edit_failed",
    "farm_action_failed",
    "farm_started",
    "stop_requested",
    "cleanup_timeout",
    "farm_stopped",
    "farm_failed",
    "metrics_unavailable",
    "below_floor",
    "farm_notification_failed",
    "telemetry_unavailable",
    "telemetry_failed",
    "fill_notification_failed",
    "confirmed_buy",
    "confirmed_sell",
    "confirmed_fill",
    "recovery_started",
    "recovery_completed",
    "recovery_blocked",
    "recovery_failed",
}
_METRICS = ("count", "size", "price", "rating", "daily", "snapshots", "attempts", "canceled")
_ACTIONS = {
    "HOLD",
    "HOLD_TIMEOUT",
    "HOLD_SESSION_TIMEOUT",
    "PULL_OPERATOR_STOP",
    "KILL_HEARTBEAT_FAILED",
    "KILL_RECOVERY_UNKNOWN_ORDERS",
    "KILL_RECOVERY_TIMEOUT",
    "KILL_SESSION_REPRICE_LIMIT",
    "KILL_SESSION_PLAN_FAILED",
    "KILL_CANCEL_FAILED",
    "PULL_BREAK_EVEN_EXIT_FILLED",
    "PULL_BREAK_EVEN_EXIT_TIMEOUT",
    "KILL_BREAK_EVEN_EXIT_UNVERIFIED",
    "PULL_TRADE_FAILED",
    "PULL_POSSIBLE_FILL",
    "PULL_NOT_SCORING",
    "PULL_RECONCILED_POSITION",
    "PULL_RECOVERY_NEW_CONFIRMED_TRADE",
    "KILL_MARKET_WS_RECONNECT",
    "KILL_USER_WS_RECONNECT",
    "KILL_USER_EVENT",
    "KILL_INVENTORY_LIMIT",
    "KILL_FILL_STREAK_COOLDOWN",
}
_TOPICS = ("scanner", "trading", "fills", "recovery")


class SafeQueueHandler(QueueHandler):
    def prepare(self, record):
        topic = record.name.removeprefix("lpradar.")
        if topic not in _TOPICS:
            topic = "system"
        label = record.msg if type(record.msg) is str and record.msg in _EVENTS else "diagnostic"
        fields = [label]
        if label == "diagnostic":
            # Keep source location without exposing URLs, tokens or SDK payloads.
            fields.append(f"line={record.lineno}")
        if record.exc_info and record.exc_info[0]:
            fields.append("error=" + record.exc_info[0].__name__)
        action = getattr(record, "action", None)
        if type(action) is str and action in _ACTIONS:
            fields.append("action=" + action)
        for key in _METRICS:
            value = getattr(record, key, None)
            if type(value) in (float, int):
                fields.append(f"{key}={value}")
        safe = logging.LogRecord(topic, record.levelno, "", 0, " ".join(fields), (), None)
        safe.created = record.created
        return safe


class PrivateFile(RotatingFileHandler):
    def _open(self):
        def private(path, flags):
            return os.open(path, flags, 0o600)

        return open(self.baseFilename, self.mode, encoding="utf-8", opener=private)

    def handleError(self, record):
        # A full volume must not send a traceback into the quoter's JSON stream.
        if not getattr(self, "_warned", False):
            self._warned = True
            print("LP Radar log write failed", file=sys.stderr)


def _file(directory, topic, max_bytes, backups):
    handler = PrivateFile(directory / f"{topic}.log", maxBytes=max_bytes, backupCount=backups)
    if topic == "errors":
        handler.setLevel(logging.WARNING)
    else:
        handler.addFilter(logging.Filter(topic))
    return handler


@contextmanager
def operational_logs(directory=None, *, worker=False, max_bytes=5 * 1024 * 1024, backups=3):
    """The bot owns four files. Only the single live worker writes recovery.log."""
    directory = Path(directory or os.environ.get("LP_LOG_DIR") or "logs")
    topics = ("recovery",) if worker else ("scanner", "trading", "fills", "errors")
    handlers = []
    if not worker:
        handlers.append(logging.StreamHandler())
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for topic in topics:
            handlers.append(_file(directory, topic, max_bytes, backups))
    except OSError:
        print("LP Radar file logging unavailable", file=sys.stderr)
    formatter = logging.Formatter(
        "%(asctime)sZ %(levelname)s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S"
    )
    formatter.converter = time.gmtime
    for handler in handlers:
        handler.setFormatter(formatter)

    queue = SimpleQueue()
    listener = QueueListener(queue, *handlers, respect_handler_level=True)
    root = logging.getLogger()
    previous = root.handlers, root.level
    incoming = SafeQueueHandler(queue)
    listener.start()
    root.handlers = [incoming]
    root.setLevel(logging.WARNING)
    app = logging.getLogger("lpradar")
    old_level = app.level
    app.setLevel(logging.INFO)
    try:
        yield
    finally:
        app.setLevel(old_level)
        root.handlers, level = previous
        root.setLevel(level)
        listener.stop()
        incoming.close()
        for handler in handlers:
            handler.close()
