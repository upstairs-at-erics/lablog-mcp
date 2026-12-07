"""The stdlib LabLogger: it returns immediately, batches, and never raises."""

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from clients.lablog_logger import LabLogger, LabLogHandler


class _Server(HTTPServer):
    accepts = 0

    def get_request(self):
        self.accepts += 1
        return super().get_request()


def _serve(bodies):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            bodies.append(json.loads(self.rfile.read(length)))
            raw = b"{}"
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            return

    server = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_enqueue_returns_without_waiting_and_batches_on_one_connection():
    bodies = []
    server = _serve(bodies)
    port = server.server_address[1]
    log = LabLogger(
        f"http://127.0.0.1:{port}", "abc123", appname="bench", batch_size=2, flush_interval=30, timeout=2
    )
    try:
        started = time.perf_counter()
        log.info("one", function="run")
        log.info("two")
        log.success("three", subfunction="verify")
        assert time.perf_counter() - started < 0.2
        log.flush()
        assert [len(batch) for batch in bodies] == [2, 1]
        assert [entry["log"] for batch in bodies for entry in batch] == ["one", "two", "three"]
        assert bodies[0][0]["appname"] == "bench" and bodies[0][0]["function"] == "run"
        assert bodies[1][0]["severity"] == "success" and bodies[1][0]["subfunction"] == "verify"
        assert server.accepts == 1
        assert log._conn is not None
    finally:
        log.close()
        server.shutdown()


def test_close_flushes_and_a_full_queue_drops_the_oldest():
    bodies = []
    server = _serve(bodies)
    port = server.server_address[1]
    log = LabLogger(f"http://127.0.0.1:{port}", "abc123", batch_size=10, flush_interval=30, timeout=2, queue_size=3)
    try:
        for number in range(5):
            log.info(f"m{number}")
        assert [entry["log"] for entry in log._queue.snapshot()] == ["m2", "m3", "m4"]
        log.close()
        assert [entry["log"] for batch in bodies for entry in batch] == ["m2", "m3", "m4"]
        assert not log._thread.is_alive()
    finally:
        server.shutdown()


def test_failures_never_raise():
    log = LabLogger("http://127.0.0.1:9", "abc123", timeout=0.2, flush_interval=30, batch_size=50)

    def explode(batch):
        raise RuntimeError("down")

    log._send = explode
    log.info(None)
    log.flush()
    log.close()
    handler = LabLogHandler(log)
    handler.emit(logging.LogRecord("lab", logging.ERROR, __file__, 1, "boom", (), None))
