"""Stdlib HTTP API for lightweight scan and asynchronous full-screen jobs.

Routes:
  GET  /health          -> 200 {"ok": true}
  POST /scan            -> 200 single scan result or {"results": [...], "warning"?}
  POST /screen          -> 202 {"id": ..., "status": "queued"|"done"}
  GET  /screen/{id}     -> 200 job status dict or 404

Errors are JSON {"error": code, "detail": ...} with 400/404/413/503.
No auth in v1 (loopback stage only). Bodies and tokens are never logged.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .jobs import ScreenQueue
from .scan import (
    REASON_CODES,
    GitHubError,
    RateLimitError,
    github_get as default_github_get,
    parse_repo_url,
    scan_repo,
)

MAX_BODY_BYTES = 1024 * 1024
BATCH_CAP_WITH_TOKEN = 50
BATCH_CAP_WITHOUT_TOKEN = 5
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8000
DEFAULT_DB = "/tmp/claimability-jobs.sqlite"


def _default_scan(url, github_get=default_github_get, *, token=None, exceptions=()):
    return scan_repo(
        url, github_get=github_get, token=token, exceptions=exceptions,
        now=lambda: datetime.now(timezone.utc),
    )


class _Handler(BaseHTTPRequestHandler):
    server_version = "claimability-api/1"

    # -- logging -----------------------------------------------------------
    def log_message(self, fmt, *args):  # noqa: N802 - stdlib hook
        # Emit method/path/status only; never headers, bodies or tokens.
        status = getattr(self, "_last_status", None)
        sys.stderr.write(
            "%s %s %s\n" % (self.command, self.path, status if status is not None else "-")
        )

    # -- response helpers --------------------------------------------------
    def _error(self, status, code, detail=None, **extra):
        payload = {"error": code, "detail": detail if detail is not None else code}
        payload.update(extra)
        self._send_json(status, payload)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error(400, "invalid_content_length", "Content-Length must be an integer")
            return None
        if length < 0:
            self._error(400, "invalid_content_length", "Content-Length must be non-negative")
            return None
        if length > MAX_BODY_BYTES:
            self._drain(length)
            self._error(413, "body_too_large", "request body exceeds %d bytes" % MAX_BODY_BYTES)
            return None
        raw = self.rfile.read(length) if length else b""
        if not raw:
            self._error(400, "malformed_json", "request body is empty")
            return None
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            self._error(400, "malformed_json", str(exc))
            return None
        if not isinstance(body, dict):
            self._error(400, "malformed_body", "request body must be a JSON object")
            return None
        return body

    def _drain(self, length, cap=16 * 1024 * 1024):
        """Discard an oversized request body so the client sees the response."""
        remaining = min(int(length), cap)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _send_json(self, status, payload):
        self._last_status = status
        data = json.dumps(payload, default=str).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- routing -----------------------------------------------------------
    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(200, {"ok": True})
            return
        if path.startswith("/screen/"):
            job_id = path[len("/screen/"):]
            if not job_id or "/" in job_id:
                self._error(404, "not_found", "unknown screen job")
                return
            job = self.server.queue.status(job_id)
            if job is None:
                self._error(404, "not_found", "unknown screen job")
                return
            self._send_json(200, job)
            return
        self._error(404, "not_found", "no such route")

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/scan":
            body = self._read_json()
            if body is None:
                return
            self._handle_scan(body)
            return
        if path == "/screen":
            body = self._read_json()
            if body is None:
                return
            self._handle_screen(body)
            return
        self._error(404, "not_found", "no such route")

    # -- handlers ----------------------------------------------------------
    def _token(self):
        if self.server.fixed_token is not None:
            return self.server.fixed_token or None
        return os.environ.get(self.server.token_env) or None

    def _validate_url(self, url):
        try:
            parse_repo_url(url)
        except ValueError as exc:
            self._error(400, "invalid_url", str(exc))
            return False
        return True

    def _validate_exceptions(self, body):
        exceptions = body.get("exceptions", [])
        if exceptions is None:
            return []
        if not isinstance(exceptions, list) or not all(isinstance(x, str) for x in exceptions):
            self._error(400, "invalid_exceptions", "exceptions must be a list of reason codes")
            return None
        unknown = [c for c in exceptions if c not in REASON_CODES]
        if unknown:
            self._error(
                400, "unknown_exception",
                "unknown exception reason code(s): " + ", ".join(unknown),
            )
            return None
        return exceptions

    def _scan_one(self, url, exceptions, token):
        return self.server.scan_fn(
            url, github_get=self.server.github_get, token=token, exceptions=exceptions
        )

    def _handle_scan(self, body):
        exceptions = self._validate_exceptions(body)
        if exceptions is None:
            return
        token = self._token()

        if "urls" in body:
            urls = body.get("urls")
            if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
                self._error(400, "malformed_body", "urls must be a list of URL strings")
                return
            if not urls:
                self._error(400, "malformed_body", "urls must not be empty")
                return
            cap = BATCH_CAP_WITH_TOKEN if token else BATCH_CAP_WITHOUT_TOKEN
            if len(urls) > cap:
                self._error(
                    400, "batch_too_large",
                    "batch of %d exceeds cap %d%s" % (
                        len(urls), cap, "" if token else " (no GITHUB_TOKEN)"),
                )
                return
            results = []
            for url in urls:
                try:
                    results.append(self._scan_one(url, exceptions, token))
                except ValueError as exc:
                    results.append({"url": url, "error": "invalid_url", "detail": str(exc)})
                except RateLimitError as exc:
                    results.append({
                        "url": url, "error": "rate_limited",
                        "reset_at": getattr(exc, "reset_at", None),
                        "detail": str(exc),
                    })
                except GitHubError as exc:
                    results.append({"url": url, "error": "github_error", "detail": str(exc)})
            payload = {"results": results}
            if not token:
                payload["warning"] = (
                    "GITHUB_TOKEN is not set; batch capped at %d" % BATCH_CAP_WITHOUT_TOKEN
                )
            self._send_json(200, payload)
            return

        if "url" not in body:
            self._error(400, "malformed_body", "body must include 'url' or 'urls'")
            return
        url = body.get("url")
        if not self._validate_url(url):
            return
        try:
            result = self._scan_one(url, exceptions, token)
        except ValueError as exc:
            self._error(400, "invalid_url", str(exc))
            return
        except RateLimitError as exc:
            self._error(
                503, "rate_limited", str(exc), reset_at=getattr(exc, "reset_at", None)
            )
            return
        except GitHubError as exc:
            status = 404 if getattr(exc, "status", 0) in (404, 410) else 502
            self._error(status, "github_error", str(exc))
            return
        self._send_json(200, result)

    def _handle_screen(self, body):
        url = body.get("url")
        if not self._validate_url(url):
            return
        job_id = self.server.queue.enqueue(url)
        job = self.server.queue.status(job_id)
        status = job["status"] if job else "queued"
        self._send_json(202, {"id": job_id, "status": status})


def create_server(
    host="127.0.0.1",
    port=0,
    queue=None,
    scan_fn=None,
    github_get=None,
    token=None,
):
    """Create a (ThreadingHTTPServer, ScreenQueue) pair for tests or main()."""
    if queue is None:
        queue = ScreenQueue(os.environ.get("CLAIMABILITY_DB", DEFAULT_DB))
    httpd = ThreadingHTTPServer((host, port), _Handler)
    httpd.queue = queue
    httpd.scan_fn = scan_fn or _default_scan
    httpd.github_get = github_get or default_github_get
    httpd.fixed_token = token
    httpd.token_env = "GITHUB_TOKEN"
    httpd.daemon_threads = True
    return httpd, queue


def main(argv=None):
    host = os.environ.get("CLAIMABILITY_HOST", DEFAULT_HOST)
    port = int(os.environ.get("CLAIMABILITY_PORT", str(DEFAULT_PORT)))
    db_path = os.environ.get("CLAIMABILITY_DB", DEFAULT_DB)
    queue = ScreenQueue(db_path)
    queue.start()
    httpd, _ = create_server(host, port, queue=queue)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        queue.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
