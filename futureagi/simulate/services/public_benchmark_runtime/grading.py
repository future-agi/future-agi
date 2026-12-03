"""Authoritative benchmark trial grading, algorithm-aware DB hashing, and server-side anti-forgery verification."""

from __future__ import annotations

import gzip
import hashlib
import inspect
import io
import json
import os
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import structlog
from django.conf import settings
from django.utils import timezone

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services.harness_releases import (
    download_release_archive,
    release_manifest_digest,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    canonical_json_bytes,
)
from simulate.services.public_benchmark_fixtures import load_reference_trajectories
from simulate.services.public_benchmark_runtime.upstream_bridge import (
    DB_HASH_ALGO_CANONICAL_JSON,
    DB_HASH_ALGO_TAU2,
    DB_HASH_ALGO_TAU_BENCH,
    WORLD_RUNTIME_TAU2_BENCH,
    WORLD_RUNTIME_TAU_BENCH,
    safe_task_slug,
)

logger = structlog.get_logger(__name__)

ALLOWED_RUNTIME_OBSERVATION_KEYS = frozenset(
    {
        "final_db",
        "final_db_hash",
        "final_user_db",
        "user_db_hash",
        "db_hash_algorithm",
        "executed_actions",
        "actions_taken",
        "user_actions_taken",
        "tool_calls",
        "outputs",
        "assertion_results",
        "env_assertion_results",
        "env_assertion_checks",
        "nl_assertions_ungraded",
        "grading_status",
        "turns_used",
        "turns",
        "max_turns",
        "terminated",
        "task_id",
        "domain",
        "world_runtime",
        "upstream_revision",
        "pytest_exit_code",
        "failed_tests",
        "duration_seconds",
        "errored",
        "error_reason",
    }
)


# --- Exact upstream DB hashing helpers -------------------------------------------------------


def check_expected_outputs(
    expected_outputs: Sequence[str],
    outputs: Sequence[str],
) -> tuple[bool, list[str]]:
    """Substring output check matching ``tau_bench/envs/base.py`` (strips commas from haystack only)."""
    normalized_outputs = [str(out).lower().replace(",", "") for out in outputs]
    missing: list[str] = []
    for expected in expected_outputs:
        needle = str(expected).lower()
        if not any(needle in haystack for haystack in normalized_outputs):
            missing.append(str(expected))
    return (len(missing) == 0), missing


def canonical_action_key(action: Any) -> str:
    if isinstance(action, str):
        return action
    return canonical_json_bytes(action).decode("utf-8")


def normalize_hash(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :]
    return cleaned


def is_sha256_hex(value: str) -> bool:
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def compute_db_hash(data: Any, algorithm: str) -> str:
    """Compute DB state hash, delegating upstream τ-bench / τ²-bench algorithms exclusively to ALK."""
    algo = str(algorithm or DB_HASH_ALGO_CANONICAL_JSON).strip()
    if algo == DB_HASH_ALGO_CANONICAL_JSON:
        return normalize_hash(canonical_digest(data))
    try:
        from fi.alk.bench.upstream_tau import compute_db_hash_by_algorithm
    except ImportError as exc:
        raise HostedHarnessError(
            "upstream_benchmark_runtime_unavailable",
            (
                f"DB hash algorithm {algo!r} requires fi.alk.bench.upstream_tau "
                "(single source of truth)."
            ),
            status_code=503,
            retryable=True,
        ) from exc
    return normalize_hash(compute_db_hash_by_algorithm(data, algo))


def _resolved_turns_used(trajectory: Mapping[str, Any]) -> int:
    raw = trajectory.get("turns_used")
    if raw is None:
        raw = trajectory.get("turns")
    return int(raw or 0)


# --- Exact upstream tau2 action comparison & env-assertion matching --------------------------


def _strip_user_tool_prefix(name: str) -> str:
    cleaned = name.strip()
    if cleaned.startswith("user:"):
        return cleaned[len("user:") :]
    return cleaned


def _normalize_predicted_tool_calls(
    trajectory: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return normalized predicted tool calls matching upstream ``tau2/evaluator/evaluator_action.py``.

    Preserves all predicted calls (including errored tool calls, matching upstream).
    """
    calls: list[dict[str, Any]] = []
    for raw_list in (
        trajectory.get("tool_calls") or (),
        trajectory.get("actions_taken") or (),
        trajectory.get("user_actions_taken") or (),
    ):
        for entry in raw_list:
            if not isinstance(entry, Mapping):
                continue
            raw_name = str(entry.get("name") or "").strip()
            if not raw_name:
                continue
            raw_args = entry.get("arguments")
            if raw_args is None:
                raw_args = entry.get("kwargs")
            arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            calls.append(
                {
                    "name": _strip_user_tool_prefix(raw_name),
                    "raw_name": raw_name,
                    "arguments": arguments,
                }
            )
    return calls


def _action_matches_tool_call(
    required_action: Mapping[str, Any],
    tool_call: Mapping[str, Any],
) -> bool:
    """Exact port of upstream ``tau2/data_model/tasks.py`` ``Action.compare_with_tool_call``.

    Matches on tool ``name`` ONLY (no ``requestor`` check, does not filter errored calls).
    When ``compare_args is None``, compares ONLY keys present in ``tool_call['arguments']``.
    """
    req_name = _strip_user_tool_prefix(str(required_action.get("name") or ""))
    tc_name = _strip_user_tool_prefix(str(tool_call.get("name") or ""))
    if not req_name or req_name != tc_name:
        return False

    raw_req_args = required_action.get("arguments")
    if raw_req_args is None:
        raw_req_args = required_action.get("kwargs")
    action_args = dict(raw_req_args) if isinstance(raw_req_args, Mapping) else {}
    tool_args = (
        dict(tool_call.get("arguments") or {})
        if isinstance(tool_call.get("arguments"), Mapping)
        else {}
    )

    compare_args = required_action.get("compare_args")
    if compare_args is None:
        compare_keys = list(tool_args.keys())
    else:
        compare_keys = list(compare_args)
    if len(compare_keys) == 0:
        return True
    filtered_tool = {k: tool_args[k] for k in compare_keys if k in tool_args}
    filtered_action = {k: action_args[k] for k in compare_keys if k in action_args}
    return filtered_tool == filtered_action


def _legacy_executed_action_names(trajectory: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for action in trajectory.get("executed_actions") or ():
        if isinstance(action, str):
            names.add(action)
        elif isinstance(action, Mapping):
            names.add(canonical_action_key(action))
            if action.get("name"):
                names.add(str(action["name"]))
    for call in _normalize_predicted_tool_calls(trajectory):
        names.add(call["name"])
        names.add(call["raw_name"])
    return names


def _expected_env_assertion_keys(
    env_assertions: Sequence[Mapping[str, Any]],
) -> list[str]:
    keys: list[str] = []
    for idx, assertion in enumerate(env_assertions):
        env_type = str(assertion.get("env_type") or "assistant")
        func_name = str(
            assertion.get("func_name")
            or assertion.get("name")
            or assertion.get("assertion")
            or f"assertion_{idx}"
        )
        keys.append(f"{env_type}:{func_name}#{idx}")
    return keys


# --- Authoritative graders (τ-bench, τ²-bench, Terminal-Bench) -------------------------------


def grade_tau_bench_db(
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: Any,
    *,
    trusted_bare_hash: bool = False,
) -> tuple[bool, str, bool]:
    """Return ``(passed, reason, timed_out)`` for τ-bench DB-hash grading with anti-forgery checks."""
    max_turns = int(
        runtime_config.get(
            "max_turns", spec.default_runtime_config.get("max_turns", 30)
        )
    )
    turns_used = _resolved_turns_used(trajectory)
    if turns_used > max_turns:
        return False, f"exceeded max_turns ({turns_used} > {max_turns})", False

    expected_db_hash = normalize_hash(trajectory.get("expected_db_hash"))
    expected_db = trajectory.get("expected_db")
    supplied_hash = normalize_hash(trajectory.get("final_db_hash"))
    final_db = trajectory.get("final_db")
    db_hash_algorithm = str(
        trajectory.get("db_hash_algorithm")
        or (DB_HASH_ALGO_TAU_BENCH if expected_db_hash else DB_HASH_ALGO_CANONICAL_JSON)
    )

    if expected_db_hash:
        if isinstance(final_db, Mapping):
            recomputed_hash = compute_db_hash(final_db, db_hash_algorithm)
            if supplied_hash:
                if not is_sha256_hex(supplied_hash):
                    return False, "invalid final_db_hash format", False
                if supplied_hash != recomputed_hash:
                    return False, "final_db_hash mismatch against final_db", False
            actual_hash = recomputed_hash
        elif supplied_hash:
            if not is_sha256_hex(supplied_hash):
                return False, "invalid final_db_hash format", False
            if not trusted_bare_hash:
                return (
                    False,
                    "unverified bare final_db_hash rejected; provide final_db or tool_calls for server verification",
                    False,
                )
            actual_hash = supplied_hash
        else:
            return False, "missing expected_db or final_db state", False

        if actual_hash != expected_db_hash:
            return (
                False,
                f"db hash mismatch ({actual_hash[:16]} != {expected_db_hash[:16]})",
                False,
            )
    else:
        if not isinstance(expected_db, Mapping) or not isinstance(final_db, Mapping):
            return False, "missing expected_db or final_db state", False
        recomputed_final = compute_db_hash(final_db, db_hash_algorithm)
        if supplied_hash:
            if not is_sha256_hex(supplied_hash):
                return False, "invalid final_db_hash format", False
            if supplied_hash != recomputed_final:
                return False, "final_db_hash mismatch against final_db", False
        expected_hash = canonical_digest(expected_db)
        final_hash = canonical_digest(final_db)
        if expected_hash != final_hash:
            return (
                False,
                f"db hash mismatch ({final_hash[:19]} != {expected_hash[:19]})",
                False,
            )

    outputs_ok, missing = check_expected_outputs(
        trajectory.get("expected_outputs") or (),
        trajectory.get("outputs") or (),
    )
    if not outputs_ok:
        return False, f"missing required outputs: {missing}", False
    return True, "db hash and required outputs matched", False


def _invoke_server_nl_judge(
    nl_judge: Callable[..., Any],
    *,
    required_assertions: Sequence[str],
    outputs: Sequence[str],
    task_id: str,
) -> dict[str, bool]:
    sig = inspect.signature(nl_judge)
    params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    all_kwargs = {
        "nl_assertions": list(required_assertions),
        "assertions": list(required_assertions),
        "outputs": list(outputs),
        "task_id": task_id,
    }
    kwargs = (
        all_kwargs
        if has_var_kw
        else {k: v for k, v in all_kwargs.items() if k in params}
    )
    raw = nl_judge(**kwargs)
    if isinstance(raw, Mapping):
        return {str(k): bool(v) for k, v in raw.items()}
    return {}


def grade_tau2_dual_control(
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: Any,
    *,
    trusted_bare_hash: bool = False,
    trust_caller_assertions: bool = False,
    trust_caller_env_assertions: bool = False,
    nl_judge: Callable[..., Any] | None = None,
) -> tuple[bool, str, bool]:
    """Return ``(passed, reason, timed_out)`` for τ²-bench dual-control grading."""
    max_turns = int(
        runtime_config.get(
            "max_turns", spec.default_runtime_config.get("max_turns", 30)
        )
    )
    turns_used = _resolved_turns_used(trajectory)
    if turns_used > max_turns:
        return False, f"exceeded max_turns ({turns_used} > {max_turns})", False

    expected_db_hash = normalize_hash(trajectory.get("expected_db_hash"))
    expected_db = trajectory.get("expected_db")
    supplied_hash = normalize_hash(trajectory.get("final_db_hash"))
    final_db = trajectory.get("final_db")
    db_hash_algorithm = str(
        trajectory.get("db_hash_algorithm")
        or (DB_HASH_ALGO_TAU2 if expected_db_hash else DB_HASH_ALGO_CANONICAL_JSON)
    )

    raw_basis = trajectory.get("reward_basis")
    if raw_basis:
        has_explicit_basis = True
        reward_basis = {
            str(item).strip().upper() for item in raw_basis if str(item).strip()
        }
    elif expected_db_hash or db_hash_algorithm == DB_HASH_ALGO_TAU2:
        # Upstream tau2 default reward_basis is ("DB", "COMMUNICATE") when omitted
        has_explicit_basis = True
        reward_basis = {"DB", "COMMUNICATE"}
    else:
        # Legacy offline bundled-fixture format without reward_basis
        has_explicit_basis = False
        reward_basis = set()

    check_db = "DB" in reward_basis if has_explicit_basis else True
    if check_db:
        if expected_db_hash:
            if isinstance(final_db, Mapping):
                recomputed_hash = compute_db_hash(final_db, db_hash_algorithm)
                if supplied_hash:
                    if not is_sha256_hex(supplied_hash):
                        return False, "invalid final_db_hash format", False
                    if supplied_hash != recomputed_hash:
                        return False, "final_db_hash mismatch against final_db", False
                actual_hash = recomputed_hash
            elif supplied_hash:
                if not is_sha256_hex(supplied_hash):
                    return False, "invalid final_db_hash format", False
                if not trusted_bare_hash:
                    return (
                        False,
                        "unverified bare final_db_hash rejected; provide final_db or tool_calls for server verification",
                        False,
                    )
                actual_hash = supplied_hash
            else:
                return False, "missing expected_db or final_db state", False
            if actual_hash != expected_db_hash:
                return (
                    False,
                    f"db hash mismatch ({actual_hash[:16]} != {expected_db_hash[:16]})",
                    False,
                )
        else:
            if not isinstance(expected_db, Mapping) or not isinstance(
                final_db, Mapping
            ):
                return False, "missing expected_db or final_db state", False
            recomputed_final = compute_db_hash(final_db, db_hash_algorithm)
            if supplied_hash:
                if not is_sha256_hex(supplied_hash):
                    return False, "invalid final_db_hash format", False
                if supplied_hash != recomputed_final:
                    return False, "final_db_hash mismatch against final_db", False
            expected_hash = canonical_digest(expected_db)
            final_hash = canonical_digest(final_db)
            if expected_hash != final_hash:
                return (
                    False,
                    f"db hash mismatch ({final_hash[:19]} != {expected_hash[:19]})",
                    False,
                )

        expected_user_db_hash = normalize_hash(trajectory.get("expected_user_db_hash"))
        if expected_user_db_hash:
            final_user_db = trajectory.get("final_user_db")
            supplied_user_hash = normalize_hash(trajectory.get("user_db_hash"))
            if isinstance(final_user_db, Mapping):
                recomputed_user = compute_db_hash(final_user_db, db_hash_algorithm)
                if supplied_user_hash:
                    if not is_sha256_hex(supplied_user_hash):
                        return False, "invalid user_db_hash format", False
                    if supplied_user_hash != recomputed_user:
                        return (
                            False,
                            "user_db_hash mismatch against final_user_db",
                            False,
                        )
                actual_user_hash = recomputed_user
            elif supplied_user_hash:
                if not is_sha256_hex(supplied_user_hash):
                    return False, "invalid user_db_hash format", False
                if not trusted_bare_hash:
                    return (
                        False,
                        "unverified bare user_db_hash rejected; provide final_user_db or tool_calls for server verification",
                        False,
                    )
                actual_user_hash = supplied_user_hash
            else:
                return False, "missing or invalid user_db_hash", False
            if actual_user_hash != expected_user_db_hash:
                return (
                    False,
                    f"user db hash mismatch ({actual_user_hash[:16]} != {expected_user_db_hash[:16]})",
                    False,
                )

    required_actions = list(trajectory.get("required_actions") or ())
    check_actions = (
        "ACTION" in reward_basis if has_explicit_basis else bool(required_actions)
    )
    if check_actions and required_actions:
        predicted_calls = _normalize_predicted_tool_calls(trajectory)
        legacy_names = _legacy_executed_action_names(trajectory)
        missing_actions: list[str] = []
        for req in required_actions:
            if isinstance(req, Mapping):
                if not any(
                    _action_matches_tool_call(req, call) for call in predicted_calls
                ):
                    missing_actions.append(canonical_action_key(req))
            else:
                key = canonical_action_key(req)
                if key not in legacy_names:
                    missing_actions.append(key)
        if missing_actions:
            return False, f"missing required actions: {missing_actions}", False

    env_assertions = list(trajectory.get("env_assertions") or ())
    check_env_assertions = (
        "ENV_ASSERTION" in reward_basis if has_explicit_basis else bool(env_assertions)
    )
    if check_env_assertions:
        if env_assertions and not trust_caller_env_assertions:
            return (
                False,
                "unverified caller env_assertion_results rejected; server-side sealed-world replay required",
                False,
            )
        env_assertion_results = trajectory.get("env_assertion_results")
        if not isinstance(env_assertion_results, Mapping):
            if env_assertions:
                return False, "missing required env_assertion_results", False
        else:
            expected_keys = _expected_env_assertion_keys(env_assertions)
            failed_env: list[str] = []
            for key in expected_keys:
                if key not in env_assertion_results or not bool(
                    env_assertion_results[key]
                ):
                    failed_env.append(key)
            if not expected_keys:
                for key, passed_val in env_assertion_results.items():
                    if not bool(passed_val):
                        failed_env.append(str(key))
            if failed_env:
                return False, f"failed env assertions: {failed_env}", False

    required_assertions = list(trajectory.get("required_assertions") or ())
    check_nl = (
        "NL_ASSERTION" in reward_basis
        if has_explicit_basis
        else bool(required_assertions)
    )
    if check_nl and required_assertions:
        if bool(trajectory.get("nl_assertions_ungraded")):
            return (
                False,
                "nl_assertions_ungraded: pinned LLM judge not configured",
                False,
            )
        if nl_judge is not None:
            server_results = _invoke_server_nl_judge(
                nl_judge,
                required_assertions=required_assertions,
                outputs=list(trajectory.get("outputs") or ()),
                task_id=str(trajectory.get("task_id") or ""),
            )
            if not all(str(a) in server_results for a in required_assertions):
                return (
                    False,
                    "nl_assertions_ungraded: pinned LLM judge not configured",
                    False,
                )
            failed_assertions = [
                str(a)
                for a in required_assertions
                if not bool(server_results.get(str(a), False))
            ]
            if failed_assertions:
                return False, f"failed assertions: {failed_assertions}", False
        elif trust_caller_assertions:
            assertion_results = trajectory.get("assertion_results") or {}
            failed_assertions = [
                str(assertion)
                for assertion in required_assertions
                if not bool(assertion_results.get(str(assertion), False))
            ]
            if failed_assertions:
                return False, f"failed assertions: {failed_assertions}", False
        else:
            # Anti-forgery: NEVER trust caller-asserted NL_ASSERTION booleans without a server-side judge
            return (
                False,
                "nl_assertions_ungraded: pinned LLM judge not configured",
                False,
            )

    expected_outputs = list(trajectory.get("expected_outputs") or ())
    check_communicate = (
        "COMMUNICATE" in reward_basis if has_explicit_basis else bool(expected_outputs)
    )
    if check_communicate and expected_outputs:
        outputs_ok, missing = check_expected_outputs(
            expected_outputs,
            trajectory.get("outputs") or (),
        )
        if not outputs_ok:
            return False, f"missing required communication outputs: {missing}", False

    return True, "db hash, actions, communication, and assertions matched", False


def _run_terminal_command_grader(
    terminal_task: Mapping[str, Any],
    candidate_files: Mapping[str, Any],
    *,
    timeout_seconds: float,
) -> tuple[bool, str, bool]:
    """Execute trusted pinned reference Terminal-Bench verification command (parity-check ONLY)."""
    grader_cmd = str(terminal_task.get("grader_cmd") or "").strip()
    grader_files = terminal_task.get("grader_files") or {}
    base_files = terminal_task.get("files") or {}
    if not grader_cmd:
        return False, "terminal task missing grader_cmd", False

    with tempfile.TemporaryDirectory(prefix="tbench-grade-") as tmpdir:
        work_dir = Path(tmpdir) / "work"
        grader_dir = Path(tmpdir) / "grader"
        work_dir.mkdir()
        grader_dir.mkdir()
        work_root = work_dir.resolve()
        grader_root = grader_dir.resolve()
        for rel_path, content in {**base_files, **candidate_files}.items():
            target = (work_root / str(rel_path)).resolve()
            if not target.is_relative_to(work_root):
                return False, f"invalid candidate file path {rel_path!r}", False
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
        for rel_path, content in grader_files.items():
            target = (grader_root / str(rel_path)).resolve()
            if not target.is_relative_to(grader_root):
                return False, f"invalid grader file path {rel_path!r}", False
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GRADER_DIR": str(grader_root),
        }
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", grader_cmd],
                cwd=str(work_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=max(1.0, float(timeout_seconds)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, f"grader timed out after {timeout_seconds:g}s", True
        if proc.returncode == 0:
            return True, "container verification tests passed", False
        return (
            False,
            f"container verification exited with code {proc.returncode}",
            False,
        )


def grade_terminal_bench_runtime(
    artifacts: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: Any,
) -> tuple[bool, str, bool]:
    """Evaluate structured E2B sandbox container test results (NEVER spawns subprocesses)."""
    timeout_seconds = float(
        runtime_config.get(
            "timeout_seconds",
            spec.default_runtime_config.get("timeout_seconds", 180),
        )
    )
    duration = artifacts.get("duration_seconds")
    if duration is not None and float(duration) > timeout_seconds:
        return (
            False,
            f"task timed out after {timeout_seconds:g}s (required {float(duration):g}s)",
            True,
        )

    exit_code = artifacts.get("pytest_exit_code")
    if exit_code is None:
        return False, "missing sandbox container test exit code", False

    raw_failed = artifacts.get("failed_tests")
    if isinstance(raw_failed, (list, tuple, set)):
        has_failed_tests = len(raw_failed) > 0
        failed_desc = ", ".join(str(item) for item in raw_failed)
    elif isinstance(raw_failed, int):
        has_failed_tests = raw_failed > 0
        failed_desc = str(raw_failed)
    else:
        has_failed_tests = bool(raw_failed)
        failed_desc = str(raw_failed or "")

    if int(exit_code) == 0 and not has_failed_tests:
        return True, "container verification tests passed", False
    if has_failed_tests:
        return (
            False,
            f"container verification failed tests ({failed_desc}, exit code {exit_code})",
            False,
        )
    return False, f"container verification exited with code {exit_code}", False


def grade_terminal_bench(
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: Any,
    *,
    allow_reference_command: bool = False,
) -> tuple[bool, str, bool]:
    """Return ``(passed, reason, timed_out)`` for Terminal-Bench container test grading."""
    if not allow_reference_command:
        return grade_terminal_bench_runtime(trajectory, runtime_config, spec)

    timeout_seconds = float(
        runtime_config.get(
            "timeout_seconds",
            spec.default_runtime_config.get("timeout_seconds", 180),
        )
    )
    duration = trajectory.get("simulated_duration_s")
    if duration is None:
        duration = trajectory.get("duration_seconds")
    if duration is not None and float(duration) > timeout_seconds:
        return (
            False,
            f"task timed out after {timeout_seconds:g}s (required {float(duration):g}s)",
            True,
        )

    terminal_task = trajectory.get("terminal_task")
    if isinstance(terminal_task, Mapping) and terminal_task.get("grader_cmd"):
        return _run_terminal_command_grader(
            terminal_task,
            trajectory.get("candidate_files") or {},
            timeout_seconds=timeout_seconds,
        )
    return grade_terminal_bench_runtime(trajectory, runtime_config, spec)


def execute_grader(
    spec: Any,
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    *,
    allow_reference_command: bool = False,
    trusted_bare_hash: bool = False,
    trust_caller_assertions: bool = False,
    trust_caller_env_assertions: bool = False,
    nl_judge: Callable[..., Any] | None = None,
) -> tuple[bool, str, bool]:
    if spec.grader_kind == "tau_bench_db_hash":
        return grade_tau_bench_db(
            trajectory,
            runtime_config,
            spec,
            trusted_bare_hash=trusted_bare_hash,
        )
    if spec.grader_kind == "tau2_dual_control":
        return grade_tau2_dual_control(
            trajectory,
            runtime_config,
            spec,
            trusted_bare_hash=trusted_bare_hash,
            trust_caller_assertions=trust_caller_assertions,
            trust_caller_env_assertions=trust_caller_env_assertions,
            nl_judge=nl_judge,
        )
    if spec.grader_kind == "terminal_bench_container_tests":
        return grade_terminal_bench(
            trajectory,
            runtime_config,
            spec,
            allow_reference_command=allow_reference_command,
        )
    raise HostedHarnessError(
        "unsupported_benchmark_grader",
        f"Unsupported benchmark grader {spec.grader_kind!r}.",
        status_code=400,
    )


# --- Sealed suite ground-truth loader & server-side tool-call replay verifier ----------------


def normalize_ground_truth_doc(doc: Mapping[str, Any]) -> dict[str, Any]:
    required_assertions = doc.get("required_assertions")
    if required_assertions is None:
        required_assertions = doc.get("nl_assertions")
    return {
        "expected_db": doc.get("expected_db"),
        "expected_db_hash": doc.get("expected_db_hash"),
        "expected_user_db_hash": doc.get("expected_user_db_hash"),
        "db_hash_algorithm": doc.get("db_hash_algorithm"),
        "gold_actions": list(doc.get("gold_actions") or []),
        "expected_outputs": list(doc.get("expected_outputs") or []),
        "required_actions": list(doc.get("required_actions") or []),
        "required_assertions": list(required_assertions or []),
        "env_assertions": list(doc.get("env_assertions") or []),
        "reward_basis": list(doc.get("reward_basis") or []),
    }


def resolve_trial_scenario_key(
    environment_job: HostedHarnessJob,
    call_entry: Any,
    *,
    scenario_key: str | None = None,
) -> str | None:
    """Resolve the trial's scenario_key strictly from server-owned DB rows or receipt stamps."""
    if scenario_key and str(scenario_key).strip():
        return str(scenario_key).strip()
    call_id = getattr(call_entry, "pk", None)
    if call_id is not None:
        exec_key = (
            HostedHarnessExecution.no_workspace_objects.filter(
                call_execution_id=call_id
            )
            .select_related("source_scenario")
            .values_list("source_scenario__scenario_key", flat=True)
            .first()
        )
        if exec_key:
            return str(exec_key)
        direct_key = (
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment_job, call_execution_id=call_id
            )
            .values_list("scenario_key", flat=True)
            .first()
        )
        if direct_key:
            return str(direct_key)
    call_meta = getattr(call_entry, "call_metadata", None) or {}
    if isinstance(call_meta, Mapping):
        stamped = call_meta.get("harness_scenario_key")
        if stamped and str(stamped).strip():
            return str(stamped).strip()
    return None


_MAX_ARCHIVE_DECOMPRESSED_BYTES = 256 * 1024 * 1024


def _safe_gzip_decompress(
    data: bytes, *, max_bytes: int = _MAX_ARCHIVE_DECOMPRESSED_BYTES
) -> bytes:
    """Stream-decompress gzip bytes with a hard ceiling to block decompression bombs."""
    out = io.BytesIO()
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
        while True:
            chunk = gz.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"gzip archive exceeds maximum decompressed size ({max_bytes} bytes)"
                )
            out.write(chunk)
    return out.getvalue()


def _verify_sealed_env_archive_integrity(
    env_bytes: bytes,
    *,
    expected_digest: str | None = None,
) -> None:
    """Verify sealed environment archive manifest digest & per-file SHA-256 before executing bundled code."""
    try:
        raw_tar = _safe_gzip_decompress(env_bytes)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as env_tar:
            members = env_tar.getmembers()
            by_name: dict[str, tarfile.TarInfo] = {}
            for member in members:
                if member.issym() or member.islnk():
                    raise ValueError(
                        f"sealed archive member {member.name!r} is a symlink/hardlink"
                    )
                if (
                    member.isdev()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise ValueError(
                        f"sealed archive member {member.name!r} is a special device"
                    )
                norm = member.name.replace("\\", "/")
                if (
                    not norm
                    or "\x00" in norm
                    or norm.startswith("/")
                    or ".." in Path(norm).parts
                ):
                    raise ValueError(
                        f"unsafe sealed archive member path {member.name!r}"
                    )
                by_name[member.name] = member

            if "release.json" not in by_name:
                raise ValueError("sealed environment archive missing release.json")
            manifest = _read_tar_json(env_tar, "release.json")
            if not isinstance(manifest, Mapping):
                raise ValueError(
                    "sealed environment release.json must be a JSON object"
                )

            manifest_digest = str(manifest.get("digest") or "")
            computed_digest = release_manifest_digest(manifest)
            if not manifest_digest or manifest_digest != computed_digest:
                raise ValueError(
                    "sealed environment release.json digest does not match manifest contents"
                )
            if expected_digest and manifest_digest != expected_digest:
                raise ValueError(
                    f"sealed environment archive digest {manifest_digest!r} != expected {expected_digest!r}"
                )

            declared_files = manifest.get("files")
            if not isinstance(declared_files, list):
                raise ValueError("sealed environment manifest missing files list")

            declared_by_path: dict[str, Mapping[str, Any]] = {}
            for record in declared_files:
                if not isinstance(record, Mapping) or not record.get("path"):
                    raise ValueError(
                        "invalid file entry in sealed environment manifest"
                    )
                declared_by_path[str(record["path"])] = record

            regular_member_names = {
                name
                for name, info in by_name.items()
                if info.isreg() and name != "release.json"
            }
            if regular_member_names != set(declared_by_path):
                raise ValueError(
                    "sealed environment archive file set does not match signed manifest"
                )

            for rel_path, record in declared_by_path.items():
                extracted = env_tar.extractfile(by_name[rel_path])
                if extracted is None:
                    raise ValueError(
                        f"unable to read sealed archive member {rel_path!r}"
                    )
                content = extracted.read()
                if len(content) != int(record.get("size", -1)):
                    raise ValueError(
                        f"sealed archive member {rel_path!r} size mismatch"
                    )
                actual_sha = hashlib.sha256(content).hexdigest()
                if actual_sha != str(record.get("sha256") or ""):
                    raise ValueError(
                        f"sealed archive member {rel_path!r} sha256 mismatch"
                    )
    except HostedHarnessError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HostedHarnessError(
            "benchmark_archive_integrity_failed",
            f"Sealed environment archive integrity check failed: {exc}",
            status_code=503,
            retryable=False,
        ) from exc


def _read_tar_json(suite_tar: tarfile.TarFile, member_path: str) -> Any:
    extracted = suite_tar.extractfile(member_path)
    if extracted is None:
        return None
    return json.loads(extracted.read().decode("utf-8"))


def load_authoritative_task_ground_truth(
    environment_job: HostedHarnessJob,
    meta: Mapping[str, Any],
    spec: Any,
    scenario_key: str | None,
) -> dict[str, Any]:
    """Load authoritative task ground truth strictly from the sealed suite release.

    Fails closed with retryable ``HostedHarnessError(503)`` if a sealed suite
    release is attached to the environment and its archive cannot be read
    (NEVER silently falls back to bundled fixtures on storage/archive errors).
    """
    if not scenario_key:
        return {}

    suite_release_id = meta.get("suite_release_id")
    if suite_release_id:
        suite_release = (
            HarnessSuiteRelease.no_workspace_objects.filter(
                id=suite_release_id,
                organization_id=environment_job.organization_id,
            )
            .only("object_key")
            .first()
        )
        if suite_release is None or not suite_release.object_key:
            raise HostedHarnessError(
                "benchmark_suite_read_failed",
                "Sealed benchmark suite release archive is missing or unavailable.",
                status_code=503,
                retryable=True,
            )
        try:
            archive_bytes = download_release_archive(suite_release.object_key)
            with tarfile.open(
                fileobj=io.BytesIO(_safe_gzip_decompress(archive_bytes)), mode="r:"
            ) as suite_tar:
                tar_names = set(suite_tar.getnames())
                slug = safe_task_slug(scenario_key)

                # 1. Explicit verifier/index.json mapping (matches ALK 1:1)
                candidate_verifier_paths: list[str] = []
                if "verifier/index.json" in tar_names:
                    v_index = _read_tar_json(suite_tar, "verifier/index.json")
                    if isinstance(v_index, Mapping) and v_index.get(scenario_key):
                        candidate_verifier_paths.append(str(v_index[scenario_key]))

                # 2. scenarios/index.json slug mapping -> verifier/scenarios/<slug>.json
                if "scenarios/index.json" in tar_names:
                    s_index = _read_tar_json(suite_tar, "scenarios/index.json")
                    if isinstance(s_index, Mapping) and s_index.get(scenario_key):
                        sc_rel = str(s_index[scenario_key])
                        parts = Path(sc_rel).parts
                        if len(parts) >= 2 and parts[0] == "scenarios":
                            candidate_verifier_paths.append(
                                f"verifier/scenarios/{parts[1]}.json"
                            )

                # 3. Direct slugged and raw paths
                candidate_verifier_paths.extend(
                    [
                        f"verifier/scenarios/{slug}.json",
                        f"verifier/scenarios/{scenario_key}.json",
                    ]
                )

                for verifier_path in dict.fromkeys(candidate_verifier_paths):
                    if verifier_path in tar_names:
                        verifier_doc = _read_tar_json(suite_tar, verifier_path)
                        if isinstance(verifier_doc, Mapping):
                            return normalize_ground_truth_doc(verifier_doc)

                # 4. Legacy fallback for already-sealed historical releases with scenario.json["grader_spec"]
                for legacy_path in dict.fromkeys(
                    [
                        f"scenarios/{slug}/scenario.json",
                        f"scenarios/{scenario_key}/scenario.json",
                    ]
                ):
                    if legacy_path in tar_names:
                        scenario_doc = _read_tar_json(suite_tar, legacy_path)
                        if isinstance(scenario_doc, Mapping) and isinstance(
                            scenario_doc.get("grader_spec"), Mapping
                        ):
                            return normalize_ground_truth_doc(
                                scenario_doc["grader_spec"]
                            )
                return {}
        except HostedHarnessError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "benchmark_sealed_ground_truth_read_failed",
                environment_id=str(environment_job.id),
                scenario_key=scenario_key,
                exc_info=True,
            )
            raise HostedHarnessError(
                "benchmark_suite_read_failed",
                f"Failed to read sealed benchmark suite release for {scenario_key!r}: {exc}",
                status_code=503,
                retryable=True,
            ) from exc

    upstream_revision = str(meta.get("upstream_revision") or spec.default_revision)
    try:
        ref_trajectories, _ = load_reference_trajectories(spec.id, upstream_revision)
    except (KeyError, ValueError):
        return {}
    for row in ref_trajectories:
        if str(row.get("task_id") or "") == scenario_key:
            return normalize_ground_truth_doc(row)
    return {}


def _boot_sealed_runner(
    runner_cls: Any,
    env_tar_path: Path,
    suite_tar_path: Path,
) -> Any:
    sig = inspect.signature(runner_cls.from_sealed_release)
    if "suite_path" in sig.parameters:
        return runner_cls.from_sealed_release(env_tar_path, suite_path=suite_tar_path)
    if "suite_archive" in sig.parameters:
        return runner_cls.from_sealed_release(
            env_tar_path, suite_archive=suite_tar_path
        )
    return runner_cls.from_sealed_release(env_tar_path)


_ALK_SUBPROCESS_REPLAY_SCRIPT = r"""
import json, sys
from pathlib import Path
from fi.alk.bench.tau_world_runner import Tau2BenchWorldRunner, TauBenchWorldRunner

payload = json.loads(sys.stdin.read())
world_runtime = payload["world_runtime"]
env_path = Path(payload["env_path"])
suite_path = Path(payload["suite_path"])
scenario_key = payload["scenario_key"]
tool_calls = payload.get("tool_calls") or []
outputs = payload.get("outputs") or []

runner_cls = TauBenchWorldRunner if world_runtime == "tau_bench_world" else Tau2BenchWorldRunner
runner = runner_cls.from_sealed_release(env_path, suite_path=suite_path)
try:
    runner.reset(scenario_key)
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        name = str(call.get("name") or "").strip()
        if not name:
            continue
        raw_args = call.get("arguments")
        if raw_args is None:
            raw_args = call.get("kwargs")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        if world_runtime == "tau2_bench_world":
            requestor = str(call.get("requestor") or "assistant").strip().lower()
            if name.startswith("user:"):
                requestor = "user"
                name = name[len("user:"):]
            runner.call_tool(name, args, requestor=requestor)
        else:
            runner.call_tool(name, args)
    for out in outputs:
        runner.record_agent_message(str(out))
    replayed = runner.finalize()
finally:
    runner.close()

sys.stdout.write(json.dumps(replayed, default=str))
"""


def _resolve_alk_runner_python() -> str | None:
    """Resolve an ALK-capable Python interpreter (e.g. ``/opt/alk-venv/bin/python``) when ``fi.alk`` isn't in-process."""
    candidates = (
        getattr(settings, "ALK_RUNNER_PYTHON", None),
        os.environ.get("ALK_RUNNER_PYTHON"),
        "/opt/alk-venv/bin/python",
    )
    for raw in candidates:
        if raw and str(raw).strip():
            p = Path(str(raw).strip())
            if p.is_file():
                return str(p)
    return None


def _run_replay_via_alk_subprocess(
    *,
    alk_python: str,
    env_path: Path,
    suite_path: Path,
    world_runtime: str,
    scenario_key: str,
    tool_calls: list[Any],
    outputs: list[str],
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    req = json.dumps(
        {
            "world_runtime": world_runtime,
            "env_path": str(env_path),
            "suite_path": str(suite_path),
            "scenario_key": scenario_key,
            "tool_calls": tool_calls,
            "outputs": outputs,
        },
        default=str,
    )
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path.home()),
    }
    proc = subprocess.run(
        [alk_python, "-I", "-c", _ALK_SUBPROCESS_REPLAY_SCRIPT],
        input=req,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RuntimeError(
            f"ALK subprocess replay exited with code {proc.returncode}: {detail}"
        )
    parsed = json.loads(proc.stdout)
    if not isinstance(parsed, dict):
        raise RuntimeError("ALK subprocess replay did not return a JSON object")
    return parsed


def verify_observations_via_sealed_world_replay(
    environment_job: HostedHarnessJob,
    meta: Mapping[str, Any],
    scenario_key: str | None,
    observations: dict[str, Any],
    *,
    db_hash_algorithm: str | None = None,
    trusted_runner_receipt: bool = False,
) -> tuple[bool, str | None, bool, bool]:
    """Deterministically replay ``tool_calls`` against the sealed world archive.

    Returns ``(replay_ok, error_reason, replay_verified, infra_errored)``:
    - ``infra_errored=True`` signals infrastructure/runtime unavailability (missing ALK
      runtime, missing sealed release IDs, or replay execution crash) so callers mark
      the trial ``errored=True`` / ``grading_status="ungraded"`` rather than blaming
      the agent with an official 0!
    - ``replay_ok=False, infra_errored=False`` signals a real submission/forgery failure
      (missing ``tool_calls`` on untrusted submission, or hash/assertion mismatch).
    """
    world_runtime = meta.get("world_runtime")
    if world_runtime not in (WORLD_RUNTIME_TAU_BENCH, WORLD_RUNTIME_TAU2_BENCH):
        return True, None, False, False

    tool_calls = observations.get("tool_calls")
    if not scenario_key:
        if trusted_runner_receipt:
            return True, None, False, False
        return (
            False,
            "untrusted benchmark submission missing scenario_key for server-side replay verification",
            False,
            False,
        )
    if not isinstance(tool_calls, list):
        if trusted_runner_receipt:
            return True, None, False, False
        return (
            False,
            "untrusted benchmark submission requires tool_calls for server-side replay verification",
            False,
            False,
        )

    in_process_runner_cls: Any = None
    alk_runner_python: str | None = None
    try:
        from fi.alk.bench.tau_world_runner import (
            Tau2BenchWorldRunner,
            TauBenchWorldRunner,
        )

        in_process_runner_cls = (
            TauBenchWorldRunner
            if world_runtime == WORLD_RUNTIME_TAU_BENCH
            else Tau2BenchWorldRunner
        )
    except ImportError:
        alk_runner_python = _resolve_alk_runner_python()
        if alk_runner_python is None:
            if trusted_runner_receipt:
                return True, None, False, False
            return (
                False,
                "server-side replay verification unavailable for executable benchmark world (fi.alk and ALK_RUNNER_PYTHON unavailable)",
                False,
                True,
            )

    env_release_id = meta.get("environment_release_id")
    suite_release_id = meta.get("suite_release_id")
    if not env_release_id or not suite_release_id:
        if trusted_runner_receipt:
            return True, None, False, False
        return (
            False,
            "server-side replay verification unavailable: missing sealed release identifiers",
            False,
            True,
        )

    env_release = (
        HarnessEnvironmentRelease.no_workspace_objects.filter(
            id=env_release_id,
            organization_id=environment_job.organization_id,
        )
        .only("object_key", "digest")
        .first()
    )
    suite_release = (
        HarnessSuiteRelease.no_workspace_objects.filter(
            id=suite_release_id,
            organization_id=environment_job.organization_id,
        )
        .only("object_key")
        .first()
    )
    if (
        env_release is None
        or not env_release.object_key
        or suite_release is None
        or not suite_release.object_key
    ):
        raise HostedHarnessError(
            "benchmark_world_replay_failed",
            "Sealed benchmark environment or suite archive is missing for server replay.",
            status_code=503,
            retryable=True,
        )

    try:
        env_bytes = download_release_archive(env_release.object_key)
        suite_bytes = download_release_archive(suite_release.object_key)
    except HostedHarnessError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HostedHarnessError(
            "benchmark_world_replay_failed",
            f"Failed to download sealed archives for server replay: {exc}",
            status_code=503,
            retryable=True,
        ) from exc

    # Verify signed manifest digest & per-file SHA-256 BEFORE executing bundled Python tools
    _verify_sealed_env_archive_integrity(env_bytes, expected_digest=env_release.digest)

    try:
        with tempfile.TemporaryDirectory(prefix="platform_tau_verify_") as tmpdir:
            tmp_root = Path(tmpdir)
            env_path = tmp_root / Path(env_release.object_key).name
            suite_path = tmp_root / Path(suite_release.object_key).name
            env_path.write_bytes(env_bytes)
            suite_path.write_bytes(suite_bytes)
            if in_process_runner_cls is not None:
                runner = _boot_sealed_runner(
                    in_process_runner_cls, env_path, suite_path
                )
                try:
                    runner.reset(scenario_key)
                    for call in tool_calls:
                        if not isinstance(call, Mapping):
                            continue
                        name = str(call.get("name") or "").strip()
                        if not name:
                            continue
                        raw_args = call.get("arguments")
                        if raw_args is None:
                            raw_args = call.get("kwargs")
                        args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
                        if world_runtime == WORLD_RUNTIME_TAU2_BENCH:
                            requestor = (
                                str(call.get("requestor") or "assistant")
                                .strip()
                                .lower()
                            )
                            if name.startswith("user:"):
                                requestor = "user"
                                name = name[len("user:") :]
                            runner.call_tool(name, args, requestor=requestor)
                        else:
                            runner.call_tool(name, args)
                    for out in observations.get("outputs") or ():
                        runner.record_agent_message(str(out))
                    replayed = runner.finalize()
                finally:
                    runner.close()
            else:
                assert alk_runner_python is not None
                replayed = _run_replay_via_alk_subprocess(
                    alk_python=alk_runner_python,
                    env_path=env_path,
                    suite_path=suite_path,
                    world_runtime=str(world_runtime),
                    scenario_key=scenario_key,
                    tool_calls=list(tool_calls),
                    outputs=[str(o) for o in (observations.get("outputs") or ())],
                )
    except HostedHarnessError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "benchmark_world_replay_execution_failed",
            environment_id=str(environment_job.id),
            scenario_key=scenario_key,
            exc_info=True,
        )
        return False, f"server-side replay verification failed: {exc}", False, True

    algo = str(
        db_hash_algorithm
        or (
            DB_HASH_ALGO_TAU_BENCH
            if world_runtime == WORLD_RUNTIME_TAU_BENCH
            else DB_HASH_ALGO_TAU2
        )
    )
    replayed_db_hash = normalize_hash(replayed.get("final_db_hash"))
    supplied_db_hash = normalize_hash(observations.get("final_db_hash"))
    if supplied_db_hash and replayed_db_hash and supplied_db_hash != replayed_db_hash:
        return (
            False,
            "final_db_hash mismatch against server tool-call replay",
            True,
            False,
        )
    supplied_final_db = observations.get("final_db")
    if isinstance(supplied_final_db, Mapping) and replayed_db_hash:
        if compute_db_hash(supplied_final_db, algo) != replayed_db_hash:
            return (
                False,
                "final_db mismatch against server tool-call replay",
                True,
                False,
            )

    observations["final_db"] = replayed.get("final_db")
    observations["final_db_hash"] = replayed_db_hash

    if world_runtime == WORLD_RUNTIME_TAU2_BENCH:
        replayed_user_hash = normalize_hash(replayed.get("user_db_hash"))
        supplied_user_hash = normalize_hash(observations.get("user_db_hash"))
        if (
            supplied_user_hash
            and replayed_user_hash
            and supplied_user_hash != replayed_user_hash
        ):
            return (
                False,
                "user_db_hash mismatch against server tool-call replay",
                True,
                False,
            )
        supplied_user_db = observations.get("final_user_db")
        if isinstance(supplied_user_db, Mapping) and replayed_user_hash:
            if compute_db_hash(supplied_user_db, algo) != replayed_user_hash:
                return (
                    False,
                    "final_user_db mismatch against server tool-call replay",
                    True,
                    False,
                )
        if replayed.get("final_user_db") is not None:
            observations["final_user_db"] = replayed["final_user_db"]
        if replayed_user_hash:
            observations["user_db_hash"] = replayed_user_hash

        replayed_env_res = replayed.get("env_assertion_results")
        supplied_env_res = observations.get("env_assertion_results")
        if isinstance(replayed_env_res, Mapping):
            if isinstance(supplied_env_res, Mapping):
                for key, expected_val in replayed_env_res.items():
                    if key in supplied_env_res and bool(supplied_env_res[key]) != bool(
                        expected_val
                    ):
                        return (
                            False,
                            "env_assertion_results mismatch against server tool-call replay",
                            True,
                            False,
                        )
            observations["env_assertion_results"] = dict(replayed_env_res)
        if isinstance(replayed.get("env_assertion_checks"), list):
            observations["env_assertion_checks"] = list(
                replayed["env_assertion_checks"]
            )

    return True, None, True, False


def grade_benchmark_trial_impl(
    environment_job: HostedHarnessJob | None,
    call_entry: Any,
    *,
    meta: Mapping[str, Any] | None,
    spec: Any | None,
    artifacts: Mapping[str, Any] | None = None,
    scenario_key: str | None = None,
    save: bool = True,
    trusted_runner_receipt: bool = False,
    nl_judge: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Execute the locked benchmark's own grader on one trial with full server-side verification."""
    if meta is None or call_entry is None or environment_job is None or spec is None:
        return None

    call_metadata = dict(getattr(call_entry, "call_metadata", None) or {})
    trial_artifacts: Mapping[str, Any] | None = artifacts
    if trial_artifacts is None:
        receipt_body = call_metadata.get("hosted_harness_receipt")
        if isinstance(receipt_body, Mapping):
            candidate = receipt_body.get("benchmark_artifacts")
            if not isinstance(candidate, Mapping):
                candidate = receipt_body.get("benchmark_trial_artifacts")
            if isinstance(candidate, Mapping):
                trial_artifacts = candidate

    if not isinstance(trial_artifacts, Mapping) or not trial_artifacts:
        return None

    sanitized_observations: dict[str, Any] = {
        key: trial_artifacts[key]
        for key in ALLOWED_RUNTIME_OBSERVATION_KEYS
        if key in trial_artifacts
    }
    runtime_config = dict(meta.get("runtime_config") or spec.upstream_runtime_config)
    now_iso = timezone.now().isoformat()
    effective_trusted_receipt = bool(trusted_runner_receipt)

    error_reason = str(sanitized_observations.get("error_reason") or "").strip()
    if bool(sanitized_observations.get("errored")) or bool(error_reason):
        verdict: dict[str, Any] = {
            "grader_kind": spec.grader_kind,
            "passed": False,
            "reward": 0.0,
            "timed_out": False,
            "errored": True,
            "reason": error_reason or "sandbox error",
            "release_id": str(meta["release_id"]),
            "upstream_revision": str(meta["upstream_revision"]),
            "graded_at": now_iso,
        }
    else:
        resolved_key = resolve_trial_scenario_key(
            environment_job, call_entry, scenario_key=scenario_key
        )
        ground_truth = load_authoritative_task_ground_truth(
            environment_job, meta, spec, resolved_key
        )
        replay_ok, replay_error, replay_verified, replay_infra_errored = (
            verify_observations_via_sealed_world_replay(
                environment_job,
                meta,
                resolved_key,
                sanitized_observations,
                db_hash_algorithm=ground_truth.get("db_hash_algorithm"),
                trusted_runner_receipt=effective_trusted_receipt,
            )
        )
        if not replay_ok:
            passed, reason, timed_out = (
                False,
                str(replay_error or "replay mismatch"),
                False,
            )
            verdict = {
                "grader_kind": spec.grader_kind,
                "passed": False,
                "reward": 0.0,
                "timed_out": False,
                "errored": bool(replay_infra_errored),
                "reason": reason,
                "release_id": str(meta["release_id"]),
                "upstream_revision": str(meta["upstream_revision"]),
                "graded_at": now_iso,
            }
            if replay_infra_errored:
                verdict["grading_status"] = "ungraded"
        else:
            eval_input = {**sanitized_observations, **ground_truth}
            passed, reason, timed_out = execute_grader(
                spec,
                eval_input,
                runtime_config,
                allow_reference_command=False,
                trusted_bare_hash=bool(replay_verified),
                trust_caller_assertions=False,
                trust_caller_env_assertions=bool(replay_verified),
                nl_judge=nl_judge,
            )
            verdict = {
                "grader_kind": spec.grader_kind,
                "passed": passed,
                "reward": 1.0 if passed else 0.0,
                "timed_out": timed_out,
                "errored": False,
                "reason": reason,
                "release_id": str(meta["release_id"]),
                "upstream_revision": str(meta["upstream_revision"]),
                "graded_at": now_iso,
            }
            if reason == "nl_assertions_ungraded: pinned LLM judge not configured":
                verdict["nl_assertions_ungraded"] = True
                verdict["grading_status"] = "ungraded"

    call_metadata["benchmark_grader"] = verdict
    call_entry.call_metadata = call_metadata
    if save and getattr(call_entry, "pk", None) is not None:
        update_fields = ["call_metadata"]
        if hasattr(call_entry, "updated_at"):
            update_fields.append("updated_at")
        call_entry.save(update_fields=update_fields)
    return verdict
