"""Track E platform-side scenario-parallelism tests (C4 v1.3 FROZEN).

Covers the three closers §8 makes blocking:
  * ingestion validator accepts exactly the FIVE-member degrade enum and the
    attempt-level projection (round-trip, eviction, multi-attempt, idempotency);
  * the shared W>1 admission guard authoritative at ``register_attempt``
    (flag AND digest, dockerfile-mode flag-only, empty-digest fail-closed,
    requested-value preservation for honest reruns);
  * the create-time serializer belt (clamp-not-reject + inline
    ``environment_values`` loopback warn) and the ``serialize_job`` / preflight
    surfacing.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from django.test import override_settings
from django.utils import timezone
from structlog.testing import capture_logs

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessJob,
    HostedHarnessReceipt,
)
from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services.harness_provider import serialize_job
from simulate.services.hosted_harness import (
    RERUN_EXECUTION_KEYS,
    HostedHarnessError,
    begin_scenarios,
    canonical_digest,
    clamp_parallelism,
    create_hosted_job,
    parallelism_w_gt_1_enabled,
    provision_scenarios,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import ingest_event_batch

DEGRADE_REASONS = (
    "resource_limited",
    "literal_local_endpoint",
    "world_start_failed",
    "fixed_port",
    "conformance_gate_failed",
)


def _payload(parallelism=1, **overrides):
    value = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": max(1, parallelism),
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 8,
            "memory_mb": 8192,
            "parallelism": parallelism,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }
    value.update(overrides)
    return value


def _event(
    attempt, seq, event_type, payload, *, event_id=None, stage="building_environment"
):
    return {
        "event_id": event_id or f"event-{seq}",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": seq,
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
        "emitted_at": datetime.now(UTC),
    }


def _degrade(attempt, seq, *, requested, effective, reason, event_id=None):
    return _event(
        attempt,
        seq,
        "parallelism_degraded",
        {"requested": requested, "effective": effective, "reason": reason},
        event_id=event_id,
    )


# ── Ingestion validator + attempt-level projection (C4 §2/§6/§8) ────────────


@pytest.mark.django_db
@pytest.mark.parametrize("reason", DEGRADE_REASONS)
def test_every_degrade_reason_accepted_visible_and_projected(organization, reason):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key=f"deg-{reason}"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    result = ingest_event_batch(
        capability.attempt,
        [_degrade(capability.attempt, 1, requested=4, effective=2, reason=reason)],
    )
    assert result["rejected"] == []
    stored = HostedHarnessEvent.no_workspace_objects.get(event_id="event-1")
    assert stored.accepted is True
    assert stored.payload == {"requested": 4, "effective": 2, "reason": reason}

    dto = serialize_job(job)
    # (b) survives to the exact feed the FE renders
    assert any(e["event_id"] == "event-1" for e in dto["events"])
    # (c) attempt-level projection reflects reason + effective
    assert dto["parallelism"]["effective"] == 2
    assert dto["parallelism"]["requested"] == 4
    assert dto["parallelism"]["degrade_reasons"] == [reason]


@pytest.mark.django_db
def test_port_not_consumable_is_rejected_and_never_touches_attempt(organization):
    # D28: port_not_consumable is a TERMINAL JOB FAILURE, not a degrade reason.
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="pnc"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    result = ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt,
                1,
                requested=4,
                effective=1,
                reason="port_not_consumable",
            )
        ],
    )
    assert result["rejected"][0]["code"] == "event_payload_invalid"
    stored = HostedHarnessEvent.no_workspace_objects.get(event_id="event-1")
    assert stored.accepted is False
    capability.attempt.refresh_from_db()
    assert capability.attempt.effective_parallelism is None
    assert capability.attempt.degrade_reasons == []
    assert serialize_job(job)["parallelism"]["effective"] == 4


@pytest.mark.django_db
def test_unknown_reason_rejected(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="unknown"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    result = ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt, 1, requested=4, effective=1, reason="made_up_reason"
            )
        ],
    )
    assert result["rejected"][0]["code"] == "event_payload_invalid"
    capability.attempt.refresh_from_db()
    assert capability.attempt.degrade_reasons == []


@pytest.mark.django_db
def test_degrade_survives_event_window_eviction(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="evict"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt,
                1,
                requested=4,
                effective=2,
                reason="resource_limited",
            )
        ],
    )
    # Plant >100 subsequent accepted events so the degrade event falls out of the
    # last-100 feed window.
    logs = [
        _event(
            capability.attempt,
            seq,
            "log",
            {"level": "info", "message": f"tick {seq}"},
            stage="running",
        )
        for seq in range(2, 108)
    ]
    ingest_event_batch(capability.attempt, logs)

    dto = serialize_job(job)
    assert len(dto["events"]) == 100
    assert all(e["event_id"] != "event-1" for e in dto["events"])  # evicted
    # ...but the attempt-level projection still drives the display.
    assert dto["parallelism"]["effective"] == 2
    assert dto["parallelism"]["degrade_reasons"] == ["resource_limited"]


@pytest.mark.django_db
def test_projection_is_attempt_level_and_new_attempt_starts_cleared(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="multi"
    )
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    ingest_event_batch(
        first.attempt,
        [
            _degrade(
                first.attempt, 1, requested=4, effective=2, reason="resource_limited"
            )
        ],
    )
    assert serialize_job(job)["parallelism"]["effective"] == 2

    # Attempt 2 (rerun): degrades differently. serialize_job reads the LATEST
    # attempt, so attempt 1's projection must not bleed through.
    second = register_attempt(job.id, endpoint_base_url="https://platform.example")
    assert second.attempt.effective_parallelism is None
    assert second.attempt.degrade_reasons == []
    ingest_event_batch(
        second.attempt,
        [
            _degrade(
                second.attempt,
                1,
                requested=4,
                effective=1,
                reason="world_start_failed",
                event_id="event-a2-1",
            )
        ],
    )
    dto = serialize_job(job)
    assert dto["parallelism"]["effective"] == 1
    assert dto["parallelism"]["degrade_reasons"] == ["world_start_failed"]


@pytest.mark.django_db
def test_multiple_reasons_accumulate_min_monotone(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="accum"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt,
                1,
                requested=4,
                effective=2,
                reason="resource_limited",
            ),
            _degrade(
                capability.attempt,
                2,
                requested=4,
                effective=1,
                reason="world_start_failed",
            ),
        ],
    )
    dto = serialize_job(job)
    assert dto["parallelism"]["effective"] == 1
    assert dto["parallelism"]["degrade_reasons"] == [
        "resource_limited",
        "world_start_failed",
    ]


@pytest.mark.django_db
def test_redelivery_and_out_of_order_cannot_raise_effective_or_double_append(
    organization,
):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="idem"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt,
                1,
                requested=4,
                effective=2,
                reason="resource_limited",
            )
        ],
    )
    # Re-deliver the identical event (same event_id) — dedup suppresses the store.
    ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt,
                1,
                requested=4,
                effective=2,
                reason="resource_limited",
            )
        ],
    )
    # Out-of-order duplicate carrying a HIGHER effective (same reason, new id).
    ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt,
                2,
                requested=4,
                effective=3,
                reason="resource_limited",
                event_id="event-hi",
            )
        ],
    )
    dto = serialize_job(job)
    assert dto["parallelism"]["effective"] == 2  # min(2, 3), never raised
    assert dto["parallelism"]["degrade_reasons"] == ["resource_limited"]  # once


@pytest.mark.django_db
def test_cross_event_invariant_violation_warns_without_rejecting_or_changing_projection(
    organization, caplog
):
    # C4 §8: on a parallelism_degraded event the platform runs a per-attempt
    # cross-event check of the two invariants — effective STRICTLY DECREASING
    # across the attempt's accepted degrade events, and <=1 event per reason —
    # and LOGS a warning on violation. It never rejects and never changes the
    # projection, which stays min-monotone + append-if-absent.
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="xevent"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    ingest_event_batch(
        capability.attempt,
        [
            _degrade(
                capability.attempt,
                1,
                requested=4,
                effective=2,
                reason="resource_limited",
            )
        ],
    )
    with caplog.at_level(
        logging.WARNING, logger="simulate.services.hosted_harness_ingestion"
    ):
        # (a) non-decreasing effective (3 >= recorded 2), a new reason.
        result_hi = ingest_event_batch(
            capability.attempt,
            [
                _degrade(
                    capability.attempt,
                    2,
                    requested=4,
                    effective=3,
                    reason="world_start_failed",
                    event_id="event-hi",
                )
            ],
        )
        # (b) duplicate reason already recorded, strictly-lower effective.
        result_dup = ingest_event_batch(
            capability.attempt,
            [
                _degrade(
                    capability.attempt,
                    3,
                    requested=4,
                    effective=1,
                    reason="resource_limited",
                    event_id="event-dup",
                )
            ],
        )
    # Never rejects.
    assert result_hi["rejected"] == []
    assert result_dup["rejected"] == []
    stored_hi = HostedHarnessEvent.no_workspace_objects.get(event_id="event-hi")
    assert stored_hi.accepted is True
    # Both violations logged exactly one warning each.
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and r.name == "simulate.services.hosted_harness_ingestion"
    ]
    assert len(warnings) == 2
    # Projection unchanged: min-monotone effective + append-if-absent reasons.
    dto = serialize_job(job)
    assert dto["parallelism"]["effective"] == 1  # min(2, 3, 1), never raised
    assert dto["parallelism"]["degrade_reasons"] == [
        "resource_limited",
        "world_start_failed",
    ]


# ── Authoritative admission guard at register_attempt (C4 §4/§5, D23/D24) ────


@override_settings(
    HARNESS_PARALLELISM_ENABLED=False,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_register_attempt_clamps_w_gt_1_when_flag_off(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="clamp-off"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    job.refresh_from_db()
    # register_attempt is the single admission source of truth: it RETURNS the
    # admitted W so the gateway never re-derives it.
    assert capability.admitted_parallelism == 1
    assert job.payload["metadata"]["parallelism_clamped"] == {
        "requested": 4,
        "admitted": 1,
    }
    # Requested value preserved for an honest later re-evaluation.
    assert job.payload["runtime"]["parallelism"] == 4


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_register_attempt_admits_when_flag_on_and_digest_listed(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="admit"
    )
    capability = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        snapshot_digest="sha256:good",
    )
    job.refresh_from_db()
    # Admitted at the requested W and RETURNED for the gateway to apply.
    assert capability.admitted_parallelism == 4
    assert "parallelism_clamped" not in job.payload["metadata"]


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_register_attempt_fails_closed_on_empty_digest(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="empty-digest"
    )
    register_attempt(
        job.id, endpoint_base_url="https://platform.example", snapshot_digest=""
    )
    job.refresh_from_db()
    assert job.payload["metadata"]["parallelism_clamped"] == {
        "requested": 4,
        "admitted": 1,
    }


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
    ALK_DAYTONA_DOCKERFILE="/hosted/Dockerfile",
)
@pytest.mark.django_db
def test_register_attempt_dockerfile_mode_is_flag_only(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="dockerfile"
    )
    register_attempt(
        job.id, endpoint_base_url="https://platform.example", snapshot_digest=None
    )
    job.refresh_from_db()
    assert "parallelism_clamped" not in job.payload["metadata"]


@override_settings(
    HARNESS_PARALLELISM_ENABLED=False,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_saved_w4_job_reruns_at_w1_and_clears_when_it_requalifies(organization):
    # A saved W=4 job registered while the flag is OFF clamps...
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="rerun-eval"
    )
    register_attempt(job.id, endpoint_base_url="https://platform.example")
    job.refresh_from_db()
    assert job.payload["metadata"]["parallelism_clamped"] == {
        "requested": 4,
        "admitted": 1,
    }

    # ...and the SAME saved job re-admits at W=4 (clamp cleared) once the flag +
    # digest qualify at the next register_attempt — the requested value was never
    # destroyed.
    with override_settings(HARNESS_PARALLELISM_ENABLED=True):
        register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="sha256:good",
        )
    job.refresh_from_db()
    assert "parallelism_clamped" not in job.payload["metadata"]
    assert job.payload["runtime"]["parallelism"] == 4


def test_clamp_predicate_matrix():
    with override_settings(HARNESS_PARALLELISM_ENABLED=False):
        assert parallelism_w_gt_1_enabled("sha256:x") is False
    with override_settings(
        HARNESS_PARALLELISM_ENABLED=True,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:x"],
        ALK_DAYTONA_DOCKERFILE="",
    ):
        assert parallelism_w_gt_1_enabled("sha256:x") is True
        assert parallelism_w_gt_1_enabled("sha256:other") is False
        assert parallelism_w_gt_1_enabled("") is False
        assert clamp_parallelism(4, "sha256:x") == (4, False)
        assert clamp_parallelism(4, "") == (1, True)
        assert clamp_parallelism(1, "") == (1, False)
    with override_settings(
        HARNESS_PARALLELISM_ENABLED=True,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
        HOSTED_SANDBOX_PROVIDER="e2b",
        ALK_DAYTONA_DOCKERFILE="/hosted/Dockerfile",
    ):
        assert parallelism_w_gt_1_enabled("e2b-build") is False


def test_e2b_build_id_is_certified_without_daytona_dockerfile_bypass():
    with override_settings(
        HOSTED_SANDBOX_PROVIDER="e2b",
        ALK_DAYTONA_DOCKERFILE="/hosted/Dockerfile",
        HARNESS_PARALLELISM_ENABLED=True,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["e2b-build"],
    ):
        assert clamp_parallelism(4, "e2b-build") == (4, False)
        assert clamp_parallelism(4, "other-build") == (1, True)


def test_e2b_create_time_admission_uses_template_build_id():
    with override_settings(
        HOSTED_SANDBOX_PROVIDER="e2b",
        ALK_DAYTONA_DOCKERFILE="/hosted/Dockerfile",
        ALK_DAYTONA_SNAPSHOT_DIGEST="sha256:daytona-only",
        ALK_E2B_TEMPLATE_REFERENCE="alk-hosted-e2b:build-123",
        ALK_E2B_TEMPLATE_BUILD_ID="build-123",
        ALK_E2B_TEMPLATE_CPU_UNITS=4,
        ALK_E2B_TEMPLATE_MEMORY_MB=8192,
        ALK_E2B_TEMPLATE_DISK_GB=12,
        ALK_E2B_MAX_TTL_SECONDS=3600,
        ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS=600,
        ALK_HOSTED_AUTHORING_TIMEOUT=900,
        ALK_HOSTED_SANDBOX_TTL_SECONDS=3600,
        HARNESS_RESOURCE_PROFILES=[],
        HARNESS_PARALLELISM_ENABLED=True,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["build-123"],
    ):
        data = _create_data(parallelism=4)
        data["runtime"].update(cpu_units=4, memory_mb=8192)
        serializer = HarnessJobCreateSerializer(data=data)
        assert serializer.is_valid(), serializer.errors
        assert "parallelism_clamped" not in serializer.validated_data["metadata"]


_E2B_REBUDGET: dict[str, object] = {
    "HOSTED_SANDBOX_PROVIDER": "e2b",
    "ALK_E2B_TEMPLATE_REFERENCE": "tpl:build-1",
    "ALK_E2B_TEMPLATE_BUILD_ID": "build-1",
    "ALK_E2B_TEMPLATE_CPU_UNITS": 4,
    "ALK_E2B_TEMPLATE_MEMORY_MB": 8192,
    "ALK_E2B_TEMPLATE_DISK_GB": 10,
    "HARNESS_RESOURCE_PROFILES": [],
    "HARNESS_PARALLEL_SNAPSHOT_DIGESTS": ["build-1"],
    "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS": 3600,
    "ALK_DAYTONA_DOCKERFILE": "",
}


def _run_job(
    organization,
    key: str,
    *,
    executions: int = 20,
    stored: int = 1800,
    metadata: dict[str, object] | None = None,
):
    payload = _payload(parallelism=4, scenario_count=executions)
    payload["runtime"].update(cpu_units=4, memory_mb=8192, max_duration_seconds=stored)
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    job.payload = {
        **job.payload,
        "metadata": {
            **(job.payload.get("metadata") or {}),
            **(metadata or {"simulation_only": True}),
        },
    }
    job.save(update_fields=["payload", "updated_at"])
    return job


@pytest.mark.django_db
def test_launch_keeps_the_budget_when_admitted_slots_match_submit(organization):
    with override_settings(
        **_E2B_REBUDGET,
        HARNESS_PARALLELISM_ENABLED=True,
        ALK_E2B_MAX_TTL_SECONDS=7200,
    ):
        job = _run_job(organization, "rebudget-match")
        capability = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="build-1",
        )

    job.refresh_from_db()
    assert capability.admitted_parallelism == 4
    assert job.payload["runtime"]["max_duration_seconds"] == 1800


@pytest.mark.django_db
def test_launch_raises_the_budget_when_fewer_slots_are_admitted(organization):
    with override_settings(
        **_E2B_REBUDGET,
        HARNESS_PARALLELISM_ENABLED=False,
        ALK_E2B_MAX_TTL_SECONDS=7200,
    ):
        job = _run_job(organization, "rebudget-raise")
        now = timezone.now()
        capability = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="build-1",
        )

    job.refresh_from_db()
    assert capability.admitted_parallelism == 1
    assert job.payload["runtime"]["max_duration_seconds"] == 7200
    assert abs((job.deadline_at - now).total_seconds() - (3600 + 7200)) < 60


@pytest.mark.django_db
def test_launch_refuses_a_run_that_no_longer_fits_the_sandbox_lifetime(organization):
    with override_settings(
        **_E2B_REBUDGET,
        HARNESS_PARALLELISM_ENABLED=False,
        ALK_E2B_MAX_TTL_SECONDS=3600,
    ):
        job = _run_job(organization, "rebudget-refuse")
        with pytest.raises(HostedHarnessError) as refused:
            register_attempt(
                job.id,
                endpoint_base_url="https://platform.example",
                snapshot_digest="build-1",
            )

    assert refused.value.code == "run_too_large"
    assert refused.value.status_code == 400
    assert "10 executions" in refused.value.message
    assert HostedHarnessAttempt.no_workspace_objects.filter(job=job).count() == 0
    job.refresh_from_db()
    assert job.current_attempt_number == 0
    assert job.payload["runtime"]["max_duration_seconds"] == 1800
    assert "parallelism_clamped" not in job.payload["metadata"]


@pytest.mark.django_db
def test_launch_rebudget_skips_jobs_that_are_not_simulation_runs(organization):
    with override_settings(
        **_E2B_REBUDGET,
        HARNESS_PARALLELISM_ENABLED=False,
        ALK_E2B_MAX_TTL_SECONDS=3600,
    ):
        job = _run_job(organization, "rebudget-non-sim", metadata={"name": "build"})
        register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="build-1",
        )

    job.refresh_from_db()
    assert job.payload["runtime"]["max_duration_seconds"] == 1800


@pytest.mark.django_db
def test_in_run_rerun_is_budgeted_on_its_own_calls(organization):
    with override_settings(
        **_E2B_REBUDGET,
        HARNESS_PARALLELISM_ENABLED=False,
        ALK_E2B_MAX_TTL_SECONDS=1800,
    ):
        job = _run_job(
            organization,
            "rebudget-in-run-rerun",
            metadata={
                "simulation_only": True,
                "execution_manifest": [{"execution_key": f"e{i}"} for i in range(20)],
                RERUN_EXECUTION_KEYS: ["e0", "e1"],
            },
        )
        register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="build-1",
        )

    job.refresh_from_db()
    assert job.payload["runtime"]["max_duration_seconds"] == 1800


@pytest.mark.django_db
def test_selected_run_rerun_without_payload_manifest_sizes_parallelism_and_budget(
    organization,
):
    from simulate.models import HostedHarnessExecution
    from simulate.services.hosted_harness import (
        RUN_SECONDS_PER_SCENARIO,
        create_selected_harness_run,
    )

    env_payload = _payload(parallelism=4, scenario_count=2)
    env_payload["runtime"].update(cpu_units=4, memory_mb=8192, max_duration_seconds=600)
    environment, _ = create_hosted_job(
        organization, env_payload, idempotency_key="rerun-no-manifest-env"
    )
    env_attempt = register_attempt(
        environment.id, endpoint_base_url="https://platform.example"
    )
    provision_scenarios(
        env_attempt.attempt,
        {
            "operation": "provision",
            "name": "Rerun sizing",
            "personas": [
                {"scenario_key": "scenario-1", "name": "Caller 1"},
                {"scenario_key": "scenario-2", "name": "Caller 2"},
            ],
        },
    )
    environment.refresh_from_db()
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.payload = {
        **environment.payload,
        "metadata": {
            **(environment.payload.get("metadata") or {}),
            "authoring_object_key": "authoring/rerun-no-manifest.tar.gz",
        },
    }
    environment.save(update_fields=["state", "payload", "updated_at"])

    with override_settings(
        **_E2B_REBUDGET,
        HARNESS_PARALLELISM_ENABLED=True,
        ALK_E2B_MAX_TTL_SECONDS=3600,
    ):
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-1", "scenario-2"],
            trials=3,
            parallelism=4,
            idempotency_key="rerun-no-manifest-run",
            for_agent_fix=True,
        )
        assert created
        assert "execution_manifest" not in (run.payload.get("metadata") or {})
        execution_keys = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run)
            .order_by("execution_key")
            .values_list("execution_key", flat=True)
        )
        assert len(execution_keys) == 6
        chosen = execution_keys[:4]
        run.payload = {
            **run.payload,
            "metadata": {
                **(run.payload.get("metadata") or {}),
                RERUN_EXECUTION_KEYS: chosen,
            },
        }
        run.save(update_fields=["payload", "updated_at"])

        admitted_cap = register_attempt(
            run.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="build-1",
        )
        assert admitted_cap.admitted_parallelism == 4

    with override_settings(
        **_E2B_REBUDGET,
        HARNESS_PARALLELISM_ENABLED=False,
        ALK_E2B_MAX_TTL_SECONDS=3600,
    ):
        clamped_cap = register_attempt(
            run.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="build-1",
        )

    run.refresh_from_db()
    assert clamped_cap.admitted_parallelism == 1
    assert (
        run.payload["runtime"]["max_duration_seconds"] == 4 * RUN_SECONDS_PER_SCENARIO
    )


# ── Create-time serializer belt + surfacing (C4 §5/§6/§7) ───────────────────


def _create_data(parallelism=4, environment_values=None):
    source = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    if environment_values is not None:
        source["environment_values"] = environment_values
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": source,
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": max(1, parallelism),
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 8,
            "memory_mb": 4096,
            "parallelism": parallelism,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {"allowed_egress_domains": ["agent.example.com"]},
        "artifacts": {"level": "full"},
        "metadata": {},
    }


@override_settings(HARNESS_PARALLELISM_ENABLED=False, ALK_DAYTONA_SNAPSHOT_DIGEST="")
def test_serializer_clamps_not_rejects_and_preserves_requested():
    serializer = HarnessJobCreateSerializer(data=_create_data(parallelism=4))
    assert serializer.is_valid(), serializer.errors
    data = serializer.validated_data
    assert data["metadata"]["parallelism_clamped"] == {
        "requested": 4,
        "admitted": 1,
    }
    # Requested value preserved so register_attempt re-evaluates honestly.
    assert data["runtime"]["parallelism"] == 4


def test_serializer_rejects_parallelism_above_maximum():
    serializer = HarnessJobCreateSerializer(data=_create_data(parallelism=9))
    assert not serializer.is_valid()
    assert "parallelism" in serializer.errors["runtime"]


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
    ALK_DAYTONA_SNAPSHOT_DIGEST="sha256:good",
    ALK_DAYTONA_DOCKERFILE="",
)
def test_serializer_admits_when_enabled():
    data = _create_data(parallelism=4)
    data["runtime"]["memory_mb"] = 8192
    serializer = HarnessJobCreateSerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    assert "parallelism_clamped" not in serializer.validated_data["metadata"]


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:profile"],
    ALK_DAYTONA_SNAPSHOT_DIGEST="",
    ALK_DAYTONA_DOCKERFILE="",
    HARNESS_RESOURCE_PROFILES=[
        {
            "name": "profile",
            "cpu_units": 4,
            "memory_mb": 8192,
            "disk_gb": 20,
            "max_parallelism": 4,
            "connectors": ["vapi"],
            "snapshot_name": "profile",
            "snapshot_digest": "sha256:profile",
        }
    ],
)
def test_serializer_uses_selected_profile_digest_for_admission():
    serializer = HarnessJobCreateSerializer(data=_create_data(parallelism=4))
    assert serializer.is_valid(), serializer.errors
    assert "parallelism_clamped" not in serializer.validated_data["metadata"]


@override_settings(HARNESS_PARALLELISM_ENABLED=True, ALK_DAYTONA_DOCKERFILE="d")
def test_serializer_scans_environment_values_loopback_at_w_gt_1():
    data = _create_data(
        parallelism=4,
        environment_values={
            "OK": "https://api.example.com",
            "LOCAL": "http://localhost:18090/x",
            "V6": "http://[::1]:9000",
        },
    )
    serializer = HarnessJobCreateSerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    warnings = serializer.validated_data["metadata"]["parallelism_warnings"]
    assert warnings[0]["code"] == "literal_local_endpoint"
    assert warnings[0]["aliases"] == ["LOCAL", "V6"]


@override_settings(HARNESS_PARALLELISM_ENABLED=True, ALK_DAYTONA_DOCKERFILE="d")
def test_serializer_does_not_scan_at_w1():
    data = _create_data(
        parallelism=1,
        environment_values={"LOCAL": "http://127.0.0.1:5000"},
    )
    serializer = HarnessJobCreateSerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    assert "parallelism_warnings" not in serializer.validated_data["metadata"]
    assert "parallelism_clamped" not in serializer.validated_data["metadata"]


def _create_data_with_secret_refs(environment_values, secret_refs):
    # github source so the env/secret alias-collision guard (not the remote
    # "must own credentials" rule) is what governs.
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            "visibility": "public",
            "environment_values": environment_values,
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": secret_refs},
        "scenario_count": 1,
        "runtime": {"parallelism": 1},
        "security": {"allowed_egress_domains": ["agent.example.com"]},
        "artifacts": {"level": "full"},
        "metadata": {},
    }


def _secret_ref(key="provider/token"):
    return {"manager": "platform-vault", "key": key, "purpose": "target_provider"}


def test_serializer_rejects_alias_in_both_env_values_and_secret_refs():
    # An alias present in BOTH the inline plaintext environment_values (Channel 1)
    # and agent.secret_refs is rejected at the top-level create serializer.
    # VAPI_API_KEY satisfies the vapi connector's missing-credentials check, while
    # APP_REGION is non-credential so the top-level collision guard governs.
    data = _create_data_with_secret_refs(
        environment_values={"APP_REGION": "us-east-1"},
        secret_refs={
            "VAPI_API_KEY": _secret_ref(),
            "APP_REGION": _secret_ref("app/region"),
        },
    )
    serializer = HarnessJobCreateSerializer(data=data)
    assert not serializer.is_valid()
    assert "cannot be both uploaded and a secret reference" in str(serializer.errors)


def test_serializer_allows_distinct_env_and_secret_aliases():
    data = _create_data_with_secret_refs(
        environment_values={"PLAINTEXT_KEY": "plaintext-value"},
        secret_refs={"VAPI_API_KEY": _secret_ref()},
    )
    serializer = HarnessJobCreateSerializer(data=data)
    assert serializer.is_valid(), serializer.errors


# ── serialize_job runtime block + no-degrade default (C4 §6) ────────────────


def _preflight(payload):
    from types import SimpleNamespace
    from unittest.mock import patch

    from simulate.services.harness_provider import HostedHarnessProvider

    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )
    # The advisory under test is the parallelism echo; source scanning and the
    # credential probe are upstream concerns with their own tests.
    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=(["vapi"], 1),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
    ):
        return HostedHarnessProvider().preflight(request)


def test_preflight_advisory_reflects_flag_and_no_stale_echo():
    payload = _payload(parallelism=4)
    with override_settings(
        HARNESS_PARALLELISM_ENABLED=False, ALK_DAYTONA_SNAPSHOT_DIGEST=""
    ):
        resp = _preflight(payload)
        assert resp.data["parallelism_enabled"] is False
        # No stale echo: the advertised effective is the clamped value, not 4.
        assert resp.data["effective_parallelism"] == 1
    with override_settings(
        HARNESS_PARALLELISM_ENABLED=True,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
        ALK_DAYTONA_SNAPSHOT_DIGEST="sha256:good",
        ALK_DAYTONA_DOCKERFILE="",
    ):
        resp = _preflight(payload)
        assert resp.data["parallelism_enabled"] is True
        assert resp.data["effective_parallelism"] == 4


@pytest.mark.django_db
def test_serialize_job_exposes_runtime_and_default_effective(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="runtime-block"
    )
    register_attempt(job.id, endpoint_base_url="https://platform.example")
    dto = serialize_job(job)
    assert dto["job"]["runtime"] == {"parallelism": 4, "cpu_units": 8}
    # No degrade event yet -> effective == requested.
    assert dto["parallelism"] == {
        "requested": 4,
        "admitted": 4,
        "effective": 4,
        "degrade_reasons": [],
    }


@pytest.mark.django_db
def test_slot_counts_use_current_attempt_beyond_recent_event_window(organization):
    job, _ = create_hosted_job(
        organization,
        _payload(parallelism=4, scenario_count=10),
        idempotency_key="queue-counts",
    )
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    provision_scenarios(
        first.attempt,
        {
            "operation": "provision",
            "name": "Queue counts",
            "personas": [
                {"scenario_key": f"scenario-{i}", "name": f"Caller {i}"}
                for i in range(1, 11)
            ],
        },
    )
    for sequence in range(1, 104):
        HostedHarnessEvent.no_workspace_objects.create(
            attempt=first.attempt,
            event_id=f"count-{sequence}",
            sequence=sequence,
            stage="running",
            event_type="scenario_started" if sequence <= 2 else "heartbeat",
            payload={"scenario_key": f"scenario-{sequence}"} if sequence <= 2 else {},
            digest="sha256:" + "a" * 64,
            emitted_at=datetime.now(UTC),
        )
    dto = serialize_job(job)
    assert len(dto["events"]) == 100
    assert dto["status"]["active_scenarios"] == 2
    assert dto["status"]["queued_scenarios"] == 8
    register_attempt(job.id, endpoint_base_url="https://platform.example")
    assert serialize_job(job)["status"]["active_scenarios"] == 0
    assert serialize_job(job)["status"]["queued_scenarios"] == 10


@pytest.mark.django_db
@pytest.mark.parametrize("terminal", [False, True])
def test_counts_ignore_malformed_and_unregistered_historical_events(
    organization, terminal
):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=2), idempotency_key="legacy-event-keys"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    provision_scenarios(
        capability.attempt,
        {
            "operation": "provision",
            "name": "Known keys",
            "personas": [
                {"scenario_key": "known", "name": "Caller"},
                {"scenario_key": "queued", "name": "Waiting caller"},
            ],
        },
    )
    for sequence, key in enumerate(
        [[], {}, None, False, 42, "", "unknown", "known", "known"], start=1
    ):
        HostedHarnessEvent.no_workspace_objects.create(
            attempt=capability.attempt,
            event_id=f"legacy-key-{sequence}",
            sequence=sequence,
            stage="running",
            event_type="scenario_started",
            payload={"scenario_key": key},
            digest="sha256:" + "a" * 64,
            emitted_at=datetime.now(UTC),
        )
    if terminal:
        job.state = HostedHarnessJob.State.COMPLETED
    status = serialize_job(job)["status"]
    assert status["active_scenarios"] == (0 if terminal else 1)
    assert status["queued_scenarios"] == (0 if terminal else job.scenario_count - 1)


@pytest.mark.django_db
@pytest.mark.parametrize("new_cycle", [False, True])
def test_slot_counts_distinguish_saved_reruns_from_infrastructure_retries(
    organization, new_cycle
):
    job, _ = create_hosted_job(
        organization,
        _payload(parallelism=2),
        idempotency_key=f"receipt-cycle-{new_cycle}",
    )
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    provision_scenarios(
        first.attempt,
        {
            "operation": "provision",
            "name": "Receipt cycle",
            "personas": [
                {"scenario_key": "scenario-1", "name": "First", "description": "First"},
                {
                    "scenario_key": "scenario-2",
                    "name": "Second",
                    "description": "Second",
                },
            ],
        },
    )
    registration = job.scenario_registrations.get(scenario_key="scenario-1")
    HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=first.attempt,
        scenario=registration,
        attempt_number=1,
        digest="sha256:" + "a" * 64,
        status="passed",
        body={"scenario_key": "scenario-1"},
    )
    if new_cycle:
        job.payload["metadata"]["attempt_cycle_start"] = 2
        job.save(update_fields=["payload"])
    second = register_attempt(job.id, endpoint_base_url="https://platform.example")
    HostedHarnessEvent.no_workspace_objects.create(
        attempt=second.attempt,
        event_id=f"cycle-start-{new_cycle}",
        sequence=1,
        stage="running",
        event_type="scenario_started",
        payload={"scenario_key": "scenario-1"},
        digest="sha256:" + "b" * 64,
        emitted_at=datetime.now(UTC),
    )
    status = serialize_job(job)["status"]
    assert status["active_scenarios"] == 1
    assert status["queued_scenarios"] == 1


@pytest.mark.django_db
def test_queued_rerun_ignores_previous_attempt_start_events(organization):
    job, _ = create_hosted_job(
        organization, _payload(parallelism=2), idempotency_key="queued-rerun-counts"
    )
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    for sequence in (1, 2):
        HostedHarnessEvent.no_workspace_objects.create(
            attempt=first.attempt,
            event_id=f"old-start-{sequence}",
            sequence=sequence,
            stage="running",
            event_type="scenario_started",
            payload={"scenario_key": f"scenario-{sequence}"},
            digest="sha256:" + "a" * 64,
            emitted_at=datetime.now(UTC),
        )
    job.payload["metadata"]["attempt_cycle_start"] = 2
    job.state = "queued"
    job.save(update_fields=["payload", "state"])
    status = serialize_job(job)["status"]
    assert status["active_scenarios"] == 0
    assert status["queued_scenarios"] == 2


@pytest.mark.parametrize(
    "metadata",
    [
        {"attempt_cycle_start": "custom-label"},
        {"attempt_cycle_start": 100},
        {"parallelism_clamped": True},
        {"parallelism_clamped": {"admitted": "invalid"}},
        {"parallelism_warnings": True},
    ],
)
def test_create_rejects_reserved_execution_metadata(metadata):
    serializer = HarnessJobCreateSerializer(data=_payload(metadata=metadata))
    assert not serializer.is_valid()
    assert "metadata" in serializer.errors


@pytest.mark.django_db
@pytest.mark.parametrize(
    "metadata",
    [
        {"attempt_cycle_start": "custom-label"},
        {"attempt_cycle_start": []},
        {"parallelism_clamped": True},
        {"parallelism_clamped": {"admitted": "invalid"}},
        {"parallelism_clamped": {"admitted": -1}},
    ],
)
def test_read_tolerates_legacy_malformed_execution_metadata(organization, metadata):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="legacy-execution-metadata"
    )
    job.payload["metadata"] = metadata
    job.save(update_fields=["payload"])
    dto = serialize_job(job)
    assert dto["parallelism"]["admitted"] == 1
    assert dto["status"]["active_scenarios"] == 0
    assert dto["status"]["queued_scenarios"] == job.scenario_count


def test_preflight_keeps_parallel_input_available_when_larger_profile_is_qualified(
    settings,
):
    from simulate.tests.test_harness_capacity import profile

    small = profile("sequential", 1)
    large = {**profile("parallel", 4), "snapshot_digest": "sha256:" + "b" * 64}
    settings.HARNESS_RESOURCE_PROFILES = [small, large]
    settings.HARNESS_PARALLELISM_ENABLED = True
    settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = [large["snapshot_digest"]]
    settings.ALK_DAYTONA_DOCKERFILE = ""
    response = _preflight(_payload(parallelism=1, scenario_count=10))
    assert response.status_code == 200
    assert response.data["effective_parallelism"] == 1
    assert response.data["parallelism_enabled"] is True
    response = _preflight(_payload(parallelism=4, scenario_count=10))
    assert response.data["effective_parallelism"] == 4


@pytest.mark.django_db
def test_a_run_s_trials_are_counted_by_their_execution_keys(organization):
    from simulate.models import HostedHarnessExecution, HostedHarnessScenario

    job, _ = create_hosted_job(
        organization,
        _payload(parallelism=4, scenario_count=2),
        idempotency_key="execution-counts",
    )
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    provision_scenarios(
        first.attempt,
        {
            "operation": "provision",
            "name": "Execution counts",
            "personas": [
                {"scenario_key": f"scenario-{i}", "name": f"Caller {i}"}
                for i in range(1, 3)
            ],
        },
    )
    first.attempt.job.refresh_from_db()
    begin_scenarios(
        first.attempt,
        {
            "operation": "begin",
            "run_test_id": str(first.attempt.job.run_test_id),
            "scenario_keys": ["scenario-1", "scenario-2"],
        },
    )
    # Each trial runs as an execution with its own hashed key, which its events and receipt name, and its call hangs
    # off the execution, not the authored scenario.
    for index, registration in enumerate(
        HostedHarnessScenario.no_workspace_objects.filter(job=job).order_by(
            "scenario_key"
        )
    ):
        call = registration.call_execution
        HostedHarnessScenario.no_workspace_objects.filter(id=registration.id).update(
            call_execution=None
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=registration,
            execution_key=f"9f2c{index}e1a",
            trial_index=0,
            call_execution=call,
        )
        HostedHarnessEvent.no_workspace_objects.create(
            attempt=first.attempt,
            event_id=f"started-{index}",
            sequence=index + 1,
            stage="running",
            event_type="scenario_started",
            payload={"scenario_key": f"9f2c{index}e1a"},
            digest="sha256:" + "a" * 64,
            emitted_at=datetime.now(UTC),
        )

    assert serialize_job(job)["status"]["active_scenarios"] == 2


# ── Alert when a run that asked for W>1 is held to one world (TH-14737) ───────


def _attempt_alerts(capture, job_id, snapshot_digest=None):
    # The alert is sent once the attempt commits, so the on-commit callbacks are run here.
    with capture_logs() as logs, capture(execute=True):
        register_attempt(
            job_id,
            endpoint_base_url="https://platform.example",
            snapshot_digest=snapshot_digest,
        )
    return [e for e in logs if e["event"] == "harness_parallelism_clamped"]


def _clamp_logs(capture, organization, key, payload, snapshot_digest=None):
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    return job, _attempt_alerts(capture, job.id, snapshot_digest)


def _two_cpu_payload():
    payload = _payload(parallelism=4)
    payload["runtime"] = {**payload["runtime"], "cpu_units": 2}
    return payload


@pytest.mark.parametrize(
    ("flag", "digests", "max_slots", "digest", "payload", "reason"),
    [
        (False, ["sha256:good"], 8, "sha256:good", None, "flag_off"),
        (True, ["sha256:good"], 8, "sha256:other", None, "image_not_certified"),
        (True, ["sha256:good"], 1, "sha256:good", None, "slot_limit"),
        (True, ["sha256:good"], 8, "sha256:good", "two_cpu", "sandbox_capacity"),
    ],
)
@pytest.mark.django_db
def test_width_one_clamp_alerts_once_with_its_reason(
    organization,
    django_capture_on_commit_callbacks,
    flag,
    digests,
    max_slots,
    digest,
    payload,
    reason,
):
    with override_settings(
        HARNESS_PARALLELISM_ENABLED=flag,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=digests,
        HARNESS_MAX_WORLD_SLOTS=max_slots,
        HARNESS_RESOURCE_PROFILES=[],
        ALK_DAYTONA_DOCKERFILE="",
    ):
        body = _two_cpu_payload() if payload == "two_cpu" else _payload(parallelism=4)
        job, alerts = _clamp_logs(
            django_capture_on_commit_callbacks,
            organization,
            f"alert-{reason}",
            body,
            digest,
        )
        assert len(alerts) == 1
        # Error level: the deployed Sentry integration turns ERROR records into
        # issues and keeps WARNING records as breadcrumbs only.
        assert alerts[0]["log_level"] == "error"
        assert alerts[0]["job_id"] == str(job.id)
        assert alerts[0]["requested"] == 4
        assert alerts[0]["admitted"] == 1
        assert alerts[0]["reason"] == reason
        # A retry that keeps the same clamp does not alert again.
        assert _attempt_alerts(django_capture_on_commit_callbacks, job.id, digest) == []


@override_settings(
    HARNESS_PARALLELISM_ENABLED=False,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_width_one_request_does_not_alert(
    organization, django_capture_on_commit_callbacks
):
    _, alerts = _clamp_logs(
        django_capture_on_commit_callbacks,
        organization,
        "alert-w1",
        _payload(parallelism=1),
    )
    assert alerts == []


@override_settings(
    HARNESS_PARALLELISM_ENABLED=False,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_one_scenario_suite_does_not_alert(
    organization, django_capture_on_commit_callbacks
):
    _, alerts = _clamp_logs(
        django_capture_on_commit_callbacks,
        organization,
        "alert-one",
        _payload(parallelism=4, scenario_count=1),
    )
    assert alerts == []


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_admitted_above_one_does_not_alert(
    organization, django_capture_on_commit_callbacks
):
    _, alerts = _clamp_logs(
        django_capture_on_commit_callbacks,
        organization,
        "alert-admit",
        _payload(parallelism=4),
        "sha256:good",
    )
    assert alerts == []


_UNCERTIFIED_PROFILE = {
    "name": "p4",
    "connectors": ["vapi"],
    "cpu_units": 4,
    "memory_mb": 8192,
    "disk_gb": 10,
    "max_parallelism": 4,
    "snapshot_name": "snap",
    "snapshot_digest": "sha256:uncertified",
}


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
    HARNESS_RESOURCE_PROFILES=[_UNCERTIFIED_PROFILE],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_uncertified_profile_alerts_as_image_not_certified(
    organization, django_capture_on_commit_callbacks
):
    # The registered image is certified, but the sandbox profile the run is sized on
    # is not, so configured_capacity holds it to one world and says why.
    _, alerts = _clamp_logs(
        django_capture_on_commit_callbacks,
        organization,
        "alert-profile",
        _payload(parallelism=4),
        "sha256:good",
    )
    assert [a["reason"] for a in alerts] == ["image_not_certified"]


@pytest.mark.parametrize(("flag", "alerts_expected"), [(False, 1), (True, 0)])
@pytest.mark.django_db
def test_two_scenarios_asking_for_four_alert_only_when_held_to_one(
    organization, django_capture_on_commit_callbacks, flag, alerts_expected
):
    with override_settings(
        HARNESS_PARALLELISM_ENABLED=flag,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:good"],
        HARNESS_RESOURCE_PROFILES=[],
        ALK_DAYTONA_DOCKERFILE="",
    ):
        job, alerts = _clamp_logs(
            django_capture_on_commit_callbacks,
            organization,
            f"alert-two-{flag}",
            _payload(parallelism=4, scenario_count=2),
            "sha256:good",
        )
    job.refresh_from_db()
    assert job.payload["metadata"]["parallelism_clamped"]["admitted"] == (
        2 if flag else 1
    )
    assert len(alerts) == alerts_expected


@override_settings(
    HARNESS_PARALLELISM_ENABLED=False,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
    HARNESS_RESOURCE_PROFILES=[],
    ALK_DAYTONA_SNAPSHOT_DIGEST="",
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_a_clamp_recorded_at_submit_still_alerts_on_the_first_attempt(
    organization, django_capture_on_commit_callbacks
):
    # The serializer's belt stores the same marker admission writes, so the marker is
    # not new at the first attempt; the first attempt alerts anyway.
    serializer = HarnessJobCreateSerializer(data=_create_data(parallelism=4))
    assert serializer.is_valid(), serializer.errors
    payload = serializer.validated_data
    assert payload["metadata"]["parallelism_clamped"] == {"requested": 4, "admitted": 1}
    job, _ = create_hosted_job(organization, payload, idempotency_key="alert-belt")

    alerts = _attempt_alerts(django_capture_on_commit_callbacks, job.id)

    assert [(a["reason"], a["requested"], a["admitted"]) for a in alerts] == [
        ("flag_off", 4, 1)
    ]
    assert _attempt_alerts(django_capture_on_commit_callbacks, job.id) == []


@override_settings(
    HARNESS_PARALLELISM_ENABLED=False,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
    HARNESS_RESOURCE_PROFILES=[],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_a_run_that_inherits_its_environment_s_clamp_marker_alerts(
    organization, django_capture_on_commit_callbacks
):
    # A run copies its environment's metadata, marker included, before its first attempt.
    payload = _payload(parallelism=4)
    payload["metadata"] = {"parallelism_clamped": {"requested": 4, "admitted": 1}}
    _, alerts = _clamp_logs(
        django_capture_on_commit_callbacks, organization, "alert-inherited", payload
    )
    assert [a["reason"] for a in alerts] == ["flag_off"]


@override_settings(
    HARNESS_PARALLELISM_ENABLED=False,
    HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
    HARNESS_RESOURCE_PROFILES=[],
    ALK_DAYTONA_DOCKERFILE="",
)
@pytest.mark.django_db
def test_an_attempt_refused_after_the_clamp_does_not_alert(
    organization, django_capture_on_commit_callbacks, monkeypatch
):
    from simulate.services import hosted_harness

    def refuse(job, admitted):
        raise HostedHarnessError("run_too_large", "the run no longer fits")

    monkeypatch.setattr(hosted_harness, "_rebudget_for_admitted", refuse)
    job, _ = create_hosted_job(
        organization, _payload(parallelism=4), idempotency_key="alert-refused"
    )
    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(HostedHarnessError):
            register_attempt(job.id, endpoint_base_url="https://platform.example")
    assert not [e for e in logs if e["event"] == "harness_parallelism_clamped"]
    job.refresh_from_db()
    assert "parallelism_clamped" not in (job.payload.get("metadata") or {})
