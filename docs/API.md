# HTTP API

Stdlib HTTP service (`python -m claimability.api`) for a lightweight GitHub-API scan and an
asynchronous full-screen job queue. No authentication in v1; intended for loopback deployment.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLAIMABILITY_HOST` | `0.0.0.0` | Bind address |
| `CLAIMABILITY_PORT` | `8000` | Bind port |
| `CLAIMABILITY_DB` | `/tmp/claimability-jobs.sqlite` | SQLite job database |
| `CLAIMABILITY_CACHE` | `/tmp/claimability-screen-cache` | Checkout cache directory for full screens (overridden by `CLAIMABILITY_SCREEN_CACHE`) |
| `GITHUB_TOKEN` | unset | Optional read-only token; raises batch cap from 5 to 50 and avoids anonymous rate limits |

Bodies and tokens are never logged. Errors are JSON `{"error": code, "detail": ...}` with
400/404/413/503.

## Routes

### `GET /health`

```sh
python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:38080/health').read().decode())"
```

```json
{"ok": true}
```

### `POST /scan`

Synchronous lightweight scan, GitHub API only (no clone). Body: `{"url": "..."}` with optional
`"exceptions": ["no_agent_guidance", ...]`. Batch form: `{"urls": ["...", "..."]}` (cap 50 with a
token, 5 without). Returns the response contract from the design spec: `band`
(`likely | borderline | reject | own_repo`), `fuzziness`, `near_fail`, `exceptions_applied`,
`signals`.

```sh
python - <<'PY'
import json, urllib.request
req = urllib.request.Request(
    "http://127.0.0.1:38080/scan",
    data=json.dumps({"url": "https://github.com/openbao/openbao"}).encode(),
    headers={"Content-Type": "application/json"},
)
print(urllib.request.urlopen(req).read().decode())
PY
```

Errors: `400 invalid_url` / `malformed_body` / `unknown_exception`, `404 github_error` for
missing or private repos, `503 rate_limited` with `reset_at`.

### `POST /screen`

Enqueues a full screen CLI run (timeout 300 s, concurrency 1). Returns `202`:

```sh
python - <<'PY'
import json, urllib.request
req = urllib.request.Request(
    "http://127.0.0.1:38080/screen",
    data=json.dumps({"url": "https://github.com/synergiator/claimability"}).encode(),
    headers={"Content-Type": "application/json"},
)
print(urllib.request.urlopen(req).read().decode())
PY
```

```json
{"id": "0f6c...", "status": "queued"}
```

A done job for the same URL within 24 h is reused (`id` of the finished job is returned).

### `GET /screen/{id}`

```sh
python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:38080/screen/0f6c...').read().decode())"
```

```json
{"id": "...", "url": "...", "status": "done", "queued_at": "...", "started_at": "...", "finished_at": "...", "result": { "...": "full CLI JSON report" }, "error": null}
```

`status` is one of `queued | running | done | failed`; `error` carries the failure reason.
Unknown ids return `404 not_found`.
