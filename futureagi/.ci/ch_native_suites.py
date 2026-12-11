"""List, measure once, or summarize the native backend test files."""

import argparse
import io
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


def selection_inventory(ci=CI):
    """Return validated paths (including missing live files) and selection errors."""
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
    errors = []
    for path in sorted(live | set(retired["files"])):
        candidate = backend / path
        try:
            valid = bool(re.fullmatch(r"(?:\w+/)+test_\w+\.py", path)) and (
                candidate.resolve().is_relative_to(backend)
            )
            if valid:
                try:
                    candidate.stat()
                except FileNotFoundError:
                    pass
        except (OSError, RuntimeError):  # Includes ELOOP on Python 3.12+.
            valid = False
        if not valid:
            errors.append(f"Not a backend test file: {path!r}")
            continue
        if not candidate.is_file():
            if path not in live:
                say(
                    f"Retired native test file no longer present: {path}",
                    file=sys.stderr,
                )
                continue
            errors.append(f"Missing live native test file: {path!r}")
        files.append(path)
    if not files:
        say("No native test files selected", file=sys.stderr)
    return files, errors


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
            )
        except subprocess.TimeoutExpired as exc:
            seconds = round(time.monotonic() - start, 2)
            # A timeout can truncate the last character in the captured bytes.
            say((exc.output or b"").decode(errors="replace"), flush=True)
            record(result, {"status": "timeout", "seconds": seconds})
            say(f"Timed out after {seconds}s: {path}", file=sys.stderr, flush=True)
            success = False
            continue
        seconds = round(time.monotonic() - start, 2)
        # Match subprocess text mode (locale encoding and universal newlines),
        # but keep decoding and the CI log sink outside the child's wall time.
        with io.TextIOWrapper(io.BytesIO(proc.stdout)) as stream:
            output = stream.read()
        say(output, flush=True)
        row = {
            "seconds": seconds,
            "setup_seconds": setup_seconds(output),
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


def summarize(files, out, selection_errors):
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
    if selection_errors:
        say("Selection errors (no files run):\n")
        for error in selection_errors:
            say(f"    {error}")
        say("")
    say("| File | Result | Pass | Fail | Error | Skip | Wall s | Setup s | Exit |")
    say("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    columns = (*COUNTS, "seconds", "setup_seconds", "exit_code")
    for path in files:
        result = (out / "results" / path).with_suffix(".json")
        # A blocked run launched no children: old results are not evidence.
        row = {"status": "not run"}
        if not selection_errors and result.exists():
            row = json.loads(result.read_text())
        fields = {key: row.get(key) for key in columns}
        rows.append({"file": path, "status": row["status"], **fields})
        cells = [value if value is not None else "—" for value in fields.values()]
        say(f"| `{path}` | {row['status']} | " + " | ".join(map(str, cells)) + " |")
    summary = {
        "db_preparation": prep,
        "selection_errors": selection_errors,
        "files": rows,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return (
        not selection_errors
        and bool(prep and prep["status"] == "ready" and rows)
        and all(row["status"] == "measured" for row in rows)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    for command in ("run", "summary"):
        sub.add_parser(command).add_argument("out", type=Path)
    args = parser.parse_args()
    if args.command != "list":
        out = args.out.resolve()
        blocked = out / "selection-failure.json"
        if blocked.is_file():
            if args.command == "summary":
                # Report what blocked this run even if the checkout has since changed.
                failure = json.loads(blocked.read_text())
                summarize(failure["files"], out, failure["errors"])
            else:
                say("Use a fresh report directory for another run.", file=sys.stderr)
            return 1
    files, errors = selection_inventory()
    if args.command == "summary":
        return 0 if summarize(files, out, errors) else 1
    if errors:
        if args.command == "run":
            out.mkdir(parents=True, exist_ok=True)
            record(blocked, {"files": files, "errors": errors})
        for error in errors:
            say(error, file=sys.stderr)
        return 1
    if args.command == "list":
        for path in files:
            say(path)
        return 0
    return 0 if measure(files, args.out.resolve()) else 1


if __name__ == "__main__":
    sys.exit(main())
