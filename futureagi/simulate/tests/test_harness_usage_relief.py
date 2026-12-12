"""D3 billing relief tests for emit_harness_authoring_usage and replay_harness_usage."""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.harness_failure_attribution import Attribution
from simulate.services.harness_usage import (
    emit_harness_authoring_usage,
    replay_harness_usage,
)

pytestmark = pytest.mark.django_db

_AUTHORING_REPORT = {
    "schema_version": "futureagi.harness-authoring-usage.v1",
    "records": [
        {
            "stage": "authoring",
            "model": "claude-sonnet-4-5",
            "tokens_in": 1000,
            "tokens_out": 500,
            "tokens_cached": 0,
            "cost_usd": 0.05,
            "credits": 5,
            "pricing_source": "litellm",
        }
    ],
}


def _make_attempt(
    organization,
    workspace,
    *,
    state=HostedHarnessAttempt.State.FAILED,
    failure_attribution=None,
    incident_ref=None,
    evidence_source=None,
):
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.FAILED,
        current_stage="failed",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    terminal_failure = {"code": "guest_crashed"}
    if evidence_source is not None:
        terminal_failure["evidence_source"] = evidence_source
    return HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        state=state,
        terminal_stage="failed",
        terminal_failure=terminal_failure,
        failure_attribution=failure_attribution,
        incident_ref=incident_ref,
        authoring_usage_report=_AUTHORING_REPORT,
    )


def test_pi_with_platform_evidence_emits_nothing_and_logs(
    organization, workspace, caplog
):
    attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=Attribution.PLATFORM_INTERNAL,
        incident_ref="HX-7Q2M9KDA",
        evidence_source="platform",
    )

    with (
        caplog.at_level(logging.INFO, logger="simulate.services.harness_usage"),
        patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit,
    ):
        emit_harness_authoring_usage(attempt, _AUTHORING_REPORT)

    mock_emit.assert_not_called()
    assert any(
        f"uncharged authoring attempt={attempt.id} incident=HX-7Q2M9KDA"
        in rec.getMessage()
        for rec in caplog.records
    )


def test_pi_with_guest_evidence_still_emits(organization, workspace):
    attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=Attribution.PLATFORM_INTERNAL,
        incident_ref="HX-8R3N9LDB",
        evidence_source="guest",
    )

    with patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit:
        emit_harness_authoring_usage(attempt, _AUTHORING_REPORT)

    mock_emit.assert_called_once()


def test_unattributed_failed_attempt_is_deferred_then_replayed_once(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=None,
        incident_ref=None,
        evidence_source=None,
    )

    with (
        patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit,
        patch("simulate.services.harness_usage.price_run"),
    ):
        # Deferred while failure_attribution is None
        replay_harness_usage(attempt)
        mock_emit.assert_not_called()

        # Reconcile persists attribution as user_actionable -> replay emits once
        attempt.failure_attribution = Attribution.USER_ACTIONABLE
        attempt.save(update_fields=["failure_attribution", "updated_at"])

        replay_harness_usage(attempt)
        mock_emit.assert_called_once()
        assert mock_emit.call_args.kwargs["key"].hex == attempt.id.hex


def test_settled_unattributed_failed_attempt_is_not_dropped_and_run_usage_still_emits(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=None,
        incident_ref=None,
        evidence_source=None,
    )
    attempt.usage_report = {"schema_version": "v1", "records": []}
    attempt.save(update_fields=["usage_report", "updated_at"])

    with (
        patch("simulate.services.harness_usage.emit_harness_usage") as mock_run_emit,
        patch(
            "simulate.services.harness_usage._emit_authoring_records"
        ) as mock_auth_emit,
        patch("simulate.services.harness_usage.price_run"),
    ):
        # Before cleanup_verified_at: run usage still emits, authoring is deferred.
        replay_harness_usage(attempt)
        mock_run_emit.assert_called_once()
        mock_auth_emit.assert_not_called()

        # Once cleanup_verified_at is set (settled), authoring usage is billed rather than lost.
        attempt.cleanup_verified_at = timezone.now()
        attempt.save(update_fields=["cleanup_verified_at", "updated_at"])
        replay_harness_usage(attempt)
        mock_auth_emit.assert_called_once()


def test_terminal_event_failure_gets_attributed_as_guest_and_billed(
    organization, workspace, settings
):
    from simulate.services.hosted_harness import canonical_digest
    from simulate.services.hosted_harness_ingestion import ingest_event_batch

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    attempt = _make_attempt(
        organization,
        workspace,
        state=HostedHarnessAttempt.State.RUNNING,
        failure_attribution=None,
        incident_ref=None,
        evidence_source=None,
    )
    attempt.terminal_stage = None
    attempt.terminal_failure = None
    attempt.save(update_fields=["terminal_stage", "terminal_failure", "updated_at"])

    payload = {
        "stage": "failed",
        "reason": None,
        "failure": {
            "domain": "infrastructure",
            "stage": "running",
            "code": "sandbox_lost",
            "message": "guest-sent infra code",
        },
    }
    event = {
        "event_id": "evt-term-fail-1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": 1,
        "sequence": 1,
        "stage": "failed",
        "type": "terminal",
        "emitted_at": timezone.now().isoformat(),
        "payload": payload,
        "digest": canonical_digest(payload),
    }
    with (
        patch("tfc.logging.sentry.capture_message"),
        patch("simulate.services.harness_usage.replay_harness_usage"),
    ):
        ingest_event_batch(attempt, [event])

    attempt.refresh_from_db()
    assert attempt.failure_attribution == Attribution.PLATFORM_INTERNAL
    assert attempt.terminal_failure["evidence_source"] == "guest"

    with patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit:
        emit_harness_authoring_usage(attempt, _AUTHORING_REPORT)
    mock_emit.assert_called_once()


def test_bare_nonzero_guest_exit_is_not_waived_while_platform_infra_is_waived(
    organization, workspace
):
    from simulate.services.harness_failure_attribution import attribute

    bare_crash_verdict = attribute(
        exit_code=137, platform_cause=None, guest=None, preflight_reason=None
    )
    assert bare_crash_verdict.attribution == Attribution.PLATFORM_INTERNAL
    assert bare_crash_verdict.evidence_source == "guest"

    bare_attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=bare_crash_verdict.attribution,
        incident_ref="HX-9S4P2MEC",
        evidence_source=bare_crash_verdict.evidence_source,
    )
    with patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit:
        emit_harness_authoring_usage(bare_attempt, _AUTHORING_REPORT)
    mock_emit.assert_called_once()

    infra_verdict = attribute(
        exit_code=None,
        platform_cause="sandbox_disappeared",
        guest=None,
        preflight_reason=None,
    )
    assert infra_verdict.attribution == Attribution.PLATFORM_INTERNAL
    assert infra_verdict.evidence_source == "platform"

    infra_attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=infra_verdict.attribution,
        incident_ref="HX-2T5Q3NFD",
        evidence_source=infra_verdict.evidence_source,
    )
    with patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit:
        emit_harness_authoring_usage(infra_attempt, _AUTHORING_REPORT)
    mock_emit.assert_not_called()


@pytest.mark.parametrize(
    ("exit_code", "cause"),
    [
        (4, "evidence_undeliverable"),
        (0, "terminal_delivery_incomplete"),
        (0, "certify_incomplete"),
        (None, "attempt_expired"),
    ],
)
def test_guest_exit_and_delivery_causes_are_platform_internal_without_waiver(
    organization, workspace, exit_code, cause
):
    from simulate.services.harness_failure_attribution import attribute

    verdict = attribute(
        exit_code=exit_code,
        platform_cause=cause,
        guest=None,
        preflight_reason=None,
    )
    assert verdict.attribution == Attribution.PLATFORM_INTERNAL
    assert verdict.code == "internal_error"
    assert verdict.evidence_source == "guest"

    attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=verdict.attribution,
        incident_ref="HX-4K8M2PQR",
        evidence_source=verdict.evidence_source,
    )
    with patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit:
        emit_harness_authoring_usage(attempt, _AUTHORING_REPORT)
    mock_emit.assert_called_once()


def test_sandbox_isolation_unavailable_waives_authoring_usage(organization, workspace):
    from simulate.services.harness_failure_attribution import (
        attribute,
        public_failure_for_dict,
    )

    verdict = attribute(
        exit_code=None,
        platform_cause="sandbox_isolation_unavailable",
        guest=None,
        preflight_reason=None,
    )
    assert verdict.attribution == Attribution.PLATFORM_INTERNAL
    assert verdict.evidence_source == "platform"

    attempt = _make_attempt(
        organization,
        workspace,
        failure_attribution=verdict.attribution,
        incident_ref="HX-7P3N9WAB",
        evidence_source=verdict.evidence_source,
    )
    pub = public_failure_for_dict(attempt.terminal_failure, attempt=attempt)
    assert pub is not None
    assert pub["charge_waived"] is True

    with patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit:
        emit_harness_authoring_usage(attempt, _AUTHORING_REPORT)
    mock_emit.assert_not_called()
