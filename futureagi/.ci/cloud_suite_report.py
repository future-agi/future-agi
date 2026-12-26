"""Report cloud suite counts and calibrated hashes, never raw receipts."""

import hashlib
import json
import os
import re
import sys
from collections import Counter
from itertools import pairwise
from pathlib import Path

MODULE = re.compile(r"ee/cloud/tests/(?:[a-zA-Z0-9_]+/)*[a-zA-Z0-9_]+\.py")
SKIPS = {"xfail", "runtime-skip", "declared-skip"}
# This fixed salt only keeps EE test names out of the public repo; it is not a secret.
SALT = "future-agi:ee-cloud-overlay:v1:"
RECEIPT_ERRORS = (OSError, ValueError, TypeError, KeyError, RecursionError)


def salted_hash(value):
    return hashlib.sha256((SALT + value).encode("utf-8", "surrogateescape")).hexdigest()


def require(condition):
    if not condition:
        raise ValueError("invalid cloud-suite receipt")


def number(path):
    text = path.read_text(encoding="ascii").strip()
    require(re.fullmatch(r"[0-9]+", text))
    return int(text)


def outcome(phases):
    """Classify one complete item (a setup skip/failure has no call phase)."""
    require(isinstance(phases, list) and len(phases) >= 2)
    names, statuses = [], []
    for part in phases:
        require(isinstance(part, list) and len(part) >= 2)
        phase, status = part[:2]
        require(status in SKIPS | {"passed", "failed", "xpass"})
        if status == "runtime-skip":
            require(len(part) == 3 and isinstance(part[2], str))
        else:
            require(len(part) == 2)
        names.append(phase)
        statuses.append(status)
    require(names[0] == "setup" and names[-1] == "teardown")
    if statuses[0] == "passed":
        require(names[-2] == "call" and all(n == "subtest" for n in names[1:-2]))
    else:
        require(len(names) == 2)
    if "failed" in statuses:
        return "failed"
    if SKIPS.intersection(statuses):
        return "skipped"
    # A non-strict xpass passed according to pytest; it is not evidence of
    # a normal retention pass. Strict xpasses already have status 'failed'.
    return "xpass" if "xpass" in statuses else "passed"


def summarize(root):
    pending = {}
    with (root / "cloud-ids.txt").open(
        encoding="utf-8", errors="surrogateescape"
    ) as stream:
        for line in stream:
            short, node = line.rstrip("\n").split(" ", 1)
            require(re.fullmatch(r"[0-9a-f]{24}", short) and short not in pending)
            pending[short] = node
    collected = len(pending)
    counts = Counter()
    retention = 0
    modules = set()
    failed = []
    with (root / "cloud-terminal.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            require(isinstance(row, list) and len(row) == 3)
            key, node, phases = row
            # Match the terminal row to a collected item using both its digest
            # prefix and nodeid. A module with no collected items cannot appear.
            require(isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key))
            require(isinstance(node, str) and node == pending.pop(key[:24]))
            module, separator, case = node.partition("::")
            require(separator and case and MODULE.fullmatch(module))
            modules.add(module)
            status = outcome(phases)
            if status == "failed":
                failed.append((key, node))
            retention += (
                status == "passed" and module == "ee/cloud/tests/test_retention.py"
            )
            counts["passed" if status == "xpass" else status] += 1
    require(not pending and collected == sum(counts.values()))
    require(number(root / "cloud-exit.txt") == int(counts["failed"] > 0))
    return collected, counts, retention, modules, failed


def failure_hashes(failed):
    hashes = set()
    for key, node in failed:
        # Other consumers use truncated display IDs. Never calibrate a failure
        # against one: verify that the overlay receipt holds the full nodeid.
        raw_digest = hashlib.sha256(node.encode("utf-8", "surrogateescape")).hexdigest()
        require(raw_digest == key)
        hashes.add(salted_hash(node))
    return hashes


def calibration_hashes(path, *, allow_empty=False):
    data = path.read_bytes()
    if not data and allow_empty:
        return set()
    # Match raw bytes so universal newlines cannot silently normalize the file.
    if not re.fullmatch(rb"(?:[0-9a-f]{64}\n)+", data):
        raise ValueError("invalid overlay calibration hash file")
    lines = data.decode("ascii").splitlines()
    if any(a >= b for a, b in pairwise(lines)):
        raise ValueError("overlay calibration hashes are not sorted and unique")
    return set(lines)


def calibration_floor(path):
    data = path.read_bytes()
    if not re.fullmatch(rb"[1-9][0-9]*\n?", data):
        raise ValueError("invalid overlay collected floor")
    return int(data)


def emit(line):
    sys.stdout.write(line + "\n")
    sys.stderr.write(line + "\n")


def emit_hash_list(label, hashes):
    emit(f"BEGIN {label}")
    for digest in sorted(hashes):
        emit(digest)
    emit(f"END {label}")


def main():
    main_push = (
        os.environ.get("GITHUB_EVENT_NAME") == "push"
        and os.environ.get("GITHUB_REF") == "refs/heads/main"
    )
    # A release tag's run gates every image: a known failure that passes there is
    # reported and blocks nothing. A new failure still does.
    release_gate = os.environ.get("RELEASE_GATE") == "true"
    try:
        require(len(sys.argv) == 5)
        collected, counts, retention, modules, failed = summarize(Path(sys.argv[1]))
    except RECEIPT_ERRORS:
        # Even exception messages may contain private paths, nodeids or reasons.
        emit("Extended overlay: missing, invalid or incomplete run receipts.")
        return 0 if main_push else 1
    emit(
        f"Extended overlay: {collected} collected, {counts['passed']} passed, "
        f"{counts['failed']} failed, {counts['skipped']} skipped ({retention} retention)."
    )
    if not collected:
        emit("Extended overlay: no tests collected.")
    if not retention:
        emit("Extended overlay: no retention tests passed.")
    if main_push:
        # The main overlay is not measured against the dev calibration. This
        # takes priority over bootstrap so main never publishes any hashes.
        return 0
    guard_failed = not collected or not retention
    bootstrap = os.environ.get("OVERLAY_BOOTSTRAP") == "1"
    if bootstrap and guard_failed:
        return 1

    try:
        current_failures = failure_hashes(failed)
    except ValueError:
        emit("Extended overlay: failing test identity could not be verified.")
        return 1
    current_modules = {salted_hash(module) for module in modules}
    if bootstrap:
        emit_hash_list("KNOWN FAILURES", current_failures)
        emit_hash_list("EXPECTED MODULES", current_modules)
        return 0

    known_path, floor_path, modules_path = map(Path, sys.argv[2:])
    try:
        known_failures = calibration_hashes(known_path, allow_empty=True)
        floor = calibration_floor(floor_path)
        expected_modules = calibration_hashes(modules_path)
    except (OSError, ValueError):
        emit("Extended overlay: missing or invalid calibration files.")
        return 1

    unknown = current_failures - known_failures
    fixed = known_failures - current_failures
    missing_modules = expected_modules - current_modules
    below_floor = collected < floor
    for digest in sorted(unknown):
        emit(f"Unknown failure: {digest}")
    for digest in sorted(fixed):
        emit(f"fixed: remove its line: {digest}")
    if below_floor:
        emit(f"Extended overlay: collected count below floor ({collected} < {floor}).")
    if missing_modules:
        emit(f"Extended overlay: expected modules missing: {len(missing_modules)}.")
    blocking_fixed = fixed and not release_gate
    return int(
        bool(
            guard_failed or unknown or blocking_fixed or below_floor or missing_modules
        )
    )


if __name__ == "__main__":
    sys.exit(main())
