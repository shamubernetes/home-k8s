#!/usr/bin/env python3
"""Localhost HTTP bridge that receives smart-maintenance Prometheus pushes and serves /metrics."""
from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import signal
import sys
import threading
import time

PORT = int(os.environ.get("METRICS_BRIDGE_PORT", "9108"))
STALE_SECONDS = float(os.environ.get("METRICS_BRIDGE_STALE_SECONDS", "2100"))
MAX_BODY_BYTES = 1024 * 1024
LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


class MetricsStore:
    def __init__(self, stale_seconds: float = STALE_SECONDS) -> None:
        self._lock = threading.Lock()
        self._stale_seconds = stale_seconds
        self._payload = b""
        self._last_monotonic: float | None = None
        self._last_wall: float = 0.0

    def update(self, payload: bytes, *, now_mono: float | None = None, now_wall: float | None = None) -> None:
        mono = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        normalized = payload if payload.endswith(b"\n") else payload + b"\n"
        with self._lock:
            self._payload = normalized
            self._last_monotonic = mono
            self._last_wall = wall

    def render(self, *, now_mono: float | None = None) -> bytes:
        mono = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            payload = self._payload
            last_mono = self._last_monotonic
            last_wall = self._last_wall
        parts = []
        if payload and last_mono is not None and (mono - last_mono) <= self._stale_seconds:
            parts.append(payload)
        footer = (
            "# HELP smart_selftest_bridge_last_import_timestamp_seconds Unix time of the last accepted SMART self-test metrics push.\n"
            "# TYPE smart_selftest_bridge_last_import_timestamp_seconds gauge\n"
            f"smart_selftest_bridge_last_import_timestamp_seconds {last_wall:.3f}\n"
        ).encode("utf-8")
        parts.append(footer)
        return b"".join(parts)


def make_handler(store: MetricsStore) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            sys.stderr.write(f"metrics-bridge: {format % args}\n")

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                body = b"ok\n"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/metrics":
                body = store.render()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/import":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if self.client_address[0] not in LOOPBACK_CLIENTS:
                self.send_error(HTTPStatus.FORBIDDEN, "imports are restricted to loopback")
                return
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else -1
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST, "invalid Content-Length")
                return
            if length <= 0:
                self.send_error(HTTPStatus.BAD_REQUEST, "empty payload")
                return
            if length > MAX_BODY_BYTES:
                self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload too large")
                return
            body = self.rfile.read(length)
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                self.send_error(HTTPStatus.BAD_REQUEST, "payload must be UTF-8")
                return
            if not text.strip():
                self.send_error(HTTPStatus.BAD_REQUEST, "blank payload")
                return
            store.update(body)
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()

    return Handler


def main() -> None:
    store = MetricsStore()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), make_handler(store))

    def shutdown_handler(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
