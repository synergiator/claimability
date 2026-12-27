"""SQLite-backed asynchronous full-screen job queue.

A job runs the existing CLI (``python -m claimability <url> --no-index --cache ...``)
in a subprocess so a hung or crashing screen can be killed on timeout and cannot
take the HTTP worker down. Results are persisted as JSON in a small SQLite table.
"""
from __future__ import annotations

import json
import os
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone

# Full screens of very large repositories need a shallow clone that can take
# several minutes before the (fast) static assessment starts. Keep the job
# timeout configurable and above the clone timeout (CLAIMABILITY_CLONE_TIMEOUT,
# default 900s) so a slow clone is not misreported as a hung screen.
SCREEN_TIMEOUT = int(os.environ.get("CLAIMABILITY_SCREEN_TIMEOUT", "1200"))
REUSE_TTL = timedelta(hours=24)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_cache_dir() -> str:
    return (
        os.environ.get("CLAIMABILITY_SCREEN_CACHE")
        or os.environ.get("CLAIMABILITY_CACHE")
        or os.path.join(tempfile.gettempdir(), "claimability-screen-cache")
    )


def run_screen(url: str, cache_dir: str | None = None, timeout: int = SCREEN_TIMEOUT) -> dict:
    """Run the full screen CLI for ``url`` and return its parsed JSON report."""
    cmd = [
        sys.executable, "-m", "claimability", url,
        "--no-index", "--cache", cache_dir or default_cache_dir(),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, env=os.environ.copy(),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("screen timed out after %ss" % timeout) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError("screen exited %s: %s" % (proc.returncode, detail[-500:]))
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("screen returned invalid JSON: %s" % exc) from exc


class ScreenQueue:
    """Thread-safe job queue with one worker thread per configured worker."""

    def __init__(
        self,
        db_path: str,
        runner=run_screen,
        workers: int = 1,
        cache_dir: str | None = None,
        reuse_ttl: timedelta = REUSE_TTL,
    ):
        self.db_path = db_path
        self.runner = runner or run_screen
        self.workers = max(1, int(workers))
        self.cache_dir = cache_dir or default_cache_dir()
        self.reuse_ttl = reuse_ttl
        self._lock = threading.Lock()
        self._pending: "queue.Queue[str | None]" = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._started = False
        self._stop_event = threading.Event()
        self._init_db()

    # -- storage -----------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        os.makedirs(parent, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        url TEXT NOT NULL,
                        status TEXT NOT NULL,
                        queued_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT,
                        result TEXT,
                        error TEXT
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS jobs_url_status ON jobs(url, status)"
                )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return {
            "id": row["id"],
            "url": row["url"],
            "status": row["status"],
            "queued_at": row["queued_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "result": json.loads(row["result"]) if row["result"] is not None else None,
            "error": row["error"],
        }

    def _reusable(self, url: str) -> str | None:
        cutoff = datetime.now(timezone.utc) - self.reuse_ttl
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT id, finished_at FROM jobs WHERE url=? AND status='done' "
                    "ORDER BY finished_at DESC",
                    (url,),
                ).fetchall()
            finally:
                conn.close()
        for row in rows:
            try:
                finished = datetime.fromisoformat(row["finished_at"])
            except (TypeError, ValueError):
                continue
            if finished.tzinfo is None:
                finished = finished.replace(tzinfo=timezone.utc)
            if finished >= cutoff:
                return row["id"]
        return None

    # -- public API --------------------------------------------------------
    def enqueue(self, url: str) -> str:
        existing = self._reusable(url)
        if existing is not None:
            return existing
        job_id = uuid.uuid4().hex
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO jobs(id, url, status, queued_at) VALUES(?, ?, 'queued', ?)",
                    (job_id, url, _now()),
                )
                conn.commit()
            finally:
                conn.close()
        if self._started:
            self._pending.put(job_id)
        return job_id

    def status(self, job_id: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            finally:
                conn.close()
        return self._row_to_dict(row)

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT id FROM jobs WHERE status='queued' ORDER BY queued_at"
                ).fetchall()
            finally:
                conn.close()
            for row in rows:
                self._pending.put(row["id"])
            for index in range(self.workers):
                thread = threading.Thread(
                    target=self._worker_loop,
                    name="claimability-screen-%d" % index,
                    daemon=True,
                )
                thread.start()
                self._threads.append(thread)

    def stop(self, timeout: float = 10.0) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
            self._stop_event.set()
            threads = list(self._threads)
            self._threads.clear()
        for _ in threads:
            self._pending.put(None)
        for thread in threads:
            thread.join(timeout)

    # -- worker ------------------------------------------------------------
    def _update(self, job_id: str, **fields) -> None:
        if not fields:
            return
        columns = ", ".join("%s=?" % key for key in fields)
        values = list(fields.values()) + [job_id]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("UPDATE jobs SET %s WHERE id=?" % columns, values)
                conn.commit()
            finally:
                conn.close()

    def _worker_loop(self) -> None:
        while True:
            job_id = self._pending.get()
            if job_id is None:
                return
            job = self.status(job_id)
            if job is None or job["status"] != "queued":
                continue
            self._update(job_id, status="running", started_at=_now())
            try:
                if self.runner is run_screen:
                    result = run_screen(job["url"], cache_dir=self.cache_dir)
                else:
                    result = self.runner(job["url"])
                payload = json.dumps(result, default=str)
                self._update(
                    job_id, status="done", result=payload,
                    finished_at=_now(), error=None,
                )
            except TimeoutError as exc:
                self._update(
                    job_id, status="failed", error=str(exc) or "screen timed out",
                    finished_at=_now(),
                )
            except Exception as exc:  # noqa: BLE001 - failures are recorded on the job
                self._update(
                    job_id, status="failed",
                    error="%s: %s" % (type(exc).__name__, exc) if str(exc) else type(exc).__name__,
                    finished_at=_now(),
                )
