"""Split deploy/tests/test_update_*.py into chunks of similar measured time.

Update CI's unit job runs one chunk per matrix leg:

  python deploy/tests/update_unit_chunks.py 2/4   # the modules of chunk 2 of 4

The plan is a pure function of the checkout, so every leg computes the same
split and the legs together run every module exactly once. Each module counts
its seconds in update_unit_durations.json; a module without a recorded time
counts as the median module. The longest modules go first, each into the least
loaded chunk.

The recorded times go stale: a module that grows, or one added without a time,
unbalances the chunks and one leg runs past the job's time limit. Refresh them
from the logs of finished unit legs (each Update CI run has six or eight):

  gh run view <run> --job <job> --log > leg.log      # once per leg, Python 3.9
  python deploy/tests/update_unit_chunks.py --measure \\
      --output deploy/tests/update_unit_durations.json leg1.log leg2.log ...

--measure computes the mean seconds each module took across the logs (the gap
between two finished tests is charged to the later test's module; the first one
is charged from the "Chunk K/N" line). It fails, with a reason on stderr and a
non-zero exit, when no log is given, a log cannot be read, a log holds no
test_update_* result (the wrong job), a log has no "Ran N tests in" line (cut
short: a job still running, or a download that stopped), or a time goes
backwards (a log of several jobs). A test that prints between its header and its
result leaves the result alone on a line; that line still ends the test.

Always write the times with --output PATH. It writes a temporary file beside
PATH and renames it over PATH only once every log has been read, so a failure
leaves the old file untouched. Do not use a shell redirect onto the times file:
the shell empties the file before this script runs, so a failing run still
empties it. Without --output the JSON goes to stdout (to look at it only).
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DURATIONS = HERE / "update_unit_durations.json"


def modules(directory: Path = HERE) -> list[str]:
    return sorted(path.stem for path in directory.glob("test_update_*.py"))


def plan(names: list[str], durations: dict[str, float], total: int) -> list[list[str]]:
    if total < 1:
        raise ValueError(f"chunk count must be at least 1, not {total}")
    for name in names:
        value = durations.get(name, 0.0)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not (
            math.isfinite(value) and value >= 0
        ):
            raise ValueError(
                f"recorded time of {name} must be a finite number of seconds, "
                f"0 or more, not {value!r}"
            )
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
_FINISHED = re.compile(
    r"\.\.\. (?:ok|FAIL|ERROR|skipped\b.*|expected failure|unexpected success)$"
)
# A test that prints between its header and its result leaves the result alone on
# a line ("ok", "skipped 'why'"), without the "... " in front. unittest prints a
# skip as skipped {reason!r}, so the reason is quoted: a printed line that only
# starts with "skipped" is not a result.
_BARE_RESULT = re.compile(
    r"(?:ok|FAIL|ERROR|skipped (?:'.*'|\".*\")|expected failure|unexpected success)$"
)
_CHUNK_LINE = re.compile(r"Chunk \d+/\d+: \d+ modules")
# unittest's last line; a log without it was cut short.
_RAN = re.compile(r"Ran \d+ tests? in ")


def measure(logs: list[str]) -> dict[str, float]:
    """Mean seconds per module over unittest -v logs with GitHub's timestamps.

    Raises ValueError for a log with no test_update_* result, one cut short (no
    "Ran N tests in" line) or whose time goes backwards, so a wrong log never
    becomes a quiet empty, partial or negative answer.
    """
    seen: dict[str, list[float]] = {}
    for number, log in enumerate(logs, start=1):
        spent: dict[str, float] = {}
        module = None
        previous = None
        ran = False
        for line in log.splitlines():
            found = _STAMP.search(_ANSI.sub("", line))
            if not found:
                continue
            stamp = datetime.fromisoformat(found.group(1)) + timedelta(
                microseconds=int((found.group(2) or "0").ljust(6, "0"))
            )
            text = found.group(3).strip()
            if previous is None and _CHUNK_LINE.match(text):
                previous = stamp
                continue
            # "Ran N tests in" ends a job; a test header or result after it
            # belongs to a job that has not ended yet, so it clears the flag.
            if _RAN.match(text):
                ran = True
            header = _HEADER.search(text)
            if header:
                module = header.group(1)
                ran = False
            if module and (_FINISHED.search(text) or _BARE_RESULT.match(text)):
                ran = False
                if previous is not None:
                    if stamp < previous:
                        raise ValueError(
                            f"log {number}: time goes backwards at {text!r} "
                            "(a log of several jobs? pass one job's log per file)"
                        )
                    spent[module] = spent.get(module, 0.0) + (stamp - previous).total_seconds()
                else:
                    spent.setdefault(module, 0.0)
                previous = stamp
                module = None
        if not spent:
            raise ValueError(
                f"log {number} has no test_update_* test results "
                "(the wrong job, or a truncated log?)"
            )
        if not ran:
            raise ValueError(
                f"log {number} is cut short: it has no 'Ran N tests in' line "
                "(a job still running, or a log that stopped downloading?)"
            )
        for name, seconds in spent.items():
            seen.setdefault(name, []).append(seconds)
    return {name: round(sum(v) / len(v), 1) for name, v in sorted(seen.items())}


def _new_file_mode() -> int:
    # The only way to read the umask is to set it. Set it closed (private), not
    # open, so a signal in between cannot leave new files world-writable.
    umask = os.umask(0o077)
    os.umask(umask)
    return 0o666 & ~umask


def write_replacing(path: Path, text: str) -> None:
    """Write text to path through a temporary file beside it, then rename over it."""
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        # mkstemp makes the file private (0600). Keep the old file's mode; a new
        # file gets what any new file would, under the caller's umask.
        try:
            mode = path.stat().st_mode & 0o777
        except FileNotFoundError:
            mode = _new_file_mode()
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        if os.path.exists(name):
            os.unlink(name)
        raise


def main(argv: list[str]) -> int:
    usage = (
        "usage: update_unit_chunks.py K/N (1 <= K <= N)\n"
        "       update_unit_chunks.py --measure [--output PATH] LOG [LOG ...]"
    )
    if argv[:1] == ["--measure"]:
        output = None
        rest: list[str] = []
        args = iter(argv[1:])
        for arg in args:
            if arg == "--output":
                path = next(args, "")  # no path at all is the empty path
                # A path may not be empty or start with "-": that is a flag (or
                # stdin's "-") in the wrong place, and would be written as a file.
                if output is not None or not path or path.startswith("-"):
                    why = "given twice" if output is not None else "needs a path"
                    print(f"--output {why}\n{usage}", file=sys.stderr)
                    return 2
                output = Path(path)
            elif arg.startswith("-"):
                print(f"unknown option {arg}\n{usage}", file=sys.stderr)
                return 2
            else:
                rest.append(arg)
        if not rest:
            print(f"--measure needs at least one log file\n{usage}", file=sys.stderr)
            return 2
        try:
            logs = [
                Path(path).read_text(encoding="utf-8", errors="replace") for path in rest
            ]
            text = json.dumps(measure(logs), indent=2) + "\n"
            if output is None:
                sys.stdout.write(text)
            else:
                write_replacing(output, text)
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
    match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", argv[0] if len(argv) == 1 else "")
    if not match or int(match.group(1)) > int(match.group(2)):
        print(usage, file=sys.stderr)
        return 2
    index, total = int(match.group(1)), int(match.group(2))
    try:
        durations = json.loads(DURATIONS.read_text(encoding="utf-8"))
        chunk = plan(modules(), durations, total)[index - 1]
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if not chunk:
        print(f"chunk {index}/{total} has no modules", file=sys.stderr)
        return 1
    print("\n".join(chunk))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
