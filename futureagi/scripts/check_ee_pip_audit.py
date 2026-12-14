#!/usr/bin/env python3
"""CI security gate for ``futureagi/ee/requirements.txt`` (OME-1919 AC3).

Runs ``pip-audit --no-deps`` against the exported EE requirements file and
fails on:
  1. Any occurrence of banned ``python-jose`` in dependency lock/export files.
  2. Any CRITICAL or HIGH vulnerability that has a published upstream fix
     (``fix_versions`` non-empty), unless explicitly tracked in
     ``ee/pip-audit-exceptions.json`` for the exact pinned package+version.

Unfixed advisories (``fix_versions == []``, e.g. ``chromadb==1.5.5``) are
reported as warnings so teams can track upstream fixes without blocking CI on
advisories with no available patch.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HIGH_SEVERITIES = frozenset({"CRITICAL", "HIGH"})
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{vuln_id}"
BANNED_PACKAGES = frozenset({"python-jose"})
_BANNED_LINE_RE = re.compile(
    r'(^|name\s*=\s*")python-jose([^a-z0-9_-]|$)', re.IGNORECASE
)


def fetch_osv_severity(vuln_id: str, aliases: list[str] | None = None) -> str:
    """Resolve advisory severity (CRITICAL/HIGH/MODERATE/LOW/UNKNOWN) via OSV."""
    candidates = [vuln_id] + [
        a for a in (aliases or []) if a.startswith("GHSA-") and a != vuln_id
    ]
    for candidate in candidates:
        url = OSV_VULN_URL.format(vuln_id=candidate)
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError):
            continue
        db_sev = str(data.get("database_specific", {}).get("severity") or "").upper()
        if db_sev:
            return db_sev
    return "UNKNOWN"


def load_exceptions(path: Path | None) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Load per-(package, version, advisory_id) tracked exceptions."""
    if path is None or not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in raw.get("exceptions", []):
        pkg = str(entry["package"]).lower()
        ver = str(entry["version"])
        vid = str(entry["id"])
        if pkg in BANNED_PACKAGES:
            raise ValueError(f"Banned package {pkg!r} cannot be allowlisted.")
        out[(pkg, ver, vid)] = entry
    return out


def check_banned_packages(files: list[Path]) -> list[str]:
    """Fail if ``python-jose`` appears in any checked dependency file."""
    hits: list[str] = []
    for path in files:
        if not path.exists():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _BANNED_LINE_RE.search(line):
                hits.append(f"{path}:{lineno}: banned package python-jose found")
    return hits


def evaluate_audit_report(
    audit_data: dict[str, Any],
    *,
    exceptions: dict[tuple[str, str, str], dict[str, Any]],
    severity_lookup: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify audit findings into (blocking, allowlisted, unfixed_crit_high)."""
    blocking: list[dict[str, Any]] = []
    allowlisted: list[dict[str, Any]] = []
    unfixed: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for dep in audit_data.get("dependencies", []):
        pkg = str(dep.get("name") or "").lower()
        ver = str(dep.get("version") or "")
        for vuln in dep.get("vulns", []):
            vid = str(vuln.get("id") or "")
            key = (pkg, ver, vid)
            if key in seen:
                continue
            seen.add(key)

            fix_versions = list(vuln.get("fix_versions") or [])
            aliases = list(vuln.get("aliases") or [])
            severity = severity_lookup.get(vid, "UNKNOWN").upper()
            record = {
                "package": pkg,
                "version": ver,
                "id": vid,
                "aliases": aliases,
                "severity": severity,
                "fix_versions": fix_versions,
            }

            if pkg in BANNED_PACKAGES:
                blocking.append(record)
                continue

            if severity not in HIGH_SEVERITIES:
                continue

            if not fix_versions:
                unfixed.append(record)
                continue

            if key in exceptions:
                allowlisted.append(record)
            else:
                blocking.append(record)

    return blocking, allowlisted, unfixed


def run_pip_audit(requirements_path: Path, pip_audit_cmd: list[str]) -> dict[str, Any]:
    """Execute ``pip-audit --no-deps`` and parse its JSON report."""
    cmd = [
        *pip_audit_cmd,
        "--no-deps",
        "-r",
        str(requirements_path),
        "--format",
        "json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"pip-audit failed with exit code {proc.returncode}:\n{proc.stderr}"
        )
    stdout = proc.stdout.strip()
    if not stdout:
        raise RuntimeError(f"pip-audit produced empty output:\n{proc.stderr}")
    parsed: dict[str, Any] = json.loads(stdout)
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--requirements",
        type=Path,
        default=Path("ee/requirements.txt"),
        help="Path to requirements file to audit (default: ee/requirements.txt)",
    )
    parser.add_argument(
        "--exceptions",
        type=Path,
        default=Path("ee/pip-audit-exceptions.json"),
        help="Path to tracked exceptions JSON (default: ee/pip-audit-exceptions.json)",
    )
    parser.add_argument(
        "--pip-audit-bin",
        default="pip-audit",
        help="Executable or command for pip-audit (default: pip-audit)",
    )
    parser.add_argument(
        "--audit-json",
        type=Path,
        default=None,
        help="Optional pre-generated pip-audit JSON file (skips invoking pip-audit)",
    )
    parser.add_argument(
        "--banned-check-files",
        type=Path,
        nargs="*",
        default=[
            Path("requirements.txt"),
            Path("ee/requirements.txt"),
            Path("uv.lock"),
        ],
        help="Dependency files checked for banned packages (e.g. python-jose)",
    )
    args = parser.parse_args(argv)

    banned_hits = check_banned_packages(args.banned_check_files)
    if banned_hits:
        for hit in banned_hits:
            sys.stderr.write(f"::error::{hit}\n")
        return 1

    if args.audit_json is not None:
        audit_data = json.loads(args.audit_json.read_text(encoding="utf-8"))
    else:
        audit_data = run_pip_audit(args.requirements, args.pip_audit_bin.split())

    exceptions = load_exceptions(args.exceptions)

    vuln_aliases: dict[str, list[str]] = {}
    for dep in audit_data.get("dependencies", []):
        for vuln in dep.get("vulns", []):
            vid = str(vuln.get("id") or "")
            if vid and vid not in vuln_aliases:
                vuln_aliases[vid] = list(vuln.get("aliases") or [])

    severity_lookup: dict[str, str] = {}
    if vuln_aliases:
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = {
                vid: pool.submit(fetch_osv_severity, vid, aliases)
                for vid, aliases in vuln_aliases.items()
            }
            for vid, fut in futs.items():
                severity_lookup[vid] = fut.result()

    blocking, allowlisted, unfixed = evaluate_audit_report(
        audit_data,
        exceptions=exceptions,
        severity_lookup=severity_lookup,
    )

    sys.stdout.write(
        f"pip-audit ({args.requirements}): "
        f"{len(blocking)} blocking fixable CRITICAL/HIGH, "
        f"{len(allowlisted)} tracked legacy exceptions, "
        f"{len(unfixed)} unfixed upstream CRITICAL/HIGH\n"
    )
    for item in unfixed:
        sys.stdout.write(
            f"  [unfixed {item['severity']}] {item['package']}=={item['version']} "
            f"{item['id']} (no upstream fix yet)\n"
        )
    if blocking:
        for item in blocking:
            fixes = ", ".join(item["fix_versions"]) or "remove package"
            sys.stderr.write(
                f"::error file=futureagi/{args.requirements}::"
                f"Fixable {item['severity']} vulnerability {item['id']} in "
                f"{item['package']}=={item['version']} (fix: {fixes})\n"
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
