"""Multi-harness Path B helpers: deterministic harness assignment and per-harness metrics."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

KNOWN_HARNESSES: tuple[str, ...] = (
    "opencode",
    "claude-code",
    "codex",
    "mini-swe-agent",
)
KNOWN_HARNESS_SET: frozenset[str] = frozenset(KNOWN_HARNESSES)

DEFAULT_MAX_CALLS = 17
DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_CONTEXT_TOKENS = 131_072

MIN_MAX_CALLS = 1
MAX_MAX_CALLS = 100
MIN_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 1800
MIN_CONTEXT_TOKENS = 8192
MAX_CONTEXT_TOKENS = 1_048_576

ELIGIBLE_RUNNER_KINDS: frozenset[str] = frozenset(
    {"container_shell", "repo_patch_swe", "harbor_bundle"}
)
EXCLUDED_BENCHMARK_IDS: frozenset[str] = frozenset({"ctf-security-bench"})

# Two-sided 95% z-score matching simulate.services.run_compare.Z.
_WILSON_Z = 1.959963984540054


def _wilson_95(passed: int, graded: int) -> list[float]:
    """Two-sided 95% Wilson score interval for passed / graded, rounded to 4 decimals."""
    if graded <= 0:
        return [0.0, 1.0]
    z = _WILSON_Z
    z2 = z * z
    p = passed / graded
    denom = 1.0 + z2 / graded
    center = (p + z2 / (2.0 * graded)) / denom
    half = (z / denom) * math.sqrt((p * (1.0 - p) + z2 / (4.0 * graded)) / graded)
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def _validate_harness_names(names: Sequence[str]) -> list[str]:
    if not names:
        raise ValueError("harness names must be non-empty")
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in names:
        name = str(raw)
        if name not in KNOWN_HARNESS_SET:
            raise ValueError(f"unknown harness {name!r}")
        if name in seen:
            raise ValueError(f"duplicate harness {name!r}")
        seen.add(name)
        ordered.append(name)
    return ordered


def assignments(
    tasks: Sequence[str],
    roster: Mapping[str, str] | Sequence[str],
    names: Sequence[str],
    trials: int,
) -> dict[str, list[str]]:
    """Assign one deterministic harness per task for Path B training runs.

    Uses ``names[position % len(names)]`` where ``position`` is the task's index in the
    sorted full train roster, so every task keeps the same harness across subsets, steps,
    restarts, and trainer processes.
    """
    ordered_names = _validate_harness_names(names)
    if trials < 1:
        raise ValueError("trials must be >= 1")
    if isinstance(roster, Mapping):
        train_roster = sorted(
            str(key) for key, split in roster.items() if str(split) == "train"
        )
    else:
        train_roster = sorted(str(key) for key in roster)
    positions = {task: idx for idx, task in enumerate(train_roster)}
    result: dict[str, list[str]] = {}
    for task in tasks:
        if task not in positions:
            raise ValueError(f"task {task!r} is not in the train roster")
        chosen = ordered_names[positions[task] % len(ordered_names)]
        result[task] = [chosen] * trials
    return result


def evaluation_assignments(
    tasks: Sequence[str],
    names: Sequence[str],
    trials: int,
) -> dict[str, list[str]]:
    """Assign every listed harness repeated ``trials`` times to every evaluation task."""
    ordered_names = _validate_harness_names(names)
    if trials < 1:
        raise ValueError("trials must be >= 1")
    per_task = list(ordered_names) * trials
    return {task: list(per_task) for task in tasks}


def build_cli_harness_metadata(
    harness_spec: Mapping[str, Any],
    assignments_map: Mapping[str, Sequence[str]],
) -> dict[str, Any]:
    """Build the canonical ``metadata.cli_harness`` dict stored on a hosted run.

    Keys match ALK's strict ``CliHarnessPlan`` schema (``extra="forbid"``) verbatim:
    ``assignments``, ``max_calls``, ``timeout_seconds``, and ``context_tokens``.
    """
    return {
        "assignments": {task: list(items) for task, items in assignments_map.items()},
        "max_calls": int(harness_spec.get("max_calls", DEFAULT_MAX_CALLS)),
        "timeout_seconds": int(
            harness_spec.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        ),
        "context_tokens": int(
            harness_spec.get("context_tokens", DEFAULT_CONTEXT_TOKENS)
        ),
    }


def episode_harness_info(
    receipt_body: Mapping[str, Any] | None,
) -> tuple[str | None, int | None, str | None]:
    """Extract ``(harness, tool_calls, stop_reason)`` from a receipt body."""
    if not isinstance(receipt_body, Mapping):
        return None, None, None
    call = receipt_body.get("call")
    if not isinstance(call, Mapping):
        return None, None, None
    cli = call.get("cli_harness")
    if not isinstance(cli, Mapping):
        raw_stop = call.get("stop_reason")
        stop = str(raw_stop).strip() or None if isinstance(raw_stop, str) else None
        return None, None, stop
    raw_name = cli.get("harness")
    name = str(raw_name).strip() or None if isinstance(raw_name, str) else None
    raw_tc = cli.get("tool_calls")
    tool_calls = (
        int(raw_tc)
        if isinstance(raw_tc, int) and not isinstance(raw_tc, bool) and raw_tc >= 0
        else None
    )
    raw_stop = cli.get("stop_reason") or call.get("stop_reason")
    stop = str(raw_stop).strip() or None if isinstance(raw_stop, str) else None
    return name, tool_calls, stop


def compute_per_harness(
    episodes: Iterable[Mapping[str, Any]],
    harnesses: Sequence[str],
    *,
    min_coverage_percent: int = 90,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Compute per-harness pass@1 metrics, Wilson 95% CI, and pooled coverage eligibility.

    Ungraded episodes (``reward is None``) never count as failures. The returned boolean
    ``all_covered`` is True only when **every** listed harness has at least one graded
    episode and meets ``min_coverage_percent``; callers must withhold the pooled
    ``pass_rate`` when ``all_covered`` is False.
    """
    ordered = list(dict.fromkeys(str(name) for name in harnesses if str(name)))
    if not ordered:
        return {}, False

    buckets: dict[str, dict[str, Any]] = {
        name: {
            "graded": 0,
            "passed": 0,
            "failed": 0,
            "ungraded": 0,
            "tool_calls": [],
        }
        for name in ordered
    }
    for ep in episodes:
        name = ep.get("harness")
        if not isinstance(name, str) or name not in buckets:
            continue
        bucket = buckets[name]
        reward = ep.get("reward")
        if reward is None:
            bucket["ungraded"] += 1
            continue
        bucket["graded"] += 1
        if float(reward) >= 1.0:
            bucket["passed"] += 1
        else:
            bucket["failed"] += 1
        tc = ep.get("tool_calls")
        if isinstance(tc, (int, float)) and not isinstance(tc, bool):
            bucket["tool_calls"].append(float(tc))

    per_harness: dict[str, dict[str, Any]] = {}
    all_covered = True
    for name in ordered:
        bucket = buckets[name]
        graded = bucket["graded"]
        passed = bucket["passed"]
        failed = bucket["failed"]
        ungraded = bucket["ungraded"]
        total_h = graded + ungraded
        covered = (
            graded > 0
            and total_h > 0
            and graded * 100 >= total_h * min_coverage_percent
        )
        if not covered:
            all_covered = False
        pass_rate = round(passed / graded, 4) if covered else None
        wilson_95 = _wilson_95(passed, graded) if covered else None
        tc_values: list[float] = bucket["tool_calls"]
        mean_tool_calls = (
            round(sum(tc_values) / len(tc_values), 4) if tc_values else None
        )
        per_harness[name] = {
            "graded": graded,
            "passed": passed,
            "failed": failed,
            "ungraded": ungraded,
            "pass_rate": pass_rate,
            "pass_rate_wilson_95": wilson_95,
            "mean_tool_calls": mean_tool_calls,
        }
    return per_harness, all_covered


__all__ = [
    "DEFAULT_CONTEXT_TOKENS",
    "DEFAULT_MAX_CALLS",
    "DEFAULT_TIMEOUT_SECONDS",
    "ELIGIBLE_RUNNER_KINDS",
    "EXCLUDED_BENCHMARK_IDS",
    "KNOWN_HARNESSES",
    "KNOWN_HARNESS_SET",
    "MAX_CONTEXT_TOKENS",
    "MAX_MAX_CALLS",
    "MAX_TIMEOUT_SECONDS",
    "MIN_CONTEXT_TOKENS",
    "MIN_MAX_CALLS",
    "MIN_TIMEOUT_SECONDS",
    "assignments",
    "build_cli_harness_metadata",
    "compute_per_harness",
    "episode_harness_info",
    "evaluation_assignments",
]
