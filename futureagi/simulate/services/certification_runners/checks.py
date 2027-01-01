"""Modular evidence checks for certification reconciliation.

Composable checklist functions indexed by ``verify`` mode (``preflight``,
``build``, ``simulate``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_RECORDING_KINDS = {
    "recording_combined",
    "recording_stereo",
    "recording_customer",
    "recording_assistant",
}
_VOICE_RUN_TESTS = {"l2_audio_room_speak_l2"}

# Attempt.terminal_failure domains -> campaign failure classes.
_TERMINAL_DOMAIN_CLASS = {
    "infrastructure": "environment",
    "target": "target",
    "transport": "transport",
    "authoring": "authoring",
    "source": "source",
    "configuration": "configuration",
}


def classify_job_failure(job: Any) -> str:
    """Map a failed job's terminal domain onto the certification failure classes."""
    attempt = job.attempts.order_by("-attempt_number").first()
    domain = (
        (attempt.terminal_failure or {}).get("domain") if attempt is not None else None
    )
    return _TERMINAL_DOMAIN_CLASS.get(
        domain if isinstance(domain, str) else "", "target"
    )


def record_check(
    checks: dict[str, dict[str, Any]],
    case: Any,
    name: str,
    ok: bool,
    detail: str = "",
) -> None:
    checks[name] = {"ok": bool(ok), "detail": detail}
    if not ok:
        logger.info(
            "certification_artifact_missing_total",
            kind=name,
            case_key=case.case_key,
        )


def is_pre_launch_cancel(job: Any, attempt: Any, expected_terminal: str) -> bool:
    return (
        expected_terminal == "canceled"
        and job.state == "canceled"
        and attempt is None
        and not job.attempts.exists()
    )


def job_checks(
    case: Any,
    job: Any,
    attempt: Any,
    expected_terminal: str,
    checks: dict[str, dict[str, Any]],
) -> None:
    """Verify job terminal state, current attempt, snapshot identity, terminal provenance, and manifest."""
    from simulate.models import HostedHarnessEvent

    record_check(
        checks,
        case,
        "job_terminal",
        job.state == expected_terminal,
        f"job state {job.state}",
    )
    if is_pre_launch_cancel(job, attempt, expected_terminal):
        return

    snapshot = (case.campaign.deployment_identity or {}).get("alk_snapshot") or {}
    if attempt is None:
        record_check(
            checks, case, "current_attempt", False, "no current attempt recorded"
        )
        record_check(
            checks, case, "snapshot_identity", False, "no current attempt recorded"
        )
        if expected_terminal == "completed":
            record_check(
                checks, case, "terminal_event", False, "no current attempt recorded"
            )
            record_check(checks, case, "manifest", False, "no current attempt recorded")
        return

    record_check(
        checks,
        case,
        "current_attempt",
        attempt.state == expected_terminal,
        f"attempt {attempt.attempt_number} state {attempt.state}",
    )
    snapshot_ok = bool(snapshot.get("name") and snapshot.get("digest")) and (
        attempt.snapshot_name == snapshot["name"]
        and attempt.snapshot_digest == snapshot["digest"]
    )
    record_check(
        checks,
        case,
        "snapshot_identity",
        snapshot_ok,
        f"attempt {attempt.snapshot_name}/{attempt.snapshot_digest}",
    )
    if expected_terminal != "completed":
        return

    record_check(
        checks,
        case,
        "terminal_event",
        attempt.terminal_event_received and attempt.terminal_stage == expected_terminal,
        f"received={attempt.terminal_event_received} stage={attempt.terminal_stage}",
    )
    terminal_event = (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=attempt,
            event_type="terminal",
            accepted=True,
        )
        .order_by("-sequence")
        .first()
    )
    expected_certification = ((job.payload or {}).get("metadata") or {}).get(
        "certification"
    )
    echoed_certification = (
        (terminal_event.payload or {}).get("certification")
        if terminal_event is not None
        else None
    )
    record_check(
        checks,
        case,
        "terminal_provenance",
        bool(expected_certification) and echoed_certification == expected_certification,
        "terminal certification metadata must match the submitted job",
    )
    record_check(
        checks,
        case,
        "manifest",
        attempt.manifest_acked,
        f"acked={attempt.manifest_acked}",
    )


def authored_scenarios(
    case: Any,
    job: Any,
    attempt: Any,
    expected_terminal: str,
    checks: dict[str, dict[str, Any]],
) -> None:
    """Verify build-only mode authored the expected number of scenarios."""
    del attempt
    if expected_terminal != "completed":
        return
    from simulate.models import HostedHarnessScenario

    spec = case.spec or {}
    expected = int(spec.get("scenario_count") or 1)
    authored = HostedHarnessScenario.no_workspace_objects.filter(job=job).count()
    record_check(
        checks,
        case,
        "authored_scenarios",
        authored >= expected,
        f"authored={authored} expected>={expected}",
    )


def execution_evidence(
    case: Any,
    job: Any,
    attempt: Any,
    expected_terminal: str,
    checks: dict[str, dict[str, Any]],
) -> None:
    """Verify per-scenario registration, execution, receipt, transcript, and modality artifacts."""
    if expected_terminal != "completed":
        return
    from simulate.models import (
        HostedHarnessArtifact,
        HostedHarnessExecution,
        HostedHarnessManifest,
        HostedHarnessReceipt,
        HostedHarnessScenario,
    )
    from simulate.services.hosted_harness import execution_manifest_for_job

    spec = case.spec or {}
    simulate_cfg = spec.get("simulate") or {}
    expected_executions = int(
        spec.get("scenario_count") or simulate_cfg.get("scenario_count") or 1
    )
    required_artifacts = set(simulate_cfg.get("require") or [])
    run_test_id = simulate_cfg.get("run_test_id") or spec.get("run_test_id")
    voice = run_test_id in _VOICE_RUN_TESTS or "recording" in required_artifacts

    manifest = (
        HostedHarnessManifest.no_workspace_objects.filter(attempt=attempt)
        .order_by("-created_at")
        .first()
        if attempt is not None
        else None
    )
    manifest_entries = (manifest.body or {}).get("entries", []) if manifest else []
    manifest_ids = {
        entry.get("artifact_id", "").removeprefix("sha256:")
        for entry in manifest_entries
    }

    execution_manifest = execution_manifest_for_job(job)
    record_check(
        checks,
        case,
        "execution_manifest",
        not case.run_job_id or len(execution_manifest) == expected_executions,
        f"entries={len(execution_manifest)} expected={expected_executions}",
    )
    evidence_targets = list(execution_manifest)
    if not evidence_targets:
        evidence_targets = [
            {"scenario_key": key}
            for key in HostedHarnessScenario.no_workspace_objects.filter(job=job)
            .order_by("created_at", "id")
            .values_list("scenario_key", flat=True)[:expected_executions]
        ]

    for target in evidence_targets:
        scenario_key = target["scenario_key"]
        execution_key = target.get("execution_key")
        prefix = f"scenario:{scenario_key}"
        if execution_key:
            execution = (
                HostedHarnessExecution.no_workspace_objects.filter(
                    job=job,
                    execution_key=execution_key,
                    source_scenario__scenario_key=scenario_key,
                )
                .select_related("source_scenario", "call_execution")
                .first()
            )
            scenario = execution.source_scenario if execution else None
        else:
            scenario = HostedHarnessScenario.no_workspace_objects.filter(
                job=job, scenario_key=scenario_key
            ).first()
            execution = (
                scenario.executions.filter(job=job)
                .select_related("call_execution")
                .first()
                if scenario is not None
                else None
            )
        record_check(checks, case, f"{prefix}:registration", scenario is not None)
        record_check(
            checks,
            case,
            f"{prefix}:execution",
            execution is not None and execution.call_execution_id is not None,
        )
        receipt = (
            HostedHarnessReceipt.no_workspace_objects.filter(
                job=job,
                attempt=attempt,
                scenario=scenario,
                execution=execution,
            ).first()
            if attempt is not None and scenario is not None and execution is not None
            else None
        )
        record_check(
            checks,
            case,
            f"{prefix}:receipt",
            receipt is not None and receipt.status in {"passed", "failed"},
            f"status={receipt.status if receipt else 'absent'}",
        )
        call = (receipt.body or {}).get("call") if receipt else None
        transcript_id = (
            (call or {}).get("transcript_artifact", "").removeprefix("sha256:")
        )
        artifact_keys = {
            scenario_key,
            execution.execution_key if execution is not None else None,
        }
        transcript = HostedHarnessArtifact.no_workspace_objects.filter(
            job=job,
            sha256=transcript_id,
            kind="transcript",
            size__gt=0,
            scenario_key__in=artifact_keys,
        ).first()
        record_check(
            checks,
            case,
            f"{prefix}:transcript",
            transcript is not None and transcript_id in manifest_ids,
        )
        if voice:
            recording_ids = {
                item.removeprefix("sha256:")
                for item in (call or {}).get("recording_artifacts", [])
            }
            recording_count = HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                sha256__in=recording_ids & manifest_ids,
                kind__in=_RECORDING_KINDS,
                size__gt=0,
                scenario_key__in=artifact_keys,
            ).count()
            record_check(checks, case, f"{prefix}:recording", recording_count > 0)
        if "tool_calls" in required_artifacts or "tool_trace" in required_artifacts:
            tool_count = HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                sha256__in=manifest_ids,
                kind="tool_trace",
                size__gt=0,
                scenario_key__in=artifact_keys,
            ).count()
            record_check(checks, case, f"{prefix}:tool_evidence", tool_count > 0)
        if "state" in required_artifacts or "result" in required_artifacts:
            result_count = HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                sha256__in=manifest_ids,
                kind="result",
                size__gt=0,
                scenario_key__in=artifact_keys,
            ).count()
            record_check(checks, case, f"{prefix}:state_evidence", result_count > 0)


def cleanup(
    case: Any,
    job: Any,
    attempt: Any,
    expected_terminal: str,
    checks: dict[str, dict[str, Any]],
) -> None:
    """Verify sandbox cleanup receipt (skipped only on pre-launch cancel)."""
    if is_pre_launch_cancel(job, attempt, expected_terminal):
        return
    from simulate.models import HostedHarnessCleanupReceipt

    receipt = (
        HostedHarnessCleanupReceipt.no_workspace_objects.filter(attempt=attempt).first()
        if attempt is not None
        else None
    )
    record_check(
        checks,
        case,
        "cleanup_receipt",
        receipt is not None and receipt.verified_absent,
        "verified_absent=%s" % (receipt.verified_absent if receipt else "absent"),
    )


CheckFn = Callable[[Any, Any, Any, str, dict[str, dict[str, Any]]], None]

CHECKS_BY_VERIFY: dict[str, tuple[CheckFn, ...]] = {
    "preflight": (),
    "build": (job_checks, authored_scenarios, cleanup),
    "simulate": (job_checks, execution_evidence, cleanup),
}
