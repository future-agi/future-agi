#!/usr/bin/env python3
"""Write the per-SHA backend certification from a full Backend CI run.

Reads the JUnit XML files the backend shards upload and writes, into
--out-dir, certification.json and certification.md. Together they record the
tested commit, the suites and shards that ran, the services, the pass, fail,
error and skip counts for each test file, the exclusions, and the overall
result. Backend CI's certification job uploads them as
backend-certification-<sha>, and only when the run was forced to full scope
(CI_FORCE_SCOPE=full, the release gate).

The verdict is the required "Backend Tests Pass" result. Even then, the
certification passes only if the junit files hold at least one test and no
failure or error: a summary can never be greener than its run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
# junit-results-<suite>-<group>/junit-<group>.xml (main, metrics legs) and
# agentic-eval-junit/agentic-eval-junit.xml.
SHARD_DIR = re.compile(r"junit-results-(?P<suite>[a-z_]+)-(?P<group>[0-9]+)")


def shard_of(path: Path) -> tuple[str, str]:
    for part in reversed(path.parts):
        m = SHARD_DIR.fullmatch(part)
        if m:
            return m["suite"], m["group"]
    if "agentic-eval" in path.name or "agentic-eval" in str(path.parent):
        return "agentic_eval", "1"
    return "unknown", "1"


def test_file(case: ET.Element) -> str:
    file = case.get("file")
    if file:
        return file
    classname = case.get("classname") or ""
    # pytest: "pkg.module.Class" -> pkg/module.py (best effort).
    parts = [p for p in classname.split(".") if p]
    while parts and parts[-1][:1].isupper():
        parts.pop()
    return "/".join(parts) + ".py" if parts else "<unknown>"


def outcome(case: ET.Element) -> str:
    for child in case:
        if child.tag in ("failure", "error", "skipped"):
            return {"failure": "failed", "error": "errors", "skipped": "skipped"}[
                child.tag
            ]
    return "passed"


def summarize(junit_files):
    files = defaultdict(lambda: dict.fromkeys(("passed", "failed", "errors", "skipped"), 0))
    shards = defaultdict(set)
    totals = dict.fromkeys(("passed", "failed", "errors", "skipped"), 0)
    for path in junit_files:
        suite, group = shard_of(path)
        shards[suite].add(group)
        root = ET.parse(path).getroot()
        for case in root.iter("testcase"):
            result = outcome(case)
            files[test_file(case)][result] += 1
            totals[result] += 1
    return files, shards, totals


def build(sha, junit_dir, verdict, services, exclusions, run_url=""):
    if not SHA.fullmatch(sha):
        raise ValueError(f"not a commit SHA: {sha!r}")
    junit_files = sorted(Path(junit_dir).rglob("*.xml"))
    files, shards, totals = summarize(junit_files)
    tests = sum(totals.values())
    passed = (
        verdict == "success"
        and tests > 0
        and totals["failed"] == 0
        and totals["errors"] == 0
    )
    return {
        "version": 1,
        "tested_commit": sha,
        "run_url": run_url,
        "scope": "full",
        "required_check": {"name": "Backend Tests Pass", "result": verdict},
        "suites": {
            suite: sorted(groups, key=int) for suite, groups in sorted(shards.items())
        },
        "junit_files": len(junit_files),
        "services": services,
        "exclusions": exclusions,
        "totals": {**totals, "tests": tests},
        "files": {name: files[name] for name in sorted(files)},
        "result": "pass" if passed else "fail",
    }


def markdown(cert):
    t = cert["totals"]
    lines = [
        f"# Backend certification for {cert['tested_commit']}",
        "",
        f"**Result: {cert['result'].upper()}** (required check "
        f"\"{cert['required_check']['name']}\": {cert['required_check']['result']})",
        "",
        f"- Tested commit: `{cert['tested_commit']}`",
        f"- Scope: {cert['scope']}",
    ]
    if cert["run_url"]:
        lines.append(f"- Run: {cert['run_url']}")
    lines += [
        f"- Tests: {t['tests']} ({t['passed']} passed, {t['failed']} failed, "
        f"{t['errors']} errors, {t['skipped']} skipped) in {cert['junit_files']} JUnit files",
        "",
        "## Suites and shards",
        "",
    ]
    lines += [
        f"- {suite}: shards {', '.join(groups)}" for suite, groups in cert["suites"].items()
    ] or ["- none"]
    lines += ["", "## Services", ""]
    lines += [f"- {name}: `{image}`" for name, image in cert["services"].items()] or [
        "- none"
    ]
    lines += ["", "## Exclusions", ""]
    lines += [f"- {item}" for item in cert["exclusions"]] or ["- none"]
    lines += [
        "",
        "## Per file",
        "",
        "| File | Passed | Failed | Errors | Skipped |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for name, c in cert["files"].items():
        lines.append(
            f"| `{name}` | {c['passed']} | {c['failed']} | {c['errors']} | {c['skipped']} |"
        )
    return "\n".join(lines) + "\n"


def compose_services(compose_file):
    """name -> image for the test services (PG, Redis, ClickHouse) as configured."""
    services = {}
    current = None
    for line in Path(compose_file).read_text(encoding="utf-8").splitlines():
        m = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
        if m:
            current = m[1]
            continue
        m = re.match(r"^    image:\s*(\S+)", line)
        if m and current and current in ("test-db", "test-redis", "test-clickhouse"):
            services[current] = m[1]
    return services


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sha", required=True)
    parser.add_argument("--junit-dir", required=True)
    parser.add_argument("--verdict", required=True)
    parser.add_argument("--compose-file", required=True)
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--run-url", default="")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args(argv)
    cert = build(
        args.sha,
        args.junit_dir,
        args.verdict,
        compose_services(args.compose_file),
        args.exclude,
        args.run_url,
    )
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "certification.json").write_text(
        json.dumps(cert, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "certification.md").write_text(markdown(cert), encoding="utf-8")
    print(f"backend certification {cert['tested_commit']}: {cert['result']}")
    return 0 if cert["result"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
