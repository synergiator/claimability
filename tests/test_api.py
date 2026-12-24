import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import datetime, timezone

from claimability.api import create_server
from claimability.jobs import ScreenQueue
from claimability.scan import GitHubError, RateLimitError

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


def _pr(login="alice", assoc="CONTRIBUTOR", merged_at="2026-12-20T12:00:00Z",
        created_at="2026-12-15T12:00:00Z", number=1):
    return {
        "number": number,
        "html_url": f"https://github.com/o/r/pull/{number}",
        "author_association": assoc,
        "user": {"login": login, "type": "User"},
        "merged_at": merged_at,
        "created_at": created_at,
    }


class FakeGitHub:
    def __init__(self, routes=None, tokens=None):
        self.routes = routes or {}
        self.tokens = tokens if tokens is not None else []
        self.calls = []

    def __call__(self, path, token=None):
        self.calls.append(path)
        if token is not None:
            self.tokens.append(token)
        for prefix in sorted(self.routes, key=len, reverse=True):
            value = self.routes[prefix]
            if path == prefix or path.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value, {"x-ratelimit-remaining": "59"}
        raise GitHubError(404, "not found: " + path)


def _routes():
    return {
        "/repos/o/r": {
            "name": "r", "full_name": "o/r", "license": {"spdx_id": "MIT"},
            "has_issues": True, "archived": False,
            "pushed_at": "2026-12-20T10:00:00Z",
        },
        "/repos/o/r/contents/AGENTS.md": {"name": "AGENTS.md", "type": "file"},
        "/repos/o/r/contents/CONTRIBUTING.md": {"name": "CONTRIBUTING.md", "type": "file"},
        "/repos/o/r/pulls": [_pr()],
        "/repos/o/r/issues": [],
        "/repos/o/r/releases": [{"published_at": "2026-11-24T12:00:00Z"}],
    }


class APITestCase(unittest.TestCase):
    scan_fn = None
    github_get = None
    use_env_token = False
    token = None

    def setUp(self):
        env_patch = mock.patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        os.environ.pop("GITHUB_TOKEN", None)
        if self.use_env_token:
            os.environ["GITHUB_TOKEN"] = "env-token"
        self.addCleanup(env_patch.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "jobs.sqlite")
        self.queue = ScreenQueue(self.db_path, runner=lambda url: {"url": url, "report": "ok"})
        self.httpd, self.server_queue = create_server(
            "127.0.0.1", 0, queue=self.queue,
            scan_fn=self.scan_fn, github_get=self.github_get, token=self.token,
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.queue.stop()
        self.thread.join(5)
        self._tmp.cleanup()

    def request(self, method, path, body=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        data = None
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        try:
            parsed = json.loads(payload)
        except ValueError:
            parsed = payload
        return resp.status, parsed


class HealthTests(APITestCase):
    def test_health_ok_without_auth(self):
        status, body = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})


class EnvTokenTests(APITestCase):
    use_env_token = True

    def setUp(self):
        self.github_get = FakeGitHub(_routes())
        super().setUp()

    def test_token_read_from_env_at_request_time(self):
        status, body = self.request("POST", "/scan", {"url": "https://github.com/o/r"})
        self.assertEqual(status, 200)
        self.assertTrue(self.github_get.tokens)
        self.assertEqual(set(self.github_get.tokens), {"env-token"})
        os.environ["GITHUB_TOKEN"] = "rotated"
        status, body = self.request("POST", "/scan", {"url": "https://github.com/o/r"})
        self.assertEqual(status, 200)
        self.assertEqual(self.github_get.tokens[-1], "rotated")


class ScanTests(APITestCase):
    github_get = FakeGitHub(_routes())
    token = "secret-token"

    def test_scan_single_uses_fake_github_get(self):
        status, body = self.request("POST", "/scan", {"url": "https://github.com/o/r"})
        self.assertEqual(status, 200)
        self.assertIn(body["band"], ("likely", "borderline", "reject", "own_repo"))
        self.assertEqual(body["url"], "https://github.com/o/r")
        self.assertIn("fuzziness", body)
        self.assertIn("near_fail", body)
        self.assertIn("secret-token", self.github_get.tokens)

    def test_unknown_exception_codes_400(self):
        status, body = self.request(
            "POST", "/scan",
            {"url": "https://github.com/o/r", "exceptions": ["bogus_code"]},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "unknown_exception")

    def test_malformed_url_400(self):
        status, body = self.request("POST", "/scan", {"url": "https://gitlab.com/o/r"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_url")

    def test_malformed_json_400(self):
        status, body = self.request("POST", "/scan", raw=b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "malformed_json")

    def test_missing_url_and_urls_400(self):
        status, body = self.request("POST", "/scan", {})
        self.assertEqual(status, 400)

    def test_body_too_large(self):
        big = json.dumps({"url": "https://github.com/o/r", "pad": "x" * (1024 * 1024 + 100)}).encode()
        status, body = self.request("POST", "/scan", raw=big)
        self.assertIn(status, (400, 413))
        self.assertIn("error", body)


class ScanEmptyTokenTests(APITestCase):
    github_get = FakeGitHub(_routes())

    def test_batch_without_token_capped_at_5(self):
        urls = ["https://github.com/o/r"] * 6
        status, body = self.request("POST", "/scan", {"urls": urls})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "batch_too_large")

    def test_small_batch_without_token_has_warning(self):
        status, body = self.request(
            "POST", "/scan", {"urls": ["https://github.com/o/r", "https://github.com/o/r"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(body["results"]), 2)
        self.assertIn("warning", body)

    def test_batch_per_item_error(self):
        status, body = self.request(
            "POST", "/scan",
            {"urls": ["https://gitlab.com/o/r", "https://github.com/o/r"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(body["results"]), 2)
        self.assertIn("error", body["results"][0])
        self.assertIn("band", body["results"][1])


class BatchTokenTests(APITestCase):
    github_get = FakeGitHub(_routes())
    token = "tok"

    def test_batch_with_token_allows_more_than_5(self):
        status, body = self.request("POST", "/scan", {"urls": ["https://github.com/o/r"] * 6})
        self.assertEqual(status, 200)
        self.assertEqual(len(body["results"]), 6)
        self.assertNotIn("warning", body)

    def test_batch_with_token_capped_at_50(self):
        status, body = self.request("POST", "/scan", {"urls": ["https://github.com/o/r"] * 51})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "batch_too_large")


class RateLimitTests(APITestCase):
    github_get = FakeGitHub({"/repos/o/r": RateLimitError(1790000000)})
    token = "tok"

    def test_rate_limit_before_work_is_503(self):
        status, body = self.request("POST", "/scan", {"url": "https://github.com/o/r"})
        self.assertEqual(status, 503)
        self.assertEqual(body["error"], "rate_limited")
        self.assertEqual(body["reset_at"], 1790000000)

    def test_batch_rate_limit_mid_batch_returns_partial(self):
        routes = _routes()

        class GH:
            def __call__(self, path, token=None):
                if path.startswith("/repos/fail"):
                    raise RateLimitError(1790000000)
                return FakeGitHub(routes)(path, token)

        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)
        self.httpd, _ = create_server(
            "127.0.0.1", 0, queue=self.queue,
            github_get=GH(), token=None,
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        status, body = self.request(
            "POST", "/scan",
            {"urls": ["https://github.com/o/r", "https://github.com/fail/x"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(body["results"]), 2)
        self.assertIn("band", body["results"][0])
        self.assertIn("error", body["results"][1])


class ScreenTests(APITestCase):
    def test_enqueue_and_status_done(self):
        self.queue.start()
        status, body = self.request("POST", "/screen", {"url": "https://github.com/o/r"})
        self.assertEqual(status, 202)
        self.assertIn("id", body)
        self.assertIn(body["status"], ("queued", "done"))
        job_id = body["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status, job = self.request("GET", "/screen/" + job_id)
            if job.get("status") == "done":
                break
            time.sleep(0.01)
        self.assertEqual(status, 200)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"], {"url": "https://github.com/o/r", "report": "ok"})

    def test_unknown_screen_id_404(self):
        status, body = self.request("GET", "/screen/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not_found")

    def test_screen_malformed_url_400(self):
        status, body = self.request("POST", "/screen", {"url": "not-a-url"})
        self.assertEqual(status, 400)

    def test_unknown_route_404(self):
        status, body = self.request("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertIn("error", body)


if __name__ == "__main__":
    unittest.main()
