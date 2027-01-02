"""When a new arm replaces the old one: section 15 of the design, as code.

Written before the first sealed run. A change after that needs a new sealed set. The
report prints the SHA-256 of this file, so that a report shows which rule it used.

``decide`` gets counts and returns every check with its numbers. All must hold. It
does not see arm names, cases or answers.

A judge set without a single true Fail can never let an arm win: such a set cannot
show whether the new arm passes what it should fail, and what was not measured does
not count as a limit that was kept.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ee.agent_bench.stats import mcnemar_exact

MIN_GAIN = {"judge": 0.05, "chat": 0.10}
MAX_P = 0.05  # judge only: 240 chat tasks can show about 10 points, not less
TIE = 0.03
MAX_FALSE_PASS_WORSE = 0.04
LARGE_STRATUM = 100
MAX_STRATUM_WORSE = 0.05
# With every token of the input at the full price, from the cache or not.
MAX_COST_MEDIAN = 1.5
MAX_COST_P95 = 2.5
MAX_TIME_P95 = 1.5
MAX_DEADLINE_SHARE = 0.01
MAX_TAKEOVER_SHARE = 0.01
# A2 on the development set: from here on it goes to the sealed set, below this it stops.
# Between the two, 200 more cases decide. Of 200 cases an arm that is truly 5 points
# better misses 3 points in 15 to 24% of all runs.
MIN_GAIN_FOR_SEALED = 0.03
STOP_BELOW = 0.01
DEVELOPMENT_CASES = 200

# Not in the design, a condition for using it: with more cases than this missing
# after all retries, nothing is decided.
MAX_MISSING_SHARE = 0.01

_ROUNDING = 1e-9


@dataclass(frozen=True)
class Counts:
    """What ``decide`` needs, over the cases that both arms finished."""

    kind: str  # judge | chat
    cases: int  # cases of the set
    pairs: int  # of them, finished by both arms
    old_right: int
    new_right: int
    only_old: int  # right in the old arm only
    only_new: int
    # 95% of the gain over groups of cases that belong together, a pair for example.
    interval: tuple[float, float] | None = None
    true_fails: int = 0  # cases whose right verdict is Fail
    old_false_pass: int = 0
    new_false_pass: int = 0
    old_no_answer: int = 0
    new_no_answer: int = 0
    # name -> (cases, right in the old arm, right in the new arm)
    strata: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    old_cost: tuple[float, float] | None = None  # median, 95th percentile
    new_cost: tuple[float, float] | None = None
    old_time_p95: float | None = None
    new_time_p95: float | None = None
    new_deadline: int = 0
    new_runs: int = 0  # finished attempts of the new arm, takeovers included
    new_takeovers: int = 0


@dataclass(frozen=True)
class Check:
    name: str
    limit: str
    found: str
    holds: bool


@dataclass(frozen=True)
class Decision:
    # replace | keep | tie | void | not_decided, and for chat not_shown
    result: str
    gain: float | None
    checks: list[Check]


def _points(share: float) -> str:
    return f"{share * 100:+.1f} points"


def _ratio(new: float | None, old: float | None) -> float | None:
    return None if new is None or not old else new / old


def decide(c: Counts, more: Sequence[Check] = ()) -> Decision:
    """``more``: checks that need other numbers than these. They must hold as well."""
    if c.new_runs and c.new_takeovers / c.new_runs > MAX_TAKEOVER_SHARE:
        share = c.new_takeovers / c.new_runs
        found = f"{c.new_takeovers} of {c.new_runs} runs ({share:.1%})"
        return Decision(
            "void", None, [Check("takeovers", "at most 1%", found, holds=False)]
        )
    missing = c.cases - c.pairs
    if not c.pairs or missing / c.cases > MAX_MISSING_SHARE:
        found = f"{missing} of {c.cases} cases"
        check = Check("cases without a finished run", "at most 1%", found, holds=False)
        return Decision("not_decided", None, [check])

    judge = c.kind == "judge"
    gain = (c.new_right - c.old_right) / c.pairs
    p = mcnemar_exact(c.only_old, c.only_new)
    least = MIN_GAIN[c.kind]
    checks = [
        Check(
            "judge accuracy" if judge else "chat tasks solved",
            f"at least {least * 100:.0f} points better",
            _points(gain),
            gain >= least - _ROUNDING,
        )
    ]
    if judge:
        checks.append(
            Check("exact McNemar", f"p < {MAX_P}", f"p = {p:.4g}", holds=p < MAX_P)
        )
        # McNemar takes every case for itself. Two halves of a pair are not.
        checks.append(
            Check(
                "95% interval of the gain, over groups",
                "above zero",
                f"{_points(c.interval[0])} to {_points(c.interval[1])}"
                if c.interval
                else "not known",
                c.interval is not None and c.interval[0] > 0,
            )
        )
        worse = (
            (c.new_false_pass - c.old_false_pass) / c.true_fails if c.true_fails else 0
        )
        checks.append(
            Check(
                "false passes",
                "at most 4 points worse",
                _points(worse) if c.true_fails else "no case with a true Fail",
                c.true_fails > 0 and worse <= MAX_FALSE_PASS_WORSE + _ROUNDING,
            )
        )
    large = {n: s for n, s in c.strata.items() if s[0] >= LARGE_STRATUM}
    changes = {n: (new - old) / size for n, (size, old, new) in large.items()}
    worst = min(changes, key=changes.__getitem__) if changes else None
    checks.append(
        Check(
            f"every stratum of {LARGE_STRATUM} or more",
            "at most 5 points worse",
            f"{worst}: {_points(changes[worst])}" if worst else "none is that large",
            worst is None or changes[worst] >= -MAX_STRATUM_WORSE - _ROUNDING,
        )
    )
    checks.append(
        Check(
            "runs without a verdict",
            "not more than the old arm",
            f"{c.new_no_answer} against {c.old_no_answer}",
            c.new_no_answer <= c.old_no_answer,
        )
    )
    if judge:
        old_cost, new_cost = c.old_cost or (None, None), c.new_cost or (None, None)
        limits = (
            ("cost, median", new_cost[0], old_cost[0], MAX_COST_MEDIAN),
            ("cost, 95th percentile", new_cost[1], old_cost[1], MAX_COST_P95),
            ("time, 95th percentile", c.new_time_p95, c.old_time_p95, MAX_TIME_P95),
        )
        for name, new, old, limit in limits:
            ratio = _ratio(new, old)
            checks.append(
                Check(
                    name,
                    f"at most {limit} times",
                    "not known" if ratio is None else f"{ratio:.2f} times",
                    ratio is not None and ratio <= limit + _ROUNDING,
                )
            )
        share = c.new_deadline / c.pairs
        checks.append(
            Check(
                "ended by the deadline",
                "at most 1%",
                f"{c.new_deadline} of {c.pairs} ({share:.1%})",
                share <= MAX_DEADLINE_SHARE + _ROUNDING,
            )
        )
    checks += more
    if all(check.holds for check in checks):
        result = "replace"
    elif not judge and gain < least - _ROUNDING:
        # 240 tasks cannot tell a smaller gain, or a tie, from luck.
        result = "not_shown"
    elif abs(gain) <= TIE + _ROUNDING:
        result = "tie"
    else:
        result = "keep"
    return Decision(result, gain, checks)


def gate_to_sealed(decision: Decision, cases: int) -> str | None:
    """What the development set says about a sealed run of A2: ``go``, ``stop`` or
    ``more`` (200 more cases of the same strata, then 3 points over all 400).

    None when nothing can be said: a void or undecided comparison, or fewer cases than
    the gate was made for."""
    if decision.gain is None or cases < DEVELOPMENT_CASES:
        return None
    if decision.gain >= MIN_GAIN_FOR_SEALED - _ROUNDING:
        return "go"
    if decision.gain < STOP_BELOW - _ROUNDING or cases >= 2 * DEVELOPMENT_CASES:
        return "stop"
    return "more"


def rule_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
