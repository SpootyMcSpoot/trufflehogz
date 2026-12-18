from __future__ import annotations

import collections
import datetime
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from trufflehogz.findings import (
    blame_link,
    commit_sha,
    detector_name,
    file_path,
    find_repo,
    is_excluded,
    iter_ndjson,
    line_link,
    line_no,
    load_errors_ndjson,
    make_finding_key,
    read_records,
    sanitize_repo,
    shortpath,
)
from trufflehogz.policy import (
    DETECTOR_REMEDIATION,
    DETECTOR_SEVERITY,
    SEVERITY_ORDER,
    highest_severity,
    normalize_detector,
)

# ---------------------------- Diagnostics and summary ----------------------------


def _print_one_sanitized(o: Dict[str, Any], org: str) -> None:
    det = detector_name(o)
    repo = sanitize_repo(find_repo(o) or "")
    fpath = file_path(o)
    ln = line_no(o)
    ver = o.get("Verified")
    sha = commit_sha(o)
    link = line_link(repo, sha, fpath, ln)
    ln_str = str(ln) if ln is not None else ""
    if link:
        print(f"[{org}] {repo} | {det} | {shortpath(fpath)}:{ln_str} | verified={ver} | {link}")
    else:
        print(f"[{org}] {repo} | {det} | {shortpath(fpath)}:{ln_str} | verified={ver}")


def print_sanitized_preview(
    ndjson_path: str, org: str, max_lines: int, exclude_regexes: List[re.Pattern]
) -> None:
    """Print up to N sanitized VERIFIED findings to stdout for quick inspection."""
    if max_lines <= 0:
        return
    shown = 0
    for obj in iter_ndjson(ndjson_path, verified_only=True, exclude_regexes=exclude_regexes):
        if shown >= max_lines:
            break
        _print_one_sanitized(obj, org)
        shown += 1
    if shown > 0:
        logging.info("[%s] preview printed %d line(s)", org, shown)


def write_markdown_summary(
    ndjson_path: str,
    org: str,
    exclude_regexes: List[re.Pattern],
    include_detailed: bool = False,
    detailed_per_repo: int = 10,
    detailed_max_total: int = 300,
    errors_path: Optional[str] = None,
    target_repo: Optional[str] = None,
    created_count: Optional[int] = None,
    skipped_count: Optional[int] = None,
    failed_repos: Optional[List[str]] = None,
) -> None:
    """
    Build a verified-only summary with strict de-duplication:
    uniqueness key = (repo, detector, file, line, commit).
    Counts and detailed rows reflect unique findings only.

    Improvements (S1/S2/S5):
    - Severity breakdown table using DETECTOR_SEVERITY mapping
    - False-positive / unverified filter statistics
    - Markdown [View](url) links in detailed table
    - Top offenders callout for repos with >= 5 findings
    """
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")

    # ---- tracking structures for verified AND unverified ----
    seen_verified: set = set()
    seen_unverified: set = set()

    # Verified counters
    ver_repo = collections.Counter()
    ver_det = collections.Counter()
    ver_sev = collections.Counter()
    ver_total = 0

    # Unverified counters (new: full breakdown instead of single int)
    unver_repo = collections.Counter()
    unver_det = collections.Counter()
    unver_sev = collections.Counter()
    unver_repo_det: collections.Counter = collections.Counter()  # (repo, detector) pairs
    unver_total = 0

    # Detailed rows (verified + unverified)
    # (detector, severity, file, line, view_link, blame_link)
    ver_repo_rows: Dict[str, List[Tuple[str, str, str, Optional[int], str, str]]] = {}
    unver_repo_rows: Dict[str, List[Tuple[str, str, str, Optional[int], str, str]]] = {}

    # S2: filter statistics
    total_lines = 0
    total_excluded = 0
    total_bad = 0

    for o in read_records(ndjson_path):
        total_lines += 1
        if o is None:
            total_bad += 1
            continue
        # Check exclusion first
        if exclude_regexes and is_excluded(o, exclude_regexes):
            total_excluded += 1
            continue

        det = detector_name(o)
        repo = sanitize_repo(find_repo(o) or "")
        if not repo:
            if target_repo:
                repo = sanitize_repo(target_repo)
            else:
                continue

        fpath = file_path(o)
        ln = line_no(o)
        sha = commit_sha(o)
        is_verified = o.get("Verified") is True
        seen = seen_verified if is_verified else seen_unverified
        key = make_finding_key(repo, det, fpath, ln, sha)
        if key in seen:
            continue
        seen.add(key)
        sev = DETECTOR_SEVERITY.get(normalize_detector(det), "sec:medium")
        if is_verified:
            ver_total += 1
            repos, detectors, severities, details = ver_repo, ver_det, ver_sev, ver_repo_rows
        else:
            unver_total += 1
            unver_repo_det[(repo, det)] += 1
            repos, detectors, severities, details = unver_repo, unver_det, unver_sev, unver_repo_rows
        repos[repo] += 1
        detectors[det] += 1
        severities[sev] += 1
        if include_detailed:
            link = line_link(repo, sha, fpath, ln)
            blame = blame_link(repo, sha, fpath, ln)
            details.setdefault(repo, []).append((det, sev, fpath, ln, link, blame))

    # ---- Build summary markdown ----
    grand_total = ver_total + unver_total
    ver_repo_count = len(ver_repo)  # repos with at least one verified finding
    content_lines: List[str] = []
    content_lines.append(f"## TruffleHog summary for `{org}`\n")
    content_lines.append("| Metric | Count |\n|---|---:|\n")
    content_lines.append(f"| Total unique findings | **{grand_total}** |\n")
    if created_count is not None:
        content_lines.append(f"| Verified findings | **{ver_total}** |\n")
        content_lines.append(f"| Repos with verified findings | **{ver_repo_count}** |\n")
        content_lines.append(f"| Issues created | **{created_count}** |\n")
        if skipped_count:
            content_lines.append(
                f"| :white_check_mark: Skipped (pre-existing issue) | **{skipped_count}** |\n"
            )
        if failed_repos:
            content_lines.append(f"| :x: Repos with issue creation failures | **{len(failed_repos)}** |\n")
        # Gap check: warn only when repos are unaccounted for (created + skipped + failed < repos with findings)
        accounted = created_count + (skipped_count or 0) + len(failed_repos or [])
        if ver_repo_count > accounted:
            content_lines.append(f"| :warning: Repos unaccounted for | **{ver_repo_count - accounted}** |\n")
    else:
        content_lines.append(f"| Verified findings (issues pending) | **{ver_total}** |\n")
    content_lines.append(f"| Unverified (informational) | **{unver_total}** |\n")
    if total_excluded > 0:
        content_lines.append(f"| Filtered as false-positive | **{total_excluded}** |\n")
    if total_bad > 0:
        content_lines.append(f"| Malformed NDJSON lines | **{total_bad}** |\n")
    content_lines.append("\n")

    # Severity breakdown — combined verified + unverified
    sev_emoji = {"sec:critical": "🔴", "sec:high": "🟠", "sec:medium": "🟡", "sec:low": "🟢"}
    any_sev = any(ver_sev.get(s, 0) + unver_sev.get(s, 0) > 0 for s in SEVERITY_ORDER)
    if any_sev:
        content_lines.append("### Findings by severity\n")
        content_lines.append("| Severity | Verified | Unverified | Total |\n|---|---:|---:|---:|\n")
        for sev in SEVERITY_ORDER[::-1]:  # critical first
            v = ver_sev.get(sev, 0)
            u = unver_sev.get(sev, 0)
            if v + u > 0:
                emoji = sev_emoji.get(sev, "")
                sev_label = sev.replace("sec:", "").upper()
                content_lines.append(f"| {emoji} {sev_label} | {v} | {u} | {v + u} |\n")
        content_lines.append("\n")

    # Top offenders callout (verified >= 5 or combined >= 10)
    all_repos = set(list(ver_repo.keys()) + list(unver_repo.keys()))
    top_offenders = [
        (r, ver_repo.get(r, 0), unver_repo.get(r, 0))
        for r in all_repos
        if ver_repo.get(r, 0) >= 5 or (ver_repo.get(r, 0) + unver_repo.get(r, 0)) >= 10
    ]
    top_offenders.sort(key=lambda x: x[1] + x[2], reverse=True)
    if top_offenders:
        content_lines.append("### Top offenders\n")
        content_lines.append("| Repository | Verified | Unverified | Total |\n|---|---:|---:|---:|\n")
        for r, v, u in top_offenders:
            content_lines.append(f"| `{r}` | {v} | {u} | {v + u} |\n")
        content_lines.append("\n")

    # Findings by repository — combined table (top 50 by total, rest in collapsible)
    if all_repos:
        content_lines.append("### Findings by repository\n")
        content_lines.append("| Repository | Verified | Unverified | Total |\n|---|---:|---:|---:|\n")
        combined_repo = [(r, ver_repo.get(r, 0), unver_repo.get(r, 0)) for r in all_repos]
        combined_repo.sort(key=lambda x: x[1] + x[2], reverse=True)
        shown = combined_repo[:50]
        rest = combined_repo[50:]
        for r, v, u in shown:
            content_lines.append(f"| `{r}` | {v} | {u} | {v + u} |\n")
        if rest:
            content_lines.append(
                "\n<details>\n<summary>Show remaining %d repositories</summary>\n\n" % len(rest)
            )
            content_lines.append("| Repository | Verified | Unverified | Total |\n|---|---:|---:|---:|\n")
            for r, v, u in rest:
                content_lines.append(f"| `{r}` | {v} | {u} | {v + u} |\n")
            content_lines.append("\n</details>\n")
        content_lines.append("\n")

    # Findings by detector — combined table
    all_dets = set(list(ver_det.keys()) + list(unver_det.keys()))
    if all_dets:
        content_lines.append("### Findings by detector\n")
        content_lines.append("| Detector | Verified | Unverified | Total |\n|---|---:|---:|---:|\n")
        combined_det = [(d, ver_det.get(d, 0), unver_det.get(d, 0)) for d in all_dets]
        combined_det.sort(key=lambda x: x[1] + x[2], reverse=True)
        for d, v, u in combined_det:
            content_lines.append(f"| {d} | {v} | {u} | {v + u} |\n")
        content_lines.append("\n")

    # Unverified breakdown: top repo × detector combinations
    if unver_repo_det:
        content_lines.append("### Unverified findings by repo × detector (top 50)\n")
        content_lines.append("| Repository | Detector | Count |\n|---|---|---:|\n")
        top_combos = unver_repo_det.most_common(50)
        for (r, d), cnt in top_combos:
            content_lines.append(f"| `{r}` | {d} | {cnt} |\n")
        omitted = len(unver_repo_det) - len(top_combos)
        if omitted > 0:
            content_lines.append(f"\n_... {omitted} more repo×detector combinations omitted._\n")
        content_lines.append("\n")

    def append_details(by_repo, counts, category):
        total_rows = 0
        for repo in sorted(by_repo, key=lambda r: counts.get(r, 0), reverse=True):
            rows = list(dict.fromkeys(by_repo[repo]))
            if not rows or total_rows >= max(1, detailed_max_total):
                continue
            content_lines.append(f"#### `{repo}`\n")
            content_lines.append(
                "| Severity | Detector | File | Line | View | Blame |\n|---|---|---|---:|---|---|\n"
            )
            for idx, (det, sev, fpath, ln, link, bl) in enumerate(rows):
                if idx >= max(1, detailed_per_repo) or total_rows >= max(1, detailed_max_total):
                    break
                ln_str = str(ln) if ln is not None else ""
                link_display = f"[View]({link})" if link else ""
                blame_display = f"[Blame]({bl})" if bl else ""
                sev_label = sev.replace("sec:", "").upper()
                content_lines.append(
                    f"| {sev_label} | {det} | `{fpath}` | {ln_str} | {link_display} | {blame_display} |\n"
                )
                total_rows += 1
            content_lines.append("\n")
        if total_rows >= max(1, detailed_max_total):
            remaining = sum(len(v) for v in by_repo.values()) - total_rows
            if remaining > 0:
                content_lines.append(f"_... {remaining} more {category} finding(s) omitted._\n\n")

    # Detailed verified findings
    if include_detailed and ver_repo_rows:
        content_lines.append("### Detailed verified findings (issues created)\n")
        append_details(ver_repo_rows, ver_repo, "verified")
    # Detailed unverified findings (informational — no issues created)
    if include_detailed and unver_repo_rows:
        content_lines.append("### Unverified findings (informational — no issues created)\n")
        content_lines.append("<details>\n<summary>Expand to view unverified findings</summary>\n\n")
        append_details(unver_repo_rows, unver_repo, "unverified")
        content_lines.append("</details>\n\n")

    errs = load_errors_ndjson(errors_path)
    if errs:
        content_lines.append("### API/Scan errors observed\n")
        content_lines.append("| Repo | Stage | Status | Message |\n|---|---|---:|---|\n")
        for e in errs:
            content_lines.append(
                f"| `{e.get('repo', '')}` | {e.get('stage', '')} | {e.get('status', '')} | {str(e.get('message', '')).replace('|', '&#124;')} |\n"
            )
        content_lines.append("\n")

    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as out:
            out.writelines(content_lines)
        print(
            f"[{org}] summary written (verified={ver_total}, unverified={unver_total}, excluded={total_excluded})"
        )
    else:
        print("".join(content_lines))


def build_issue_body(
    repo: str, items: List[Dict[str, Any]], run_url: str, scanner_repo: str = "", findings_hash: str = ""
) -> str:
    """Build the GitHub issue body with severity badge (I1), commit SHA (I2),
    redacted preview (I3), verified status (I4), detector-specific remediation (I5),
    FP suppression guide (I6), scan timestamp (I7), and hash explanation (I8)."""
    count_text = "1 verified secret" if len(items) == 1 else f"{len(items)} verified secrets"
    # Adjust text if using --include-unverified (items may be unverified)
    has_unverified = any(it.get("verified") is not True for it in items)
    if has_unverified or (len(items) > 0 and items[0].get("original_repo")):
        count_text = "1 finding" if len(items) == 1 else f"{len(items)} findings"

    # I1: Severity badge at top
    sev = highest_severity(items)
    sev_label = sev.replace("sec:", "").upper()
    sev_emoji = {"CRITICAL": "🔴", "HIGH": "🟠", "MEDIUM": "🟡", "LOW": "🟢"}.get(sev_label, "⚪")

    # I7: Scan timestamp
    scan_time = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    header = [
        f"## {sev_emoji} Secret Detection Alert — Severity: {sev_label}",
        "",
        f"**Status**: {count_text} found in this repository",
        f"**Severity**: {sev_emoji} **{sev_label}**",
        f"**Scan date**: {scan_time}",
        f"**Scan**: [View workflow run]({run_url})" if run_url else "",
    ]

    # I8: Findings hash explanation
    if findings_hash:
        header.append(
            f"**Findings hash**: `{findings_hash}` _(used for deduplication — same secrets produce the same hash)_"
        )

    header.extend(
        [
            "",
            "> **SECURITY NOTICE**: Do not paste secret values in this issue. All secrets below should be considered compromised.",
            "",
            "### Findings",
            "",
            "| Detector | File | Line | Commit | Verified | Redacted | View | Blame |",
            "|---|---|---:|---|---|---|---|---|",
        ]
    )
    rows = []
    # Collect unique detector types for targeted remediation
    seen_detectors: set = set()
    for it in items:
        path = it.get("file", "") or ""
        ln = it.get("line")
        sha = it.get("commit")
        # Use original_repo for link if available (consolidation mode)
        # Skip _filesystem_ placeholder — it's not a valid GitHub repo
        orig = it.get("original_repo") or ""
        link_repo = orig if orig and orig != "_filesystem_" else repo
        link_url = line_link(link_repo, sha, path, ln)
        bl_url = blame_link(link_repo, sha, path, ln)
        ln_str = str(ln) if ln is not None else ""

        # I2: Short commit SHA
        sha_display = f"`{sha[:7]}`" if sha else ""

        # I3: Redacted preview
        redacted = it.get("redacted", "") or ""
        redacted_display = f"`{redacted[:40]}`" if redacted else ""

        # I4: Verified status
        ver_display = "✅" if it.get("verified") is True else "❓"

        # Format link as markdown to make it clickable
        link_display = f"[View]({link_url})" if link_url else ""
        blame_display = f"[Blame]({bl_url})" if bl_url else ""

        det_name = it.get("detector", "")
        rows.append(
            f"| {det_name} | `{path}` | {ln_str} | {sha_display} | {ver_display} | {redacted_display} | {link_display} | {blame_display} |"
        )
        seen_detectors.add(normalize_detector(det_name))

    # Build remediation guide link if scanner_repo is provided
    remediation_link = ""
    if scanner_repo:
        remediation_link = (
            f"https://github.com/{scanner_repo}/blob/main/README.md#remediating-discovered-secrets"
        )

    guidance = [
        "",
        "---",
        "",
        "## Remediation Steps",
        "",
        "### Step 1: Rotate/Revoke Immediately",
        "**Assume all secrets above are compromised.**",
        "",
    ]

    # I5: Detector-specific remediation
    specific_guidance = []
    for det in sorted(seen_detectors):
        if det in DETECTOR_REMEDIATION:
            specific_guidance.append(f"**{det}**:\n{DETECTOR_REMEDIATION[det]}")
    if specific_guidance:
        guidance.append("### Detector-Specific Rotation Steps")
        guidance.append("")
        for sg in specific_guidance:
            guidance.append(sg)
            guidance.append("")

    guidance.extend(
        [
            "### Step 2: Remove from Git History",
            "**Recent commits** (last few commits):",
            "```bash",
            "git rebase -i HEAD~5  # Edit/drop commits containing secrets",
            "```",
            "",
            "**Older commits** (anywhere in history):",
            "```bash",
            "# Install git-filter-repo first: pip install git-filter-repo",
            "git filter-repo --replace-text <(echo 'YOUR_SECRET_HERE==>REDACTED')",
            "```",
            "",
            "### Step 3: Force Push & Notify Team",
            "```bash",
            "git push --force-with-lease",
            "```",
            "**WARNING**: Coordinate with your team before force-pushing to shared branches.",
            "",
        ]
    )

    # Response Options section — label-based feedback loop
    guidance.extend(
        [
            "---",
            "",
            "## 📨 Response Options",
            "",
            "Use **labels** or **comment commands** to tell the scanner how to handle this finding on future scans.",
            "Adding a suppression label prevents the scanner from re-creating this issue.",
            "",
            "### Quick Actions (add a label in the sidebar)",
            "",
            "| Label | When to Use | Effect |",
            "|---|---|---|",
            "| `trufflehog:false-positive` | Not a real secret (test data, example, docs) | 🚫 Suppressed on future scans |",
            "| `trufflehog:accepted-risk` | Real but team accepts the risk | 🚫 Suppressed on future scans |",
            "| `trufflehog:wont-fix` | Won't remediate (already revoked, low impact) | 🚫 Suppressed on future scans |",
            "| `trufflehog:remediated` | Secret rotated and removed from history | ✅ Informational (close issue) |",
            "",
            "### Comment Commands",
            "",
            "Or comment on this issue with one of these commands:",
            "",
            "```",
            "/trufflehog false-positive",
            "/trufflehog accepted-risk",
            "/trufflehog wont-fix",
            "/trufflehog remediated",
            "```",
            "",
            "The scanner will automatically apply the corresponding label on the next scan run.",
            "",
            "### Manual Suppression (regex allowlist)",
            "",
            "To permanently suppress this detector/file combination across all repos, add a regex",
            "to the exclude patterns file in the scanner repository:",
            "",
            "```",
            "# In .github/trufflehog/false_positives.txt, add a line like:",
            f"file={path}.*detector=.*  # Suppress findings in this file",
            "```",
            "",
            "See the [exclude patterns documentation](https://github.com/"
            + (scanner_repo or "your-org/trufflehog")
            + "/blob/main/README.md) for details.",
            "",
        ]
    )

    # Always show additional resources
    resources = [
        "### Additional Resources",
        "- [Removing sensitive data from a repository](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)",
        "- [GitHub secret scanning documentation](https://docs.github.com/en/code-security/secret-scanning)",
    ]

    if remediation_link:
        resources.insert(1, f"- [Complete remediation guide]({remediation_link})")

    resources.append("")
    guidance.extend(resources)

    return "\n".join([s for s in header if s != ""] + rows + guidance)
