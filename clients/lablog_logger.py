"""
Non-blocking LabLog logger. Python 3.9+, standard library only.

Calls return as soon as the entry is queued. A daemon thread posts batches to
`/hooks/logs/<slug>/batch/` on one keep-alive connection, reconnecting after a failure.
The queue holds 10_000 entries; past that the oldest are dropped rather than blocking the caller.
Nothing here raises into the caller.

    from lablog_logger import LabLogger

    log = LabLogger("http://127.0.0.1:8005", "abc123", appname="my-script")
    log.info("started", function="main")
    log.flush()
"""

from __future__ import annotations

import atexit
import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPSConnection
from urllib.parse import urlsplit

_QUEUE_MAX = 10_000


class _Queue:
    def __init__(self, maxsize):
        self.maxsize = maxsize
        self._items = deque()
        self._cv = threading.Condition()

    def put(self, item):
        with self._cv:
            while len(self._items) >= self.maxsize:
                self._items.popleft()
            self._items.append(item)
            self._cv.notify()

    def pop_batch(self, limit):
        with self._cv:
            batch = []
            while self._items and len(batch) < limit:
                batch.append(self._items.popleft())
            return batch

    def __len__(self):
        with self._cv:
            return len(self._items)

    def snapshot(self):
        with self._cv:
            return list(self._items)


class LabLogger:
    def __init__(
        self, base_url, slug, appname="", batch_size=50, flush_interval=0.5, timeout=2, queue_size=_QUEUE_MAX
    ):
        self.base_url = str(base_url).rstrip("/")
        self.slug = slug
        self.appname = appname or ""
        self.batch_size = max(1, int(batch_size))
        self.flush_interval = float(flush_interval)
        self.timeout = float(timeout)
        parts = urlsplit(self.base_url if "://" in self.base_url else f"http://{self.base_url}")
        self._secure = parts.scheme == "https"
        self._host = parts.hostname or "localhost"
        self._port = parts.port or (443 if self._secure else 80)
        prefix = parts.path.rstrip("/")
        self._path = f"{prefix}/hooks/logs/{slug}/batch/"
        self._queue = _Queue(max(1, int(queue_size)))
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._conn = None
        self._conn_lock = threading.Lock()
        self._inflight = 0
        self._inflight_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="lablog-logger", daemon=True)
        self._thread.start()
        atexit.register(self.flush)

    def debug(self, msg, function=None, subfunction=None, **json_fields):
        self._emit("debug", msg, function, subfunction, json_fields)

    def info(self, msg, function=None, subfunction=None, **json_fields):
        self._emit("info", msg, function, subfunction, json_fields)

    def success(self, msg, function=None, subfunction=None, **json_fields):
        self._emit("success", msg, function, subfunction, json_fields)

    def warning(self, msg, function=None, subfunction=None, **json_fields):
        self._emit("warning", msg, function, subfunction, json_fields)

    def error(self, msg, function=None, subfunction=None, **json_fields):
        self._emit("error", msg, function, subfunction, json_fields)

    def critical(self, msg, function=None, subfunction=None, **json_fields):
        self._emit("critical", msg, function, subfunction, json_fields)

    def _emit(self, severity, msg, function, subfunction, extra):
        try:
            payload = {
                "log": "" if msg is None else str(msg),
                "severity": severity,
                "date": datetime.now(timezone.utc).isoformat(),
                "appname": self.appname,
            }
            if function:
                payload["function"] = function
            if subfunction:
                payload["subfunction"] = subfunction
            for key, value in (extra or {}).items():
                if value is not None:
                    payload[key] = value
            self._queue.put(payload)
            if len(self._queue) >= self.batch_size:
                self._wake.set()
        except Exception:
            return

    def flush(self):
        """Send everything currently queued. Returns once the send has finished or the wait runs out."""
        try:
            self._wake.set()
            deadline = time.monotonic() + max(self.timeout * 4, 1.0)
            while time.monotonic() < deadline:
                with self._inflight_lock:
                    pending = len(self._queue) or self._inflight
                if not pending or not self._thread.is_alive():
                    return
                time.sleep(0.005)
        except Exception:
            return

    def close(self):
        """Flush, stop the background thread and close the connection."""
        try:
            self._stop.set()
            self._wake.set()
            self.flush()
            self._thread.join(timeout=max(self.timeout * 4, 1.0))
            self._drop_conn()
            atexit.unregister(self.flush)
        except Exception:
            return

    def _run(self):
        while not self._stop.is_set() or len(self._queue):
            self._wake.wait(self.flush_interval)
            self._wake.clear()
            try:
                self._drain()
            except Exception:
                continue
            if self._stop.is_set() and not len(self._queue):
                break

    def _drain(self):
        while True:
            with self._inflight_lock:
                batch = self._queue.pop_batch(self.batch_size)
                if not batch:
                    return
                self._inflight += 1
            try:
                self._send(batch)
            finally:
                with self._inflight_lock:
                    self._inflight -= 1

    def _send(self, batch):
        body = json.dumps(batch).encode()
        for attempt in (1, 2):
            try:
                conn = self._connection()
                conn.request(
                    "POST",
                    self._path,
                    body=body,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                response = conn.getresponse()
                response.read()
                if response.status >= 500:
                    raise OSError(f"LabLog returned {response.status}")
                return
            except Exception:
                self._drop_conn()
                if attempt == 2:
                    return

    def _connection(self):
        with self._conn_lock:
            if self._conn is None:
                kind = HTTPSConnection if self._secure else HTTPConnection
                self._conn = kind(self._host, self._port, timeout=self.timeout)
            return self._conn

    def _drop_conn(self):
        with self._conn_lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                return


class LabLogHandler(logging.Handler):
    """`logging` handler that enqueues records on a LabLogger. Never raises."""

    def __init__(self, lablog, level=logging.NOTSET):
        super().__init__(level)
        self.lablog = lablog

    def emit(self, record):
        try:
            if record.levelno >= logging.CRITICAL:
                severity = "critical"
            elif record.levelno >= logging.ERROR:
                severity = "error"
            elif record.levelno >= logging.WARNING:
                severity = "warning"
            elif record.levelno >= logging.INFO:
                severity = "info"
            else:
                severity = "debug"
            self.lablog._emit(severity, record.getMessage(), record.funcName, None, {})
        except Exception:
            self.handleError(record)
