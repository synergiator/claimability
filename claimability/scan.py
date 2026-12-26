"""Lightweight GitHub-API-only repository scanner.

No clone, no repository code execution. Every network call goes through an
injectable ``github_get(path, token)`` returning ``(parsed_json, headers_dict)``
so the scanner can be exercised offline with fakes.
"""
import base64
import json
import re
import statistics
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API_BASE = "https://api.github.com"
TIMEOUT = 15

OWNER = "synergiator"

BANDS = ("likely", "borderline", "reject", "own_repo")

REASON_CODES = (
    "no_agent_guidance",
    "license_nonfree",
    "ai_contributions_prohibited",
    "archived",
    "has_issues_false",
    "no_outside_merges_90d",
)

FREE_ALLOWLIST = {
    "MIT",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "0BSD",
    "MPL-2.0",
    "Unlicense",
    "CC0-1.0",
    "Zlib",
}

SIGNALS = (
    "license",
    "agent_guidance",
    "contributing",
    "has_issues",
    "archived",
    "outside_merges_90d",
    "unassigned_bugs",
    "activity",
)

AGENT_GUIDANCE_CANDIDATES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".github/AGENTS.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
)

CONTRIBUTING_CANDIDATES = (
    "CONTRIBUTING.md",
    "CONTRIBUTING",
    "CONTRIBUTING.rst",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
)

NONFREE_HEADER_KEYWORDS = (
    "business source license",
    "server side public license",
    "sspl",
    "source-available",
    "source available",
    "commons clause",
    "all rights reserved",
    "proprietary",
)

FREE_HEADER_KEYWORDS = (
    ("gnu affero general public license", "review"),
    ("gnu lesser general public license", "review"),
    ("gnu general public license", "review"),
    ("mozilla public license", "review"),
    ("apache license", "permissive"),
    ("mit license", "permissive"),
    ("permission is hereby granted, free of charge", "permissive"),
    ("redistribution and use in source and binary forms", "permissive"),
    ("permission to use, copy, modify, and/or distribute", "permissive"),
    ("permission to use, copy, modify, and distribute", "permissive"),
    ("this is free and unencumbered software released into the public domain", "permissive"),
    ("the unlicense", "permissive"),
    ("cc0", "permissive"),
    ("zlib", "permissive"),
    ("isc license", "permissive"),
)

INSIDER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
PR_SAMPLE_SIZE = 50
WINDOW_DAYS = 90

CONTRIBUTING_MAX_BYTES = 64 * 1024
POLICY_EVIDENCE_MAX_CHARS = 240
POLICY_PROXIMITY_CHARS = 80

_AI_TERM_RE = re.compile(
    r"(?i)(?:"
    r"\bai\b|\bai[-\s]+generated\b|\bai[-\s]+assisted\b|"
    r"\bllms?\b|\bchatgpt\b|\bcopilot\b|"
    r"\bgenerated\s+code\b|\bmachine[-\s]+generated\b|\blarge\s+language\s+models?\b"
    r")"
)

# "generated code" is an AI term unless the sentence is about SDK/codegen
# artifacts, e.g. "Do not submit PRs that modify generated code" for AutoRest.
_NON_AI_GENERATED_CODE_RE = re.compile(
    r"(?i)modify\s+generated\s+code|\bfolder\b|\bsdk\b"
)

_PROHIBITION_RE = re.compile(
    r"(?i)(?:"
    r"\bnot\s+(?:accepted|accept)\b|\bdo\s+not\s+accept\b|"
    r"\bdo\s+not\s+(?:use|submit|accept|create)\b|"
    r"\bdon'?t\s+(?:use|submit|accept)\b|"
    r"\bno\s+longer\s+accept(?:ed|s|ing)?\b|"
    r"\bdisabl\w*\b|"
    r"\bnot\s+allowed\b|\bnot\s+permitted\b|"
    r"\bprohibit\w*\b|\bbanned\b|"
    r"\b(?:we|maintainers?|project|repo\w*|this\s+\w+)\s+ban\b|"
    r"\bban\s+(?:ai|llm|generative|all)\b|"
    r"\bmay\s+be\s+closed\b|"
    r"\bwill\s+be\s+(?:closed|rejected|locked)\b|"
    r"\bwill\s+(?:be\s+)?reject\w*\b|\brejected\b|"
    r"\bno\s+ai[-\s]+(?:generated|assisted|contributions?|code|"
    r"pull\s+requests?|prs?|issues?|content|prose)\b|"
    r"\bdisallow\w*\b|\bforbidden\b|\bmust\s+not\b"
    r")"
)

# A prohibition match preceded by a negation is not a prohibition, e.g.
# "nothing is rejected", "no AI-generated PRs will be rejected",
# "AI contributions are not prohibited". The negation may sit up to a few
# words before the matched prohibition word.
_PROHIBITION_NEGATION_BEFORE_RE = re.compile(
    r"(?i)\b(?:nothing|never|no|not|nobody|none)\b(?:\s+[\w'-]+){0,5}\s*$"
)

# Double negative where the prohibition match itself starts with "no", e.g.
# "No AI-generated PRs will be rejected" (= not rejected).
_PROHIBITION_DOUBLE_NEGATION_AFTER_RE = re.compile(
    r"(?i)^\s*(?:[\w'-]+\s+){0,4}"
    r"(?:will\s+be|is|are|get|gets)\s+"
    r"(?:rejected|closed|locked|banned|prohibited|blocked|denied|refused|removed|deleted)\b"
)

# Permission matches that are really exceptions to acceptance, e.g.
# "accepted by exception" or "only occasionally accepted".
_PERMISSION_EXCEPTION_BEFORE_RE = re.compile(r"(?i)occasionally\s+(?:\w+\s+){0,3}$")
_PERMISSION_EXCEPTION_AFTER_RE = re.compile(r"(?i)^\s*(?:\w+\s+){0,3}by\s+exception\b")
_PERMISSION_NEGATION_BEFORE_RE = re.compile(
    r"(?i)(?:\bnot|\bnever|\bdon'?t)\s+(?:be\s+)?$"
)

_PERMISSION_RE = re.compile(
    r"(?i)(?:"
    r"\bwelcome\w*\b|\ballowed\b|\bpermitted\b|\bencouraged\b|"
    r"\baccepted\b|\baccepts\b|\bacceptable\b|\bok\b|\bokay\b|\bfine\b(?!-?tun)|"
    r"\bmay\s+use\b|\bcan\s+be\s+used\b|"
    r"\buse\s+ai(?:\s+tools?)?\s+to\s+(?:assist|help|develop|write)\b|"
    r"\bleverage\s+ai\b"
    r")"
)

# A qualified prohibition restricts how AI may be used (quality, scale,
# metadata, communication, oversight) instead of banning AI contributions.
_QUALIFIED_PROHIBITION_RE = re.compile(
    r"(?i)(?:"
    r"\bunreviewed\b|\buntested\b|\bunexplained\b|\bunverified\b|\blow[- ]quality\b|"
    r"untested,\s*unreviewed|"
    r"\bbulk\b|\bmass[- ]?submit\w*\b|\bat\s+scale\b|\bin\s+bursts?\b|\bspam\b|"
    r"\bmetadata\b|\btrailers?\b|\bsigned-off-by\b|\bco-author\w*\b|"
    r"\bco-signing\b|\bcommitted\s+as\b|\bcommit\s+messages?\b|"
    r"\breply\s+to\b|\breplies\b|\bquestions\s+about\s+your\s+issue\b|"
    r"\brespond\w*\s+to\s+review\s+comments\b|"
    r"\bwithout\s+(?:relying|review|testing|understanding|disclosure)\b|"
    r"\bunsupervised\b|\bautomat\w+\b|\blarge\b|\bnon[- ]atomic\b|"
    r"\bmust\s+not\s+(?:submit|manage|approve|merge)\b|"
    r"\bguidelines?\b|\bexpectations?\b|\bstandards?\b|\brequirements?\b|"
    r"\bunderstood\b|\bpersonally\s+tested\b|\bpersonally\s+reviewed\b|"
    r"\bif\s+you\s+cannot\s+explain\b|"
    r"\barbitrarily[- ]selected\b|\bissue[- ]shopping\b|"
    r"\breasons?\b[^.;]{0,80}\b(?:rejected|closed)\b|"
    r"\bunsolicited\b|\bspeculative\b|\bapproved\s+issue\b"
    r")"
)

# An explicit ban on AI-written prose overrides a permission elsewhere in the
# document unless the sentence restricts autonomous text generation.
_PROSE_BAN_RE = re.compile(
    r"(?i)(?:"
    r"\bcontributor\s+communication\b|\bpull\s+request\s+descriptions?\b|"
    r"\bpr\s+descriptions?\b"
    r")"
)
_AUTONOMY_QUALIFIER_RE = re.compile(r"(?i)\bunsupervised\b|\bautomat\w+\b")

# Attribution/metadata rules say how AI may be credited, not whether AI
# contributions are allowed.
_ATTRIBUTION_RULE_RE = re.compile(
    r"(?i)(?:"
    r"\bsigned-off-by\b|\bco-authored-by\b|\btrailers?\b|"
    r"\bcommit\s+metadata\b|\bas\s+authors?\b|\bcommitters?\b|"
    r"\badd\s+.*\btags?\b"
    r")"
)


class GitHubError(Exception):
    """Non-rate-limit GitHub API error (status, message)."""

    def __init__(self, status, message=""):
        super().__init__(f"GitHub API error {status}: {message}")
        self.status = status
        self.message = message


class RateLimitError(Exception):
    """GitHub rate limit exhausted; reset_at is the X-RateLimit-Reset header."""

    def __init__(self, reset_at):
        super().__init__(f"GitHub rate limit exceeded; reset_at={reset_at}")
        self.reset_at = reset_at


def parse_repo_url(url):
    """Return (owner, repo) for https://github.com/o/r(.git|/) else ValueError."""
    if not isinstance(url, str):
        raise ValueError("repository URL must be a string")
    m = re.fullmatch(r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", url)
    if not m:
        raise ValueError(f"not a GitHub repository URL: {url!r}")
    owner, repo = m.groups()
    if owner in (".", "..") or repo in (".", ".."):
        raise ValueError(f"not a GitHub repository URL: {url!r}")
    return owner, repo


def github_get(path, token=None):
    """Real GitHub REST GET via urllib; returns (json, lowercase-headers)."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "synergiator-claimability",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(API_BASE + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.load(resp)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return data, resp_headers
    except urllib.error.HTTPError as exc:
        err_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        status = exc.code
        remaining = err_headers.get("x-ratelimit-remaining")
        if status in (403, 429) and remaining == "0":
            try:
                reset_at = int(err_headers.get("x-ratelimit-reset", "0"))
            except ValueError:
                reset_at = 0
            raise RateLimitError(reset_at) from exc
        if status == 429:
            try:
                reset_at = int(err_headers.get("x-ratelimit-reset", "0"))
            except ValueError:
                reset_at = 0
            raise RateLimitError(reset_at) from exc
        raise GitHubError(status, str(exc)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GitHubError(0, str(exc)) from exc


def _parse_ts(value):
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _resolve_now(now):
    if isinstance(now, datetime):
        dt = now
    elif callable(now):
        dt = now()
    else:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _classify_spdx(spdx):
    if spdx:
        upper = spdx.upper()
        if "GPL" in upper or upper.startswith("MPL-"):
            return True, True
    if spdx in FREE_ALLOWLIST:
        return True, False
    return None, False


def _first_header(text):
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:120]
    return None


def _classify_license_header(text):
    """Return (free_class, free_but_review, header_line) from LICENSE text."""
    header_line = _first_header(text)
    lowered = text[:4000].lower()
    for keyword in NONFREE_HEADER_KEYWORDS:
        if keyword in lowered:
            return False, False, header_line
    for keyword, kind in FREE_HEADER_KEYWORDS:
        if keyword in lowered:
            return True, kind == "review", header_line
    return None, False, header_line


def _is_exception_permission(sentence, match):
    """True if a permission word is qualified as a rare exception or negated."""
    before = sentence[:match.start()]
    after = sentence[match.end():]
    return bool(
        _PERMISSION_EXCEPTION_BEFORE_RE.search(before)
        or _PERMISSION_EXCEPTION_AFTER_RE.search(after)
        or _PERMISSION_NEGATION_BEFORE_RE.search(before)
    )


def _is_negated_prohibition(sentence, match):
    """True if a prohibition match is negated (single or double negative)."""
    before = sentence[:match.start()]
    if _PROHIBITION_NEGATION_BEFORE_RE.search(before[-48:]):
        return True
    if re.match(r"(?i)^no\b", match.group(0)):
        after = sentence[match.end():]
        if _PROHIBITION_DOUBLE_NEGATION_AFTER_RE.search(after):
            return True
    return False


def _is_non_ai_generated_code(sentence, term):
    """True if a 'generated code' match refers to SDK/codegen output."""
    if term.group(0).lower().split() != ["generated", "code"]:
        return False
    return bool(_NON_AI_GENERATED_CODE_RE.search(sentence))


def _clause_bounds(sentence, pos):
    """Return (start, end) of the semicolon-delimited clause containing pos."""
    start = sentence.rfind(";", 0, pos) + 1
    end = sentence.find(";", pos)
    if end == -1:
        end = len(sentence)
    return start, end


def _is_qualified_prohibition(sentence):
    """True if the prohibition is a narrow restriction, not a blanket ban."""
    if _PROSE_BAN_RE.search(sentence) and not _AUTONOMY_QUALIFIER_RE.search(sentence):
        return False
    return bool(_QUALIFIED_PROHIBITION_RE.search(sentence))


def _sentence_evidence(sentence):
    evidence = " ".join(sentence.split())
    if len(evidence) > POLICY_EVIDENCE_MAX_CHARS:
        evidence = evidence[:POLICY_EVIDENCE_MAX_CHARS].rstrip()
    return evidence


def _classify_sentence(sentence):
    """Return (prohibited_evidence, permitted_evidence) for one sentence."""
    term_matches = [
        term for term in _AI_TERM_RE.finditer(sentence)
        if not _is_non_ai_generated_code(sentence, term)
    ]
    if not term_matches:
        return None, None
    prohibited = None
    permitted = None
    attribution_rule = bool(_ATTRIBUTION_RULE_RE.search(sentence))

    for match in _PROHIBITION_RE.finditer(sentence):
        if _is_negated_prohibition(sentence, match):
            continue
        if attribution_rule:
            # Attribution/metadata rules are not AI-contribution prohibitions,
            # and are not permission evidence either.
            return None, None
        clause_start, clause_end = _clause_bounds(sentence, match.start())
        clause_terms = [
            term for term in term_matches
            if clause_start <= term.start() < clause_end
        ]
        if not clause_terms:
            continue
        proximity = min(
            min(abs(match.start() - term.end()), abs(term.start() - match.end()))
            for term in clause_terms
        )
        if proximity <= POLICY_PROXIMITY_CHARS:
            prohibited = _sentence_evidence(sentence)
            break

    for term in term_matches:
        for match in _PERMISSION_RE.finditer(sentence):
            if _is_exception_permission(sentence, match):
                continue
            proximity = min(
                abs(match.start() - term.end()),
                abs(term.start() - match.end()),
            )
            if proximity <= POLICY_PROXIMITY_CHARS:
                permitted = _sentence_evidence(sentence)
                break
        if permitted is not None:
            break

    return prohibited, permitted


def classify_contributing_ai_policy(text):
    """Classify CONTRIBUTING text into (ai_policy, evidence).

    ai_policy is one of 'prohibited', 'permitted', 'not_mentioned', 'unclear'.
    """
    if not isinstance(text, str) or not text.strip():
        return "unclear", None
    prohibited = None
    permitted = None
    for line in text.splitlines():
        normalized = " ".join(line.split())
        if not normalized:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", normalized):
            bad, good = _classify_sentence(sentence)
            if bad is not None and not _is_qualified_prohibition(sentence):
                # Blanket prohibition: no permission elsewhere overrides it.
                return "prohibited", bad
            if bad is not None and prohibited is None:
                prohibited = bad
            if good is not None and permitted is None:
                permitted = good
    if prohibited is not None:
        if permitted is not None:
            # The prohibition was qualified and the document explicitly
            # permits AI, so the permission wins.
            return "permitted", permitted
        return "prohibited", prohibited
    if permitted is not None:
        return "permitted", permitted
    return "not_mentioned", None


def _decode_contributing_text(payload):
    """Return decoded first 64 KiB of payload content, or None if unavailable."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("content")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        decoded = base64.b64decode(raw)
    except Exception:
        return None
    return decoded[:CONTRIBUTING_MAX_BYTES].decode("utf-8", "replace")


def _fetch_contents_file(owner, repo, path, github_get, token):
    """Return (status, payload): status in {'present','missing','error'}."""
    try:
        payload, _ = github_get(f"/repos/{owner}/{repo}/contents/{path}", token)
    except RateLimitError:
        raise
    except GitHubError as exc:
        if exc.status == 404:
            return "missing", None
        return "error", None
    if isinstance(payload, list):
        return "missing", None
    if not isinstance(payload, dict):
        return "missing", None
    if payload.get("type") not in ("file", None):
        return "missing", None
    if payload.get("type") is None and "content" not in payload:
        return "missing", None
    return "present", payload


def _find_root_file(owner, repo, candidates, github_get, token):
    """Return (path_or_None, had_error)."""
    had_error = False
    for candidate in candidates:
        status, payload = _fetch_contents_file(owner, repo, candidate, github_get, token)
        if status == "present":
            return candidate, False
        if status == "error":
            had_error = True
    return None, had_error


def _fetch_tree_paths(owner, repo, branch, github_get, token):
    """Return a lower-cased set of every path in the default-branch tree.

    Returns None when the tree cannot be used (no branch, request error,
    malformed payload, or truncated listing), signalling callers to fall
    back to per-candidate probing.
    """
    if not isinstance(branch, str) or not branch:
        return None
    quoted = urllib.parse.quote(branch, safe="")
    try:
        payload, _ = github_get(
            f"/repos/{owner}/{repo}/git/trees/{quoted}?recursive=1", token
        )
    except RateLimitError:
        raise
    except GitHubError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("truncated") is True:
        return None
    tree = payload.get("tree")
    if not isinstance(tree, list):
        return None
    paths = set()
    for entry in tree:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if isinstance(path, str):
            paths.add(path.lower())
    return paths


def _first_tree_candidate(candidates, tree_paths):
    """Return the first candidate present in tree_paths, preserving its spelling."""
    for candidate in candidates:
        if candidate.lower() in tree_paths:
            return candidate
    return None


def scan_repo(url, github_get=github_get, *, token=None, now=datetime, exceptions=()):
    """Scan a GitHub repository via the API and return the lightweight response."""
    owner, repo = parse_repo_url(url)

    exceptions = list(exceptions or [])
    unknown_codes = [code for code in exceptions if code not in REASON_CODES]
    if unknown_codes:
        raise ValueError("unknown exception reason code(s): " + ", ".join(map(str, unknown_codes)))

    now_dt = _resolve_now(now)
    base = f"/repos/{owner}/{repo}"

    repo_data, _ = github_get(base, token)
    if not isinstance(repo_data, dict):
        raise GitHubError(0, "unexpected repository payload")

    signals = {}
    observed = {}
    unknown = []

    # --- license ---------------------------------------------------------
    lic_obj = repo_data.get("license")
    spdx = lic_obj.get("spdx_id") if isinstance(lic_obj, dict) else None
    free_class, free_but_review = _classify_spdx(spdx)
    file_header = None
    if free_class is None:
        status, payload = _fetch_contents_file(owner, repo, "LICENSE", github_get, token)
        if status == "present" and isinstance(payload, dict):
            raw = payload.get("content")
            text = ""
            if raw:
                try:
                    text = base64.b64decode(raw).decode("utf-8", "replace")
                except Exception:
                    text = ""
            if text:
                free_class, free_but_review, file_header = _classify_license_header(text)
            else:
                free_class, free_but_review = None, False
            if free_class is not True:
                inner = payload.get("license")
                inner_spdx = inner.get("spdx_id") if isinstance(inner, dict) else None
                if inner_spdx:
                    c2, r2 = _classify_spdx(inner_spdx)
                    if c2 is not None:
                        free_class, free_but_review = c2, r2
        elif status == "missing":
            free_class, free_but_review = False, False
        else:
            # LICENSE could not be read: unknown, which still triggers license_nonfree.
            free_class = None
            free_but_review = False
    signals["license"] = {
        "spdx": spdx,
        "file_header": file_header,
        "free_class": free_class,
        "free_but_review": bool(free_but_review),
    }
    observed["license"] = free_class is not None

    # Discover candidate files from one recursive tree listing; fall back to
    # per-candidate /contents probes when the tree is unavailable or truncated.
    tree_paths = _fetch_tree_paths(
        owner, repo, repo_data.get("default_branch"), github_get, token
    )

    # --- agent_guidance --------------------------------------------------
    if tree_paths is not None:
        ag_path = _first_tree_candidate(AGENT_GUIDANCE_CANDIDATES, tree_paths)
        ag_error = False
    else:
        ag_path, ag_error = _find_root_file(
            owner, repo, AGENT_GUIDANCE_CANDIDATES, github_get, token
        )
    if ag_path is not None:
        signals["agent_guidance"] = {"path": ag_path, "present": True}
        observed["agent_guidance"] = True
    elif ag_error:
        signals["agent_guidance"] = {"path": None, "present": None}
        observed["agent_guidance"] = False
    else:
        signals["agent_guidance"] = {"path": None, "present": False}
        observed["agent_guidance"] = True

    # --- contributing ----------------------------------------------------
    contrib_path = None
    contrib_payload = None
    contrib_error = False
    if tree_paths is not None:
        candidate = _first_tree_candidate(CONTRIBUTING_CANDIDATES, tree_paths)
        if candidate is not None:
            status, payload = _fetch_contents_file(
                owner, repo, candidate, github_get, token
            )
            if status == "present":
                contrib_path = candidate
                contrib_payload = payload
            elif status == "error":
                contrib_error = True
    else:
        for candidate in CONTRIBUTING_CANDIDATES:
            status, payload = _fetch_contents_file(owner, repo, candidate, github_get, token)
            if status == "present":
                contrib_path = candidate
                contrib_payload = payload
                break
            if status == "error":
                contrib_error = True
                break
    if contrib_path is not None:
        text = _decode_contributing_text(contrib_payload)
        if text is None:
            ai_policy, evidence = "unclear", None
        else:
            ai_policy, evidence = classify_contributing_ai_policy(text)
        signals["contributing"] = {
            "present": True,
            "path": contrib_path,
            "ai_policy": ai_policy,
            "evidence": evidence,
        }
        observed["contributing"] = True
    elif contrib_error:
        signals["contributing"] = {
            "present": None,
            "path": None,
            "ai_policy": None,
            "evidence": None,
        }
        observed["contributing"] = False
    else:
        signals["contributing"] = {
            "present": False,
            "path": None,
            "ai_policy": None,
            "evidence": None,
        }
        observed["contributing"] = True

    # --- has_issues / archived -------------------------------------------
    has_issues = repo_data.get("has_issues")
    if isinstance(has_issues, bool):
        signals["has_issues"] = {"value": has_issues}
        observed["has_issues"] = True
    else:
        signals["has_issues"] = {"value": None}
        observed["has_issues"] = False

    archived = repo_data.get("archived")
    if isinstance(archived, bool):
        signals["archived"] = {"value": archived}
        observed["archived"] = True
    else:
        signals["archived"] = {"value": None}
        observed["archived"] = False

    # --- outside_merges_90d ----------------------------------------------
    try:
        pulls, _ = github_get(
            f"/repos/{owner}/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page={PR_SAMPLE_SIZE}",
            token,
        )
        if not isinstance(pulls, list):
            raise GitHubError(0, "unexpected pulls payload")
        window = timedelta(days=WINDOW_DAYS)
        merged_count = 0
        durations = []
        sample_urls = []
        for pr in pulls[:PR_SAMPLE_SIZE]:
            if not isinstance(pr, dict):
                continue
            assoc = str(pr.get("author_association") or "").upper()
            if assoc in INSIDER_ASSOCIATIONS:
                continue
            user = pr.get("user") or {}
            if not isinstance(user, dict):
                user = {}
            if user.get("type") == "Bot":
                continue
            login = str(user.get("login") or "")
            if login.lower().endswith("[bot]"):
                continue
            merged_at = _parse_ts(pr.get("merged_at"))
            if merged_at is None:
                continue
            if not (timedelta(0) <= (now_dt - merged_at) <= window):
                continue
            merged_count += 1
            url_ = pr.get("html_url")
            if url_:
                sample_urls.append(url_)
            created_at = _parse_ts(pr.get("created_at"))
            if created_at is not None and merged_at >= created_at:
                durations.append((merged_at - created_at).total_seconds() / 86400.0)
        median_days = round(statistics.median(durations), 2) if durations else None
        signals["outside_merges_90d"] = {
            "merged": merged_count,
            "sampled": len(pulls),
            "median_days": median_days,
            "sample_urls": sample_urls,
        }
        observed["outside_merges_90d"] = True
    except RateLimitError:
        raise
    except GitHubError:
        signals["outside_merges_90d"] = {
            "merged": None,
            "sampled": None,
            "median_days": None,
            "sample_urls": [],
        }
        observed["outside_merges_90d"] = False

    # --- unassigned_bugs -------------------------------------------------
    try:
        issues, _ = github_get(f"/repos/{owner}/{repo}/issues?state=open&per_page=100", token)
        if not isinstance(issues, list):
            raise GitHubError(0, "unexpected issues payload")
        count = 0
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            if issue.get("pull_request"):
                continue
            if issue.get("assignees"):
                continue
            labels = issue.get("labels") or []
            names = []
            for label in labels:
                if isinstance(label, dict):
                    names.append(str(label.get("name") or "").lower())
                else:
                    names.append(str(label).lower())
            if "bug" in names:
                count += 1
        signals["unassigned_bugs"] = {"count": count}
        observed["unassigned_bugs"] = True
    except RateLimitError:
        raise
    except GitHubError:
        signals["unassigned_bugs"] = {"count": None}
        observed["unassigned_bugs"] = False

    # --- activity --------------------------------------------------------
    pushed_raw = repo_data.get("pushed_at")
    pushed_dt = _parse_ts(pushed_raw)
    pushed_at = pushed_dt.date().isoformat() if pushed_dt else None
    latest_release_days = None
    try:
        releases, _ = github_get(f"/repos/{owner}/{repo}/releases?per_page=10", token)
        if not isinstance(releases, list):
            raise GitHubError(0, "unexpected releases payload")
        release_dt = None
        for rel in releases:
            if not isinstance(rel, dict):
                continue
            release_dt = _parse_ts(rel.get("published_at")) or _parse_ts(rel.get("created_at"))
            if release_dt is not None:
                break
        if release_dt is not None:
            latest_release_days = max(0, (now_dt - release_dt).days)
        signals["activity"] = {"pushed_at": pushed_at, "latest_release_days": latest_release_days}
        observed["activity"] = pushed_dt is not None
    except RateLimitError:
        raise
    except GitHubError:
        signals["activity"] = {"pushed_at": pushed_at, "latest_release_days": None}
        observed["activity"] = False

    # --- near_fail -------------------------------------------------------
    near_fail = []

    def add(reason, evidence):
        near_fail.append({"reason": reason, "evidence": evidence, "waived": False})

    ag = signals["agent_guidance"]
    if ag["present"] is False:
        add("no_agent_guidance", "no AGENTS.md or equivalent at root")
    elif ag["present"] is None:
        add("no_agent_guidance", "agent guidance presence could not be determined")

    lic = signals["license"]
    if lic["free_class"] is not True:
        parts = [f"spdx={lic['spdx']}"]
        if lic["free_class"] is None:
            if lic["file_header"]:
                parts.append(f"LICENSE header unknown/unrecognized: {lic['file_header']}")
            else:
                parts.append("license unknown/unreadable (LICENSE file not verifiable)")
        elif lic["file_header"]:
            parts.append(f"LICENSE header={lic['file_header']}")
        add("license_nonfree", "; ".join(parts))

    contrib = signals["contributing"]
    if contrib["present"] is True and contrib.get("ai_policy") == "prohibited":
        add(
            "ai_contributions_prohibited",
            contrib.get("evidence") or "CONTRIBUTING prohibits AI contributions",
        )

    if signals["archived"]["value"] is True:
        add("archived", "repository is archived")
    if signals["has_issues"]["value"] is False:
        add("has_issues_false", "repository has issues disabled")

    om = signals["outside_merges_90d"]
    if owner != OWNER and om["merged"] == 0:
        add(
            "no_outside_merges_90d",
            f"0 outside-contributor merges in last 90 days (sampled {om['sampled']} closed PRs)",
        )

    # --- exceptions / waivers --------------------------------------------
    applied = []
    for code in exceptions:
        if code not in applied:
            applied.append(code)
    exception_set = set(exceptions)
    for entry in near_fail:
        if entry["reason"] in exception_set:
            entry["waived"] = True

    # --- fuzziness -------------------------------------------------------
    unknown = [name for name in SIGNALS if not observed.get(name, False)]
    observed_count = len(SIGNALS) - len(unknown)
    sample_size = om["sampled"] if isinstance(om["sampled"], int) else 0
    if observed_count == 8 and sample_size >= 10:
        level = "low"
    elif observed_count in (6, 7):
        level = "medium"
    else:
        level = "high"
    fuzziness = {
        "level": level,
        "observed": observed_count,
        "total": len(SIGNALS),
        "unknown": unknown,
        "sample_size": sample_size,
    }

    # --- band ------------------------------------------------------------
    if owner == OWNER:
        band = "own_repo"
        near_fail = []
    elif any(not entry["waived"] for entry in near_fail):
        band = "reject"
    elif level != "low":
        band = "borderline"
    else:
        band = "likely"

    return {
        "url": url,
        "owner": owner,
        "scanned_at": now_dt.isoformat(),
        "band": band,
        "fuzziness": fuzziness,
        "near_fail": near_fail,
        "exceptions_applied": applied,
        "signals": signals,
    }
