"""HTTP server for the Mobile-to-Cloud bridge.

Read-only diagnostics only: no checkout, no eligibility bypass, and
no credential, token, cookie, or card handling. Stored reports are
redacted (see :mod:`bridge.store`). Configuration comes from
environment variables only: ``EPLUS_BRIDGE_TOKEN``,
``EPLUS_BRIDGE_HOST``, ``EPLUS_BRIDGE_PORT``, ``EPLUS_BRIDGE_DB``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import dashboard as dashboard_module
from . import store as store_module

__all__ = ["main", "run"]

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8765
_DEFAULT_DB = "bridge.db"


def _env_host() -> str:
    return os.environ.get("EPLUS_BRIDGE_HOST") or _DEFAULT_HOST


def _env_port() -> int:
    try:
        return int(os.environ.get("EPLUS_BRIDGE_PORT") or _DEFAULT_PORT)
    except ValueError:
        return _DEFAULT_PORT


def _env_db() -> str:
    return os.environ.get("EPLUS_BRIDGE_DB") or _DEFAULT_DB


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


class _Handler(BaseHTTPRequestHandler):
    """Serve the dashboard and the diagnostics JSON API."""

    db_path = _DEFAULT_DB
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        # Log only the request line; never log headers or bodies.
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    def _send_json(self, status: int, payload: dict | list) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _open_db(self):
        return store_module.init_db(self.db_path)

    def _check_token(self) -> bool:
        expected = os.environ.get("EPLUS_BRIDGE_TOKEN")
        if not expected:
            return True
        return self.headers.get("Authorization") == f"Bearer {expected}"

    def _parse_limit(self, query: dict) -> int:
        raw = query.get("limit", [None])[0]
        try:
            limit = int(raw) if raw is not None else 50
        except (TypeError, ValueError):
            return 50
        return max(1, min(limit, 200))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            conn = self._open_db()
            try:
                reports = store_module.list_reports(conn)
            finally:
                conn.close()
            self._send_html(200, dashboard_module.render_dashboard(reports))
            return
        if path == "/api/v1/status":
            conn = self._open_db()
            try:
                row = conn.execute("SELECT COUNT(*) FROM reports").fetchone()
                count = int(row[0]) if row else 0
            finally:
                conn.close()
            payload = {"service": "eplus-bridge", "status": "ok", "reports": count}
            self._send_json(200, payload)
            return
        if path == "/api/v1/diagnostics":
            query = parse_qs(parsed.query)
            conn = self._open_db()
            try:
                reports = store_module.list_reports(conn, self._parse_limit(query))
            finally:
                conn.close()
            self._send_json(200, reports)
            return
        if path.startswith("/api/v1/diagnostics/"):
            suffix = path[len("/api/v1/diagnostics/"):]
            if "/" in suffix or not suffix:
                self._send_json(404, {"error": "not found"})
                return
            try:
                report_id = int(suffix)
            except ValueError:
                self._send_json(404, {"error": "not found"})
                return
            conn = self._open_db()
            try:
                report = store_module.get_report(conn, report_id)
            finally:
                conn.close()
            if report is None:
                self._send_json(404, {"error": "not found"})
                return
            self._send_json(200, report)
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/api/v1/diagnostics":
            self._send_json(404, {"error": "not found"})
            return
        if not self._check_token():
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"error": "invalid content length"})
            return
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"error": "invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return
        conn = self._open_db()
        try:
            report_id = store_module.insert_report(conn, payload)
        finally:
            conn.close()
        self._send_json(201, {"id": report_id})


def run(host: str, port: int, db_path: str) -> None:
    """Start the bridge server and serve until interrupted."""
    if not _is_loopback(host):
        print(
            "Warning: bridge is bound to a non-loopback address "
            f"({host}); restrict access to trusted networks only.",
            file=sys.stderr,
        )
    conn = store_module.init_db(db_path)
    conn.close()
    handler = type("BoundHandler", (_Handler,), {"db_path": db_path})
    server = ThreadingHTTPServer((host, port), handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> int:
    """Parse arguments (defaults from the environment) and run."""
    parser = argparse.ArgumentParser(description="ePlus bridge server")
    parser.add_argument("--host", default=_env_host())
    parser.add_argument("--port", type=int, default=_env_port())
    parser.add_argument("--db", default=_env_db())
    args = parser.parse_args()
    run(args.host, args.port, args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
