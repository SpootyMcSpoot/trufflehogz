#!/usr/bin/env python3
"""
TruffleHog findings -> per-repo GitHub issues, with diagnostics and false-positive filtering.

Key features
- Multi-threaded issue creation (ThreadPoolExecutor)
- Structured logging with per-thread context
- GitHub API retries with backoff and a simple global rate limiter
- Auto-labels based on detector type and severity; creates missing labels only when needed
- De-dupes repeated findings; only Verified==True are eligible for issues
- DRY-RUN support
- Sanitized console preview and Markdown summary (with commit/line links)
- Diagnostics for NDJSON (per-repo and merged)
- False-positive filtering via regex allow-list file (--exclude-patterns-file)
- Detailed per-repo subsection in summary (detector + link to commit/line)
- Optional errors NDJSON inclusion (HTTP errors etc.) into the summary

Environment
  GH_APP_ID              GitHub App ID (preferred)
  GH_APP_PRIVATE_KEY     GitHub App private key (PEM format)
  GH_APP_INSTALLATION_ID GitHub App installation ID
  GH_PAT                 GitHub Classic PAT with repo and read:org (fallback)
  GH_TOKEN               GitHub Actions token (fallback, also checks GITHUB_TOKEN)

CLI
  --ndjson PATH          TruffleHog NDJSON path (default: findings.ndjson)
  --run-url URL          Link back to the workflow run
  --max-workers N        Thread count (default: min(8, cpu_count()*2))
  --labels "a,b,c"       Extra labels to union with auto labels
  --dry-run              Do not write to GitHub
  --title-prefix STR     Issue title prefix (default: "[TruffleHog]")
  --log-level LEVEL      Logging level (default: INFO)
  --print-sanitized N    Print up to N sanitized VERIFIED finding lines to stdout
  --write-summary        Write a Markdown summary to GITHUB_STEP_SUMMARY
  --org STR              Optional org name for display in logs
  --errors-ndjson PATH   Optional NDJSON of errors (e.g., HTTP 401) to include in summary

Diagnostics
  --diag-dir PATH        Directory of per-repo .ndjson to inspect
  --diag-max-files N     Max number of files to print diagnostics for (default: 25)
  --diag-max-lines N     Max sanitized lines to print per file (default: 3)
  --validate             Print stats about --ndjson (total lines, bad lines, unique repos/detectors) and exit (read-only)

False-positive filtering
  --exclude-patterns-file PATH
                         Path to newline-delimited regexes (comments starting with #).
                         If a regex matches the composed check string for a finding,
                         that finding is ignored in logs, summary, and issue creation.

Summary detail controls
  --summary-detailed             Include a per-repo detailed subsection (detector + link)
  --summary-detailed-per-repo N  Max rows per repo in detailed subsection (default: 10)
  --summary-detailed-max N       Max total rows overall across all repos (default: 300)
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime
import json
import logging
import os
import random
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote as urlquote
from urllib.request import Request, urlopen

# Keep existing imports from trufflehog_scanner working for callers.
from trufflehogz.findings import (  # noqa: F401
    blame_link,
    commit_sha,
    compose_match_string,
    compute_findings_hash,
    deepget,
    extract_repo,
    file_path,
    find_repo,
    is_excluded,
    iter_ndjson,
    line_link,
    line_no,
    load_errors_ndjson,
    load_exclude_regexes,
    load_findings,
    make_finding_key,
    ndjson_stats,
    sanitize_repo,
    shortpath,
)
from trufflehogz.policy import (  # noqa: F401
    COMMENT_COMMANDS,
    DEFAULT_LABELS,
    DETECTOR_REMEDIATION,
    DETECTOR_SEVERITY,
    DETECTOR_TYPES,
    SEVERITY_ORDER,
    SUPPRESSION_LABEL_NAMES,
    SUPPRESSION_LABELS,
    _severity_rank,
    highest_severity,
    labels_for_items,
    normalize_detector,
)
from trufflehogz.report import (  # noqa: F401
    _print_one_sanitized,
    build_issue_body,
    print_sanitized_preview,
    write_markdown_summary,
)

try:
    import jwt

    JWT_AVAILABLE = True
except ImportError:
    JWT_AVAILABLE = False
    logging.warning("PyJWT not available, GitHub App authentication disabled")

# ---------------------------- Helper functions ----------------------------


def _safe_int_env(name: str, default: int) -> int:
    """Safely parse an integer environment variable, returning default on failure."""
    try:
        return int(os.environ.get(name, str(default)))
    except (ValueError, TypeError):
        return default


# ---------------------------- Configuration constants ----------------------------

API_BASE = "https://api.github.com"

# API rate limiting and retry configuration
DEFAULT_RATE_LIMIT_PER_SEC = 4.0  # GitHub API calls per second
DEFAULT_API_TIMEOUT_SEC = 30  # Timeout for individual API calls
DEFAULT_MAX_RETRIES = 5  # Maximum retry attempts for failed API calls
DEFAULT_BACKOFF_BASE = 1.5  # Exponential backoff base multiplier
MAX_BACKOFF_SEC = 16.0  # Maximum backoff sleep time

# Issue deduplication window
DEFAULT_ISSUE_DEDUP_DAYS = 7  # Days to search for existing issues

# ---------------------------- Rate limiting ----------------------------


class RateLimiter:
    def __init__(self, calls_per_sec: float = DEFAULT_RATE_LIMIT_PER_SEC):
        self.interval = 1.0 / max(0.1, abs(calls_per_sec) if calls_per_sec else DEFAULT_RATE_LIMIT_PER_SEC)
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self) -> None:
        # Calculate wait time while holding lock, then release before sleeping
        # to avoid blocking other threads unnecessarily
        wait_for = 0.0
        with self.lock:
            now = time.time()
            wait_for = self.last + self.interval - now
            if wait_for > 0:
                self.last = now + wait_for  # Reserve our slot
            else:
                self.last = now
        if wait_for > 0:
            time.sleep(wait_for)


GLOBAL_LIMITER = RateLimiter(calls_per_sec=DEFAULT_RATE_LIMIT_PER_SEC)

# ---------------------------- GitHub App Authentication ----------------------------


def get_github_app_token(app_id: str, private_key: str, installation_id: str) -> str:
    """
    Generate installation access token from GitHub App credentials.

    Returns: Installation access token (valid for 1 hour)
    """
    if not JWT_AVAILABLE:
        raise RuntimeError("PyJWT is required for GitHub App authentication. Install with: pip install PyJWT")

    # Create JWT for app authentication
    now = int(time.time())
    payload = {
        "iat": now,
        "exp": now + (10 * 60),  # JWT expires in 10 minutes
        "iss": app_id,
    }

    jwt_token = jwt.encode(payload, private_key, algorithm="RS256")

    # Exchange JWT for installation access token
    GLOBAL_LIMITER.wait()
    headers = {
        "Authorization": f"Bearer {jwt_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    url = f"{API_BASE}/app/installations/{installation_id}/access_tokens"
    req = Request(url, method="POST", headers=headers)

    try:
        with urlopen(req, timeout=DEFAULT_API_TIMEOUT_SEC) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            token = data.get("token")
            if not token:
                raise ValueError("No token in GitHub App response")
            logging.info("Successfully authenticated with GitHub App (installation_id=%s)", installation_id)
            return token
    except HTTPError as e:
        logging.error("Failed to authenticate with GitHub App: HTTP %d", e.code)
        raise
    except Exception as e:
        logging.error("Failed to authenticate with GitHub App: %s", e)
        raise


def get_auth_token() -> str:
    """
    Get authentication token from either GitHub App or PAT.

    Priority:
    1. GitHub App (GH_APP_ID + GH_APP_PRIVATE_KEY + GH_APP_INSTALLATION_ID)
    2. Classic PAT (GH_PAT)
    3. GitHub Actions token (GH_TOKEN or GITHUB_TOKEN)

    Returns: Authentication token
    Raises: ValueError if no authentication method available
    """
    app_id = os.environ.get("GH_APP_ID")
    private_key = os.environ.get("GH_APP_PRIVATE_KEY")
    installation_id = os.environ.get("GH_APP_INSTALLATION_ID")

    if app_id and private_key and installation_id:
        try:
            return get_github_app_token(app_id, private_key, installation_id)
        except Exception as e:
            logging.warning("GitHub App authentication failed, falling back to PAT: %s", e)

    pat = os.environ.get("GH_PAT")
    if pat:
        logging.info("Authenticating with PAT")
        return pat

    # Also check GH_TOKEN and GITHUB_TOKEN for GitHub Actions compatibility
    gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if gh_token:
        logging.info("Authenticating with GH_TOKEN/GITHUB_TOKEN")
        return gh_token

    raise ValueError(
        "No authentication method available. Set either GH_PAT, GH_TOKEN, or GitHub App credentials (GH_APP_ID, GH_APP_PRIVATE_KEY, GH_APP_INSTALLATION_ID)"
    )


# ---------------------------- Logging ----------------------------


def setup_logging(level: str = "INFO") -> None:
    """Configure root logger with timestamp, level, thread, and function context."""
    lvl = getattr(logging, level.upper(), logging.INFO)
    fmt = "%(asctime)s %(levelname)s %(threadName)s %(funcName)s: %(message)s"
    logging.basicConfig(level=lvl, format=fmt)


# ---------------------------- GitHub API ----------------------------


class GHClient:
    """GitHub API client with rate limiting, retries, and multi-org App auth.

    Wraps urllib to call the GitHub REST API. Supports both PAT and GitHub App
    authentication. For App auth, tokens are org-scoped: call for_org() to get
    a client with the correct installation token for a given org.

    All mutating calls (POST/PATCH/PUT/DELETE) are skipped in dry_run mode.
    GET calls always execute (needed for dedup checks even in dry-run).
    """

    def __init__(self, token: str, dry_run: bool = False, app_id: str = "", app_private_key: str = ""):
        self.token = token
        self.api_base = API_BASE
        self.dry_run = dry_run
        self._app_id = app_id
        self._app_private_key = app_private_key
        self._org_token_cache: Dict[
            str, str
        ] = {}  # org -> installation access token (GIL-safe for simple dict ops; worst case is a duplicate token mint)

    def _get_installation_for_org(self, org: str) -> int:
        """Look up the GitHub App installation ID for a given org via the App JWT."""
        if not JWT_AVAILABLE:
            raise RuntimeError("PyJWT required for multi-org App auth")
        now = int(time.time())
        payload = {"iat": now, "exp": now + (10 * 60), "iss": self._app_id}
        jwt_token = jwt.encode(payload, self._app_private_key, algorithm="RS256")

        GLOBAL_LIMITER.wait()
        url = f"{self.api_base}/orgs/{org}/installation"
        req = Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {jwt_token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        with urlopen(req, timeout=DEFAULT_API_TIMEOUT_SEC) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            installation_id = data.get("id")
            logging.info("Found installation %s for org %s", installation_id, org)
            return installation_id

    def for_org(self, org: str) -> "GHClient":
        """Return a GHClient with an installation token scoped to the target org.

        GitHub App installation tokens are org-scoped: a token minted for org A
        cannot access private repos in org B.  When the scanner processes findings
        across multiple orgs, each org needs its own token.

        Falls back to the default token when App credentials are not available
        (e.g. PAT-based auth) or when the lookup fails.
        """
        if not self._app_id or not self._app_private_key:
            return self  # PAT auth — token already works cross-org

        if org in self._org_token_cache:
            return GHClient(token=self._org_token_cache[org], dry_run=self.dry_run)

        try:
            installation_id = self._get_installation_for_org(org)
            token = get_github_app_token(self._app_id, self._app_private_key, str(installation_id))
            self._org_token_cache[org] = token
            logging.info("Obtained org-scoped token for %s (installation=%s)", org, installation_id)
            return GHClient(token=token, dry_run=self.dry_run)
        except Exception as e:
            logging.warning("Failed to get org-scoped token for %s, using default: %s", org, e)
            return self

    def _req(self, method: str, path: str, payload: Optional[dict], attempt: int) -> dict:
        """Execute a single HTTP request against the GitHub API.

        Waits on the global rate limiter before each call. Returns parsed JSON.
        Raises HTTPError or URLError on failure (caller handles retries).
        """
        GLOBAL_LIMITER.wait()
        url = f"{self.api_base}{path}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        try:
            with urlopen(req, timeout=DEFAULT_API_TIMEOUT_SEC) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body.strip() else {}
        except HTTPError as e:
            reset_hint = e.headers.get("X-RateLimit-Reset")
            remain = e.headers.get("X-RateLimit-Remaining")
            logging.warning(
                "HTTPError %s on %s %s (remain=%s reset=%s attempt=%d)",
                e.code,
                method,
                path,
                remain,
                reset_hint,
                attempt,
            )
            raise
        except URLError as e:
            logging.warning("URLError on %s %s attempt=%d error=%s", method, path, attempt, e)
            raise

    def call(
        self,
        method: str,
        path: str,
        payload: Optional[dict] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
    ) -> dict:
        """Call the GitHub API with automatic retries and exponential backoff.

        Certain HTTP status codes (400, 401, 404, 422) are not retried because
        they indicate permanent errors (bad request, auth failure, not found,
        validation error). All other errors are retried up to max_retries times.
        """
        if self.dry_run and method.upper() in ("POST", "PATCH", "PUT", "DELETE"):
            logging.info("DRY RUN: %s %s payload=%s", method, path, payload)
            return {}
        for attempt in range(1, max_retries + 1):
            try:
                return self._req(method, path, payload, attempt)
            except HTTPError as e:
                if e.code in (400, 401, 404, 422):
                    # Bubble known errors (e.g., 401 auth, 404 no permission to labels)
                    raise
                if attempt >= max_retries:
                    logging.error("Max retries reached for %s %s", method, path)
                    raise
                sleep_s = min(MAX_BACKOFF_SEC, backoff_base**attempt) + random.uniform(0, 0.5)
                time.sleep(sleep_s)
            except URLError:
                if attempt >= max_retries:
                    logging.error("Max retries reached for %s %s", method, path)
                    raise
                sleep_s = min(MAX_BACKOFF_SEC, backoff_base**attempt) + random.uniform(0, 0.5)
                time.sleep(sleep_s)
        return {}

    def repo_meta(self, repo: str) -> Optional[dict]:
        try:
            return self.call("GET", f"/repos/{repo}", None)
        except HTTPError as e:
            logging.warning("Failed to get repo meta for %s: HTTP %d", repo, e.code)
            return None

    def search_issue_by_title(self, repo: str, title: str) -> bool:
        """
        Search for an issue (open or closed) by exact title match using Issues API.

        Note: Uses /repos/{repo}/issues instead of /search/issues because
        fine-grained PATs may not have access to the Search API.

        Searches both open and closed issues to prevent re-creating issues
        for findings that were previously reported.
        """
        try:
            # Check both open and closed issues (state=all)
            # We check first 2 pages (60 issues) to cover recent history
            for page in [1, 2]:
                data = self.call("GET", f"/repos/{repo}/issues?state=all&per_page=30&page={page}", None)
                if isinstance(data, list):
                    for issue in data:
                        if isinstance(issue, dict) and issue.get("title") == title:
                            state = issue.get("state", "unknown")
                            logging.info(
                                "Found existing issue in %s with title: %s (state=%s)", repo, title, state
                            )
                            return True
                    # If we got fewer than 30 results, no need to check next page
                    if len(data) < 30:
                        break
            return False
        except HTTPError as e:
            logging.warning("Failed to list issues in %s: HTTP %d (may create duplicate)", repo, e.code)
            return False

    def search_recent_issues(
        self, repo: str, title_pattern: str, days: int = DEFAULT_ISSUE_DEDUP_DAYS
    ) -> bool:
        return self._recent_match(repo, title_pattern, days)

    def search_recent_issues_with_hash(
        self, repo: str, title_pattern: str, hash_pattern: str, days: int = DEFAULT_ISSUE_DEDUP_DAYS
    ) -> bool:
        return self._recent_match(repo, title_pattern, days, hash_pattern)

    def _recent_match(self, repo: str, title: str, days: int, finding_hash: Optional[str] = None) -> bool:
        """Include closed issues only for a specific findings hash."""
        state = "open" if finding_hash is None else "all"
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
        path = f"/repos/{repo}/issues?state={state}&sort=created&direction=desc&per_page=30"
        try:
            for page in (1, 2):
                issues = self.call("GET", f"{path}&page={page}", None)
                if not isinstance(issues, list):
                    break
                for issue in issues:
                    if not isinstance(issue, dict):
                        continue
                    name = issue.get("title") or ""
                    if title not in name or (finding_hash is not None and finding_hash not in name):
                        continue
                    try:
                        created = datetime.datetime.fromisoformat(issue["created_at"].replace("Z", "+00:00"))
                    except (KeyError, AttributeError, ValueError, TypeError):
                        continue
                    if created.tzinfo is not None and created >= cutoff:
                        logging.info("Found matching recent issue in %s", repo)
                        return True
                if len(issues) < 30:
                    break
        except HTTPError as exc:
            logging.warning("Failed to list recent issues in %s: HTTP %d", repo, exc.code)
        return False

    def get_labels(self, repo: str) -> List[str]:
        names: List[str] = []
        page = 1
        max_pages = 10  # Guard against infinite loops (1000 labels should be enough)
        while page <= max_pages:
            data = self.call("GET", f"/repos/{repo}/labels?per_page=100&page={page}", None)
            if not isinstance(data, list) or not data:
                break
            names.extend([x.get("name", "") for x in data if isinstance(x, dict)])
            if len(data) < 100:
                break
            page += 1
        return [n for n in names if n]

    def create_labels_if_needed(self, repo: str, labels: List[str]) -> None:
        """E2: POST-first strategy — try to create, treat 422/409 as 'already exists'.
        Eliminates the GET /labels pagination entirely."""
        for lbl in labels:
            try:
                self.call("POST", f"/repos/{repo}/labels", {"name": lbl})
                logging.info("Created label %s in %s", lbl, repo)
            except HTTPError as e:
                if e.code in (409, 422):
                    pass  # Label already exists — expected
                else:
                    logging.warning("Could not create label %s in %s (HTTP %d)", lbl, repo, e.code)

    def create_issue(self, repo: str, title: str, body: str, labels: Optional[List[str]] = None) -> dict:
        payload: Dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
        if self.dry_run:
            logging.info("DRY RUN: would create issue in %s title=%s labels=%s", repo, title, labels)
            return {"number": 0, "html_url": "(dry-run)"}
        try:
            result = self.call("POST", f"/repos/{repo}/issues", payload)
            logging.info("Successfully created issue in %s: %s", repo, result.get("html_url", ""))
            return result
        except HTTPError as e:
            logging.error("Failed to create issue in %s: HTTP %d - %s", repo, e.code, e.reason)
            raise

    def verify_issue_exists(self, repo: str, issue_number: int) -> bool:
        """Verify that a created issue actually exists by fetching it back."""
        if self.dry_run or issue_number <= 0:
            return self.dry_run
        try:
            data = self.call("GET", f"/repos/{repo}/issues/{issue_number}", None)
            if isinstance(data, dict) and data.get("number") == issue_number:
                logging.info(
                    "Verified issue #%d exists in %s (state=%s)", issue_number, repo, data.get("state", "?")
                )
                return True
            logging.warning(
                "Verification failed for issue #%d in %s: unexpected response", issue_number, repo
            )
            return False
        except HTTPError as e:
            logging.error("Verification failed for issue #%d in %s: HTTP %d", issue_number, repo, e.code)
            return False

    def create_suppression_labels(self, repo: str) -> None:
        """Create the suppression labels (with colors and descriptions) in the target repo.
        Uses POST-first strategy; 422/409 means label already exists."""
        for label_name, props in SUPPRESSION_LABELS.items():
            try:
                self.call(
                    "POST",
                    f"/repos/{repo}/labels",
                    {
                        "name": label_name,
                        "color": props["color"],
                        "description": props["description"],
                    },
                )
                logging.info("Created suppression label %s in %s", label_name, repo)
            except HTTPError as e:
                if e.code in (409, 422):
                    pass  # Already exists
                else:
                    logging.warning(
                        "Could not create suppression label %s in %s (HTTP %d)", label_name, repo, e.code
                    )

    def get_suppressed_hashes(self, repo: str, title_prefix: str = "[TruffleHog]") -> set:
        """Fetch findings hashes from issues that have suppression labels.

        Returns a set of hash strings. If the current scan's findings hash
        is in this set, the scanner should skip issue creation for that repo.

        Searches issues labeled with any of SUPPRESSION_LABEL_NAMES, extracts
        the 8-char hex hash from the title pattern: [TruffleHog] Secrets scan report (HASH)
        """
        suppressed: set = set()
        hash_re = re.compile(r"\(([a-f0-9]{8})\)\s*$")

        for label in SUPPRESSION_LABEL_NAMES:
            try:
                encoded_label = urlquote(label, safe="")
                for page in [1, 2]:
                    data = self.call(
                        "GET",
                        f"/repos/{repo}/issues?state=all&labels={encoded_label}&per_page=30&page={page}",
                        None,
                    )
                    if not isinstance(data, list):
                        break
                    for issue in data:
                        if not isinstance(issue, dict):
                            continue
                        title = issue.get("title", "")
                        if title_prefix not in title:
                            continue
                        m = hash_re.search(title)
                        if m:
                            suppressed.add(m.group(1))
                    if len(data) < 30:
                        break
            except HTTPError as e:
                logging.warning("Failed to check suppression label %s in %s: HTTP %d", label, repo, e.code)

        if suppressed:
            logging.info("Found %d suppressed finding hash(es) in %s: %s", len(suppressed), repo, suppressed)
        return suppressed

    def process_comment_commands(self, repo: str, title_prefix: str = "[TruffleHog]") -> int:
        """Scan open TruffleHog issues for /trufflehog comment commands.

        When a comment contains a recognized command (e.g., '/trufflehog false-positive'),
        the corresponding label is applied to the issue automatically. This allows teams
        to suppress findings via comments without needing the label sidebar.

        Returns the number of labels applied.
        """
        if self.dry_run:
            logging.info("DRY RUN: would process comment commands in %s", repo)
            return 0

        applied = 0
        try:
            for page in [1, 2]:
                data = self.call(
                    "GET",
                    f"/repos/{repo}/issues?state=open&per_page=30&page={page}",
                    None,
                )
                if not isinstance(data, list):
                    break
                for issue in data:
                    if not isinstance(issue, dict):
                        continue
                    title = issue.get("title", "")
                    if title_prefix not in title:
                        continue

                    # Get existing labels on this issue
                    existing_labels = set()
                    for lbl in issue.get("labels", []):
                        if isinstance(lbl, dict):
                            existing_labels.add(lbl.get("name", ""))

                    issue_number = issue.get("number")
                    if not issue_number:
                        continue

                    # Fetch comments for this issue
                    try:
                        comments = self.call(
                            "GET",
                            f"/repos/{repo}/issues/{issue_number}/comments?per_page=100",
                            None,
                        )
                        if not isinstance(comments, list):
                            continue

                        for comment in comments:
                            if not isinstance(comment, dict):
                                continue
                            body = (comment.get("body") or "").strip().lower()
                            for cmd, label in COMMENT_COMMANDS.items():
                                if body.startswith(cmd) and label not in existing_labels:
                                    try:
                                        self.call(
                                            "POST",
                                            f"/repos/{repo}/issues/{issue_number}/labels",
                                            {"labels": [label]},
                                        )
                                        logging.info(
                                            "Applied label %s to %s#%d via comment command",
                                            label,
                                            repo,
                                            issue_number,
                                        )
                                        existing_labels.add(label)
                                        applied += 1
                                    except HTTPError as e:
                                        logging.warning(
                                            "Failed to apply label %s to %s#%d: HTTP %d",
                                            label,
                                            repo,
                                            issue_number,
                                            e.code,
                                        )
                    except HTTPError as e:
                        logging.warning(
                            "Failed to fetch comments for %s#%d: HTTP %d", repo, issue_number, e.code
                        )

                if len(data) < 30:
                    break
        except HTTPError as e:
            logging.warning("Failed to list issues in %s for comment commands: HTTP %d", repo, e.code)

        if applied > 0:
            logging.info("Applied %d label(s) from comment commands in %s", applied, repo)
        return applied


def repo_is_actionable(meta: Optional[dict]) -> bool:
    """Return True if the repo is accessible and not archived/disabled.

    We skip repos that can't receive issues -- archived repos reject
    issue creation with 422, and disabled repos are inaccessible.
    """
    if not meta:
        return False
    if meta.get("archived"):
        logging.info("Repo archived, skipping")
        return False
    if not meta.get("has_issues", True):
        logging.info("Issues disabled, skipping")
        return False
    return True


def process_repo(
    repo: str,
    items: List[Dict[str, Any]],
    gh: GHClient,
    title_prefix: str,
    run_url: str,
    extra_labels: Optional[List[str]],
    dry_run: bool,
    scanner_repo: str = "",
    force_create: bool = False,
) -> Tuple[str, Optional[bool]]:
    """Process findings for a single repo: dedup check, label setup, issue creation.

    This is the per-repo worker function called from a ThreadPoolExecutor.
    It performs the full lifecycle:
    1. Get an org-scoped token (GitHub App only)
    2. Verify the repo is accessible and not archived
    3. Process any pending /trufflehog comment commands on existing issues
    4. Compute a deterministic hash of the findings for deduplication
    5. Check suppression labels and existing issues (skippable with force_create)
    6. Create labels, then the issue itself
    7. Verify the issue actually exists via GET-back check

    Returns: (repo_name, result) where result is True (created), False (failed),
             or None (skipped/deduped -- not an error)
    """
    # Get an org-scoped token for the target repo's org (no-op for PAT auth)
    org = repo.split("/")[0] if "/" in repo else ""
    if org:
        gh = gh.for_org(org)
    logging.info("Processing repo %s with %d finding(s)", repo, len(items))
    meta = gh.repo_meta(repo)
    if not repo_is_actionable(meta):
        return (repo, None)

    # Process any /trufflehog comment commands on existing issues (applies labels)
    try:
        gh.process_comment_commands(repo, title_prefix)
    except Exception as e:
        logging.warning("Comment command processing failed for %s: %s", repo, e)

    # I9/E6: Compute unique hash; title uses hash only (no date) for cheaper dedup
    findings_hash = compute_findings_hash(items)
    title = f"{title_prefix} Secrets scan report ({findings_hash})"

    if not force_create:
        # Check suppression labels: if an existing issue with this hash has been
        # labeled false-positive/accepted-risk/wont-fix, skip issue creation
        suppressed_hashes = gh.get_suppressed_hashes(repo, title_prefix)
        if findings_hash in suppressed_hashes:
            logging.info(
                "Finding hash %s is suppressed in %s (labeled false-positive/accepted-risk/wont-fix)",
                findings_hash,
                repo,
            )
            return (repo, None)

        # Primary: exact title match (hash-based, date-free) — 1-2 API calls
        if gh.search_issue_by_title(repo, title):
            logging.info("Issue already exists for %s with same findings (hash=%s)", repo, findings_hash)
            return (repo, None)

        # Secondary: search for issues with same hash within 90 days (2 pages max)
        title_pattern = f"{title_prefix} Secrets scan report"
        hash_pattern = f"({findings_hash})"
        if gh.search_recent_issues_with_hash(repo, title_pattern, hash_pattern, days=90):
            logging.info(
                "Issue already exists in %s with same findings (hash=%s), skipping", repo, findings_hash
            )
            return (repo, None)
    else:
        logging.info("Force-create enabled, skipping deduplication checks")

    auto = labels_for_items(items, extra_labels)
    try:
        gh.create_labels_if_needed(repo, auto)
    except HTTPError as e:
        logging.warning(
            "Skipping label creation in %s due to HTTP %d; continuing to issue body.", repo, e.code
        )

    # Create suppression labels so team can use them immediately
    try:
        gh.create_suppression_labels(repo)
    except Exception as e:
        logging.warning("Suppression label creation failed in %s: %s", repo, e)

    body = build_issue_body(repo, items, run_url, scanner_repo, findings_hash=findings_hash)
    try:
        created = gh.create_issue(repo, title, body, auto) or {}
        issue_number = created.get("number")
        if issue_number and isinstance(issue_number, int) and issue_number > 0:
            # Post-creation verification: confirm the issue actually exists
            if gh.verify_issue_exists(repo, issue_number):
                logging.info("Created and verified issue in %s number=%s", repo, issue_number)
                return (repo, True)
            else:
                logging.error(
                    "Issue #%d was reportedly created in %s but verification FAILED", issue_number, repo
                )
                return (repo, False)
        elif gh.dry_run:
            logging.info("DRY RUN: would create issue in %s", repo)
            return (repo, True)
        else:
            logging.error("Issue creation in %s returned no valid issue number: %s", repo, created)
            return (repo, False)
    except HTTPError as e:
        logging.warning("Failed to create issue in %s: HTTP %d", repo, e.code)
        return (repo, False)


# ---------------------------- Diagnostics helpers ----------------------------


def diagnose_findings_dir(
    diag_dir: str,
    org: str,
    max_files: int,
    max_lines: int,
    exclude_regexes: Optional[List[re.Pattern]] = None,
) -> None:
    """Print quick diagnostics for per-repo NDJSON files."""
    if not diag_dir or not os.path.isdir(diag_dir):
        logging.info("[%s] diag dir not found: %s", org, diag_dir)
        return

    printed = 0
    for root, _dirs, files in os.walk(diag_dir):
        for fn in sorted(files):
            if not fn.endswith(".ndjson") or printed >= max_files:
                continue
            path = os.path.join(root, fn)
            print(f"[{org}] diag file: {path} bytes={os.path.getsize(path)}")

            c = 0
            for obj in iter_ndjson(path):
                if c >= max_lines:
                    break
                _print_one_sanitized(obj, org)
                c += 1
            printed += 1


# ---------------------------- CLI and main ----------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--ndjson", default="findings.ndjson")
    p.add_argument("--run-url", default="")
    p.add_argument("--scanner-repo", default="", help="GitHub repository with remediation docs (org/repo)")
    p.add_argument("--max-workers", type=int, default=0)
    p.add_argument("--labels", default="")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--title-prefix", default="[TruffleHog]")
    p.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    p.add_argument("--print-sanitized", type=int, default=_safe_int_env("MAX_FINDING_LOG_LINES", 0))
    p.add_argument("--write-summary", action="store_true")
    p.add_argument("--org", default=os.environ.get("ORG", ""))

    # Diagnostics
    p.add_argument("--diag-dir", default="")
    p.add_argument("--diag-max-files", type=int, default=25)
    p.add_argument("--diag-max-lines", type=int, default=3)
    p.add_argument("--validate", action="store_true")

    # False positives
    p.add_argument("--exclude-patterns-file", default=None)

    # Summary details
    p.add_argument("--summary-detailed", action="store_true")
    p.add_argument("--summary-detailed-per-repo", type=int, default=10)
    p.add_argument("--summary-detailed-max", type=int, default=300)

    # Errors NDJSON (optional)
    p.add_argument("--errors-ndjson", default=None)

    # Testing flags
    p.add_argument(
        "--include-unverified",
        action="store_true",
        help="Include unverified findings for issue creation (for testing only)",
    )
    p.add_argument(
        "--target-repo",
        default=None,
        help="Override target repo for issue creation (for self-test, e.g. 'org/repo')",
    )
    p.add_argument(
        "--force-create",
        action="store_true",
        help="Skip deduplication checks and always create issues (for testing only)",
    )
    return p.parse_args()


def main() -> int:
    """Entry point: parse args, load findings, create issues, write summary.

    Execution flow:
    1. Load false-positive regex patterns
    2. Run optional diagnostics (--diag-dir) and preview (--print-sanitized)
    3. If --validate: print stats and exit
    4. Authenticate (GitHub App > PAT > GITHUB_TOKEN)
    5. Load verified findings from NDJSON, grouped by repo
    6. Dispatch process_repo() via ThreadPoolExecutor (one thread per repo)
    7. Write summary to GITHUB_STEP_SUMMARY with actual created/failed counts
    8. Exit 0 on success, 2 if any issue creation failed
    """
    args = parse_args()
    setup_logging(args.log_level)

    # Load FP regexes
    exclude_regexes = load_exclude_regexes(args.exclude_patterns_file)

    # Diagnostics for per-repo files (raw, not filtered)
    if args.diag_dir:
        try:
            diagnose_findings_dir(args.diag_dir, args.org, args.diag_max_files, args.diag_max_lines)
        except Exception as e:
            logging.warning("diagnose_findings_dir failed: %s", e)

    # Optional preview for merged NDJSON (filtered by exclude patterns + Verified)
    if os.path.exists(args.ndjson):
        try:
            print_sanitized_preview(args.ndjson, args.org, args.print_sanitized, exclude_regexes)
        except Exception as e:
            logging.warning("Sanitized preview failed: %s", e)

    # Read-only validation stats
    if args.validate:
        try:
            total, bad, repo_cnt, det_cnt = ndjson_stats(args.ndjson, exclude_regexes, args.org)
            logging.info(
                "[%s] stats: lines=%d bad=%d unique_repos=%d unique_detectors=%d",
                args.org,
                total,
                bad,
                repo_cnt,
                det_cnt,
            )
        except Exception as e:
            logging.warning("validate stats failed: %s", e)
        return 0

    # If this invocation is clearly diagnostics-only (no summary requested and no NDJSON), exit quietly.
    if args.diag_dir and not args.write_summary and not os.path.exists(args.ndjson):
        logging.info("[%s] diagnostics-only run; no merged NDJSON to process", args.org)
        return 0

    def write_summary(**results):
        if not args.write_summary or not os.path.exists(args.ndjson):
            return
        try:
            write_markdown_summary(
                args.ndjson,
                args.org,
                exclude_regexes,
                include_detailed=args.summary_detailed,
                detailed_per_repo=max(1, args.summary_detailed_per_repo),
                detailed_max_total=max(1, args.summary_detailed_max),
                errors_path=args.errors_ndjson,
                target_repo=args.target_repo,
                **results,
            )
        except Exception as exc:
            logging.warning("Summary generation failed: %s", exc)

    try:
        token = get_auth_token()
    except ValueError as e:
        logging.info("Skipping issue creation: %s", e)
        write_summary()
        return 0

    # Allow findings without repo metadata when --target-repo is specified (e.g., filesystem scans)
    allow_no_repo = bool(args.target_repo)
    findings = load_findings(
        args.ndjson, exclude_regexes, include_unverified=args.include_unverified, allow_no_repo=allow_no_repo
    )
    if not findings:
        if args.include_unverified:
            logging.info("No findings detected after filtering; no issues created")
        else:
            logging.info("No verified findings detected after filtering; no issues created")
        write_summary()
        return 0

    app_id = os.environ.get("GH_APP_ID", "")
    app_private_key = os.environ.get("GH_APP_PRIVATE_KEY", "")
    gh = GHClient(token=token, dry_run=args.dry_run, app_id=app_id, app_private_key=app_private_key)
    extra_labels = [s.strip() for s in args.labels.split(",") if s.strip()] if args.labels else None
    max_workers = args.max_workers or max(1, min(8, (os.cpu_count() or 2) * 2))

    # If --target-repo is set, consolidate all findings into a single issue for that repo
    if args.target_repo:
        all_items = []
        for repo, items in findings.items():
            # Annotate each item with its original repo for the issue body
            for item in items:
                item["original_repo"] = repo
            all_items.extend(items)
        findings = {args.target_repo: all_items}
        logging.info(
            "Using target-repo override: %s (consolidated %d findings)", args.target_repo, len(all_items)
        )

    created_count = 0
    skipped_count = 0
    failed_repos: List[str] = []
    with cf.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="issue") as pool:
        futures = {}
        for repo, items in findings.items():
            fut = pool.submit(
                process_repo,
                repo,
                items,
                gh,
                args.title_prefix,
                args.run_url,
                extra_labels,
                args.dry_run,
                args.scanner_repo,
                args.force_create,
            )
            futures[fut] = repo
        for fut in cf.as_completed(futures):
            try:
                repo, result = fut.result()
                if result is True:
                    created_count += 1
                elif result is None:
                    skipped_count += 1
                else:
                    failed_repos.append(repo)
            except Exception as e:
                failed_repos.append(futures[fut])
                logging.error("Worker failed for %s: %s", futures[fut], e)

    logging.info(
        "Issues created: %d, skipped/deduped: %d, failed: %d", created_count, skipped_count, len(failed_repos)
    )

    write_summary(
        created_count=created_count if not args.dry_run else None,
        skipped_count=skipped_count if not args.dry_run else None,
        failed_repos=failed_repos if not args.dry_run else None,
    )

    # Exit non-zero if any issue creation failed (so the workflow step fails)
    if failed_repos and not args.dry_run:
        logging.error("Issue creation failed for %d repo(s): %s", len(failed_repos), ", ".join(failed_repos))
        return 2
    return 0


def _secure_entrypoint():
    try:
        code = main()
    except KeyboardInterrupt:
        logging.error("Interrupted by user")
        code = 130
    except Exception as e:
        logging.exception("Fatal error: %s", e)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    _secure_entrypoint()
