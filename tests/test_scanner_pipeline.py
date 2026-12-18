"""Exercise the CLI without credentials or network access."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from trufflehogz.findings import compute_findings_hash, load_findings
from trufflehogz.report import build_issue_body


@pytest.mark.parametrize("flags", [(False, True), (True, False)])
def test_verified_record_wins_regardless_of_order(tmp_path, flags):
    path = tmp_path / "findings.ndjson"
    rows = [{"DetectorName": "Example", "Verified": flag, "Redacted": str(flag)} for flag in flags]
    path.write_text("\n".join(map(json.dumps, rows)))
    items = load_findings(path, [], include_unverified=True, allow_no_repo=True)
    assert items == load_findings(path, [], allow_no_repo=True)
    (item,) = items["_filesystem_"]
    assert item["verified"] is True
    assert item["redacted"] == "True"


@pytest.mark.parametrize("flag", ["false", "true", 1, None])
def test_only_boolean_true_counts_as_verified(tmp_path, flag):
    path = tmp_path / "findings.ndjson"
    path.write_text(json.dumps({"DetectorName": "Example", "Verified": flag}))
    assert not load_findings(path, [], allow_no_repo=True)
    items = load_findings(path, [], include_unverified=True, allow_no_repo=True)["_filesystem_"]
    assert items[0]["verified"] is False
    body = build_issue_body("org/repo", items, "")
    assert "1 finding found" in body
    assert "| ❓ |" in body


def test_mixed_locations_have_a_stable_hash():
    items = [
        {"file": "a", "line": None, "commit": None},
        {"file": "a", "line": 3, "commit": None},
        {"file": "a", "line": 3, "commit": "abc"},
    ]
    assert compute_findings_hash(items) == compute_findings_hash(items[::-1])


def test_cli_summary_handles_duplicates_and_invalid_records(tmp_path):
    scanner = Path(__file__).resolve().parents[1] / "trufflehog_scanner.py"
    findings = tmp_path / "input.ndjson"
    summary = tmp_path / "summary.md"
    record = {
        "Verified": True,
        "DetectorName": "Example",
        "Raw": "never-print-this",
        "SourceMetadata": {"Data": {"Github": {"repository": "org/repo", "file": "a.py", "line": 3}}},
    }
    rows = [record, record, dict(record, Verified=False), None, []]
    findings.write_text("\n".join(map(json.dumps, rows)) + "\ninvalid\n")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(scanner),
            "--ndjson",
            str(findings),
            "--write-summary",
            "--summary-detailed",
            "--print-sanitized",
            "1",
        ],
        cwd=tmp_path,
        env={"GITHUB_STEP_SUMMARY": str(summary), "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    report = summary.read_text()
    assert "Total unique findings | **2**" in report
    assert "Malformed NDJSON lines | **3**" in report
    assert report.count("#### `org/repo`") == 2
    assert "never-print-this" not in report + result.stdout + result.stderr
