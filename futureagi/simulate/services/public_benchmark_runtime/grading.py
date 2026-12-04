"""Pure-Django benchmark verdict validation and storage for locked public benchmarks.

Platform is a thin control plane: all τ-bench / τ²-bench world replay and grading
runs exclusively inside E2B sandboxes via ALK. This module validates authenticated
E2B ``benchmark_verdict`` payloads against locked release metadata, enforces
non-deterministic NL assertion honesty, supports structured Phase-B
``terminal_bench`` pytest observation grading (integers/strings only — zero
subprocesses), and fails closed whenever a trusted E2B verdict is missing or
mismatched.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from django.utils import timezone

from simulate.models import HostedHarnessJob
from simulate.services.hosted_harness_validation import validate_jsonb_strings

BENCHMARK_VERDICT_SCHEMA = "futureagi.benchmark-verdict.v1"

VERIFICATION_MODE_PINNED_REPLAY = "pinned_reference_replay"
VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY = "pinned_reference_trajectory_replay"
VERIFICATION_MODE_LIVE_WORLD_REPLAY = "live_upstream_world_replay"
VERIFICATION_MODE_BUNDLED_SUITE = "bundled_reference_suite"
VALID_VERIFICATION_MODES = frozenset(
    {
        VERIFICATION_MODE_LIVE_WORLD_REPLAY,
        VERIFICATION_MODE_PINNED_REPLAY,
        VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY,
        VERIFICATION_MODE_BUNDLED_SUITE,
    }
)
SOURCE_MODE_UPSTREAM_CHECKOUT = "upstream_checkout"
SOURCE_MODE_PINNED_ARCHIVE = "pinned_archive"
SOURCE_MODE_BUNDLED_FIXTURES = "bundled_fixtures"
SOURCE_MODE_BUNDLED_SUITE = "bundled_reference_suite"
WORLD_RUNTIME_TAU_BENCH = "tau_bench_world"
WORLD_RUNTIME_TAU2_BENCH = "tau2_bench_world"
WORLD_RUNTIME_FUNCTION_CALLING = "function_calling_world"
WORLD_RUNTIME_VERIFIABLE_REASONING = "verifiable_reasoning_world"
WORLD_RUNTIME_CONTAINER_SHELL = "container_shell_world"
WORLD_RUNTIME_SWE_REPO_PATCH = "swe_repo_patch_world"
DB_HASH_ALGO_TAU_BENCH = "tau_bench_consistent_hash"
DB_HASH_ALGO_TAU2 = "tau2_dict_hash"
DB_HASH_ALGO_CANONICAL_JSON = "canonical_json"
BENCHMARK_GRADER_PROOF_ENGINE = "benchmark_grader"

FIX_ACTION_RAISE_LIMIT = "raise_limit_to_match"
FIX_ACTION_MATCH_UPSTREAM = "match_upstream_config"
SUPPORTED_PARITY_FIX_ACTIONS = frozenset(
    {FIX_ACTION_RAISE_LIMIT, FIX_ACTION_MATCH_UPSTREAM}
)
REFERENCE_AGENT_NAME = "pinned-reference-agent"

TERMINAL_BENCH_GRADER_KINDS = frozenset(
    {"terminal_bench_container_tests", "terminal_bench_pytest"}
)

KNOWN_BENCHMARK_GRADER_KINDS: frozenset[str] = frozenset(
    {
        "tau_bench_db_hash",
        "tau2_dual_control",
        "bfcl_ast",
        "bfcl_multi_turn_state",
        "toolbench_exec",
        "symbolic_verifier",
        "numeric_exact",
        "math_symbolic",
        "code_sandbox_tests",
        "terminal_bench_container_tests",
        "ctf_flag_verifier",
        "swe_repo_patch_tests",
    }
)

GRADER_KIND_LABELS: dict[str, str] = {
    "tau_bench_db_hash": "τ-bench DB-hash grader",
    "tau2_dual_control": "τ²-bench dual-control grader",
    "bfcl_ast": "BFCL AST grader",
    "bfcl_multi_turn_state": "BFCL multi-turn state grader",
    "toolbench_exec": "ToolBench API execution grader",
    "symbolic_verifier": "Symbolic verifier",
    "numeric_exact": "Canonical numeric verifier",
    "math_symbolic": "Symbolic math verifier",
    "code_sandbox_tests": "Isolated code test harness",
    "terminal_bench_container_tests": "Terminal test suite",
    "terminal_bench_pytest": "Terminal test suite",
    "ctf_flag_verifier": "CTF flag verifier",
    "swe_repo_patch_tests": "SWE FAIL_TO_PASS / PASS_TO_PASS",
}

_ALLOWED_VERDICT_GRADER_KINDS: frozenset[str] = (
    KNOWN_BENCHMARK_GRADER_KINDS | TERMINAL_BENCH_GRADER_KINDS | {"custom_private"}
)

TRUSTED_VERDICT_REQUIRED_REASON = (
    "Trusted E2B benchmark verdict is required; Platform never runs ALK graders "
    "in-process."
)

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

_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_HEX_RE = re.compile(r"^[0-9a-f]{7,}$")
_SENSITIVE_VERDICT_DETAIL_KEYS = frozenset(
    {
        "env_assertion_checks",
        "expected_answer",
        "expected_calls",
        "expected_db_hash",
        "expected_flag",
        "expected_flag_sha256",
        "expected_outputs",
        "expected_patch",
        "expected_state",
        "expected_user_db_hash",
        "failed_assertions",
        "gold_actions",
        "gold_answer",
        "gold_calls",
        "gold_code",
        "gold_edits",
        "gold_message",
        "gold_patch",
        "gold_solution",
        "gold_trajectory",
        "ground_truth",
        "held_out_tests",
        "hidden_tests",
        "kf_answer",
        "kf_calls",
        "kf_code",
        "kf_patch",
        "known_failure",
        "missing_actions",
        "nl_assertions",
        "oracle_command",
        "output_checks",
        "possible_answer",
        "reference_solution",
        "required_actions",
        "required_assertions",
        "required_calls",
        "secret_flag",
        "solution",
        "solution_code",
        "test_list",
        "test_patch",
        "verifier_ground_truth",
        "verifier_script",
        "verifier_spec",
    }
)


def _revisions_match(expected: str, actual: str) -> bool:
    """Compare pinned revision against verdict revision with prefix-safe hex SHA matching."""
    exp = str(expected or "").strip().lower()
    act = str(actual or "").strip().lower()
    if not exp or not act:
        return False
    if exp == act:
        return True
    if _HEX_RE.fullmatch(exp) and _HEX_RE.fullmatch(act):
        return exp.startswith(act) or act.startswith(exp)
    return False


def _sanitize_verdict_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _sanitize_verdict_details(value)
    if isinstance(value, (list, tuple)):
        return [_sanitize_verdict_value(item) for item in value]
    return value


def _sanitize_verdict_details(details: Mapping[str, Any]) -> dict[str, Any]:
    """Strip held-out ground-truth keys recursively (case-insensitively) before storage."""
    cleaned: dict[str, Any] = {}
    for key, value in details.items():
        key_str = str(key)
        if key_str.lower() in _SENSITIVE_VERDICT_DETAIL_KEYS:
            continue
        cleaned[key_str] = _sanitize_verdict_value(value)
    return cleaned


_TOP_LEVEL_VERDICT_SAFE_HASH_KEYS = frozenset(
    {"expected_db_hash", "expected_user_db_hash"}
)


def sanitize_benchmark_verdict_payload(verdict: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of a receipt ``benchmark_verdict`` safe to persist in call metadata."""
    cleaned: dict[str, Any] = {}
    for key, value in verdict.items():
        key_str = str(key)
        lowered = key_str.lower()
        if (
            lowered in _SENSITIVE_VERDICT_DETAIL_KEYS
            and lowered not in _TOP_LEVEL_VERDICT_SAFE_HASH_KEYS
        ):
            continue
        if key_str == "details":
            cleaned[key_str] = _sanitize_verdict_value(value)
        else:
            cleaned[key_str] = value
    return cleaned


def safe_task_slug(task_id: str) -> str:
    """Convert any upstream task ID into a collision-free, filesystem-safe slug."""
    if _SAFE_SLUG_RE.match(task_id) and task_id not in (".", ".."):
        return task_id
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", task_id).strip("._-")[:48] or "task"
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}__{digest}"


def grade_terminal_bench_runtime(
    artifacts: Mapping[str, Any],
    runtime_config: Mapping[str, Any] | None = None,
    spec: Any = None,
) -> tuple[bool, str, bool]:
    """Evaluate structured E2B sandbox container test results (NEVER spawns subprocesses)."""
    cfg = dict(runtime_config or {})
    default_timeout = 180
    if spec is not None and isinstance(
        getattr(spec, "default_runtime_config", None), Mapping
    ):
        default_timeout = int(spec.default_runtime_config.get("timeout_seconds", 180))
    timeout_seconds = float(cfg.get("timeout_seconds", default_timeout))

    duration = artifacts.get("duration_seconds")
    if duration is not None:
        try:
            duration_val = float(duration)
        except (TypeError, ValueError):
            return (
                False,
                "invalid duration_seconds in sandbox container artifacts",
                False,
            )
        if duration_val > timeout_seconds:
            return (
                False,
                f"task timed out after {timeout_seconds:g}s (required {duration_val:g}s)",
                True,
            )

    exit_code = artifacts.get("pytest_exit_code")
    if exit_code is None or isinstance(exit_code, bool):
        return False, "missing sandbox container test exit code", False
    try:
        parsed_exit_code = int(exit_code)
    except (TypeError, ValueError):
        return False, "invalid sandbox container test exit code", False

    raw_failed = artifacts.get("failed_tests")
    if isinstance(raw_failed, (list, tuple, set)):
        has_failed_tests = len(raw_failed) > 0
        failed_desc = ", ".join(str(item) for item in raw_failed)
    elif isinstance(raw_failed, int) and not isinstance(raw_failed, bool):
        has_failed_tests = raw_failed > 0
        failed_desc = str(raw_failed)
    else:
        has_failed_tests = bool(raw_failed)
        failed_desc = str(raw_failed or "")

    if parsed_exit_code == 0 and not has_failed_tests:
        return True, "container verification tests passed", False
    if has_failed_tests:
        return (
            False,
            f"container verification failed tests ({failed_desc}, exit code {parsed_exit_code})",
            False,
        )
    return False, f"container verification exited with code {parsed_exit_code}", False


def _fail_closed_verdict(
    *,
    meta: Mapping[str, Any],
    reason: str,
    now_iso: str,
    scenario_key: str | None = None,
) -> dict[str, Any]:
    stored: dict[str, Any] = {
        "grader_kind": str(meta.get("grader_kind") or "").strip(),
        "benchmark_id": str(meta.get("benchmark_id") or "").strip(),
        "release_id": str(meta.get("release_id") or "").strip(),
        "upstream_revision": str(meta.get("upstream_revision") or "").strip(),
        "passed": False,
        "reward": 0.0,
        "timed_out": False,
        "errored": False,
        "grading_status": "ungraded",
        "reason": reason,
        "graded_at": now_iso,
    }
    if scenario_key:
        stored["task_id"] = str(scenario_key)
    return stored


def _validate_e2b_verdict(
    verdict: Mapping[str, Any],
    *,
    meta: Mapping[str, Any],
    now_iso: str,
    scenario_key: str | None = None,
) -> dict[str, Any]:
    """Validate an authenticated E2B controller verdict against locked release metadata."""
    expected_grader_kind = str(meta.get("grader_kind") or "").strip()
    expected_benchmark_id = str(meta.get("benchmark_id") or "").strip()
    expected_upstream_revision = str(meta.get("upstream_revision") or "").strip()
    expected_release_id = str(meta.get("release_id") or "").strip()

    if expected_grader_kind not in _ALLOWED_VERDICT_GRADER_KINDS:
        return _fail_closed_verdict(
            meta=meta,
            reason=(
                f"Locked release grader_kind {expected_grader_kind!r} is not a "
                "recognized benchmark grader."
            ),
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    try:
        validate_jsonb_strings(dict(verdict), field="benchmark_verdict")
    except Exception as exc:  # noqa: BLE001
        return _fail_closed_verdict(
            meta=meta,
            reason=f"Malformed E2B benchmark verdict: {exc}",
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    schema_version = verdict.get("schema_version")
    if schema_version is not None and str(schema_version) != BENCHMARK_VERDICT_SCHEMA:
        return _fail_closed_verdict(
            meta=meta,
            reason=(
                f"Unexpected benchmark verdict schema_version {schema_version!r} "
                f"(expected {BENCHMARK_VERDICT_SCHEMA!r})."
            ),
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    actual_grader_kind = str(verdict.get("grader_kind") or "").strip()
    if actual_grader_kind != expected_grader_kind:
        return _fail_closed_verdict(
            meta=meta,
            reason=(
                f"Benchmark verdict grader_kind {actual_grader_kind!r} does not match "
                f"locked release grader_kind {expected_grader_kind!r}."
            ),
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    actual_benchmark_id = str(verdict.get("benchmark_id") or "").strip()
    if actual_benchmark_id != expected_benchmark_id:
        return _fail_closed_verdict(
            meta=meta,
            reason=(
                f"Benchmark verdict benchmark_id {actual_benchmark_id!r} is missing or "
                f"does not match locked release benchmark_id {expected_benchmark_id!r}."
            ),
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    actual_revision = str(verdict.get("upstream_revision") or "").strip()
    if not _revisions_match(expected_upstream_revision, actual_revision):
        return _fail_closed_verdict(
            meta=meta,
            reason=(
                f"Benchmark verdict upstream_revision {actual_revision!r} is missing or "
                f"does not match locked release upstream_revision "
                f"{expected_upstream_revision!r}."
            ),
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    raw_passed = verdict.get("passed")
    if not isinstance(raw_passed, bool):
        return _fail_closed_verdict(
            meta=meta,
            reason="Benchmark verdict 'passed' must be a boolean.",
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    raw_errored = verdict.get("errored", False)
    raw_timed_out = verdict.get("timed_out", False)
    raw_nl_ungraded = verdict.get("nl_assertions_ungraded", False)
    if (
        not isinstance(raw_errored, bool)
        or not isinstance(raw_timed_out, bool)
        or not isinstance(raw_nl_ungraded, bool)
    ):
        return _fail_closed_verdict(
            meta=meta,
            reason="Benchmark verdict boolean flags are malformed.",
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    raw_status = str(verdict.get("grading_status") or "").strip().lower()
    if raw_status and raw_status not in {"graded", "partial", "ungraded"}:
        return _fail_closed_verdict(
            meta=meta,
            reason=f"Benchmark verdict grading_status {raw_status!r} is invalid.",
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    if raw_passed and raw_errored:
        return _fail_closed_verdict(
            meta=meta,
            reason=(
                "Contradictory benchmark verdict: 'passed' and 'errored' cannot "
                "both be true."
            ),
            now_iso=now_iso,
            scenario_key=scenario_key,
        )

    passed = raw_passed
    errored = raw_errored
    timed_out = raw_timed_out
    nl_ungraded = raw_nl_ungraded
    grading_status = raw_status or "graded"

    details = verdict.get("details")
    if errored and "details" in verdict and details is not None:
        if not isinstance(details, Mapping):
            return _fail_closed_verdict(
                meta=meta,
                reason="Benchmark verdict 'details' must be a mapping when errored=True.",
                now_iso=now_iso,
                scenario_key=scenario_key,
            )
        failure_domain = str(details.get("failure_domain") or "").strip().lower()
        if failure_domain not in ("", "agent"):
            # Infrastructure / environment / grading faults must NEVER count as
            # agent errors or deflate pass^k — downgrade to ungraded.
            errored = False
            passed = False
            grading_status = "ungraded"

    # Non-deterministic NL assertion honesty & ungraded trials: an ungraded
    # trial can NEVER count as either a pass or an agent error.
    if nl_ungraded or grading_status == "ungraded":
        passed = False
        errored = False
        grading_status = "ungraded"

    if errored:
        passed = False

    raw_reward = verdict.get("reward")
    if (
        passed
        and isinstance(raw_reward, (int, float))
        and not isinstance(raw_reward, bool)
    ):
        reward = max(0.0, min(1.0, float(raw_reward)))
    else:
        reward = 1.0 if passed else 0.0

    reason = str(verdict.get("reason") or "").strip()
    if nl_ungraded and not reason:
        reason = "nl_assertions_ungraded: pinned LLM judge not configured"

    stored: dict[str, Any] = {
        "grader_kind": expected_grader_kind,
        "benchmark_id": expected_benchmark_id,
        "release_id": expected_release_id,
        "upstream_revision": expected_upstream_revision,
        "passed": passed,
        "reward": reward,
        "timed_out": timed_out,
        "errored": errored,
        "reason": reason,
        "grading_status": grading_status,
        "graded_at": str(verdict.get("graded_at") or now_iso),
    }
    if nl_ungraded:
        stored["nl_assertions_ungraded"] = True

    task_id = str(verdict.get("task_id") or scenario_key or "").strip()
    if task_id:
        stored["task_id"] = task_id

    for optional_key in (
        "world_runtime",
        "verification_mode",
        "db_hash_algorithm",
        "final_db_hash",
        "expected_db_hash",
        "user_db_hash",
        "expected_user_db_hash",
        "judge_model_id",
        "judge_prompt_digest",
    ):
        val = verdict.get(optional_key)
        if val is not None and str(val).strip():
            stored[optional_key] = str(val).strip()

    for bool_key in (
        "db_hash_match",
        "actions_matched",
        "outputs_matched",
        "env_assertions_matched",
        "nl_assertions_matched",
        "fail_to_pass_matched",
        "pass_to_pass_matched",
    ):
        if isinstance(verdict.get(bool_key), bool):
            stored[bool_key] = verdict[bool_key]

    for int_key in ("turns_used", "max_turns"):
        raw_int = verdict.get(int_key)
        if isinstance(raw_int, int) and not isinstance(raw_int, bool):
            stored[int_key] = raw_int

    if isinstance(verdict.get("reward_basis"), list):
        stored["reward_basis"] = [
            str(item) for item in verdict["reward_basis"] if str(item).strip()
        ]

    details = verdict.get("details")
    if isinstance(details, Mapping):
        sanitized_details = _sanitize_verdict_details(details)
        if sanitized_details:
            stored["details"] = sanitized_details

    return stored


def record_hosted_benchmark_verdict(
    environment_job: HostedHarnessJob | None,
    call_entry: Any,
    *,
    verdict: Mapping[str, Any] | None = None,
    artifacts: Mapping[str, Any] | None = None,
    scenario_key: str | None = None,
    save: bool = True,
    trusted_runner_receipt: bool = False,
    meta: Mapping[str, Any] | None = None,
    spec: Any | None = None,
) -> dict[str, Any] | None:
    """Validate and persist a hosted benchmark trial verdict onto ``call_metadata['benchmark_grader']``.

    Platform NEVER runs ALK graders or spawns subprocesses in-process:
    - Trusted E2B receipts with ``benchmark_verdict`` are validated against the locked
      release's ``grader_kind``, ``benchmark_id``, and ``upstream_revision``.
    - Phase-B ``terminal_bench`` trials with structured ``pytest_exit_code`` /
      ``failed_tests`` observations are evaluated purely in Python (zero subprocesses).
    - Missing trusted verdicts on ``tau_bench_db_hash`` / ``tau2_dual_control`` (or any
      untrusted SDK submission attempting to supply ``verdict`` or ``artifacts``) fail
      closed as ``errored=False, passed=False, grading_status="ungraded"`` (tracked in
      ``ungraded_trials`` rather than deflating ``pass^k`` as an agent failure).
    """
    if environment_job is None or call_entry is None:
        return None

    if meta is None:
        from simulate.services.public_benchmarks import benchmark_release_metadata

        meta = benchmark_release_metadata(environment_job)
    if meta is None:
        return None

    if spec is None:
        from simulate.services.public_benchmarks import get_benchmark_spec

        try:
            spec = get_benchmark_spec(
                str(meta["benchmark_id"]),
                organization=getattr(environment_job, "organization", None),
            )
        except Exception:  # noqa: BLE001
            spec = None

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

    trusted_verdict: Mapping[str, Any] | None = (
        verdict if trusted_runner_receipt and isinstance(verdict, Mapping) else None
    )
    if trusted_verdict is None and trusted_runner_receipt:
        receipt_body = call_metadata.get("hosted_harness_receipt")
        if isinstance(receipt_body, Mapping) and isinstance(
            receipt_body.get("benchmark_verdict"), Mapping
        ):
            trusted_verdict = receipt_body["benchmark_verdict"]

    now_iso = timezone.now().isoformat()
    expected_grader_kind = str(meta.get("grader_kind") or "").strip()
    runtime_config = dict(
        meta.get("runtime_config")
        or (getattr(spec, "upstream_runtime_config", None) or {})
    )

    stored: dict[str, Any]
    if trusted_verdict is not None:
        stored = _validate_e2b_verdict(
            trusted_verdict,
            meta=meta,
            now_iso=now_iso,
            scenario_key=scenario_key,
        )
    elif isinstance(trial_artifacts, Mapping) and (
        bool(trial_artifacts.get("errored"))
        or bool(str(trial_artifacts.get("error_reason") or "").strip())
    ):
        # Missing trusted verdict on a sandbox/world-boot fault stays ungraded
        # (errored=False, grading_status="ungraded") so platform/world faults
        # never penalize the agent; only an explicit ALK benchmark_verdict with
        # errored=True counts as an agent trial error.
        error_reason = (
            str(trial_artifacts.get("error_reason") or "").strip() or "sandbox error"
        )
        stored = _fail_closed_verdict(
            meta=meta,
            reason=error_reason,
            now_iso=now_iso,
            scenario_key=scenario_key,
        )
    elif (
        trusted_runner_receipt
        and expected_grader_kind in TERMINAL_BENCH_GRADER_KINDS
        and isinstance(trial_artifacts, Mapping)
        and (
            "pytest_exit_code" in trial_artifacts
            or "failed_tests" in trial_artifacts
            or "duration_seconds" in trial_artifacts
        )
    ):
        sanitized = {
            k: trial_artifacts[k]
            for k in ALLOWED_RUNTIME_OBSERVATION_KEYS
            if k in trial_artifacts
        }
        passed, reason, timed_out = grade_terminal_bench_runtime(
            sanitized, runtime_config, spec
        )
        stored = {
            "grader_kind": expected_grader_kind,
            "benchmark_id": str(meta["benchmark_id"]),
            "release_id": str(meta["release_id"]),
            "upstream_revision": str(meta["upstream_revision"]),
            "passed": passed,
            "reward": 1.0 if passed else 0.0,
            "timed_out": timed_out,
            "errored": False,
            "grading_status": "graded",
            "reason": reason,
            "graded_at": now_iso,
        }
        if scenario_key:
            stored["task_id"] = str(scenario_key)
    elif (
        verdict is not None
        or (isinstance(trial_artifacts, Mapping) and bool(trial_artifacts))
        or trusted_runner_receipt
    ):
        stored = _fail_closed_verdict(
            meta=meta,
            reason=TRUSTED_VERDICT_REQUIRED_REASON,
            now_iso=now_iso,
            scenario_key=scenario_key,
        )
    else:
        return None

    call_metadata["benchmark_grader"] = stored
    call_entry.call_metadata = call_metadata
    if save and getattr(call_entry, "pk", None) is not None:
        update_fields = ["call_metadata"]
        if hasattr(call_entry, "updated_at"):
            update_fields.append("updated_at")
        call_entry.save(update_fields=update_fields)
    return stored


def grade_benchmark_trial_impl(
    environment_job: HostedHarnessJob | None,
    call_entry: Any,
    *,
    meta: Mapping[str, Any] | None,
    spec: Any | None,
    verdict: Mapping[str, Any] | None = None,
    artifacts: Mapping[str, Any] | None = None,
    scenario_key: str | None = None,
    save: bool = True,
    trusted_runner_receipt: bool = False,
) -> dict[str, Any] | None:
    """Thin wrapper delegating to :func:`record_hosted_benchmark_verdict`."""
    return record_hosted_benchmark_verdict(
        environment_job,
        call_entry,
        verdict=verdict,
        artifacts=artifacts,
        scenario_key=scenario_key,
        save=save,
        trusted_runner_receipt=trusted_runner_receipt,
        meta=meta,
        spec=spec,
    )
