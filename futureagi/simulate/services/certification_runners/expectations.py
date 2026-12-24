"""Expectation-driven reconciliation for production certification cases.

Dispatches on ``case.spec["expect"]["outcome"]`` (``completed``, ``refused``,
``failed``, ``parked``) instead of branching ad-hoc inside the service layer.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from simulate.services.certification_runners.checks import (
    CHECKS_BY_VERIFY,
    classify_job_failure,
    cleanup,
    job_checks,
    record_check,
)


def _extract_input_request_fields(input_request: Mapping[str, Any] | None) -> set[str]:
    """Extract requested environment/credential field names from ``build_input_request_of``."""
    if not isinstance(input_request, Mapping):
        return set()
    names: set[str] = set()
    for key in (
        "fields",
        "missing_fields",
        "missing_credentials",
        "required_fields",
        "env_vars",
    ):
        raw = input_request.get(key)
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    names.add(item.strip())
                elif isinstance(item, Mapping):
                    for field_key in ("name", "env_var", "key", "field"):
                        val = item.get(field_key)
                        if isinstance(val, str) and val.strip():
                            names.add(val.strip())
                            break
    return names


def _extract_failure_code_and_attribution(job: Any, attempt: Any) -> tuple[str, str]:
    """Return ``(code, attribution)`` from the job/attempt failure record."""
    tf = (attempt.terminal_failure or {}) if attempt is not None else {}
    jf = job.failure or {}
    pub = tf.get("public_failure") or jf.get("public_failure") or {}
    code = str(
        pub.get("code")
        or tf.get("public_code")
        or tf.get("code")
        or jf.get("public_code")
        or jf.get("code")
        or ""
    ).strip()
    attribution = str(
        pub.get("attribution") or tf.get("attribution") or jf.get("attribution") or ""
    ).strip()
    if not attribution and code:
        from simulate.services.harness_failure_attribution import (
            REASON_ATTRIBUTION,
        )

        mapped = REASON_ATTRIBUTION.get(code)
        if mapped:
            attribution = str(mapped)
    return code, attribution


def _reconcile_completed(case: Any, expected_terminal: str) -> dict[str, Any]:
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_build_checkpoint import build_input_request_of

    spec = case.spec or {}
    verify = spec.get("verify", "build")
    job = case.run_job or case.hosted_harness_job
    checks: dict[str, dict[str, Any]] = {}

    if verify == "preflight" and job is None and expected_terminal == "completed":
        pf = (case.failure_detail or {}).get("preflight") or {}
        ok = bool(pf.get("ok"))
        record_check(
            checks,
            case,
            "preflight_ready",
            ok,
            f"status={pf.get('status_code')} ready={pf.get('ready_to_submit')}",
        )
        return {
            "ok": ok,
            "checks": checks,
            "missing": [] if ok else ["preflight_ready"],
            "failure_class": None if ok else "configuration",
        }

    if job is None:
        return {
            "ok": False,
            "checks": {"job_submitted": {"ok": False, "detail": "no job linked"}},
            "missing": ["job_submitted"],
            "failure_class": "environment",
        }

    attempt = job.attempts.filter(attempt_number=job.current_attempt_number).first()

    if expected_terminal == "canceled":
        job_checks(case, job, attempt, expected_terminal, checks)
        cleanup(case, job, attempt, expected_terminal, checks)
    elif job.state == HostedHarnessJob.State.PARKED:
        input_request = build_input_request_of(job)
        requested_fields = sorted(_extract_input_request_fields(input_request))
        fields_note = ", ".join(requested_fields) if requested_fields else "unspecified"
        record_check(
            checks,
            case,
            "job_not_parked",
            False,
            f"job parked waiting for input fields: {fields_note}",
        )
        return {
            "ok": False,
            "checks": checks,
            "missing": ["job_not_parked"],
            "failure_class": "configuration",
        }
    else:
        for check_fn in CHECKS_BY_VERIFY.get(verify, CHECKS_BY_VERIFY["build"]):
            check_fn(case, job, attempt, expected_terminal, checks)

    missing = [name for name, item in checks.items() if not item["ok"]]
    ok = not missing
    failure_class: str | None = None
    if not ok:
        if "cleanup_receipt" in missing:
            failure_class = "cleanup"
        elif "snapshot_identity" in missing:
            failure_class = "environment"
        elif "job_terminal" in missing:
            failure_class = classify_job_failure(job)
        else:
            failure_class = "evidence"
    return {
        "ok": ok,
        "checks": checks,
        "missing": missing,
        "failure_class": failure_class,
    }


def _reconcile_refused(case: Any, expected_terminal: str) -> dict[str, Any]:
    del expected_terminal
    from simulate.models import HostedHarnessAttempt, HostedHarnessJob

    expect = (case.spec or {}).get("expect") or {}
    expected_code = str(expect.get("code") or "")
    refusal = (case.failure_detail or {}).get("refusal") or {}
    actual_code = str(refusal.get("code") or "")

    checks: dict[str, dict[str, Any]] = {}
    record_check(
        checks,
        case,
        "refusal_code",
        bool(expected_code) and actual_code == expected_code,
        f"expected={expected_code} actual={actual_code or 'none'}",
    )
    job_exists = (
        case.hosted_harness_job_id is not None
        or HostedHarnessJob.no_workspace_objects.filter(
            organization=case.campaign.organization,
            idempotency_key=case.idempotency_key,
        ).exists()
    )
    record_check(
        checks,
        case,
        "no_job_created",
        not job_exists,
        f"job_exists={job_exists}",
    )
    attempt_exists = HostedHarnessAttempt.no_workspace_objects.filter(
        job__organization=case.campaign.organization,
        job__idempotency_key=case.idempotency_key,
    ).exists()
    record_check(
        checks,
        case,
        "no_attempt_created",
        not attempt_exists,
        f"attempt_exists={attempt_exists}",
    )
    missing = [name for name, item in checks.items() if not item["ok"]]
    return {
        "ok": not missing,
        "checks": checks,
        "missing": missing,
        "failure_class": None if not missing else "configuration",
    }


def _reconcile_failed(case: Any, expected_terminal: str) -> dict[str, Any]:
    from simulate.models import HostedHarnessJob

    if expected_terminal == "canceled":
        return _reconcile_completed(case, expected_terminal)

    expect = (case.spec or {}).get("expect") or {}
    expected_code = str(expect.get("code") or "")
    expected_attribution = expect.get("attribution")

    job = case.run_job or case.hosted_harness_job
    checks: dict[str, dict[str, Any]] = {}
    if job is None:
        return {
            "ok": False,
            "checks": {"job_submitted": {"ok": False, "detail": "no job linked"}},
            "missing": ["job_submitted"],
            "failure_class": "environment",
        }
    attempt = job.attempts.filter(attempt_number=job.current_attempt_number).first()
    record_check(
        checks,
        case,
        "job_failed",
        job.state == HostedHarnessJob.State.FAILED,
        f"job state {job.state}",
    )
    actual_code, actual_attribution = _extract_failure_code_and_attribution(
        job, attempt
    )
    record_check(
        checks,
        case,
        "failure_code",
        bool(expected_code) and actual_code == expected_code,
        f"expected={expected_code} actual={actual_code or 'none'}",
    )
    if expected_attribution:
        record_check(
            checks,
            case,
            "failure_attribution",
            actual_attribution == expected_attribution,
            f"expected={expected_attribution} actual={actual_attribution or 'none'}",
        )
    cleanup(case, job, attempt, "failed", checks)

    missing = [name for name, item in checks.items() if not item["ok"]]
    ok = not missing
    failure_class = None
    if not ok:
        failure_class = "cleanup" if "cleanup_receipt" in missing else "evidence"
    return {
        "ok": ok,
        "checks": checks,
        "missing": missing,
        "failure_class": failure_class,
    }


def _reconcile_parked(case: Any, expected_terminal: str) -> dict[str, Any]:
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_build_checkpoint import build_input_request_of

    if expected_terminal == "canceled":
        return _reconcile_completed(case, expected_terminal)

    expect = (case.spec or {}).get("expect") or {}
    expected_fields = set(expect.get("fields") or [])

    job = case.run_job or case.hosted_harness_job
    checks: dict[str, dict[str, Any]] = {}
    if job is None:
        return {
            "ok": False,
            "checks": {"job_submitted": {"ok": False, "detail": "no job linked"}},
            "missing": ["job_submitted"],
            "failure_class": "environment",
        }
    attempt = job.attempts.filter(attempt_number=job.current_attempt_number).first()
    record_check(
        checks,
        case,
        "job_parked",
        job.state == HostedHarnessJob.State.PARKED,
        f"job state {job.state}",
    )
    input_request = build_input_request_of(job)
    actual_fields = _extract_input_request_fields(input_request)
    missing_fields = sorted(expected_fields - actual_fields)
    record_check(
        checks,
        case,
        "parked_fields",
        bool(expected_fields) and not missing_fields,
        f"expected={sorted(expected_fields)} actual={sorted(actual_fields)}",
    )
    cleanup(case, job, attempt, "parked", checks)

    missing = [name for name, item in checks.items() if not item["ok"]]
    ok = not missing
    failure_class = None
    if not ok:
        failure_class = "cleanup" if "cleanup_receipt" in missing else "configuration"
    return {
        "ok": ok,
        "checks": checks,
        "missing": missing,
        "failure_class": failure_class,
    }


ExpectationFn = Callable[[Any, str], dict[str, Any]]

EXPECTATIONS: dict[str, ExpectationFn] = {
    "completed": _reconcile_completed,
    "refused": _reconcile_refused,
    "failed": _reconcile_failed,
    "parked": _reconcile_parked,
}


def reconcile_expectation(
    case: Any, expected_terminal: str = "completed"
) -> dict[str, Any]:
    """Reconcile a terminal/settled certification case against its declared expectation."""
    expect = (case.spec or {}).get("expect") or {"outcome": "completed"}
    outcome = str(expect.get("outcome") or "completed")
    fn = EXPECTATIONS.get(outcome)
    if fn is None:
        raise ValueError(f"unknown expect.outcome: {outcome!r}")
    return fn(case, expected_terminal)
