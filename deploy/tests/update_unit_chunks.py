"""Split deploy/tests/test_update_*.py into chunks of similar measured time.

Update CI's unit job runs one chunk per matrix leg:

  python deploy/tests/update_unit_chunks.py 2/3   # the modules of chunk 2 of 3

The plan is a pure function of the checkout, so every leg computes the same
split and the legs together run every module exactly once. Each module counts
its seconds in update_unit_durations.json; a module without a recorded time
counts as the median module. The longest modules go first, each into the least
loaded chunk.

The recorded times go stale: a module that grows, or one added without a time,
unbalances the chunks and one leg runs past the job's time limit. Refresh them
from the logs of finished unit legs (each Update CI run has six or eight):

  gh run view <run> --job <job> --log > leg.log      # once per leg, Python 3.9
  python deploy/tests/update_unit_chunks.py --measure leg1.log leg2.log ...

--measure prints, as JSON, the mean seconds each module took across the logs
(the gap between two finished tests is charged to the later test's module).
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DURATIONS = HERE / "update_unit_durations.json"


def modules(directory: Path = HERE) -> list[str]:
    return sorted(path.stem for path in directory.glob("test_update_*.py"))


def plan(names: list[str], durations: dict[str, float], total: int) -> list[list[str]]:
    if total < 1:
        raise ValueError(f"chunk count must be at least 1, not {total}")
    known = sorted(durations[name] for name in names if name in durations)
    median = known[len(known) // 2] if known else 1.0
    weight = {name: durations.get(name, median) for name in names}
    chunks: list[list[str]] = [[] for _ in range(total)]
    loads = [0.0] * total
    for name in sorted(names, key=lambda name: (-weight[name], name)):
        index = min(range(total), key=lambda i: (loads[i], i))
        chunks[index].append(name)
        loads[index] += weight[name]
    return [sorted(chunk) for chunk in chunks]


# GitHub stamps 7 fractional digits; datetime.fromisoformat on 3.9 takes 3 or 6.
_STAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6})\d*)?Z ?(.*)")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_HEADER = re.compile(r"\((test_update_\w+)\.[\w.]+\)")
_FINISHED = re.compile(r"\.\.\. (?:ok|FAIL|ERROR|skipped\b.*|expected failure|unexpected success)$")


def measure(logs: list[str]) -> dict[str, float]:
    """Mean seconds per module over unittest -v logs with GitHub's timestamps."""
    seen: dict[str, list[float]] = {}
    for log in logs:
        spent: dict[str, float] = {}
        module = None
        previous = None
        for line in log.splitlines():
            found = _STAMP.search(_ANSI.sub("", line))
            if not found:
                continue
            stamp = datetime.fromisoformat(found.group(1)) + timedelta(
                microseconds=int((found.group(2) or "0").ljust(6, "0"))
            )
            text = found.group(3).strip()
            header = _HEADER.search(text)
            if header:
                module = header.group(1)
            if module and _FINISHED.search(text):
                if previous is not None:
                    spent[module] = spent.get(module, 0.0) + (stamp - previous).total_seconds()
                else:
                    spent.setdefault(module, 0.0)
                previous = stamp
                module = None
        for name, seconds in spent.items():
            seen.setdefault(name, []).append(seconds)
    return {name: round(sum(v) / len(v), 1) for name, v in sorted(seen.items())}


def main(argv: list[str]) -> int:
    if argv[:1] == ["--measure"] and len(argv) > 1:
        logs = [Path(path).read_text(encoding="utf-8", errors="replace") for path in argv[1:]]
        print(json.dumps(measure(logs), indent=2))
        return 0
    match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", argv[0] if len(argv) == 1 else "")
    if not match or int(match.group(1)) > int(match.group(2)):
        print("usage: update_unit_chunks.py K/N (1 <= K <= N)", file=sys.stderr)
        return 2
    index, total = int(match.group(1)), int(match.group(2))
    durations = json.loads(DURATIONS.read_text(encoding="utf-8"))
    chunk = plan(modules(), durations, total)[index - 1]
    if not chunk:
        print(f"chunk {index}/{total} has no modules", file=sys.stderr)
        return 1
    print("\n".join(chunk))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
