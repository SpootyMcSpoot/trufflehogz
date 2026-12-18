from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from typing import Any, Dict, Generator, List, Optional, Tuple
from urllib.parse import quote as urlquote
from urllib.parse import urlparse

# ---------------------------- Helpers to read fields ----------------------------


def deepget(obj: Dict[str, Any], path: List[str]) -> Optional[Any]:
    cur: Any = obj
    for k in path:
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        else:
            return None
    return cur


def sanitize_repo(repo: str) -> str:
    if not repo or "/" not in repo:
        return repo or ""
    owner, name = repo.split("/", 1)
    if name.lower().endswith(".git"):
        name = name[:-4]
    return f"{owner}/{name}"


def extract_repo(owner_repo_or_url: Optional[str]) -> Optional[str]:
    if not owner_repo_or_url:
        return None
    s = str(owner_repo_or_url).strip()
    if s.startswith("http"):
        p = urlparse(s)
        parts = [x for x in p.path.split("/") if x]
        if len(parts) >= 2:
            return sanitize_repo(f"{parts[0]}/{parts[1]}")
    if "/" in s:
        parts = s.split("/")
        if len(parts) >= 2:
            return sanitize_repo(f"{parts[0]}/{parts[1]}")
    return None


def _metadata_values(obj, field):
    data = deepget(obj, ["SourceMetadata", "Data"])
    sources = ["Git", "Github", "GitHub"]
    if field in ("file", "line"):
        sources.append("Filesystem")
    for source in sources:
        yield deepget(data, [source, field])
    yield deepget(data, [field])


def find_repo(o: dict) -> Optional[str]:
    for c in _metadata_values(o, "repository"):
        repo = extract_repo(c)
        if repo:
            return repo
    m = re.search(r'https://github\.com/([^/]+)/([^/"\s]+)', json.dumps(o))
    if m:
        return sanitize_repo(f"{m.group(1)}/{m.group(2)}")
    return None


def file_path(o: dict) -> str:
    return next((str(v) for v in _metadata_values(o, "file") if v), "")


def line_no(o: dict) -> Optional[int]:
    for v in _metadata_values(o, "line"):
        if isinstance(v, int) or (isinstance(v, str) and v.isdecimal()):
            return int(v)
    return None


def commit_sha(o: dict) -> Optional[str]:
    return next((str(v) for v in _metadata_values(o, "commit") if v), None)


def detector_name(obj: dict) -> str:
    return obj.get("DetectorName") or obj.get("DetectorType") or "Unknown"


def shortpath(p: str) -> str:
    p = str(p or "").strip()
    if not p:
        return ""
    parts = [x for x in p.split("/") if x]
    if len(parts) <= 3:
        return "/".join(parts)
    return ".../" + "/".join(parts[-3:])


def line_link(repo: str, commit: Optional[str], path: str, line: Optional[int]) -> str:
    """
    Generate a GitHub link to the file WITHOUT line anchor.

    SECURITY: We intentionally omit the #L{line} anchor to prevent GitHub from
    automatically showing code previews that would expose the secret in the issue.
    Users can still find the exact line by looking at the Line column in the table.
    """
    if repo and path:
        # Strip container/filesystem prefixes (e.g. /repo/) for clean GitHub URLs
        clean = re.sub(r"^/repo/", "", path).lstrip("/")
        quoted = urlquote(clean, safe="/")
        # NOTE: No line anchor to prevent GitHub's auto code preview
        if commit:
            return f"https://github.com/{repo}/blob/{commit}/{quoted}"
        else:
            return f"https://github.com/{repo}/blob/HEAD/{quoted}"
    if repo and commit:
        return f"https://github.com/{repo}/commit/{commit}"
    return ""


def blame_link(repo: str, commit: Optional[str], path: str, line: Optional[int]) -> str:
    """Generate a GitHub blame link WITH line anchor.

    Blame view is safe to deep-link (no auto code-preview expansion in issues)
    and the line anchor helps reviewers jump straight to the responsible commit.
    """
    if repo and path:
        # Strip container/filesystem prefixes (e.g. /repo/) for clean GitHub URLs
        clean = re.sub(r"^/repo/", "", path).lstrip("/")
        quoted = urlquote(clean, safe="/")
        ref = commit or "HEAD"
        anchor = f"#L{line}" if line else ""
        return f"https://github.com/{repo}/blame/{ref}/{quoted}{anchor}"
    return ""


# ---------------------------- False-positive filtering ----------------------------


def load_exclude_regexes(path: Optional[str]) -> List[re.Pattern]:
    regs: List[re.Pattern] = []
    if not path:
        return regs
    if not os.path.isfile(path):
        logging.warning("Exclude patterns file not found: %s", path)
        return regs
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            try:
                regs.append(re.compile(s, re.IGNORECASE))
            except re.error as e:
                logging.warning("Bad regex ignored: %r error=%s", s, e)
    logging.info("Loaded %d exclude pattern(s) from %s", len(regs), path)
    return regs


def compose_match_string(o: Dict[str, Any]) -> str:
    """Build a pipe-delimited string from a finding for regex matching.

    This is what false-positive regexes are matched against. Each field is
    prefixed so patterns can target specific attributes, e.g.:
      detector=AWS | verified=True | repo=org/repo | file=path/to.py | redacted=AKIA...
    """
    det = detector_name(o)
    repo = find_repo(o) or ""
    repo = sanitize_repo(repo)
    fpath = file_path(o)
    redacted = o.get("Redacted") or ""
    ver = o.get("Verified")
    parts = [
        f"detector={det}",
        f"verified={ver}",
        f"repo={repo}",
        f"file={fpath}",
        f"redacted={redacted}",
    ]
    return " | ".join(parts)


def is_excluded(o: Dict[str, Any], regexes: List[re.Pattern]) -> bool:
    """Check if a finding matches any false-positive regex pattern."""
    if not regexes:
        return False
    s = compose_match_string(o)
    for rx in regexes:
        if rx.search(s):
            return True
    return False


# ---------------------------- Finding processing ----------------------------


def make_finding_key(
    repo: str, detector: str, path: str, line: Optional[int], commit: Optional[str]
) -> Tuple[str, str, str, int, str]:
    """
    Stable key to identify a unique finding instance.

    Converts None values to canonical forms to ensure proper deduplication:
    - None line numbers become -1 (unknown line)
    - None commits become empty string
    """
    canonical_line = line if line is not None else -1
    canonical_commit = str(commit) if commit else ""
    return (sanitize_repo(repo or ""), str(detector or ""), str(path or ""), canonical_line, canonical_commit)


def read_records(path: Optional[str]):
    """Yield one dict or an invalid-record marker per nonblank NDJSON line."""
    if not path or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                record = None
            yield record if isinstance(record, dict) else None


def iter_ndjson(
    path: str, verified_only: bool = False, exclude_regexes: Optional[List[re.Pattern]] = None
) -> Generator[Dict[str, Any], None, None]:
    """Generator that yields parsed NDJSON objects, optionally filtered."""

    for obj in read_records(path):
        if obj is None or (verified_only and obj.get("Verified") is not True):
            continue
        if not is_excluded(obj, exclude_regexes):
            yield obj


def load_findings(
    ndjson_path: str,
    exclude_regexes: List[re.Pattern],
    include_unverified: bool = False,
    allow_no_repo: bool = False,
) -> Dict[str, List[Dict[str, Any]]]:
    """Read NDJSON and return findings grouped by repo, filtered to Verified==True (or all if include_unverified) and not excluded, de-duped.

    If allow_no_repo is True, findings without repo metadata are grouped under '_filesystem_' (useful for filesystem scans with --target-repo).
    A verified record takes precedence over an unverified duplicate in either input order.
    """
    by_repo = {}

    verified_only = not include_unverified
    for obj in iter_ndjson(ndjson_path, verified_only=verified_only, exclude_regexes=exclude_regexes):
        repo = sanitize_repo(find_repo(obj) or "")
        if not repo:
            if allow_no_repo:
                repo = "_filesystem_"
            else:
                continue

        item = {
            "detector": detector_name(obj),
            "file": file_path(obj),
            "line": line_no(obj),
            "commit": commit_sha(obj),
            "redacted": obj.get("Redacted") or "",
            "verified": obj.get("Verified") is True,
        }

        key = make_finding_key(repo, item["detector"], item["file"], item["line"], item["commit"])
        records = by_repo.setdefault(repo, {})
        if key not in records or (item["verified"] and not records[key]["verified"]):
            records[key] = item

    mode = "verified and not excluded" if verified_only else "all (including unverified), not excluded"
    logging.info("Loaded findings for %d repo(s) (%s)", len(by_repo), mode)
    return {repo: list(records.values()) for repo, records in by_repo.items()}


def ndjson_stats(path: str, exclude_regexes: List[re.Pattern], org: str) -> Tuple[int, int, int, int]:
    total, bad, repos, dets = 0, 0, set(), set()

    for obj in read_records(path):
        total += 1
        if obj is None:
            bad += 1
        elif not is_excluded(obj, exclude_regexes):
            if repo := find_repo(obj):
                repos.add(sanitize_repo(repo))
            if detector := obj.get("DetectorName") or obj.get("DetectorType"):
                dets.add(str(detector))
    return total, bad, len(repos), len(dets)


def load_errors_ndjson(path):
    return list(iter_ndjson(path))


def compute_findings_hash(items: List[Dict[str, Any]]) -> str:
    """Deterministic 8-char hex hash of a set of findings.

    The hash is derived from a sorted, canonical representation of all
    locations (file, line, commit). This means:
    - Same findings in different order produce the same hash.
    - Adding or removing a finding changes the hash.
    - The hash appears in the issue title for deduplication.
    """
    # Create a stable, sorted representation of all findings
    stable_items = []
    for item in items:
        # Use key characteristics: file, line, commit
        stable_items.append((item.get("file", ""), item.get("line", -1), item.get("commit", "")))

    # Sort to ensure deterministic ordering
    stable_items.sort(key=lambda row: (row[0], row[1] is None, row[1], row[2] or "", row[2] is None))

    # Hash the representation
    hasher = hashlib.sha256()
    for file, line, commit in stable_items:
        hasher.update(f"{file}:{line}:{commit}".encode("utf-8"))

    # Return first 8 characters (short but unique enough)
    return hasher.hexdigest()[:8]
