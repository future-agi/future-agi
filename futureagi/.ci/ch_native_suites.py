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


def say(text, file=None, flush=False):
    """Write one line; CI logs and the step summary read these streams."""
    stream = file or sys.stdout
    stream.write(f"{text}\n")
    if flush:
        stream.flush()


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
            say(f"Retired native test file no longer present: {path}", file=sys.stderr)
    if not files:
        say("No native test files selected", file=sys.stderr)
    return files


# pytest's --durations report lists each phase; "0.12s setup    tests/x.py::t".
SETUP_LINE = re.compile(r"^\s*(\d+(?:\.\d+)?)s setup\s", re.MULTILINE)


def setup_seconds(output):
    """Sum of the setup phases in pytest's durations report, or None if absent."""
    found = SETUP_LINE.findall(output)
    return round(sum(map(float, found)), 3) if found else None


def counts_from_junit(report):
    suite = ET.parse(report).find("testsuite")
    if suite is None:
        raise ValueError("missing JUnit testsuite")
    # A failed call can also have a teardown error. Count actual passing
    # cases rather than subtracting both outcomes from the suite total.
    nonpass = ("failure", "error", "skipped")
    cases = suite.findall("testcase")
    return {
        "passed": sum(all(case.find(tag) is None for tag in nonpass) for case in cases),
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
        say(f"\nMeasuring {path}", flush=True)
        start = time.monotonic()
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-ra",
                    # Every phase of every test, so setup time can be summed.
                    "--durations=0",
                    "--durations-min=0",
                    f"--junitxml={report}",
                    path,
                ],
                cwd=BACKEND,
                check=False,
                timeout=FILE_TIMEOUT_SECONDS,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except subprocess.TimeoutExpired as exc:
            # On timeout CPython hands back the captured output as bytes.
            partial = exc.output or b""
            if isinstance(partial, bytes):
                partial = partial.decode(errors="replace")
            say(partial, flush=True)
            seconds = round(time.monotonic() - start, 2)
            record(result, {"status": "timeout", "seconds": seconds})
            say(f"Timed out after {seconds}s: {path}", file=sys.stderr, flush=True)
            success = False
            continue
        say(proc.stdout, flush=True)
        row = {
            "seconds": round(time.monotonic() - start, 2),
            "setup_seconds": setup_seconds(proc.stdout),
            "exit_code": proc.returncode,
        }
        try:
            metrics = counts_from_junit(report)
        except (OSError, ET.ParseError, KeyError, ValueError) as exc:
            say(f"No usable JUnit for {path}: {exc}", file=sys.stderr)
            row["status"] = "no report"
        else:
            row.update(metrics)
            if proc.returncode or metrics["failed"] or metrics["errors"]:
                row["status"] = "failed"
            elif not metrics["passed"]:
                row["status"] = "no passes"
            elif row["setup_seconds"] is None:
                # A passing file always has setup phases in --durations=0 output;
                # ordinary JUnit testcase time also counts the call phase.
                row["status"] = "no setup timing"
            else:
                row["status"] = "measured"
        success &= row["status"] == "measured"
        record(result, row)
    return success


def summarize(files, out):
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    say("## Native ClickHouse measurement\n")
    say("Fresh services; no historical rehearsal snapshot or host PID fixture.")
    receipt = out / "db-preparation.json"
    prep = json.loads(receipt.read_text()) if receipt.is_file() else None
    if prep is None:
        say("One-time DB preparation: not measured.")
    else:
        say(
            f"One-time DB preparation: {prep['path']} ({prep['status']}), "
            f"{prep['seconds']} s including dump lookup, excluding service startup."
        )
        if prep["path"] == "migrated from zero":
            say("No usable dump was restored; this run does not validate restore.")
    say("Wall s includes pytest startup, collection and teardown.")
    say(
        "Setup s sums the setup phases in pytest's --durations=0 report, including "
        "session fixtures that run during the first test's setup. pytest rounds "
        "each phase to 0.01 s, and a timed-out file prints no report; "
        "a dash means not measured.\n"
    )
    say("| File | Result | Pass | Fail | Error | Skip | Wall s | Setup s | Exit |")
    say("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    columns = (*COUNTS, "seconds", "setup_seconds", "exit_code")
    for path in files:
        result = (out / "results" / path).with_suffix(".json")
        row = (
            json.loads(result.read_text()) if result.exists() else {"status": "not run"}
        )
        fields = {key: row.get(key) for key in columns}
        rows.append({"file": path, "status": row["status"], **fields})
        cells = [value if value is not None else "—" for value in fields.values()]
        say(f"| `{path}` | {row['status']} | " + " | ".join(map(str, cells)) + " |")
    summary = {"db_preparation": prep, "files": rows}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return bool(prep and prep["status"] == "ready" and rows) and all(
        row["status"] == "measured" for row in rows
    )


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
            say(path)
        return 0
    action = measure if args.command == "run" else summarize
    return 0 if action(files, args.out.resolve()) else 1


if __name__ == "__main__":
    sys.exit(main())
