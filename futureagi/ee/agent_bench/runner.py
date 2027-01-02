"""Runs every case on every arm: order, retries and resume are the same for judge
and chat."""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections import defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ee.agent_bench.arms import arm_choice, build_name
from ee.agent_bench.cases import (
    append_line,
    fingerprint,
    is_sealed,
    load_results,
    mend_end,
)
from ee.agent_bench.recorder import DEFAULT_MODEL, BenchmarkHalted, Recorder, Tape

__all__ = ["Outcome", "arm_choice", "run_matrix"]

logger = logging.getLogger(__name__)

# So many runs in a row that never asked the model: the harness is broken, not the arm.
MAX_SILENT_RUNS = 6
# So many runs in a row that ended because the route refused the request: then it refuses
# something that every run sends, and says nothing about an arm.
MAX_REFUSED_RUNS = 4
# Stands before the build of runs that were made without a model.
REHEARSAL = "rehearsal of "


@dataclass
class Outcome:
    answer: Any  # None: no usable answer
    correct: bool
    error: str | None = None
    deadline: bool = False
    engine: dict[str, Any] | None = None
    facts: dict[str, Any] = field(default_factory=dict)
    # False: our own machine was too slow to give the arm what it asked for.
    measured: bool = True


RunCase = Callable[[dict[str, Any], str, Tape], Outcome]


def _where(error: BaseException) -> str:
    """What broke and where, for the innermost cause."""
    while error.__cause__ or error.__context__:
        error = error.__cause__ or error.__context__  # type: ignore[assignment]
    frames = traceback.extract_tb(error.__traceback__)
    place = (
        f" at {Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""
    )
    return f"{type(error).__name__}{place}"


# Ways a run can end that say nothing about the arm.
_NO_RESULT = frozenset({"transport", "not_measured"})


def is_counted(line: dict[str, Any]) -> bool:
    """Whether an attempt is the result of its run. The answer plays no part in it."""
    return line["status"] not in _NO_RESULT and not (line.get("engine") or {}).get(
        "takeover"
    )


class _Matrix:
    def __init__(
        self,
        run_case: RunCase,
        recorder: Recorder,
        results_path: Path,
        max_attempts: int,
        pause_seconds: float,
        build: str | None,
    ):
        self.run_case = run_case
        self.recorder = recorder
        self.results_path = results_path
        self.max_attempts = max_attempts
        self.pause_seconds = pause_seconds
        self.build = build or build_name()
        self.lock = threading.Lock()
        self.silent = 0
        self.refused: list[dict[str, Any]] = []  # not written yet
        self.crashes: set[str] = set()
        self.known: defaultdict[tuple[str, str, int], list[dict]] = defaultdict(list)
        known = load_results(results_path)
        mend_end(results_path)
        for line in known:
            if line["build"] != self.build:
                raise ValueError(
                    f"{results_path} holds runs of build {line['build']}, this is "
                    f"{self.build}. Use a new results file."
                )
            if (model := line.get("model", DEFAULT_MODEL)) != recorder.model:
                raise ValueError(
                    f"{results_path} holds runs of {model}, this is {recorder.model}. "
                    "Use a new results file."
                )
            self.known[line["case_id"], line["arm"], line["repeat"]].append(line)

    def finish(self, case: dict[str, Any], arm: str, repeat: int) -> None:
        """Attempts until one counts. Only the way it failed can cause another one."""
        earlier = self.known[case["id"], arm, repeat]
        sha = fingerprint(case)
        if any(line["case_sha"] != sha for line in earlier):
            raise ValueError(f"{case['id']} has changed since its last run.")
        if any(map(is_counted, earlier)):
            return
        for attempt in range(1, self.max_attempts + 1):
            self.recorder.raise_if_halted()
            line = self.attempt(case, arm, repeat, len(earlier) + attempt, sha)
            if line is None:
                continue
            if is_counted(line):
                return
            if line["status"] in _NO_RESULT and attempt < self.max_attempts:
                time.sleep(self.pause_seconds * attempt)

    def attempt(
        self, case: dict[str, Any], arm: str, repeat: int, attempt: int, sha: str
    ) -> dict[str, Any] | None:
        """The line that was written, or None after a crash of our own code."""
        run_id = f"{case['id']}.{arm}.r{repeat}.a{attempt}"
        tape = self.recorder.open_run(run_id)
        crash = None
        started = time.monotonic()
        try:
            outcome = self.run_case(case, arm, tape)
        except Exception as exc:
            logger.warning("agent_bench_run_crashed run=%s", run_id, exc_info=True)
            crash = _where(exc)
            outcome = Outcome(None, correct=False, error=f"crash_{type(exc).__name__}")
        seconds = time.monotonic() - started
        self.recorder.forget(tape)
        if self.recorder.halted and tape.touched_by_halt:
            # Its last request was refused by us. That says nothing about the arm.
            raise BenchmarkHalted(self.recorder.halted)
        if crash and not tape.ended_in_transport_error:
            # Code that breaks is no answer of an arm. Once can be bad luck.
            with self.lock:
                again = crash in self.crashes
                self.crashes.add(crash)
            if again:
                self.recorder.halt(f"crash {crash}")
                raise BenchmarkHalted(f"crash {crash}")
            return None

        if not outcome.measured:
            status = "not_measured"
        elif outcome.answer is not None:
            status = "ok"
        elif tape.ended_in_transport_error:
            status = "transport"
        else:
            status = "no_answer"
        line = {
            "run_id": run_id,
            "case_id": case["id"],
            "case_sha": sha,
            "kind": case["kind"],
            "stratum": case["stratum"],
            "arm": arm,
            "repeat": repeat,
            "attempt": attempt,
            "status": status,
            "answer": outcome.answer if status == "ok" else None,
            "correct": {"ok": bool(outcome.correct), "no_answer": False}.get(status),
            "error": outcome.error,
            "seconds": round(max(seconds - tape.held_seconds, 0.0), 3),
            "held_seconds": round(tape.held_seconds, 3),
            "deadline": outcome.deadline,
            "usage": tape.usage(),
            "engine": outcome.engine,
            "facts": outcome.facts,
            "build": self.build,
            "model": self.recorder.model,
            "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        with self.lock:
            self.write(line, tape.calls[-1].error if tape.calls else None)
            self.silent = 0 if tape.calls else self.silent + 1
            if self.silent >= MAX_SILENT_RUNS:
                self.recorder.halt("no_model_calls")
        return line

    def write(self, line: dict[str, Any], last_error: str | None) -> None:
        """A run that ended with a 400 waits for one that did not. Alone it is the arm's
        own fault and counts. When only such runs come, none of them does."""
        if line["status"] == "no_answer" and last_error == "status_400":
            self.refused.append(line)
            if len(self.refused) >= MAX_REFUSED_RUNS:
                self.refused.clear()
                self.recorder.halt("upstream_400")
                raise BenchmarkHalted("upstream_400")
            return
        append_line(self.results_path, line)
        if line["status"] == "ok":
            self.write_refused()

    def write_refused(self) -> None:
        while self.refused and self.recorder.halted != "upstream_400":
            append_line(self.results_path, self.refused.pop(0))


def run_matrix(
    cases: list[dict[str, Any]],
    arms: Sequence[str],
    run_case: RunCase,
    *,
    recorder: Recorder,
    results_path: Path,
    repeats: int = 1,
    workers: int = 2,
    max_attempts: int = 3,
    pause_seconds: float = 10.0,
    progress: Callable[[int, int], None] | None = None,
    build: str | None = None,
) -> None:
    """One case at a time goes through all arms, so that load and cache state are the
    same for them. The order of the arms moves on with every case. The same crash of
    our own code twice ends the run."""
    results_path = Path(results_path)
    results_path.parent.mkdir(parents=True, exist_ok=True)
    matrix = _Matrix(
        run_case, recorder, results_path, max_attempts, pause_seconds, build
    )
    done = 0

    def one(job: tuple[int, int, dict[str, Any]]) -> None:
        nonlocal done
        repeat, position, case = job
        for step in range(len(arms)):
            matrix.finish(case, arms[(position + repeat + step) % len(arms)], repeat)
        with matrix.lock:
            done += 1
            if progress:
                progress(done, len(cases) * repeats)

    jobs = [
        (repeat, position, case)
        for repeat in range(repeats)
        for position, case in enumerate(cases)
    ]
    with ThreadPoolExecutor(workers, thread_name_prefix="agent-bench") as pool:
        futures = [pool.submit(one, job) for job in jobs]
        try:
            for future in futures:
                future.result()
        except BaseException:
            # The first reason counts. What has not started stays undone.
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        finally:
            with matrix.lock:
                matrix.write_refused()
    recorder.raise_if_halted()


def paths_are_apart(cases_path: Path, *outputs: Path) -> None:
    """Sealed cases may leave no trace outside their folder."""
    if is_sealed(cases_path):
        for path in outputs:
            if not is_sealed(path):
                raise ValueError(f"{path} must be inside the sealed folder.")
