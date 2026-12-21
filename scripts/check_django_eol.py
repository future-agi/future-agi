#!/usr/bin/env python3
"""CI gate: verify all pinned Django versions match and are within official security support.

Fails if:
1. Any tracked manifest/Dockerfile/lockfile is missing a Django pin.
2. Manifests disagree on the pinned Django version.
3. The pinned Django major.minor series is unknown or past its official
   extended security-support end-of-life (EOL) date.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

# Official Django security-support end dates (https://www.djangoproject.com/download/#supported-versions).
# Dates use the first day of the announced EOL month so CI blocks before support lapses.
DJANGO_SERIES_EOL: dict[tuple[int, int], dt.date] = {
    (4, 2): dt.date(2026, 4, 1),  # 4.2 LTS
    (5, 0): dt.date(2025, 4, 1),
    (5, 1): dt.date(2025, 12, 1),
    (5, 2): dt.date(2028, 4, 1),  # 5.2 LTS
    (6, 0): dt.date(2027, 4, 1),
    (6, 1): dt.date(2027, 12, 1),
    (6, 2): dt.date(2030, 4, 1),  # 6.2 LTS
}

MANIFEST_RELPATHS: tuple[str, ...] = (
    "Dockerfile",
    "futureagi/Dockerfile",
    "futureagi/pyproject.toml",
    "futureagi/requirements.txt",
    "futureagi/requirements-test.txt",
    "futureagi/ee/requirements.txt",
)

UV_LOCK_RELPATH = "futureagi/uv.lock"

_PIN_RE = re.compile(
    r"""(?<![A-Za-z0-9._-])django==(\d+\.\d+(?:\.\d+)?)\b""",
    re.IGNORECASE,
)
_UV_LOCK_PACKAGE_RE = re.compile(
    r"""\[\[package\]\]\s*\nname\s*=\s*"django"\s*\nversion\s*=\s*"(\d+\.\d+(?:\.\d+)?)" """,
    re.VERBOSE,
)


def parse_version_tuple(version: str) -> tuple[int, int, int]:
    parts = [int(p) for p in version.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def extract_manifest_pins(repo_root: Path) -> tuple[dict[str, list[str]], list[str]]:
    pins: dict[str, list[str]] = {}
    errors: list[str] = []

    for rel in MANIFEST_RELPATHS:
        path = repo_root / rel
        if not path.is_file():
            errors.append(f"Missing expected manifest: {rel}")
            continue
        text = path.read_text(encoding="utf-8")
        found = sorted(set(_PIN_RE.findall(text)))
        if not found:
            errors.append(f"No django==X.Y.Z pin found in {rel}")
        pins[rel] = found

    lock_path = repo_root / UV_LOCK_RELPATH
    if lock_path.is_file():
        lock_text = lock_path.read_text(encoding="utf-8")
        lock_found = sorted(set(_UV_LOCK_PACKAGE_RE.findall(lock_text)))
        if not lock_found:
            errors.append(f'No [[package]] name = "django" version found in {UV_LOCK_RELPATH}')
        pins[UV_LOCK_RELPATH] = lock_found
    else:
        errors.append(f"Missing expected lockfile: {UV_LOCK_RELPATH}")

    return pins, errors


def evaluate_django_support(
    repo_root: Path,
    today: dt.date,
    warn_days: int = 90,
) -> dict[str, object]:
    pins, errors = extract_manifest_pins(repo_root)
    warnings: list[str] = []

    all_versions = sorted({v for vals in pins.values() for v in vals})
    if len(all_versions) > 1:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(pins.items()))
        errors.append(f"Django version mismatch across manifests ({all_versions}): {detail}")

    pinned_version: str | None = all_versions[0] if len(all_versions) == 1 else None
    eol_date: dt.date | None = None
    days_remaining: int | None = None

    if pinned_version is not None:
        major, minor, _patch = parse_version_tuple(pinned_version)
        series = (major, minor)
        eol_date = DJANGO_SERIES_EOL.get(series)
        if eol_date is None:
            errors.append(
                f"Django {pinned_version} (series {major}.{minor}) is not in the known "
                f"supported release schedule (DJANGO_SERIES_EOL)."
            )
        else:
            days_remaining = (eol_date - today).days
            if today >= eol_date:
                errors.append(
                    f"Django {pinned_version} (series {major}.{minor}) reached end-of-support "
                    f"on {eol_date.isoformat()} (evaluated on {today.isoformat()}). "
                    "Upgrade to a supported Django LTS series."
                )
            elif days_remaining <= warn_days:
                warnings.append(
                    f"Django {pinned_version} (series {major}.{minor}) reaches end-of-support "
                    f"on {eol_date.isoformat()} ({days_remaining} days remaining)."
                )

    return {
        "ok": len(errors) == 0,
        "today": today.isoformat(),
        "pinned_version": pinned_version,
        "eol_date": eol_date.isoformat() if eol_date else None,
        "days_remaining": days_remaining,
        "pins": pins,
        "warnings": warnings,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Path to repository root (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--today",
        type=str,
        default=None,
        help="Override evaluation date as YYYY-MM-DD (UTC today by default).",
    )
    parser.add_argument(
        "--warn-days",
        type=int,
        default=90,
        help="Emit warning when EOL is within this many days (default: 90).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    today = (
        dt.date.fromisoformat(args.today)
        if args.today
        else dt.datetime.now(dt.UTC).date()
    )
    result = evaluate_django_support(
        repo_root=args.repo_root.resolve(),
        today=today,
        warn_days=args.warn_days,
    )

    if args.as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for warning in result["warnings"]:
            print(f"::warning title=Django EOL approaching::{warning}")
        for error in result["errors"]:
            print(f"::error title=Django end-of-support gate::{error}", file=sys.stderr)
        if result["ok"]:
            print(
                f"OK: Django {result['pinned_version']} pinned consistently across "
                f"{len(result['pins'])} files (EOL {result['eol_date']}, "
                f"{result['days_remaining']} days remaining as of {result['today']})."
            )

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
