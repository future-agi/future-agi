"""Parity verification and runtime config drift checks for public benchmarks."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.public_benchmark_fixtures import load_reference_trajectories
from simulate.services.public_benchmark_runtime.grading import execute_grader
from simulate.services.public_benchmark_runtime.upstream_bridge import (
    SOURCE_MODE_BUNDLED_FIXTURES,
    VERIFICATION_MODE_PINNED_REPLAY,
    configured_upstream_source_path,
    evaluate_live_upstream_parity,
)

FIX_ACTION_RAISE_LIMIT = "raise_limit_to_match"
FIX_ACTION_MATCH_UPSTREAM = "match_upstream_config"
SUPPORTED_PARITY_FIX_ACTIONS = frozenset(
    {FIX_ACTION_RAISE_LIMIT, FIX_ACTION_MATCH_UPSTREAM}
)
REFERENCE_AGENT_NAME = "pinned-reference-agent"


def runtime_config_drift(
    spec: Any,
    runtime_config: Mapping[str, Any],
) -> tuple[str, Any, Any] | None:
    """Return the first ``(config_key, current_value, upstream_value)`` that differs from upstream,
    including any extra non-upstream keys."""
    for key, upstream_value in spec.upstream_runtime_config.items():
        current_value = runtime_config.get(key)
        if current_value != upstream_value:
            return key, current_value, upstream_value
    for extra_key in sorted(set(runtime_config) - set(spec.upstream_runtime_config)):
        return extra_key, runtime_config[extra_key], None
    return None


def drift_mismatch_payload(
    task_id: str,
    drift: tuple[str, Any, Any],
    reason: str | None = None,
) -> dict[str, Any]:
    cfg_key, cur_val, up_val = drift
    is_lower = (
        isinstance(cur_val, (int, float))
        and isinstance(up_val, (int, float))
        and cur_val < up_val
    )
    if reason:
        why = (
            f"Hosted {cfg_key}={cur_val} differs from upstream {cfg_key}={up_val}. "
            f"{reason}"
        ).strip()
    elif up_val is None:
        why = (
            f"Runtime config drift: unexpected key {cfg_key}={cur_val!r} is not part of "
            "upstream runtime config; scores would not be comparable."
        )
    else:
        why = (
            f"Runtime config drift: hosted {cfg_key}={cur_val} does not match "
            f"upstream {cfg_key}={up_val}; scores would not be comparable."
        )
    return {
        "task": task_id,
        "why": why,
        "fix_action": (
            FIX_ACTION_RAISE_LIMIT if is_lower else FIX_ACTION_MATCH_UPSTREAM
        ),
        "fix_label": ("Raise limit to match" if is_lower else "Match upstream config"),
        "config_key": cfg_key,
        "current_value": cur_val,
        "upstream_value": up_val,
    }


def evaluate_parity(
    spec: Any,
    *,
    upstream_revision: str,
    runtime_config: Mapping[str, Any],
    repeats: int,
) -> dict[str, Any]:
    """Run live upstream world replay when configured, else replay pinned reference trajectories."""
    source_path = configured_upstream_source_path(spec)
    if source_path is not None and spec.id in (
        "tau-bench-retail",
        "tau-bench-airline",
        "tau2-bench",
    ):
        return evaluate_live_upstream_parity(
            spec,
            source_path=source_path,
            upstream_revision=upstream_revision,
            runtime_config=runtime_config,
            repeats=repeats,
            drift_fn=runtime_config_drift,
            drift_mismatch_fn=drift_mismatch_payload,
            reference_agent_name=REFERENCE_AGENT_NAME,
        )

    try:
        trajectories, fixture_digest = load_reference_trajectories(
            spec.id, upstream_revision
        )
    except (KeyError, ValueError) as exc:
        raise HostedHarnessError(
            "parity_fixture_missing",
            str(exc),
            status_code=409,
        ) from exc

    rows: list[dict[str, Any]] = []
    first_mismatch: dict[str, Any] | None = None
    drift = runtime_config_drift(spec, runtime_config)

    for trajectory in trajectories:
        task_id = str(trajectory["task_id"])
        upstream_verdict = str(trajectory["upstream_verdict"])
        known_failure = bool(trajectory.get("known_failure"))
        hosted_passed, reason, _timed_out = execute_grader(
            spec,
            trajectory,
            runtime_config,
            allow_reference_command=True,
            trusted_bare_hash=True,
            trust_caller_assertions=True,
            trust_caller_env_assertions=True,
        )
        hosted_verdict = "pass" if hosted_passed else "fail"
        matched = hosted_verdict == upstream_verdict

        rows.append(
            {
                "task": task_id,
                "upstream": upstream_verdict,
                "hosted": hosted_verdict,
                "match": matched,
                "known_failure": known_failure,
            }
        )
        if not matched and first_mismatch is None:
            if drift is not None:
                first_mismatch = drift_mismatch_payload(task_id, drift, reason=reason)
            else:
                first_mismatch = {
                    "task": task_id,
                    "why": reason or "Hosted grader verdict disagreed with upstream.",
                    "fix_action": FIX_ACTION_MATCH_UPSTREAM,
                    "fix_label": "Match upstream config",
                    "config_key": "",
                    "current_value": None,
                    "upstream_value": None,
                }

    if drift is not None and first_mismatch is None:
        first_mismatch = drift_mismatch_payload(
            rows[0]["task"] if rows else spec.known_failure_task,
            drift,
        )

    total = len(rows)
    matched_count = sum(1 for row in rows if row["match"])
    known_failure_rows = [row for row in rows if row["known_failure"]]
    known_failures = len(known_failure_rows)
    known_failure_matched = bool(known_failure_rows) and all(
        row["match"] and row["upstream"] == "fail" and row["hosted"] == "fail"
        for row in known_failure_rows
    )
    is_matched = (
        total > 0
        and matched_count == total
        and first_mismatch is None
        and drift is None
        and known_failure_matched
    )

    return {
        "benchmark_id": spec.id,
        "upstream_revision": upstream_revision,
        "matched": matched_count,
        "total": total,
        "is_matched": is_matched,
        "known_failures": known_failures,
        "known_failure_task": spec.known_failure_task,
        "known_failure_matched": known_failure_matched,
        "reference_agent": REFERENCE_AGENT_NAME,
        "verification_mode": VERIFICATION_MODE_PINNED_REPLAY,
        "source_mode": SOURCE_MODE_BUNDLED_FIXTURES,
        "world_runtime": None,
        "fixture_digest": fixture_digest,
        "rows": rows,
        "mismatch": first_mismatch,
        **spec.determinism_metadata(repeats=repeats),
    }
