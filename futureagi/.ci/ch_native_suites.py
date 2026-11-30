"""List, measure once, or summarize the native backend test files."""

import argparse
import json
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

CI = Path(__file__).resolve().parent
BACKEND = CI.parent
NATIVE_REASONS = (
    "Skipped: could not import 'chdb': No module named 'chdb'",
    "Skipped: live ClickHouse tests are opt-in: set FI_LIVE_CH_TESTS=1",
)
COUNTS = ("passed", "failed", "errors", "skipped")
FILE_TIMEOUT_SECONDS = 10 * 60


def selected_files(ci=CI):
    backend = ci.resolve().parent
    rules = json.loads((ci / "runtime-skips.json").read_text())
    live = {
        path
        for rule in rules
        if any(re.fullmatch(rule["reason"], reason) for reason in NATIVE_REASONS)
        for path in rule["files"]
    }
    # Retirement is historical evidence, not a requirement that a file still
    # exist. Keep measuring surviving files without restoring skip allowances.
    retired = json.loads((ci / "fixtures/runtime-skips-retired.json").read_text())
    files = []
    for path in sorted(live | set(retired["files"])):
        candidate = backend / path
        if not (
            re.fullmatch(r"(?:\w+/)+test_\w+\.py", path)
            and candidate.resolve().is_relative_to(backend)
        ):
            raise ValueError(f"Not a backend test file: {path!r}")
        if candidate.is_file():
            files.append(path)
        elif path in live:
            raise ValueError(f"Missing live native test file: {path!r}")
        else:
            print(f"Retired native test file no longer present: {path}", file=sys.stderr)
    if not files:
        print("No native test files selected", file=sys.stderr)
    return files


def counts_from_junit(report):
    suite = ET.parse(report).find("testsuite")
    if suite is None:
        raise ValueError("missing JUnit testsuite")
    # A failed call can also have a teardown error. Count actual passing
    # cases rather than subtracting both outcomes from the suite total.
    nonpass = ("failure", "error", "skipped")
    return {
        "passed": sum(
            all(case.find(tag) is None for tag in nonpass)
            for case in suite.findall("testcase")
        ),
        "failed": int(suite.attrib["failures"]),
        "errors": int(suite.attrib["errors"]),
        "skipped": int(suite.attrib["skipped"]),
    }


def record(result, row):
    temp = result.with_suffix(".tmp")
    temp.write_text(json.dumps(row))
    temp.replace(result)


def measure(files, out):
    success = bool(files)
    for path in files:
        report = (out / "junit" / path).with_suffix(".xml")
        report.parent.mkdir(parents=True, exist_ok=True)
        result = (out / "results" / path).with_suffix(".json")
        result.parent.mkdir(parents=True, exist_ok=True)
        record(result, {"status": "incomplete"})
        print(f"\nMeasuring {path}", flush=True)
        start = time.monotonic()
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-ra",
                    f"--junitxml={report}",
                    path,
                ],
                cwd=BACKEND,
                check=False,
                timeout=FILE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            seconds = round(time.monotonic() - start, 2)
            record(result, {"status": "timeout", "seconds": seconds})
            print(f"Timed out after {seconds}s: {path}", file=sys.stderr, flush=True)
            success = False
            continue
        row = {
            "seconds": round(time.monotonic() - start, 2),
            "exit_code": proc.returncode,
        }
        try:
            counts = counts_from_junit(report)
        except (OSError, ET.ParseError, KeyError, ValueError) as exc:
            print(f"No usable JUnit for {path}: {exc}", file=sys.stderr)
            row["status"] = "no report"
        else:
            row.update(counts)
            if proc.returncode or counts["failed"] or counts["errors"]:
                row["status"] = "failed"
            elif not counts["passed"]:
                row["status"] = "no passes"
            else:
                row["status"] = "measured"
        success &= row["status"] == "measured"
        record(result, row)
    return success


def summarize(files, out):
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    print("## Native ClickHouse measurement\n")
    print("Fresh services; no historical rehearsal snapshot or host PID fixture.")
    print("Seconds include pytest startup and teardown; a dash means not measured.\n")
    print("| File | Result | Pass | Fail | Error | Skip | Seconds | Exit |")
    print("|---|---|---:|---:|---:|---:|---:|---:|")
    for path in files:
        result = (out / "results" / path).with_suffix(".json")
        row = (
            json.loads(result.read_text()) if result.exists() else {"status": "not run"}
        )
        fields = {key: row.get(key) for key in (*COUNTS, "seconds", "exit_code")}
        rows.append({"file": path, "status": row["status"], **fields})
        cells = [value if value is not None else "—" for value in fields.values()]
        print(f"| `{path}` | {row['status']} | " + " | ".join(map(str, cells)) + " |")
    (out / "summary.json").write_text(json.dumps(rows, indent=2) + "\n")
    return bool(rows) and all(row["status"] == "measured" for row in rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    for command in ("run", "summary"):
        sub.add_parser(command).add_argument("out", type=Path)
    args = parser.parse_args()
    files = selected_files()
    if args.command == "list":
        for path in files:
            print(path)
        return 0
    action = measure if args.command == "run" else summarize
    return 0 if action(files, args.out.resolve()) else 1


if __name__ == "__main__":
    sys.exit(main())
