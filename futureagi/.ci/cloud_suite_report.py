"""Report cloud suite counts, never raw pytest output or receipt contents."""

import json
import re
import sys
from collections import Counter
from pathlib import Path

MODULE = re.compile(r"ee/cloud/tests/(?:[a-zA-Z0-9_]+/)*[a-zA-Z0-9_]+\.py")
SKIPS = {"xfail", "runtime-skip", "declared-skip"}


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
    with (root / "cloud-terminal.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            require(isinstance(row, list) and len(row) == 3)
            key, node, phases = row
            # Collection has a 24-hex digest prefix, terminal receipts the full
            # digest. The shared display ID may be truncated for huge params.
            require(isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key))
            require(isinstance(node, str) and node == pending.pop(key[:24]))
            module, separator, case = node.partition("::")
            require(separator and case and MODULE.fullmatch(module))
            status = outcome(phases)
            if status == "failed":
                modules.add(module)
            retention += (
                status == "passed" and module == "ee/cloud/tests/test_retention.py"
            )
            counts["passed" if status == "xpass" else status] += 1
    require(not pending and collected == sum(counts.values()))
    require(number(root / "cloud-exit.txt") == int(counts["failed"] > 0))
    return collected, counts, retention, modules


def emit(line):
    sys.stdout.write(line + "\n")
    sys.stderr.write(line + "\n")


def main():
    try:
        require(len(sys.argv) == 3)
        collected, counts, retention, modules = summarize(Path(sys.argv[1]))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        # Even exception messages may contain private paths, nodeids or reasons.
        emit("Extended overlay: missing, invalid or incomplete run receipts.")
        return 1
    emit(
        f"Extended overlay: {collected} collected, {counts['passed']} passed, "
        f"{counts['failed']} failed, {counts['skipped']} skipped ({retention} retention)."
    )
    if modules:
        emit("\nFailing modules:")
        for module in sorted(modules):
            emit(f"- `{module}`")
    try:
        ceiling = number(Path(sys.argv[2]))
    except (OSError, ValueError):
        emit("\nFailure ceiling is missing or not calibrated.")
        return 1
    emit(f"\nFailure ceiling: {ceiling}.")
    return int(not collected or not retention or counts["failed"] > ceiling)


if __name__ == "__main__":
    sys.exit(main())
