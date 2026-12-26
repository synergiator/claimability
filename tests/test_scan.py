import base64
import json
import unittest
from datetime import datetime, timezone

from claimability import scan
from claimability.scan import (
    RateLimitError,
    classify_contributing_ai_policy,
    parse_repo_url,
    scan_repo,
)

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


def _pr(login="alice", assoc="CONTRIBUTOR", merged_at="2026-12-20T12:00:00Z",
        created_at="2026-12-15T12:00:00Z", user_type="User", number=1):
    return {
        "number": number,
        "html_url": f"https://github.com/o/r/pull/{number}",
        "author_association": assoc,
        "user": {"login": login, "type": user_type},
        "merged_at": merged_at,
        "created_at": created_at,
        "updated_at": "2026-12-21T12:00:00Z",
    }


def _repo(**overrides):
    data = {
        "name": "r",
        "full_name": "o/r",
        "owner": {"login": "o"},
        "license": {"spdx_id": "MIT"},
        "has_issues": True,
        "archived": False,
        "pushed_at": "2026-12-20T10:00:00Z",
        "default_branch": "main",
    }
    data.update(overrides)
    return data


class FakeGitHub:
    """In-memory fake for the injectable github_get(path, token)."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def __call__(self, path, token=None):
        self.calls.append(path)
        for prefix in sorted(self.routes, key=len, reverse=True):
            value = self.routes[prefix]
            if path == prefix or path.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value, {"x-ratelimit-remaining": "59"}
        raise scan.GitHubError(404, "not found: " + path)


def _contributing_payload(text):
    return {
        "name": "CONTRIBUTING.md",
        "type": "file",
        "content": base64.b64encode(text.encode("utf-8")).decode(),
    }


def _base_routes(**overrides):
    routes = {
        "/repos/o/r": _repo(),
        "/repos/o/r/contents/AGENTS.md": {"name": "AGENTS.md", "type": "file"},
        "/repos/o/r/contents/CONTRIBUTING.md": _contributing_payload(
            "Contributions are welcome. Please open an issue first.\n"
        ),
        "/repos/o/r/pulls": [_pr()],
        "/repos/o/r/issues": [],
        "/repos/o/r/releases": [{"published_at": "2026-11-24T12:00:00Z"}],
    }
    routes.update(overrides)
    return routes


def _scan(routes=None, url="https://github.com/o/r", **kwargs):
    gh = routes if isinstance(routes, FakeGitHub) else FakeGitHub(routes or _base_routes())
    return scan_repo(url, github_get=gh, now=NOW, **kwargs), gh


class ParseRepoUrlTests(unittest.TestCase):
    def test_accepts_plain_url(self):
        self.assertEqual(parse_repo_url("https://github.com/openbao/openbao"), ("openbao", "openbao"))

    def test_accepts_git_suffix_and_trailing_slash(self):
        self.assertEqual(parse_repo_url("https://github.com/o/r.git"), ("o", "r"))
        self.assertEqual(parse_repo_url("https://github.com/o/r/"), ("o", "r"))

    def test_rejects_non_github_and_malformed(self):
        for bad in [
            "",
            "https://gitlab.com/o/r",
            "http://github.com/o/r",
            "https://github.com/o",
            "https://github.com/o/r/issues",
            "github.com/o/r",
            "https://github.com/o/r/extra",
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_repo_url(bad)


class GithubGetTests(unittest.TestCase):
    def test_raises_rate_limit_error_on_403_remaining_zero(self):
        import io
        import urllib.error

        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1790000000"}
        err = urllib.error.HTTPError("https://api.github.com/x", 403, "rate limited", headers, io.BytesIO(b"{}"))
        orig = scan.urllib.request.urlopen

        def fake_urlopen(req, timeout=15):
            raise err

        scan.urllib.request.urlopen = fake_urlopen
        try:
            with self.assertRaises(RateLimitError) as ctx:
                scan.github_get("/repos/o/r", None)
            self.assertEqual(ctx.exception.reset_at, 1790000000)
        finally:
            scan.urllib.request.urlopen = orig


class ScanBasicsTests(unittest.TestCase):
    def test_response_contract_and_likely_band(self):
        result, _ = _scan()
        for key in ("url", "owner", "scanned_at", "band", "fuzziness", "near_fail", "exceptions_applied", "signals"):
            self.assertIn(key, result)
        self.assertEqual(result["url"], "https://github.com/o/r")
        self.assertEqual(result["owner"], "o")
        self.assertEqual(result["band"], "borderline")
        self.assertEqual(result["near_fail"], [])
        self.assertEqual(result["exceptions_applied"], [])
        sig = result["signals"]
        for key in ("license", "agent_guidance", "contributing", "has_issues", "archived",
                    "outside_merges_90d", "unassigned_bugs", "activity"):
            self.assertIn(key, sig)
        self.assertEqual(sig["license"]["spdx"], "MIT")
        self.assertTrue(sig["license"]["free_class"])
        self.assertFalse(sig["license"]["free_but_review"])
        self.assertEqual(sig["agent_guidance"], {"path": "AGENTS.md", "present": True})
        self.assertEqual(sig["contributing"], {
            "present": True,
            "path": "CONTRIBUTING.md",
            "ai_policy": "not_mentioned",
            "evidence": None,
        })
        self.assertEqual(sig["has_issues"], {"value": True})
        self.assertEqual(sig["archived"], {"value": False})
        self.assertEqual(sig["outside_merges_90d"]["merged"], 1)
        self.assertEqual(sig["outside_merges_90d"]["sampled"], 1)
        self.assertEqual(sig["outside_merges_90d"]["median_days"], 5.0)
        self.assertEqual(sig["outside_merges_90d"]["sample_urls"], ["https://github.com/o/r/pull/1"])
        self.assertEqual(sig["unassigned_bugs"], {"count": 0})
        self.assertEqual(sig["activity"]["pushed_at"], "2026-12-20")
        self.assertEqual(sig["activity"]["latest_release_days"], 30)


class LicenseTests(unittest.TestCase):
    def test_unknown_spdx_reads_license_header_busl(self):
        routes = _base_routes(**{
            "/repos/o/r": _repo(license={"spdx_id": "NOASSERTION"}),
            "/repos/o/r/contents/LICENSE": {
                "type": "file",
                "content": base64.b64encode(b"Business Source License 1.1\n...").decode(),
                "license": {"spdx_id": "NOASSERTION"},
            },
        })
        result, gh = _scan(routes)
        lic = result["signals"]["license"]
        self.assertFalse(lic["free_class"])
        self.assertIn("Business Source License", lic["file_header"])
        reasons = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertIn("license_nonfree", reasons)
        self.assertTrue(any(c.endswith("/contents/LICENSE") for c in gh.calls))
        self.assertEqual(result["band"], "reject")

    def test_unknown_spdx_with_free_header_is_free(self):
        routes = _base_routes(**{
            "/repos/o/r": _repo(license={"spdx_id": "NOASSERTION"}),
            "/repos/o/r/contents/LICENSE": {
                "type": "file",
                "content": base64.b64encode(b"Mozilla Public License Version 2.0\n...").decode(),
                "license": {"spdx_id": "NOASSERTION"},
            },
        })
        result, _ = _scan(routes)
        lic = result["signals"]["license"]
        self.assertTrue(lic["free_class"])
        self.assertIn("Mozilla Public License", lic["file_header"])
        self.assertNotIn("license_nonfree", [nf["reason"] for nf in result["near_fail"]])

    def test_none_license_without_file_is_nonfree(self):
        routes = _base_routes(**{"/repos/o/r": _repo(license=None)})
        result, _ = _scan(routes)
        lic = result["signals"]["license"]
        self.assertIsNone(lic["spdx"])
        self.assertFalse(lic["free_class"])
        self.assertIsNone(lic["file_header"])
        self.assertIn("license_nonfree", [nf["reason"] for nf in result["near_fail"]])

    def test_copyleft_is_free_but_review_and_not_near_fail(self):
        for spdx in ("GPL-3.0", "AGPL-3.0-only", "LGPL-2.1"):
            with self.subTest(spdx=spdx):
                routes = _base_routes(**{"/repos/o/r": _repo(license={"spdx_id": spdx})})
                result, _ = _scan(routes)
                lic = result["signals"]["license"]
                self.assertTrue(lic["free_but_review"])
                self.assertTrue(lic["free_class"])
                self.assertNotIn("license_nonfree", [nf["reason"] for nf in result["near_fail"]])
                self.assertEqual(result["band"], "borderline")

    def test_mpl_2_0_spdx_is_free_but_review(self):
        routes = _base_routes(**{"/repos/o/r": _repo(license={"spdx_id": "MPL-2.0"})})
        result, _ = _scan(routes)
        lic = result["signals"]["license"]
        self.assertTrue(lic["free_class"])
        self.assertTrue(lic["free_but_review"])
        self.assertNotIn("license_nonfree", [nf["reason"] for nf in result["near_fail"]])

    def test_non_rate_limit_github_error_maps_to_github_error(self):
        import io
        import urllib.error

        err = urllib.error.HTTPError("https://api.github.com/x", 500, "server error",
                                     {"X-RateLimit-Remaining": "50"}, io.BytesIO(b"{}"))
        orig = scan.urllib.request.urlopen

        def fake_urlopen(req, timeout=15):
            raise err

        scan.urllib.request.urlopen = fake_urlopen
        try:
            with self.assertRaises(scan.GitHubError) as ctx:
                scan.github_get("/repos/o/r", None)
            self.assertEqual(ctx.exception.status, 500)
        finally:
            scan.urllib.request.urlopen = orig

    def test_429_without_remaining_header_raises_rate_limit(self):
        import io
        import urllib.error

        err = urllib.error.HTTPError("https://api.github.com/x", 429, "too many",
                                     {"X-RateLimit-Reset": "1790000123"}, io.BytesIO(b"{}"))
        orig = scan.urllib.request.urlopen

        def fake_urlopen(req, timeout=15):
            raise err

        scan.urllib.request.urlopen = fake_urlopen
        try:
            with self.assertRaises(RateLimitError) as ctx:
                scan.github_get("/repos/o/r", None)
            self.assertEqual(ctx.exception.reset_at, 1790000123)
        finally:
            scan.urllib.request.urlopen = orig

    def test_allowlist_spdx_does_not_fetch_license(self):
        result, gh = _scan()
        self.assertFalse(any(c.endswith("/license") for c in gh.calls))


class NearFailTests(unittest.TestCase):
    def test_missing_agent_guidance(self):
        routes = _base_routes()
        routes.pop("/repos/o/r/contents/AGENTS.md")
        result, _ = _scan(routes)
        self.assertEqual(result["signals"]["agent_guidance"]["present"], False)
        reasons = [nf["reason"] for nf in result["near_fail"]]
        self.assertIn("no_agent_guidance", reasons)
        self.assertEqual(result["band"], "reject")

    def test_archived_and_has_issues_false(self):
        routes = _base_routes(**{"/repos/o/r": _repo(archived=True, has_issues=False)})
        result, _ = _scan(routes)
        reasons = [nf["reason"] for nf in result["near_fail"]]
        self.assertIn("archived", reasons)
        self.assertIn("has_issues_false", reasons)
        self.assertEqual(result["band"], "reject")

    def test_zero_outside_merges(self):
        routes = _base_routes(**{"/repos/o/r/pulls": [_pr(assoc="OWNER"), _pr(login="dependabot[bot]", number=2)]})
        result, _ = _scan(routes)
        sig = result["signals"]["outside_merges_90d"]
        self.assertEqual(sig["merged"], 0)
        self.assertEqual(sig["sampled"], 2)
        self.assertIn("no_outside_merges_90d", [nf["reason"] for nf in result["near_fail"]])
        self.assertEqual(result["band"], "reject")


class OutsideMergesTests(unittest.TestCase):
    def test_filters_insiders_bots_and_old_merges(self):
        prs = [
            _pr(login="alice", assoc="CONTRIBUTOR", number=1,
                created_at="2026-12-10T12:00:00Z", merged_at="2026-12-14T12:00:00Z"),  # 4d
            _pr(login="bob", assoc="FIRST_TIME_CONTRIBUTOR", number=2,
                created_at="2026-11-01T12:00:00Z", merged_at="2026-11-11T12:00:00Z"),  # 10d
            _pr(login="owner", assoc="OWNER", number=3),
            _pr(login="member", assoc="MEMBER", number=4),
            _pr(login="collab", assoc="COLLABORATOR", number=5),
            _pr(login="renovate[bot]", assoc="NONE", user_type="Bot", number=6),
            _pr(login="bot-user", assoc="NONE", user_type="Bot", number=7),
            _pr(login="carol", assoc="CONTRIBUTOR", number=8,
                created_at="2026-01-01T12:00:00Z", merged_at="2026-02-01T12:00:00Z"),  # old
            _pr(login="dave", assoc="CONTRIBUTOR", number=9, merged_at=None),  # unmerged
        ]
        routes = _base_routes(**{"/repos/o/r/pulls": prs})
        result, _ = _scan(routes)
        sig = result["signals"]["outside_merges_90d"]
        self.assertEqual(sig["merged"], 2)
        self.assertEqual(sig["sampled"], 9)
        self.assertEqual(sig["median_days"], 7.0)
        self.assertEqual(sig["sample_urls"], [
            "https://github.com/o/r/pull/1",
            "https://github.com/o/r/pull/2",
        ])


class UnassignedBugsTests(unittest.TestCase):
    def test_counts_open_unassigned_bug_issues_not_prs(self):
        issues = [
            {"number": 1, "assignees": [], "labels": [{"name": "bug"}], "pull_request": None},
            {"number": 2, "assignees": [], "labels": [{"name": "Bug"}], "pull_request": None},
            {"number": 3, "assignees": [{"login": "a"}], "labels": [{"name": "bug"}]},
            {"number": 4, "assignees": [], "labels": [{"name": "enhancement"}]},
            {"number": 5, "assignees": [], "labels": [{"name": "bug"}], "pull_request": {"url": "x"}},
        ]
        routes = _base_routes(**{"/repos/o/r/issues": issues})
        result, _ = _scan(routes)
        self.assertEqual(result["signals"]["unassigned_bugs"], {"count": 2})


class OwnRepoTests(unittest.TestCase):
    def test_synergiator_owner_short_circuits_to_own_repo(self):
        routes = {
            "/repos/synergiator/claimability": _repo(owner={"login": "synergiator"},
                                                      license={"spdx_id": "NOASSERTION"},
                                                      archived=False),
            "/repos/synergiator/claimability/pulls": [],
            "/repos/synergiator/claimability/issues": [],
            "/repos/synergiator/claimability/releases": [],
        }
        result, _ = _scan(routes, url="https://github.com/synergiator/claimability")
        self.assertEqual(result["band"], "own_repo")
        self.assertEqual(result["near_fail"], [])
        self.assertNotIn("no_outside_merges_90d", [nf["reason"] for nf in result["near_fail"]])


class ExceptionTests(unittest.TestCase):
    def test_exception_waives_own_near_fail_only(self):
        routes = _base_routes()
        routes.pop("/repos/o/r/contents/AGENTS.md")
        result, _ = _scan(routes, exceptions=["no_agent_guidance"])
        self.assertEqual(result["band"], "borderline")
        self.assertEqual(result["exceptions_applied"], ["no_agent_guidance"])
        entries = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertIn("no_agent_guidance", entries)
        self.assertTrue(entries["no_agent_guidance"]["waived"])
        self.assertTrue(entries["no_agent_guidance"]["evidence"])

    def test_exception_does_not_waive_other_near_fails(self):
        routes = _base_routes(**{"/repos/o/r": _repo(archived=True)})
        routes.pop("/repos/o/r/contents/AGENTS.md")
        result, _ = _scan(routes, exceptions=["no_agent_guidance"])
        self.assertEqual(result["band"], "reject")
        entries = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertTrue(entries["no_agent_guidance"]["waived"])
        self.assertFalse(entries["archived"]["waived"])

    def test_hard_condition_is_waivable(self):
        routes = _base_routes(**{"/repos/o/r/pulls": []})
        result, _ = _scan(routes, exceptions=["no_outside_merges_90d"])
        entries = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertTrue(entries["no_outside_merges_90d"]["waived"])
        # outside_merges_90d was observed (sampled 0), so fuzziness can still be low
        self.assertNotEqual(result["band"], "reject")

    def test_unknown_exception_raises_value_error(self):
        with self.assertRaises(ValueError):
            _scan(exceptions=["made_up_reason"])

    def test_exception_echoed_even_without_matching_near_fail(self):
        result, _ = _scan(exceptions=["archived"])
        self.assertEqual(result["exceptions_applied"], ["archived"])
        self.assertEqual(result["near_fail"], [])


class LicenseUnknownTests(unittest.TestCase):
    def test_license_fetch_error_marks_signal_unknown_and_not_near_fail(self):
        routes = _base_routes(**{
            "/repos/o/r": _repo(license={"spdx_id": "NOASSERTION"}),
            "/repos/o/r/contents/LICENSE": scan.GitHubError(500, "boom"),
        })
        result, _ = _scan(routes)
        lic = result["signals"]["license"]
        self.assertIsNone(lic["free_class"])
        self.assertIn("license", result["fuzziness"]["unknown"])
        entries = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertIn("license_nonfree", entries)
        self.assertIn("unreadable", entries["license_nonfree"]["evidence"])
        self.assertEqual(result["band"], "reject")

    def test_unknown_license_header_text_triggers_nonfree(self):
        routes = _base_routes(**{
            "/repos/o/r": _repo(license={"spdx_id": "NOASSERTION"}),
            "/repos/o/r/contents/LICENSE": {
                "type": "file",
                "content": base64.b64encode(b"Custom terms with no recognizable license grant\n").decode(),
                "license": {"spdx_id": "NOASSERTION"},
            },
        })
        result, _ = _scan(routes)
        lic = result["signals"]["license"]
        self.assertIsNone(lic["free_class"])
        self.assertIn("license", result["fuzziness"]["unknown"])
        entries = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertIn("license_nonfree", entries)
        self.assertIn("unknown/unrecognized", entries["license_nonfree"]["evidence"])

    def test_cc_by_nc_header_not_free(self):
        routes = _base_routes(**{
            "/repos/o/r": _repo(license={"spdx_id": "NOASSERTION"}),
            "/repos/o/r/contents/LICENSE": {
                "type": "file",
                "content": base64.b64encode(b"Creative Commons Attribution-NonCommercial 4.0\n").decode(),
                "license": {"spdx_id": "NOASSERTION"},
            },
        })
        result, _ = _scan(routes)
        self.assertIs(result["signals"]["license"]["free_class"], None)


class FuzzinessTests(unittest.TestCase):
    def _routes_with_low_sample(self, n, unknown_releases=False, unknown_bugs=False):
        prs = [_pr(number=i + 1) for i in range(n)]
        routes = _base_routes(**{"/repos/o/r/pulls": prs})
        if unknown_releases:
            routes["/repos/o/r/releases"] = scan.GitHubError(500, "boom")
        if unknown_bugs:
            routes["/repos/o/r/issues"] = scan.GitHubError(500, "boom")
        return routes

    def test_low_requires_all_eight_and_sample_at_least_10(self):
        result, _ = _scan(self._routes_with_low_sample(10))
        fz = result["fuzziness"]
        self.assertEqual(fz["total"], 8)
        self.assertEqual(fz["observed"], 8)
        self.assertEqual(fz["unknown"], [])
        self.assertEqual(fz["sample_size"], 10)
        self.assertEqual(fz["level"], "low")
        self.assertEqual(result["band"], "likely")

    def test_sample_under_10_is_high_and_borderline(self):
        result, _ = _scan(self._routes_with_low_sample(9))
        fz = result["fuzziness"]
        self.assertEqual(fz["sample_size"], 9)
        self.assertEqual(fz["level"], "high")
        self.assertEqual(result["band"], "borderline")

    def test_six_or_seven_observed_is_medium(self):
        result, _ = _scan(self._routes_with_low_sample(12, unknown_releases=True))
        fz = result["fuzziness"]
        self.assertEqual(fz["observed"], 7)
        self.assertEqual(fz["unknown"], ["activity"])
        self.assertEqual(fz["level"], "medium")
        self.assertEqual(result["band"], "borderline")

    def test_six_observed_is_medium_and_five_is_high(self):
        result, _ = _scan(self._routes_with_low_sample(12, unknown_releases=True, unknown_bugs=True))
        fz = result["fuzziness"]
        self.assertEqual(fz["observed"], 6)
        self.assertEqual(set(fz["unknown"]), {"activity", "unassigned_bugs"})
        self.assertEqual(fz["level"], "medium")
        # A 5th unknown pushes to high.
        routes = self._routes_with_low_sample(12, unknown_releases=True, unknown_bugs=True)
        routes["/repos/o/r/contents/CONTRIBUTING.md"] = scan.GitHubError(500, "boom")
        result2, _ = _scan(routes)
        self.assertEqual(result2["fuzziness"]["observed"], 5)
        self.assertEqual(result2["fuzziness"]["level"], "high")


class ContributingAiPolicyTests(unittest.TestCase):
    def test_classifier_empty_and_unclear(self):
        self.assertEqual(classify_contributing_ai_policy(""), ("unclear", None))
        self.assertEqual(classify_contributing_ai_policy("   \n\t"), ("unclear", None))
        self.assertEqual(
            classify_contributing_ai_policy("Please sign the CLA before submitting.\n"),
            ("not_mentioned", None),
        )

    def test_classifier_prohibition_wins_over_permission_same_line(self):
        policy, evidence = classify_contributing_ai_policy(
            "AI-assisted patches are welcome, but machine-generated code is not accepted.\n"
        )
        self.assertEqual(policy, "prohibited")
        self.assertIn("not accepted", evidence)

    def test_openbao_style_prohibition_with_permission_line_is_prohibited(self):
        text = (
            "> Disable all generative AI agents while working on OpenBao!\n"
            "(This includes GitHub Copilot, Cursor, Claude Code, and others.)\n"
            "\n"
            "Please do not submit such pull-requests to this project. Thanks!\n"
            "Please do not use generative AI to create issues against OpenBao.\n"
            "Issues which are very clearly AI generated may be closed and/or locked.\n"
            "\n"
            "> Use of AI in other capacity (search, discussion, &c) remains fine.\n"
        )
        policy, evidence = classify_contributing_ai_policy(text)
        self.assertEqual(policy, "prohibited")
        self.assertIn("Disable all generative AI agents", evidence)

    def test_disable_generative_ai_agents_is_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "Disable all generative AI agents while working on this repository.\n"
        )
        self.assertEqual(policy, "prohibited")

    def test_llm_provider_issue_accepted_by_exception_is_not_permitted(self):
        policy, _ = classify_contributing_ai_policy(
            "Issues opened for custom LLM providers will only occasionally be accepted by exception.\n"
        )
        self.assertEqual(policy, "not_mentioned")

    def test_not_acceptable_is_not_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "AI-generated pull requests with tests are acceptable.\n"
        )
        self.assertEqual(policy, "permitted")

    def test_nothing_is_rejected_is_not_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "AI-assistance box; nothing is rejected for it.\n"
        )
        self.assertNotEqual(policy, "prohibited")

    def test_no_ai_at_all_budget_choice_is_not_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "| A chat plan (Claude Pro, ChatGPT Plus, Gemini...) or no AI at all | Research |\n"
        )
        self.assertNotEqual(policy, "prohibited")

    def test_no_ai_generated_prs_will_be_rejected_is_not_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "No AI-generated PRs will be rejected.\n"
        )
        self.assertNotEqual(policy, "prohibited")

    def test_no_ai_generated_code_is_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "No AI-generated code is allowed.\n"
        )
        self.assertEqual(policy, "prohibited")

    def test_classifier_evidence_trimmed_to_240_chars(self):
        long = "x" * 300 + " AI-generated pull requests will be closed.\n"
        policy, evidence = classify_contributing_ai_policy(long)
        self.assertEqual(policy, "prohibited")
        self.assertIsNotNone(evidence)
        self.assertLessEqual(len(evidence), 240)

    def test_contributing_prohibited_emits_near_fail(self):
        routes = _base_routes(**{
            "/repos/o/r/contents/CONTRIBUTING.md": _contributing_payload(
                "We do not accept AI-generated pull requests.\n"
            ),
        })
        result, _ = _scan(routes)
        sig = result["signals"]["contributing"]
        self.assertTrue(sig["present"])
        self.assertEqual(sig["path"], "CONTRIBUTING.md")
        self.assertEqual(sig["ai_policy"], "prohibited")
        self.assertIn("AI-generated", sig["evidence"])
        entries = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertIn("ai_contributions_prohibited", entries)
        self.assertFalse(entries["ai_contributions_prohibited"]["waived"])
        self.assertIn("do not accept AI-generated", entries["ai_contributions_prohibited"]["evidence"])
        self.assertEqual(result["band"], "reject")
        self.assertEqual(result["fuzziness"]["observed"], 8)

    def test_contributing_permitted_is_signal_only(self):
        routes = _base_routes(**{
            "/repos/o/r/contents/CONTRIBUTING.md": _contributing_payload(
                "AI-assisted contributions are welcome.\n"
            ),
        })
        result, _ = _scan(routes)
        sig = result["signals"]["contributing"]
        self.assertEqual(sig["ai_policy"], "permitted")
        self.assertIn("AI-assisted contributions are welcome", sig["evidence"])
        self.assertNotIn(
            "ai_contributions_prohibited",
            [nf["reason"] for nf in result["near_fail"]],
        )
        self.assertEqual(result["fuzziness"]["observed"], 8)

    def test_contributing_not_mentioned(self):
        routes = _base_routes(**{
            "/repos/o/r/contents/CONTRIBUTING.md": _contributing_payload(
                "Bug reports and documentation fixes are welcome.\n"
            ),
        })
        result, _ = _scan(routes)
        sig = result["signals"]["contributing"]
        self.assertEqual(sig, {
            "present": True,
            "path": "CONTRIBUTING.md",
            "ai_policy": "not_mentioned",
            "evidence": None,
        })
        self.assertEqual(result["near_fail"], [])

    def test_contributing_absent_shape(self):
        routes = _base_routes()
        routes.pop("/repos/o/r/contents/CONTRIBUTING.md")
        result, _ = _scan(routes)
        self.assertEqual(result["signals"]["contributing"], {
            "present": False,
            "path": None,
            "ai_policy": None,
            "evidence": None,
        })
        self.assertEqual(result["fuzziness"]["observed"], 8)

    def test_prohibited_does_not_waive_agent_guidance(self):
        routes = _base_routes(**{
            "/repos/o/r/contents/CONTRIBUTING.md": _contributing_payload(
                "AI-generated submissions are not permitted.\n"
            ),
        })
        routes.pop("/repos/o/r/contents/AGENTS.md")
        result, _ = _scan(routes)
        entries = {nf["reason"]: nf for nf in result["near_fail"]}
        self.assertIn("no_agent_guidance", entries)
        self.assertIn("ai_contributions_prohibited", entries)
        self.assertFalse(entries["no_agent_guidance"]["waived"])
        self.assertFalse(entries["ai_contributions_prohibited"]["waived"])
        self.assertEqual(result["band"], "reject")

        result2, _ = _scan(routes, exceptions=["ai_contributions_prohibited"])
        entries2 = {nf["reason"]: nf for nf in result2["near_fail"]}
        self.assertTrue(entries2["ai_contributions_prohibited"]["waived"])
        self.assertFalse(entries2["no_agent_guidance"]["waived"])
        self.assertEqual(result2["band"], "reject")

    def test_prohibition_false_positive_guard(self):
        routes = _base_routes(**{
            "/repos/o/r/contents/CONTRIBUTING.md": _contributing_payload(
                "Maintainers review email; see MAINTAINERS for claims and repair policy.\n"
                "We do not accept claims by email; maintainers review claims.\n"
                "Claim repair work must be discussed with maintainers.\n"
            ),
        })
        result, _ = _scan(routes)
        sig = result["signals"]["contributing"]
        self.assertEqual(sig["ai_policy"], "not_mentioned")
        self.assertIsNone(sig["evidence"])
        self.assertEqual(result["near_fail"], [])

    def test_contributing_without_content_is_unclear(self):
        routes = _base_routes(**{
            "/repos/o/r/contents/CONTRIBUTING.md": {"name": "CONTRIBUTING.md", "type": "file"},
        })
        result, _ = _scan(routes)
        sig = result["signals"]["contributing"]
        self.assertEqual(sig, {
            "present": True,
            "path": "CONTRIBUTING.md",
            "ai_policy": "unclear",
            "evidence": None,
        })
        self.assertNotIn(
            "ai_contributions_prohibited",
            [nf["reason"] for nf in result["near_fail"]],
        )
        self.assertEqual(result["fuzziness"]["observed"], 8)

    def test_contributing_under_docs_path_classified(self):
        routes = _base_routes()
        routes.pop("/repos/o/r/contents/CONTRIBUTING.md")
        routes["/repos/o/r/contents/docs/CONTRIBUTING.md"] = _contributing_payload(
            "Pull requests containing AI-generated code will be closed.\n"
        )
        result, gh = _scan(routes)
        sig = result["signals"]["contributing"]
        self.assertEqual(sig["path"], "docs/CONTRIBUTING.md")
        self.assertEqual(sig["ai_policy"], "prohibited")
        self.assertIn("ai_contributions_prohibited", [nf["reason"] for nf in result["near_fail"]])
        self.assertTrue(any(c.endswith("/contents/docs/CONTRIBUTING.md") for c in gh.calls))

    def test_contributing_fetch_error_is_unobserved(self):
        routes = _base_routes(**{
            "/repos/o/r/contents/CONTRIBUTING.md": scan.GitHubError(500, "boom"),
        })
        result, _ = _scan(routes)
        self.assertIsNone(result["signals"]["contributing"]["present"])
        self.assertIn("contributing", result["fuzziness"]["unknown"])

    def test_qualified_prohibition_with_document_permission_is_permitted(self):
        cases = {
            "Avalonia": (
                "Avalonia accepts AI-assisted contributions.\n"
                "AI-assisted pull requests that don't follow these guidelines will be closed.\n"
            ),
            "backstage": (
                "You are encouraged to use tools that help you write good code, including AI tools. "
                "However, you always need to understand and explain the changes you're proposing to make, "
                "whether or not you used an LLM as part of your process to produce them. "
                "**Do not submit an AI-generated PR you haven't personally understood and tested**, "
                "as this wastes maintainers' time.\n"
                "PRs that appear to violate this guideline will be closed without review.\n"
            ),
            "grails-core": (
                "Contributions prepared with the help of generative AI tools are permitted, but the same "
                "quality, completeness, and attribution standards apply as for any other contribution.\n"
                "Pull requests prepared with AI tooling must also meet the following expectations — "
                "these are the most common reasons AI-assisted contributions are rejected:\n"
            ),
            "WeKnora same sentence": (
                "Using AI tools to assist your development is fine, but **automated bulk submissions and "
                "unverified AI-generated PRs are strictly prohibited**.\n"
            ),
            "brainapi2": (
                "You may use AI tools to help you write code. You remain responsible for every line you submit.\n"
                "- Read, run and understand your change before you open the pull request. "
                "Pull requests with untested, unreviewed or unexplained generated code will be closed.\n"
            ),
            "dbsight": (
                "Using AI tools (Claude, Copilot, ChatGPT...) is fine; the project itself is built with Claude.\n"
                "- **Say so in the PR** when a significant part was generated, and keep the PR focused. "
                "Large unreviewed dumps of generated code will be closed.\n"
            ),
            "table": (
                "- You may use AI tools to help generate code, but you remain responsible for understanding, "
                "testing, and verifying every submitted change. "
                "Do not submit unreviewed, low-quality, or irrelevant generated code.\n"
                "- Do not mass-submit unrelated or low-quality AI-generated pull requests. "
                "We treat that behavior as spam and may close the pull requests.\n"
            ),
            "agones": (
                "Using AI tools to help write your PR is acceptable, **but as the author, you are responsible "
                "for understanding every change**.\n"
                "Listing AI tooling as a co-author, co-signing commits using an AI tool, or using the "
                "assisted-by, co-developed or similar commit trailer is not allowed.\n"
                "Large AI generated PRs and AI generated commit messages are not allowed.\n"
            ),
            "substrate": (
                "Using AI tools to help write your PR is acceptable, but as the author, you are responsible "
                "for understanding every change.\n"
                "Large AI generated PRs and AI generated commit messages are not allowed.\n"
            ),
            "CorsixTH": (
                "If you use AI tools, they must not submit, manage, approve, or merge pull requests, "
                "communicate on the your behalf, or draft or make review decisions.\n"
                "AI tools can be used to help develop, review, document, test, or refactor CorsixTH, "
                "but must not be used to generate creative assets.\n"
            ),
            "dynamorio": (
                "While you are welcome to use AI tools to assist your development, a human must always be "
                "in charge.\n"
                "- Communicate personally: do not use unsupervised AI to automatically generate your text "
                "for bug reports, feature requests, Pull Request descriptions, or comments.\n"
            ),
            "MvvmCross": (
                "Contributions made with the assistance of AI tools are welcome, but contributors must use "
                "them responsibly.\n"
                "6. Do not use AI to reply to questions about your issue or pull request. "
                "The questions are for you, not an AI model.\n"
            ),
            "TypeScript": (
                "* Don't use AI to do anything \"at scale\" in this repo (e.g. creating large numbers of "
                "issues, PRs, or comments) unless you've discussed with a maintainer first. "
                "Feel free to log an issue to discuss as a starting point.\n"
                "You may use AI tools to assist in PR authorship.\n"
            ),
        }
        for name, text in cases.items():
            with self.subTest(name):
                policy, evidence = classify_contributing_ai_policy(text)
                self.assertEqual(policy, "permitted", (name, evidence))
                self.assertIsNotNone(evidence)

    def test_metadata_attribution_rule_is_not_prohibited(self):
        cases = {
            "basilisk": (
                "AI-assisted development tools may be used in Basilisk development only when their use is "
                "consistent with applicable sponsor, contractual, institutional, export-control, security, "
                "and other legal requirements.\n"
                "All AI-assisted contributions must be reviewed and validated by the human contributor "
                "before submission. AI systems and AI service providers must not be identified as authors, "
                "co-authors, committers, or contributors in Basilisk commit metadata.\n"
            ),
            "Mudlet": (
                "AI agents MUST NOT add Signed-off-by tags. The human submitter is responsible for:\n"
                "* Reviewing all AI-generated code and testing it\n"
            ),
            "CubeSandbox": (
                "Do not add `Co-authored-by:` trailers for AI tools or vendors. GitHub parses that trailer "
                "and adds the AI product to the contributors graph.\n"
                "AI agents MUST NOT add Signed-off-by tags. Only humans can legally certify the Developer "
                "Certificate of Origin (DCO).\n"
            ),
        }
        for name, text in cases.items():
            with self.subTest(name):
                policy, _ = classify_contributing_ai_policy(text)
                self.assertNotEqual(policy, "prohibited", name)

    def test_attribution_rule_is_not_permission_evidence(self):
        # "AI agents MUST NOT add Signed-off-by tags" neither prohibits AI
        # contributions nor counts as permission for the blanket ban.
        text = (
            "AI-assisted contributions are welcome.\n"
            "We prohibit all content created with generative AI and/or LLMs from being contributed.\n"
            "AI agents MUST NOT add Signed-off-by tags.\n"
        )
        policy, _ = classify_contributing_ai_policy(text)
        self.assertEqual(policy, "prohibited")

    def test_bare_ban_with_object_phrase_is_not_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "**AI assistance is welcome.** This project is itself an AI tool; "
            "it would be strange to ban the tooling.\n"
        )
        self.assertNotEqual(policy, "prohibited")

    def test_ban_ai_phrasing_still_prohibited(self):
        for text in (
            "We ban AI-generated code.\n",
            "This project will ban AI contributions.\n",
            "Maintainers ban LLM-generated pull requests.\n",
        ):
            with self.subTest(text=text):
                policy, _ = classify_contributing_ai_policy(text)
                self.assertEqual(policy, "prohibited")

    def test_unrelated_prohibition_across_semicolon_is_not_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "- Don't bypass hooks (`--no-verify` is banned); the pre-commit AI review is advisory, "
            "**`ci.yml` is the hard gate**.\n"
        )
        self.assertEqual(policy, "not_mentioned")

    def test_sdk_generated_code_is_not_ai_context(self):
        text = (
            "### Issues with Generated Code\n"
            "Much of the management plane SDK code is generated from metadata specs about the REST APIs. "
            "Do not submit PRs that modify generated code. Instead,\n"
            "- File an issue describing the problem,\n"
            "- Add additional methods in the 'Customizations' folder of a project\n"
        )
        policy, _ = classify_contributing_ai_policy(text)
        self.assertEqual(policy, "not_mentioned")

    def test_blanket_prohibitions_stay_prohibited_despite_permission(self):
        cases = {
            "MonoGame": (
                "AI-assisted contributions are welcome.\n"
                "We prohibit all content created with generative AI and/or LLMs from being contributed "
                "to MonoGame.\n"
            ),
            "NewPipe": (
                "AI contributions are acceptable.\n"
                "* Using generative tools such as AI, LLMs, agents or any other tool is strictly prohibited.\n"
            ),
            "openbao": (
                "> Use of AI in other capacity (search, discussion, &c) remains fine.\n"
                "> Disable all generative AI agents while working on OpenBao!\n"
            ),
            "pouchdb": (
                "Use of AI tools is welcome.\n"
                "Thus, it is expressly forbidden to contribute material generated by AI, LLMs,\n"
            ),
            "biome": (
                "If you are using **any kind of AI assistance** to contribute to Biome, it must be "
                "disclosed in the pull request.\n"
                "Please do not use AI to write pull request descriptions or contributor communication "
                "for this project.\n"
            ),
            "Catima": (
                "**Note:** submitting LLM (\"AI\") generated code is strongly discouraged, as such code is "
                "often (subtly) incorrect.\n"
                "Please do not use LLMs to quickly generate a \"fix\" and moving the cost of labor to me "
                "as a reviewer.\n"
            ),
        }
        for name, text in cases.items():
            with self.subTest(name):
                policy, evidence = classify_contributing_ai_policy(text)
                self.assertEqual(policy, "prohibited", (name, evidence))

    def test_sniffnet_discouragement_stays_prohibited(self):
        text = (
            "1. purely LLM-generated code contributions are strongly discouraged and will most likely be "
            "rejected: you must understand and be able to defend every line you submit, and disclose AI "
            "assistance if any was used in the process\n"
        )
        policy, _ = classify_contributing_ai_policy(text)
        self.assertEqual(policy, "prohibited")

    def test_qualified_prohibition_without_permission_stays_prohibited(self):
        policy, _ = classify_contributing_ai_policy(
            "Pull requests with untested, unreviewed or unexplained generated code will be closed.\n"
        )
        self.assertEqual(policy, "prohibited")

    def test_own_repo_clears_ai_prohibition(self):
        routes = {
            "/repos/synergiator/r": _repo(owner={"login": "synergiator"}),
            "/repos/synergiator/r/contents/AGENTS.md": {"name": "AGENTS.md", "type": "file"},
            "/repos/synergiator/r/contents/CONTRIBUTING.md": _contributing_payload(
                "AI-generated pull requests are not accepted.\n"
            ),
            "/repos/synergiator/r/pulls": [_pr()],
            "/repos/synergiator/r/issues": [],
            "/repos/synergiator/r/releases": [],
        }
        result, _ = _scan(routes, url="https://github.com/synergiator/r")
        self.assertEqual(result["signals"]["contributing"]["ai_policy"], "prohibited")
        self.assertEqual(result["band"], "own_repo")
        self.assertEqual(result["near_fail"], [])

    def test_new_exception_code_accepted_and_echoed(self):
        result, _ = _scan(exceptions=["ai_contributions_prohibited"])
        self.assertEqual(result["exceptions_applied"], ["ai_contributions_prohibited"])
        self.assertEqual(result["near_fail"], [])
        with self.assertRaises(ValueError):
            _scan(exceptions=["made_up_reason"])


class TreeDiscoveryTests(unittest.TestCase):
    TREE_ROUTE = "/repos/o/r/git/trees/main"

    def _tree(self, paths, truncated=False):
        return {
            "sha": "abc",
            "truncated": truncated,
            "tree": [{"path": p, "type": "blob"} for p in paths],
        }

    def test_tree_finds_agents_and_docs_contributing_without_probes(self):
        routes = _base_routes(**{
            self.TREE_ROUTE: self._tree(["README.md", "AGENTS.md", "docs/CONTRIBUTING.md"]),
            "/repos/o/r/contents/docs/CONTRIBUTING.md": _contributing_payload(
                "AI-assisted contributions are welcome.\n"
            ),
        })
        # No /contents/AGENTS.md or root /contents/CONTRIBUTING.md routes exist.
        result, gh = _scan(routes)
        self.assertTrue(any("/git/trees/" in c for c in gh.calls))
        self.assertEqual(result["signals"]["agent_guidance"], {"path": "AGENTS.md", "present": True})
        sig = result["signals"]["contributing"]
        self.assertEqual(sig["present"], True)
        self.assertEqual(sig["path"], "docs/CONTRIBUTING.md")
        self.assertEqual(sig["ai_policy"], "permitted")
        contents_calls = [c for c in gh.calls if "/contents/" in c]
        self.assertEqual(contents_calls, ["/repos/o/r/contents/docs/CONTRIBUTING.md"])
        self.assertFalse(any(c.endswith("/contents/AGENTS.md") for c in gh.calls))
        self.assertFalse(any(c.endswith("/contents/CONTRIBUTING.md") for c in gh.calls))

    def test_tree_match_is_case_insensitive_and_preserves_candidate_spelling(self):
        routes = _base_routes(**{
            self.TREE_ROUTE: self._tree(["agents.md", "docs/contributing.MD"]),
            "/repos/o/r/contents/docs/CONTRIBUTING.md": _contributing_payload(
                "Contributions are welcome.\n"
            ),
        })
        result, gh = _scan(routes)
        self.assertEqual(result["signals"]["agent_guidance"]["path"], "AGENTS.md")
        self.assertEqual(result["signals"]["contributing"]["path"], "docs/CONTRIBUTING.md")
        contents_calls = [c for c in gh.calls if "/contents/" in c]
        self.assertEqual(contents_calls, ["/repos/o/r/contents/docs/CONTRIBUTING.md"])

    def test_tree_with_no_candidates_reports_absent_without_contents_calls(self):
        routes = _base_routes(**{self.TREE_ROUTE: self._tree(["README.md", "src/main.py"])})
        result, gh = _scan(routes)
        self.assertTrue(any("/git/trees/" in c for c in gh.calls))
        self.assertEqual(result["signals"]["agent_guidance"], {"path": None, "present": False})
        self.assertEqual(result["signals"]["contributing"], {
            "present": False,
            "path": None,
            "ai_policy": None,
            "evidence": None,
        })
        self.assertEqual([c for c in gh.calls if "/contents/" in c], [])

    def test_truncated_tree_falls_back_to_probes(self):
        routes = _base_routes(**{
            self.TREE_ROUTE: self._tree(["README.md"], truncated=True),
        })
        result, gh = _scan(routes)
        self.assertTrue(any("/git/trees/" in c for c in gh.calls))
        self.assertTrue(any(c.endswith("/contents/AGENTS.md") for c in gh.calls))
        self.assertEqual(result["signals"]["agent_guidance"], {"path": "AGENTS.md", "present": True})
        self.assertEqual(result["signals"]["contributing"]["path"], "CONTRIBUTING.md")

    def test_tree_error_falls_back_and_still_works(self):
        routes = _base_routes(**{self.TREE_ROUTE: scan.GitHubError(500, "boom")})
        result, gh = _scan(routes)
        self.assertTrue(any("/git/trees/" in c for c in gh.calls))
        self.assertTrue(any(c.endswith("/contents/AGENTS.md") for c in gh.calls))
        self.assertEqual(result["signals"]["agent_guidance"], {"path": "AGENTS.md", "present": True})
        sig = result["signals"]["contributing"]
        self.assertEqual(sig["path"], "CONTRIBUTING.md")
        self.assertEqual(sig["ai_policy"], "not_mentioned")
        self.assertEqual(result["fuzziness"]["observed"], 8)

    def test_tree_contribution_content_error_is_unobserved(self):
        routes = _base_routes(**{
            self.TREE_ROUTE: self._tree(["AGENTS.md", "CONTRIBUTING.md"]),
            "/repos/o/r/contents/CONTRIBUTING.md": scan.GitHubError(500, "boom"),
            "/repos/o/r/contents/AGENTS.md": {"name": "AGENTS.md", "type": "file"},
        })
        result, gh = _scan(routes)
        self.assertIsNone(result["signals"]["contributing"]["present"])
        self.assertIn("contributing", result["fuzziness"]["unknown"])


if __name__ == "__main__":
    unittest.main()
