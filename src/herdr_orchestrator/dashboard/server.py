from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit

from herdr_orchestrator.dashboard.observer import HerdrObserver, SqliteObserver
from herdr_orchestrator.dashboard.projector import RuntimeProjector
from herdr_orchestrator.model import WorkflowConfig
from herdr_orchestrator.store import SCHEMA_VERSION

ASSET_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}
_ASSET_CACHE: dict[str, bytes] = {}
DEFAULT_SSE_CONNECTION_LIMIT = 16

_STATE_DB_REQUIRED_COLUMNS = {
    "schema_meta": frozenset({"version"}),
    "jobs": frozenset(
        {
            "id",
            "workflow",
            "title",
            "harness",
            "dedupe_key",
            "placement",
            "state",
            "attempts",
            "max_attempts",
            "available_at",
            "lease_until",
            "agent_name",
            "error_code",
            "execution_path",
            "herdr_workspace_id",
            "receipt_kind",
            "agent_settled",
            "task_verified",
            "error_summary",
            "correlation_id",
            "created_at",
            "updated_at",
        }
    ),
    "receipts": frozenset(
        {
            "id",
            "job_id",
            "attempt",
            "state",
            "agent_name",
            "agent_state",
            "member_reused",
            "pane_id",
            "error_code",
            "placement",
            "execution_path",
            "herdr_workspace_id",
            "agent_settled",
            "task_verified",
            "error_summary",
            "correlation_id",
            "observed_at",
        }
    ),
}


class SnapshotFeed:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._event_id = 0
        self._snapshot: dict[str, object] | None = None
        self._sse_frame_id = 0
        self._sse_frame_bytes: bytes | None = None
        self._snapshot_json_id = 0
        self._snapshot_json_bytes: bytes | None = None
        self._closed = False

    def publish(self, snapshot: dict[str, object]) -> int:
        with self._condition:
            if self._closed:
                return self._event_id
            self._event_id += 1
            self._snapshot = snapshot
            self._sse_frame_bytes = None
            self._snapshot_json_bytes = None
            self._condition.notify_all()
            return self._event_id

    def sse_frame(self, event_id: int, snapshot: dict[str, object]) -> bytes:
        with self._condition:
            if self._sse_frame_id == event_id and self._sse_frame_bytes is not None:
                return self._sse_frame_bytes
        payload = json.dumps(
            snapshot,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        frame = f"id: {event_id}\nevent: snapshot\ndata: ".encode() + payload + b"\n\n"
        with self._condition:
            if self._event_id == event_id:
                self._sse_frame_id = event_id
                self._sse_frame_bytes = frame
        return frame

    def snapshot_json(self, event_id: int, snapshot: dict[str, object]) -> bytes:
        with self._condition:
            if self._snapshot_json_id == event_id and self._snapshot_json_bytes is not None:
                return self._snapshot_json_bytes
        encoded = json.dumps(
            {"event_id": event_id, "snapshot": snapshot},
            ensure_ascii=False,
        ).encode()
        with self._condition:
            if self._event_id == event_id:
                self._snapshot_json_id = event_id
                self._snapshot_json_bytes = encoded
        return encoded

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()

    def is_closed(self) -> bool:
        with self._condition:
            return self._closed

    def current(self) -> tuple[int, dict[str, object] | None]:
        with self._condition:
            return self._event_id, self._snapshot

    def wait_after(
        self,
        event_id: int,
        *,
        timeout: float,
    ) -> tuple[int, dict[str, object] | None]:
        with self._condition:
            if self._closed:
                return self._event_id, None
            if self._snapshot is not None and event_id > self._event_id:
                return self._event_id, self._snapshot
            wait_id = min(event_id, self._event_id)
            self._condition.wait_for(
                lambda: self._closed or self._event_id > wait_id,
                timeout=timeout,
            )
            if self.is_closed():
                return self._event_id, None
            if self._event_id <= wait_id:
                return event_id, None
            return self._event_id, self._snapshot


class SseConnectionBudget:
    def __init__(self, maximum: int = DEFAULT_SSE_CONNECTION_LIMIT) -> None:
        if type(maximum) is not int or maximum < 1:
            raise ValueError("dashboard_sse_limit_invalid")
        self.maximum = maximum
        self._lock = threading.Lock()
        self._active = 0

    def acquire(self) -> bool:
        with self._lock:
            if self._active >= self.maximum:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._lock:
            if self._active:
                self._active -= 1


def _validate_state_db(path: Path) -> None:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("dashboard_state_db_invalid") from exc
    if not resolved.is_file():
        raise ValueError("dashboard_state_db_not_found: run just seed or just enqueue")

    try:
        with closing(
            sqlite3.connect(
                f"{resolved.as_uri()}?mode=ro",
                uri=True,
                timeout=5,
            )
        ) as connection:
            connection.row_factory = sqlite3.Row
            version_row = connection.execute("SELECT version FROM schema_meta LIMIT 1").fetchone()
            version = None if version_row is None else int(version_row["version"])
            columns_by_table = {
                table: {
                    str(row["name"])
                    for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                }
                for table in _STATE_DB_REQUIRED_COLUMNS
            }
    except (OSError, TypeError, ValueError, sqlite3.Error) as exc:
        raise ValueError("dashboard_state_db_incompatible") from exc

    if version != SCHEMA_VERSION or any(
        not required.issubset(columns_by_table.get(table, set()))
        for table, required in _STATE_DB_REQUIRED_COLUMNS.items()
    ):
        raise ValueError("dashboard_state_db_incompatible")


class DashboardMonitor:
    def __init__(
        self,
        snapshot: Callable[[], dict[str, object]],
        feed: SnapshotFeed,
        *,
        poll_seconds: float,
    ) -> None:
        self.snapshot = snapshot
        self.feed = feed
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="dashboard-monitor",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.poll_seconds + 2)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                snapshot = self.snapshot()
            except Exception as exc:
                snapshot = {
                    "schema_version": 1,
                    "generated_at": time.time(),
                    "source_health": {
                        "queue": "unavailable",
                        "herdr": "unknown",
                        "herdr_error": None,
                    },
                    "error": type(exc).__name__,
                }
            self.feed.publish(snapshot)
            self._stop.wait(self.poll_seconds)


class DashboardServer:
    def __init__(
        self,
        config: WorkflowConfig,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        poll_seconds: float = 2.0,
        projector: RuntimeProjector | None = None,
        max_sse_connections: int = DEFAULT_SSE_CONNECTION_LIMIT,
    ) -> None:
        if host not in {"127.0.0.1", "localhost"}:
            raise ValueError("dashboard_host_must_be_loopback")
        if not 0 <= port <= 65535:
            raise ValueError("dashboard_port_invalid")
        if not 0.25 <= poll_seconds <= 60:
            raise ValueError("dashboard_poll_seconds_invalid")
        _validate_state_db(config.state_db)
        self.config = config
        self.host = host
        self.port = port
        self.feed = SnapshotFeed()
        self.sse_budget = SseConnectionBudget(max_sse_connections)
        self.projector = projector or RuntimeProjector(
            config.name,
            SqliteObserver(config.state_db, config.name),
            HerdrObserver(config.workspace),
        )
        self.monitor = DashboardMonitor(
            self.projector.snapshot,
            self.feed,
            poll_seconds=poll_seconds,
        )
        handler = _handler(self.feed, self.sse_budget)
        try:
            self.httpd = ThreadingHTTPServer((host, port), handler)
        except OSError as exc:
            raise ValueError("dashboard_bind_failed") from exc
        self.httpd.daemon_threads = True
        self._state_lock = threading.Lock()
        self._state = "created"

    @property
    def address(self) -> tuple[str, int]:
        host, port = self.httpd.server_address[:2]
        return str(host), int(port)

    def serve_forever(self) -> None:
        with self._state_lock:
            if self._state != "created":
                return
            self._state = "serving"
        try:
            if self.feed.is_closed():
                return
            self.monitor.start()
            self.httpd.serve_forever(poll_interval=0.05)
        finally:
            self.feed.close()
            self.monitor.stop()
            self.httpd.server_close()
            with self._state_lock:
                self._state = "closed"

    def shutdown(self) -> None:
        with self._state_lock:
            if self._state == "closed":
                return
            serving = self._state == "serving"
            if not serving:
                self._state = "closed"
        self.feed.close()
        if serving:
            self.httpd.shutdown()
        else:
            self.httpd.server_close()


def _handler(
    feed: SnapshotFeed,
    sse_budget: SseConnectionBudget,
) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "HerdrDashboard/1"
        sys_version = ""

        def do_GET(self) -> None:
            if not self._host_allowed():
                self.send_error(HTTPStatus.MISDIRECTED_REQUEST)
                return
            path = urlparse(self.path).path
            if path == "/api/snapshot":
                self._snapshot()
                return
            if path == "/api/events":
                self._events()
                return
            if path == "/api/health":
                event_id, snapshot = feed.current()
                self._json(
                    {
                        "ok": snapshot is not None,
                        "event_id": event_id,
                    },
                    HTTPStatus.OK if snapshot is not None else HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
            asset = "index.html" if path == "/" else path.removeprefix("/assets/")
            if path == "/" or path.startswith("/assets/"):
                self._asset(asset)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _host_allowed(self) -> bool:
            raw_host = self.headers.get("Host")
            if not raw_host:
                return False
            try:
                parsed = urlsplit(f"//{raw_host}")
                request_port = parsed.port
            except ValueError:
                return False
            server_address = self.server.server_address
            if not isinstance(server_address, tuple) or len(server_address) < 2:
                return False
            server_port = int(server_address[1])
            return parsed.hostname in {"127.0.0.1", "localhost"} and (
                request_port is None or request_port == server_port
            )

        def _snapshot(self) -> None:
            event_id, snapshot = feed.current()
            if snapshot is None:
                self._json(
                    {"error": "snapshot_not_ready"},
                    HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
            self._json_bytes(feed.snapshot_json(event_id, snapshot), HTTPStatus.OK)

        def _events(self) -> None:
            if not sse_budget.acquire():
                self._json(
                    {"error": "dashboard_sse_limit"},
                    HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
            try:
                requested = self.headers.get("Last-Event-ID", "0")
                try:
                    event_id = max(0, int(requested))
                except ValueError:
                    event_id = 0
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.close_connection = True
                try:
                    while True:
                        next_id, snapshot = feed.wait_after(event_id, timeout=15)
                        if feed.is_closed():
                            return
                        if snapshot is None:
                            self.wfile.write(b": heartbeat\n\n")
                        else:
                            self.wfile.write(feed.sse_frame(next_id, snapshot))
                            event_id = next_id
                        self.wfile.flush()
                except OSError:
                    return
            finally:
                sse_budget.release()

        def _asset(self, name: str) -> None:
            if name not in {
                "index.html",
                "dashboard.css",
                "cytoscape.min.js",
                "topology.js",
                "topology-style.js",
                "dashboard-utils.js",
                "source-warning.js",
                "timeline-continuity.js",
                "dashboard-topology.js",
                "dashboard.js",
            }:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = _ASSET_CACHE.get(name)
            if data is None:
                asset = files("herdr_orchestrator.dashboard.static").joinpath(name)
                data = asset.read_bytes()
                _ASSET_CACHE[name] = data
            self.send_response(HTTPStatus.OK)
            self.send_header(
                "Content-Type",
                ASSET_TYPES.get(Path(name).suffix, "application/octet-stream"),
            )
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; connect-src 'self'; "
                "style-src 'self'; script-src 'self'; img-src 'self' data:; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, payload: object, status: HTTPStatus) -> None:
            self._json_bytes(json.dumps(payload, ensure_ascii=False).encode(), status)

        def _json_bytes(self, data: bytes, status: HTTPStatus) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

    return DashboardHandler
