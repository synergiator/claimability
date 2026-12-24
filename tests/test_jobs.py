import json
import os
import tempfile
import threading
import time
import unittest

from claimability.jobs import ScreenQueue


def _wait(queue, job_id, statuses=("done", "failed"), timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = queue.status(job_id)
        if job and job["status"] in statuses:
            return job
        time.sleep(0.01)
    raise AssertionError("job did not reach %s in time: %r" % (statuses, queue.status(job_id)))


class ScreenQueueTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "jobs.sqlite3")

    def tearDown(self):
        self._tmp.cleanup()

    def test_unknown_id_returns_none(self):
        queue = ScreenQueue(self.db_path)
        self.assertIsNone(queue.status("does-not-exist"))

    def test_transitions_queued_running_done(self):
        started = threading.Event()
        release = threading.Event()

        def runner(url):
            started.set()
            release.wait(5)
            return {"url": url, "status": "ok"}

        queue = ScreenQueue(self.db_path, runner=runner)
        job_id = queue.enqueue("https://github.com/openbao/openbao")
        self.assertEqual(queue.status(job_id)["status"], "queued")
        queue.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual(queue.status(job_id)["status"], "running")
            release.set()
            job = _wait(queue, job_id)
        finally:
            queue.stop()
        self.assertEqual(job["id"], job_id)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"], {"url": "https://github.com/openbao/openbao", "status": "ok"})
        self.assertIsNone(job["error"])
        self.assertIsNotNone(job["queued_at"])
        self.assertIsNotNone(job["started_at"])
        self.assertIsNotNone(job["finished_at"])

    def test_failure_recorded(self):
        def runner(url):
            raise RuntimeError("clone failed")

        queue = ScreenQueue(self.db_path, runner=runner)
        job_id = queue.enqueue("https://github.com/o/r")
        queue.start()
        try:
            job = _wait(queue, job_id)
        finally:
            queue.stop()
        self.assertEqual(job["status"], "failed")
        self.assertIn("clone failed", job["error"])
        self.assertIsNone(job["result"])
        self.assertIsNotNone(job["finished_at"])

    def test_timeout_recorded(self):
        def runner(url):
            raise TimeoutError("screen timed out after 300s")

        queue = ScreenQueue(self.db_path, runner=runner)
        job_id = queue.enqueue("https://github.com/o/r-timeout")
        queue.start()
        try:
            job = _wait(queue, job_id)
        finally:
            queue.stop()
        self.assertEqual(job["status"], "failed")
        self.assertIn("timed out", job["error"])

    def test_reuse_done_within_24h(self):
        calls = []

        def runner(url):
            calls.append(url)
            return {"url": url}

        queue = ScreenQueue(self.db_path, runner=runner)
        first = queue.enqueue("https://github.com/o/r")
        queue.start()
        try:
            done = _wait(queue, first)
            again = queue.enqueue("https://github.com/o/r")
        finally:
            queue.stop()
        self.assertEqual(done["status"], "done")
        self.assertEqual(again, first)
        self.assertEqual(len(calls), 1)
        # second enqueue for the same URL returns a status view too
        self.assertEqual(queue.status(again)["status"], "done")

    def test_expired_reuse_creates_new_job(self):
        queue = ScreenQueue(self.db_path, runner=lambda url: {"url": url})
        job_id = queue.enqueue("https://github.com/o/r")
        queue.start()
        try:
            _wait(queue, job_id)
        finally:
            queue.stop()
        old = "2000-01-01T00:00:00+00:00"
        conn = queue._connect()
        try:
            conn.execute("UPDATE jobs SET finished_at=? WHERE id=?", (old, job_id))
            conn.commit()
        finally:
            conn.close()
        new_id = queue.enqueue("https://github.com/o/r")
        self.assertNotEqual(new_id, job_id)
        self.assertEqual(queue.status(new_id)["status"], "queued")

    def test_failed_job_is_not_reused(self):
        calls = []

        def runner(url):
            calls.append(url)
            raise RuntimeError("boom")

        queue = ScreenQueue(self.db_path, runner=runner)
        first = queue.enqueue("https://github.com/o/r")
        queue.start()
        try:
            _wait(queue, first)
            second = queue.enqueue("https://github.com/o/r")
        finally:
            queue.stop()
        self.assertNotEqual(second, first)
        self.assertGreaterEqual(len(calls), 1)

    def test_concurrent_enqueue_and_multiple_workers(self):
        seen = []
        lock = threading.Lock()
        gate = threading.Barrier(2, timeout=5)

        def runner(url):
            gate.wait()
            with lock:
                seen.append(url)
            return {"url": url}

        queue = ScreenQueue(self.db_path, runner=runner, workers=2)
        ids = [queue.enqueue("https://github.com/o/r%d" % i) for i in range(2)]
        queue.start()
        try:
            jobs = [_wait(queue, i) for i in ids]
        finally:
            queue.stop()
        self.assertTrue(all(j["status"] == "done" for j in jobs))
        self.assertEqual(sorted(seen), ["https://github.com/o/r0", "https://github.com/o/r1"])

    def test_result_persisted_as_json(self):
        queue = ScreenQueue(self.db_path, runner=lambda url: {"nested": [1, 2], "url": url})
        job_id = queue.enqueue("https://github.com/o/r")
        queue.start()
        try:
            _wait(queue, job_id)
        finally:
            queue.stop()
        conn = queue._connect()
        try:
            raw = conn.execute("SELECT result FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(json.loads(raw), {"nested": [1, 2], "url": "https://github.com/o/r"})


if __name__ == "__main__":
    unittest.main()
