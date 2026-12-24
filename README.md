# Synergiator Claimability Agent v0.6
A Python 3.12, standard-library-first repository screening scaffold. It estimates the feasibility of sustained, verifiable upstream engineering contributions using 50 weighted criteria (1,000 points). Default screening consumes no LLM tokens.

## Quick start
Run from the extracted directory with Python and Git installed:
```sh
python -m claimability https://github.com/apache/cloudstack.git --no-index
python -m claimability /path/to/checkout --offline --no-index
python -m unittest discover -s tests
python -m claimability.benchmark
```
For optional persistent metadata caching, add `--metadata-cache metadata.sqlite --cache-ttl 3600`. Cache only successful metadata collections; keep the database private. GitHub token is optional. Cached checkouts are reused, not automatically refreshed.

## Semantic qualification
Configure `GREPAI_ADAPTER` to a trusted executable implementing the protocol in docs/PROVIDERS.md. Set `OPENAI_API_KEY` and `OPENAI_MODEL` for the default inference adapter.
```sh
python -m claimability https://github.com/apache/cloudstack.git --semantic --budget 4000 --max-calls 3
```
Indexing is enabled by default, but an absent adapter is reported rather than silently replaced. Semantic calls are opt-in. Budget is a conservative byte-based reservation, not exact provider token accounting. Search costs are provisional per-criterion estimates, not measured dynamic prices.

## Interpret results
`score` is conservative quality-adjusted evidence credit / 1000. `verified_score` is strictly verified outcome credit; `estimated_score` is observed-weight extrapolation and may be misleading on sparse evidence. `lower`/`upper` are policy bounds, `coverage` is observed weight fraction, and `confidence` is quality-weighted coverage. Rejected repositories must be excluded from eligible rankings. Unknown gates prevent automatic qualification. See docs/SCORING.md.

## HTTP API
Run `python -m claimability.api` (or build the included `Dockerfile`) to serve:
- `GET /health` — liveness `{"ok": true}`.
- `POST /scan` — synchronous lightweight GitHub-API scan for `{"url": "..."}` or batch `{"urls": [...]}`. The `contributing` signal also classifies any explicit AI-contribution policy in CONTRIBUTING (`prohibited | permitted | not_mentioned | unclear` with quoted evidence); an explicit prohibition raises the waivable `ai_contributions_prohibited` near-fail.
- `POST /screen` — enqueue a full screen CLI run; returns `{"id": ..., "status": "queued"}`.
- `GET /screen/{id}` — job status (`queued|running|done|failed`) and report when done.

Environment: `CLAIMABILITY_HOST`, `CLAIMABILITY_PORT`, `CLAIMABILITY_DB`, `CLAIMABILITY_CACHE`,
optional `GITHUB_TOKEN`. See `docs/API.md` for request/response examples and error codes.

## Architecture and handoff
- `engine.py`: deterministic proxies and aggregation; `config/criteria.json`: approved rubric.
- `providers.py`: source, grepai and OpenAI interfaces; `metadata.py`: bounded GitHub collector; `cache.py`: optional SQLite metadata cache.
- `adaptive.py`: bounded semantic acquisition; `benchmark.py`: synthetic and optional live controls.
- `AGENTS.md`: coding-agent operating contract; `docs/PROVIDERS.md`: integration guide; `docs/SCORING.md`: methodology and calibration plan.

## Limitations
17 deterministic and eight semantic criteria supported, with overlap. No verified outcome collector, positive qualification gate implementation, actual grepai integration test, or empirical calibration yet. GitHub samples are bounded and potentially biased; file presence is not proof of capability. No persistent semantic evidence cache or automatic checkout refresh. Live benchmarks require network access. The v0.5 score is intentionally not comparable to the old midpoint score.

## v0.6 operational integration
Set `SYNERGIATOR_SOURCE_ADAPTER` to a trusted executable accepting JSON `{ "url": "https://..." }` and returning `{ "path": "/local/checkout" }`. Python source plugins still override this default. `--refresh` fast-forwards cached Git checkouts only; external providers manage their own freshness. Reports record HEAD and dirty status; dirty evidence is explicitly not commit-pinned. Offline CLI requires a local checkout and disables indexing. Issue triage is a separate 0–100 proxy, not verified claimability. The live benchmark pool contains 24 candidates; no live results are asserted. Eligibility checks accept explicit reviewed decisions from trusted metadata providers, otherwise remain unknown. No real Synergiator or grepai executable was available for integration testing.
