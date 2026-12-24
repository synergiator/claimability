# Benchmark artifacts

The `benchmarks/` directory holds three captures. Their provenance differs.

- `controls.json` is the pre-v0.5 midpoint output: each synthetic control reports `score` 507.5, the midpoint of the 1,000-point scale.
- `v05-results.json` and `v06-results.json` are byte-identical captures (same SHA-256) of the synthetic controls under the v0.5 score semantics described in docs/SCORING.md, produced by `python -m claimability.benchmark`.

All three files record `"live": {}`. No live benchmark scores are asserted. The benchmark pool holds 24 candidate repositories, but no live run is included in these captures.
