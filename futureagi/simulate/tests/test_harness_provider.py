from __future__ import annotations

import io
import json
import logging
import tarfile
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import override_settings
from django.utils import timezone
from minio.error import S3Error
from rest_framework.response import Response
from rest_framework.test import APIClient
from urllib3.exceptions import MaxRetryError

from simulate.models import (
    AgentScan,
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
)
from simulate.models.run_test import RunTest
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from simulate.serializers.harness_job import (
    HarnessJobCreateSerializer,
    HarnessPreflightSerializer,
)
from simulate.services import harness_agent_versions, harness_provider
from simulate.services.harness_credentials import agent_version_secret_ref
from simulate.services.harness_provider import (
    HostedHarnessProvider,
    SandboxHarnessProvider,
    _validate_known_hosted_egress,
    _validate_required_credential_files,
    get_harness_provider,
)
from simulate.services.harness_usage import _billable_records
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    create_selected_harness_run,
    max_executions_per_run,
    provision_scenarios,
    record_cleanup,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_event_batch,
    ingest_result_receipt,
)
from tfc.settings.hosted_lifetimes import resolve_hosted_lifetimes
from tfc.utils.private_storage import PrivateStorageConfigurationError

_LIVEKIT_REFS = {
    "LIVEKIT_URL": {
        "key": "harness-livekit_url",
        "manager": "platform-vault",
        "purpose": "target_provider",
        "version": "1",
    },
    "LIVEKIT_API_KEY": {
        "key": "harness-livekit_api_key",
        "manager": "platform-vault",
        "purpose": "target_provider",
        "version": "1",
    },
    "LIVEKIT_API_SECRET": {
        "key": "harness-livekit_api_secret",
        "manager": "platform-vault",
        "purpose": "target_provider",
        "version": "1",
    },
}


def _v1_payload(**overrides):
    payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "visibility": "public",
        },
        "agent": {
            "connector": "auto",
            "config": {},
            "secret_refs": _LIVEKIT_REFS,
        },
        "scenario_count": 10,
        "seed": 42,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 4,
            "memory_mb": 8192,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["api.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }
    payload.update(overrides)
    return payload


def test_default_provider_is_hosted():
    assert isinstance(get_harness_provider(), HostedHarnessProvider)


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="hosted")
def test_hosted_job_detail_returns_not_found_for_template_id(auth_client):
    response = auth_client.get("/simulate/api/harness-jobs/env-voice-support/")

    assert response.status_code == 404
    assert response.json()["detail"] == "Hosted harness job not found"


def test_e2b_health_exposes_relayed_public_ingress(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.E2B_API_KEY = "configured"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600

    assert HostedHarnessProvider().health() == {
        "configured": True,
        "provider": "e2b",
        "sandbox_provider": "e2b",
        "public_ingress": True,
    }


def test_boxd_health_says_public_callbacks_are_unsupported(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"
    settings.BOXD_API_KEY = "configured"
    settings.ALK_BOXD_SNAPSHOT = "alk-hosted"
    settings.ALK_BOXD_SNAPSHOT_DIGEST = "sha256:" + "ab" * 32

    assert HostedHarnessProvider().health() == {
        "configured": True,
        "provider": "boxd",
        "sandbox_provider": "boxd",
        "public_ingress": False,
        "public_ingress_detail": "public callbacks are not supported on boxd sandboxes",
    }


def test_daytona_health_preserves_public_provider_name(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = "configured"
    settings.ALK_DAYTONA_DOCKERFILE = ""
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_SNAPSHOT_DIGEST = "sha256:digest"

    assert HostedHarnessProvider().health() == {
        "configured": True,
        "provider": "daytona",
        "sandbox_provider": "daytona",
        "public_ingress": True,
    }


def test_hosted_job_scenario_count_is_bounded_at_the_admission_ceiling():
    accepted = HarnessJobCreateSerializer(data=_v1_payload(scenario_count=200))
    assert accepted.is_valid(), accepted.errors
    assert accepted.validated_data["runtime"]["max_duration_seconds"] == 72_000
    assert HarnessJobCreateSerializer(data=_v1_payload(scenario_count=1000)).is_valid()

    rejected = HarnessJobCreateSerializer(data=_v1_payload(scenario_count=1001))
    assert not rejected.is_valid()
    assert "scenario_count" in rejected.errors


def test_large_hosted_job_gets_a_per_scenario_runtime_budget():
    serializer = HarnessJobCreateSerializer(data=_v1_payload(scenario_count=50))

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["runtime"]["max_duration_seconds"] == 18_000


def test_small_hosted_job_preserves_the_requested_runtime_budget():
    serializer = HarnessJobCreateSerializer(data=_v1_payload(scenario_count=10))

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["runtime"]["max_duration_seconds"] == 600


@pytest.mark.django_db
def test_authoring_cannot_be_ready_without_registered_durable_snapshot(user, workspace):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="missing-authoring-snapshot",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    attempt.terminal_stage = "completed"
    attempt.save(update_fields=["terminal_stage", "updated_at"])

    result = record_cleanup(attempt.id, provider_ref="", verified_absent=True)

    assert result.state == HostedHarnessJob.State.FAILED
    assert result.failure["code"] == "authoring_snapshot_missing"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "saved_budget,effective_budget",
    [
        (1_073_741_824, 10_737_418_240),
        (21_474_836_480, 21_474_836_480),
    ],
)
def test_selected_run_creates_independent_scenario_trials_and_preserves_history(
    user, workspace, auth_client, saved_budget, effective_budget
):
    environment_payload = _v1_payload(scenario_count=2)
    environment_payload["artifacts"]["max_artifact_bytes"] = saved_budget
    with override_settings(HARNESS_MAX_ARTIFACT_BYTES=0):
        environment, _ = create_hosted_job(
            user.organization,
            environment_payload,
            idempotency_key="authored-environment",
            workspace=workspace,
        )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Selected Run suite",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "scenario-a",
                    "name": "A",
                    "role": "customer",
                    "situation": "First situation",
                    "outcome": "First outcome",
                    "persona": {"name": "A"},
                },
                {
                    "scenario_key": "scenario-b",
                    "name": "B",
                    "role": "customer",
                    "situation": "Second situation",
                    "outcome": "Second outcome",
                    "persona": {"name": "B"},
                },
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    metadata = dict(payload.get("metadata") or {})
    metadata["authoring_object_key"] = "harness/environments/authored.tar.gz"
    payload["metadata"] = metadata
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    assert environment.test_execution_id is None
    assert environment.run_test.executions.filter(deleted=False).count() == 0

    with override_settings(HARNESS_MAX_ARTIFACT_BYTES=10_737_418_240):
        first, created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a", "scenario-b"],
            trials=3,
            idempotency_key="submission-one",
        )
        same, duplicate_created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a", "scenario-b"],
            trials=3,
            idempotency_key="submission-one",
        )
        second, second_created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="submission-two",
        )

    assert created is True
    assert duplicate_created is False
    assert same.id == first.id
    assert second_created is True
    assert second.id != first.id
    assert first.environment_id == environment.id
    assert first.max_artifact_bytes == effective_budget
    assert first.payload["artifacts"]["max_artifact_bytes"] == effective_budget
    environment.refresh_from_db()
    assert environment.max_artifact_bytes == saved_budget
    assert environment.payload["artifacts"]["max_artifact_bytes"] == saved_budget
    assert first.test_execution.trials == 3
    assert first.test_execution.total_calls == 6
    assert first.payload["runtime"]["max_duration_seconds"] >= 6 * 360
    assert (
        CallExecution.no_workspace_objects.filter(
            test_execution=first.test_execution
        ).count()
        == 6
    )
    allocations = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=first).order_by(
            "source_scenario__scenario_key", "trial_index"
        )
    )
    assert [
        (allocation.source_scenario.scenario_key, allocation.trial_index)
        for allocation in allocations
    ] == [
        ("scenario-a", 1),
        ("scenario-a", 2),
        ("scenario-a", 3),
        ("scenario-b", 1),
        ("scenario-b", 2),
        ("scenario-b", 3),
    ]
    assert len({allocation.execution_key for allocation in allocations}) == 6
    for group in (allocations[:3], allocations[3:]):
        assert len({allocation.call_execution.row_id for allocation in group}) == 1
        assert (
            len(
                {
                    allocation.call_execution.call_metadata["system_prompt"]
                    for allocation in group
                }
            )
            == 1
        )
        assert (
            len(
                {
                    json.dumps(
                        allocation.call_execution.call_metadata["row_data"],
                        sort_keys=True,
                    )
                    for allocation in group
                }
            )
            == 1
        )
    assert first.test_execution.calls.filter(deleted=False).count() == 6
    assert second.test_execution.calls.filter(deleted=False).count() == 1
    client = auth_client
    detail = client.get(
        f"/simulate/api/harness-environments/{environment.id}/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert detail.status_code == 200, detail.content
    assert [scenario["scenario_key"] for scenario in detail.json()["scenarios"]] == [
        "scenario-a",
        "scenario-b",
    ]
    assert detail.json()["overview"]["runs_count"] == 2
    latest_run = (
        environment.simulation_runs.filter(deleted=False)
        .order_by("-created_at", "-id")
        .first()
    )
    assert detail.json()["overview"]["run"]["test_execution_id"] == str(
        latest_run.test_execution_id
    )
    assert detail.json()["overview"]["run"]["simulation_url"].endswith(
        f"/runs/{environment.run_test_id}/{latest_run.test_execution_id}"
    )
    listing = client.get(
        "/simulate/api/harness-environments/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert listing.status_code == 200, listing.content
    assert listing.json()["results"][0]["id"] == str(environment.id)
    assert listing.json()["count"] == 1
    with (
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        start.side_effect = RuntimeError("scheduler unavailable")
        failed_dispatch = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-b"], "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY="submission-three",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert failed_dispatch.status_code == 503
        assert failed_dispatch.json()["code"] == "run_not_created"
        assert not environment.simulation_runs.filter(scenario_count=2).exists()

        start.side_effect = None
        response = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-b"], "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY="submission-three",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert response.status_code == 202, response.content
        assert response.json()["scenario_count"] == 1
        assert response.json()["trials"] == 2
        assert response.json()["total_calls"] == 2
        assert start.call_count == 2
        child = environment.simulation_runs.get(scenario_count=2)
        assert start.call_args_list[1].args[0] == str(child.id)
        assert start.call_args_list[1].args[0] != start.call_args_list[0].args[0]
        child.refresh_from_db()
        child.test_execution.refresh_from_db()
        assert child.state == HostedHarnessJob.State.QUEUED
        assert (
            child.test_execution.status
            == SimulationTestExecution.ExecutionStatus.PENDING
        )

        duplicate = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-b"], "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY="submission-three",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert duplicate.status_code == 202
        assert duplicate.json()["job_id"] == response.json()["job_id"]
        assert (
            duplicate.json()["test_execution_id"]
            == response.json()["test_execution_id"]
        )
        assert start.call_count == 2
    for payload in (
        {"scenario_ids": [], "trials": 1},
        {"scenario_ids": ["not-from-this-environment"], "trials": 1},
        {"scenario_ids": ["scenario-a"], "trials": 0},
    ):
        invalid = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=str(uuid4()),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert invalid.status_code == 400
    assert environment.simulation_runs.count() == 3

    run_attempt = register_attempt(
        first.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    event_payload = {
        "scenario_key": allocations[0].execution_key,
        "world_index": 0,
        "scenario_attempt": 1,
    }
    event = {
        "event_id": str(uuid4()),
        "job_id": str(first.id),
        "attempt_id": str(run_attempt.id),
        "attempt_number": run_attempt.attempt_number,
        "sequence": 1,
        "stage": "running",
        "type": "scenario_started",
        "payload": event_payload,
        "digest": canonical_digest(event_payload),
        "emitted_at": datetime.now(UTC),
    }
    assert ingest_event_batch(run_attempt, [event])["rejected"] == []
    allocations[0].call_execution.refresh_from_db()
    assert allocations[0].call_execution.status == CallExecution.CallStatus.ONGOING
    allocations[1].call_execution.refresh_from_db()
    assert allocations[1].call_execution.status == CallExecution.CallStatus.PENDING
    for allocation in allocations[:2]:
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(first.id),
            "attempt_id": str(run_attempt.id),
            "attempt_number": run_attempt.attempt_number,
            "scenario_key": allocation.execution_key,
            "scenario_id": str(allocation.source_scenario.scenario_id),
            "scenario_attempt": 1,
            "world_index": None,
            "status": "skipped",
            "sub_goals": [],
            "evaluations": [],
            "call": None,
            "failure": None,
        }
        body["digest"] = canonical_digest(body)
        ingest_result_receipt(run_attempt, body)

    assert (
        HostedHarnessReceipt.no_workspace_objects.filter(
            job=first, execution__isnull=False
        ).count()
        == 2
    )
    history = client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert history.status_code == 200, history.content
    first_run = next(
        row
        for row in history.json()["results"]
        if row["id"] == str(first.test_execution_id)
    )
    assert first_run["outcome_passed"] == 0
    assert first_run["outcome_failed"] == 0
    assert first_run["outcome_skipped"] == 2
    receipts = list(
        HostedHarnessReceipt.no_workspace_objects.filter(job=first).order_by(
            "execution__trial_index"
        )
    )
    for receipt in receipts:
        receipt.status = "passed"
        receipt.body = {"call": {"duration_ms": 1000}}
        receipt.save(update_fields=["status", "body"])
    report = {
        "records": [
            {
                "id": str(uuid4()),
                "action": "text_call",
                "scenario_key": allocation.execution_key,
                "amount": 1,
                "funding": "platform",
                "occurred_at": datetime.now(UTC).isoformat(),
            }
            for allocation in allocations[:2]
        ]
    }
    assert len(list(_billable_records(run_attempt, report))) == 2


def test_customer_cannot_submit_platform_simulator_secret_purpose():
    payload = _v1_payload()
    payload["agent"]["secret_refs"] = {
        "DEEPGRAM_API_KEY": {
            "manager": "platform-vault",
            "key": "DEEPGRAM_API_KEY",
            "purpose": "simulator_provider",
        }
    }

    serializer = HarnessJobCreateSerializer(data=payload)

    assert not serializer.is_valid()
    assert "target_provider" in str(serializer.errors)


def test_customer_cannot_submit_platform_config_secret_manager():
    payload = _v1_payload()
    payload["agent"]["secret_refs"] = {
        "DEEPGRAM_API_KEY": {
            "manager": "platform-config",
            "key": "DEEPGRAM_API_KEY",
            "purpose": "target_provider",
        }
    }

    serializer = HarnessJobCreateSerializer(data=payload)

    assert not serializer.is_valid()
    assert "platform-vault" in str(serializer.errors)


def test_customer_cannot_use_reserved_simulator_alias_for_agent_secret():
    payload = _v1_payload()
    payload["agent"]["secret_refs"] = {
        "SIMULATOR_DEEPGRAM_API_KEY": {
            "manager": "platform-vault",
            "key": "customer-secret",
            "purpose": "target_provider",
        }
    }

    serializer = HarnessJobCreateSerializer(data=payload)

    assert not serializer.is_valid()
    assert "reserved" in str(serializer.errors)


def test_known_daytona_egress_rejects_overflow_without_vault_resolution(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = [
        f"base-{index}.example.com" for index in range(19)
    ]
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    with pytest.raises(
        HostedHarnessError, match="selected sandbox provider supports at most 20"
    ):
        _validate_known_hosted_egress(_v1_payload(), "https://harness.example.test/")


def test_daytona_preflight_ignores_webrtc_cidrs_and_keeps_domain_policy(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.ALK_HOSTED_WEBRTC_EGRESS_CIDRS = [
        f"143.223.{index}.0/24" for index in range(11)
    ]
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    _validate_known_hosted_egress(_v1_payload(), "https://harness.example.test/")


def test_e2b_egress_is_not_subject_to_daytona_domain_cap(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = [
        f"base-{index}.example.com" for index in range(25)
    ]
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    _validate_known_hosted_egress(_v1_payload(), "https://harness.example.test/")


def test_e2b_preflight_rejects_resources_larger_than_template(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 2
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 4096
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    with pytest.raises(HostedHarnessError, match="requires 4 vCPU"):
        _validate_known_hosted_egress(_v1_payload(), "https://harness.example.test/")


def test_e2b_serializer_uses_fixed_template_resources_and_lifetime(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 2
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 4096
    settings.ALK_E2B_TEMPLATE_DISK_GB = 12
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    settings.ALK_HOSTED_AUTHORING_TIMEOUT = 900
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 3600

    payload = _v1_payload()
    payload["runtime"].update(
        cpu_units=4,
        memory_mb=8192,
        max_duration_seconds=3600,
    )
    serializer = HarnessPreflightSerializer(data=payload)

    assert serializer.is_valid(), serializer.errors
    runtime = serializer.validated_data["runtime"]
    assert runtime["cpu_units"] == 2
    assert runtime["memory_mb"] == 4096
    assert runtime["max_duration_seconds"] == 2880
    _validate_known_hosted_egress(
        serializer.validated_data, "https://harness.example.test/"
    )


def test_e2b_serializer_rejects_impossible_configured_lifetime(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    settings.ALK_HOSTED_AUTHORING_TIMEOUT = 900
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200

    serializer = HarnessPreflightSerializer(data=_v1_payload())

    assert not serializer.is_valid()
    assert "configured sandbox lifetime exceeds" in str(serializer.errors)


def _apply_hosted_lifetimes(settings, environ):
    lifetimes = resolve_hosted_lifetimes(environ)
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = (
        lifetimes.authoring_max_duration_seconds
    )
    settings.ALK_HOSTED_AUTHORING_TIMEOUT = lifetimes.authoring_timeout_seconds
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = lifetimes.sandbox_ttl_seconds
    return lifetimes


def test_e2b_default_lifetimes_fit_one_hour_provider_limit(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    lifetimes = _apply_hosted_lifetimes(settings, {"ALK_E2B_MAX_TTL_SECONDS": "3600"})

    assert lifetimes.authoring_max_duration_seconds == 1650
    assert lifetimes.authoring_timeout_seconds == 1950
    assert lifetimes.sandbox_ttl_seconds == 3600
    assert lifetimes.authoring_timeout_seconds <= 3600
    assert lifetimes.sandbox_ttl_seconds <= 3600
    assert (
        lifetimes.authoring_timeout_seconds
        == lifetimes.authoring_max_duration_seconds + 300
    )
    serializer = HarnessPreflightSerializer(data=_v1_payload())

    assert serializer.is_valid(), serializer.errors


def test_e2b_explicit_lifetime_above_provider_limit_is_kept_and_refused(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    lifetimes = _apply_hosted_lifetimes(
        settings,
        {
            "ALK_E2B_MAX_TTL_SECONDS": "3600",
            "ALK_HOSTED_SANDBOX_TTL_SECONDS": "7200",
        },
    )

    assert lifetimes.sandbox_ttl_seconds == 7200
    serializer = HarnessPreflightSerializer(data=_v1_payload())

    assert not serializer.is_valid()
    assert "configured sandbox lifetime exceeds" in str(serializer.errors)


def test_hosted_lifetimes_without_provider_limit_are_unchanged():
    for environ in ({}, {"ALK_E2B_MAX_TTL_SECONDS": "0"}):
        lifetimes = resolve_hosted_lifetimes(environ)

        assert lifetimes.authoring_max_duration_seconds == 10800
        assert lifetimes.authoring_timeout_seconds == 11100
        assert lifetimes.sandbox_ttl_seconds == 7200


def test_hosted_lifetimes_keep_explicit_values_under_a_limit():
    lifetimes = resolve_hosted_lifetimes(
        {
            "ALK_E2B_MAX_TTL_SECONDS": "3600",
            "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS": "3600",
            "ALK_HOSTED_AUTHORING_TIMEOUT": "",
            "ALK_HOSTED_SANDBOX_TTL_SECONDS": "",
        }
    )

    assert lifetimes.authoring_max_duration_seconds == 3600
    assert lifetimes.authoring_timeout_seconds == 3900
    assert lifetimes.sandbox_ttl_seconds == 3600


def test_daytona_preflight_rejects_known_egress_overflow(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = [
        f"base-{index}.example.com" for index in range(19)
    ]
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    request = SimpleNamespace(
        validated_data=_v1_payload(),
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 400
    assert response.data["error"] == "egress_domain_limit_exceeded"


@pytest.mark.parametrize(
    ("sites", "code"),
    [
        ([], "browser_sites_required"),
        (["https://shop.example.com"], "browser_sites_invalid"),
        (None, "browser_sites_invalid"),
    ],
)
def test_preflight_refuses_a_wrong_site_list(settings, sites, code):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["browser"] = {"allowed_sites": sites}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 400
    assert response.data["error"] == code


def test_the_sites_count_against_the_sandbox_list_at_preflight(settings):
    from simulate.services.harness_provider import _validate_known_hosted_egress
    from simulate.services.hosted_harness_gateway import (
        _known_simulator_egress_inputs,
        _resolved_egress_domains,
    )

    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    baseline = len(
        _resolved_egress_domains(
            payload,
            {},
            _known_simulator_egress_inputs(),
            "harness.example.test",
            browser_sites=[],
        )
    )
    # A list exactly at the provider's limit of 20 without the browser.
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = [
        f"base-{index}.example.com" for index in range(20 - baseline)
    ]
    _validate_known_hosted_egress(payload, "https://harness.example.test")

    payload["browser"] = {"allowed_sites": ["shop.example.com"]}
    with pytest.raises(HostedHarnessError) as caught:
        _validate_known_hosted_egress(payload, "https://harness.example.test")
    assert caught.value.code == "egress_domain_limit_exceeded"


def test_daytona_preflight_requires_only_the_provider_the_source_uses(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    def _status_by_name(response):
        return {
            item["environment_name"]: item["status"]
            for item in response.data["credentials"]["requirements"]
        }

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(["livekit"], 12),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is False
    assert response.data["verdict"] == "warn"
    assert any(w["code"] == "missing_env_values" for w in response.data["warnings"])
    assert response.data["credentials"]["detected_connectors"] == ["livekit"]
    assert response.data["credentials"]["scanned_files"] == 12
    statuses = _status_by_name(response)
    assert statuses["LIVEKIT_URL"] == "missing"
    assert statuses["VAPI_API_KEY"] == "optional"
    assert statuses["RETELL_API_KEY"] == "optional"
    # One family is not a choice; the picker only appears for an ambiguous scan.
    assert response.data["credentials"]["credential_choices"] == []

    payload["agent"]["secret_refs"] = _LIVEKIT_REFS
    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(["livekit"], 12),
    ):
        ready = HostedHarnessProvider().preflight(request)
    assert ready.data["ready_to_submit"] is True
    assert _status_by_name(ready)["LIVEKIT_URL"] == "configured"


def test_daytona_preflight_leaves_credentials_optional_when_source_is_unclassified(
    settings,
):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=([], 3),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.data["ready_to_submit"] is True
    assert {
        item["status"] for item in response.data["credentials"]["requirements"]
    } == {"optional"}
    assert response.data["credentials"]["credential_choices"] == []

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(["livekit", "retell"], 3),
    ):
        ambiguous = HostedHarnessProvider().preflight(request)
    assert ambiguous.data["ready_to_submit"] is False
    assert ambiguous.data["verdict"] == "warn"
    choice = ambiguous.data["credentials"]["credential_choices"][0]
    assert choice["satisfied"] is False
    assert choice["options"] == [
        ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"],
        ["RETELL_API_KEY"],
    ]
    ambiguous_creds = next(
        item for item in ambiguous.data["checks"] if item["id"] == "credentials_present"
    )
    assert ambiguous_creds["status"] == "warn"
    assert (
        ambiguous_creds["detail"]
        == "Provide one of LIVEKIT_URL + LIVEKIT_API_KEY + LIVEKIT_API_SECRET or RETELL_API_KEY"
    )
    assert (
        ambiguous_creds["fix"]
        == "Add one of LIVEKIT_URL + LIVEKIT_API_KEY + LIVEKIT_API_SECRET or RETELL_API_KEY under target credentials"
    )


def test_daytona_preflight_requires_detected_vertex_credential_file(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is False
    requirement = next(
        item
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] == "GOOGLE_APPLICATION_CREDENTIALS_JSON"
    )
    assert requirement == {
        "id": "credential-file:GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "environment_name": "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "provider": "Google Vertex AI",
        "purpose": "Agent service-account credential file",
        "kind": "file",
        "required": True,
        "status": "missing",
    }

    payload["agent"]["secret_refs"] = {
        "GOOGLE_APPLICATION_CREDENTIALS_JSON": {
            "manager": "platform-vault",
            "key": "uploaded-google-adc",
            "version": "1",
            "purpose": "target_provider",
        }
    }
    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
    ):
        ready = HostedHarnessProvider().preflight(request)

    assert ready.data["ready_to_submit"] is True


def test_daytona_launch_guard_rejects_missing_detected_vertex_file():
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _validate_required_credential_files(SimpleNamespace(), payload)

    assert exc_info.value.code == "credential_file_required"
    assert exc_info.value.status_code == 422
    assert "upload GOOGLE_APPLICATION_CREDENTIALS JSON" in str(exc_info.value)


@pytest.mark.parametrize("off_value", ["false", "0", "no", " FALSE "])
def test_launch_guard_waives_vertex_file_when_vertex_is_off(off_value):
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
    ):
        analysis = _validate_required_credential_files(
            SimpleNamespace(),
            payload,
            values={"GOOGLE_GENAI_USE_VERTEXAI": off_value},
        )

    assert analysis == ([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7)


@pytest.mark.parametrize("off_value", ["false", "0", "no", " FALSE "])
def test_launch_guard_does_not_waive_vertex_file_from_source_environment_values(
    off_value,
):
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["source"]["environment_values"] = {"GOOGLE_GENAI_USE_VERTEXAI": off_value}

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _validate_required_credential_files(SimpleNamespace(), payload)

    assert exc_info.value.code == "credential_file_required"
    assert exc_info.value.status_code == 422


def test_launch_guard_ignores_lowercase_vertex_key():
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _validate_required_credential_files(
            SimpleNamespace(),
            payload,
            values={"google_genai_use_vertexai": "false"},
        )

    assert exc_info.value.code == "credential_file_required"
    assert exc_info.value.status_code == 422


@pytest.mark.parametrize("on_value", ["true", "1", ""])
def test_launch_guard_still_requires_vertex_file_when_vertex_is_on(on_value):
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _validate_required_credential_files(
            SimpleNamespace(),
            payload,
            values={"GOOGLE_GENAI_USE_VERTEXAI": on_value},
        )

    assert exc_info.value.code == "credential_file_required"
    assert exc_info.value.status_code == 422


def test_preflight_ready_without_vertex_file_when_vertex_is_off():
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["credential_values"] = {"GOOGLE_GENAI_USE_VERTEXAI": "false"}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is True
    assert response.data["credential_files"] == []
    assert not any(
        item.get("kind") == "file"
        for item in response.data["credentials"]["requirements"]
    )
    file_check = next(
        c for c in response.data["checks"] if c["id"] == "credential_files"
    )
    assert file_check["status"] == "skipped"


def test_preflight_ready_when_connected_version_vault_turns_vertex_off():
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )
    runtime = SimpleNamespace(
        agent_version_id="ver-123",
        source_kind="github",
        credential_names=["GOOGLE_GENAI_USE_VERTEXAI", "OPENAI_API_KEY"],
        credential_fingerprints={},
        agent_payload={"connector": "auto", "config": {}},
        preflight_report={},
    )

    with (
        patch(
            "simulate.services.harness_provider._reused_build_runtime",
            return_value=runtime,
        ),
        patch(
            "simulate.services.harness_provider._with_reused_agent_names",
            side_effect=lambda _rt, data: data,
        ),
        patch(
            "simulate.services.harness_provider._check_connected_agent_keys",
            return_value=[],
        ),
        patch(
            "simulate.services.harness_agent_versions.version_definition_id",
            return_value="agent-123",
        ),
        patch(
            "simulate.services.harness_agent_versions.stored_version_values",
            return_value={
                "GOOGLE_GENAI_USE_VERTEXAI": "false",
                "OPENAI_API_KEY": "sk-stored",
            },
        ),
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ) as probe_mock,
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is True
    assert response.data["credential_files"] == []
    file_check = next(
        c for c in response.data["checks"] if c["id"] == "credential_files"
    )
    assert file_check["status"] == "skipped"
    # Stored vault secrets must never be injected into the live credential probe.
    probed_payload = probe_mock.call_args.args[0]
    assert "OPENAI_API_KEY" not in (probed_payload.get("credential_values") or {})


def test_preflight_skips_vault_read_when_scan_needs_no_adc_file():
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )
    runtime = SimpleNamespace(
        agent_version_id="ver-123",
        source_kind="github",
        credential_names=["OPENAI_API_KEY"],
        credential_fingerprints={},
        agent_payload={"connector": "auto", "config": {}},
        preflight_report={},
    )

    with (
        patch(
            "simulate.services.harness_provider._reused_build_runtime",
            return_value=runtime,
        ),
        patch(
            "simulate.services.harness_provider._with_reused_agent_names",
            side_effect=lambda _rt, data: data,
        ),
        patch(
            "simulate.services.harness_provider._check_connected_agent_keys",
            return_value=[],
        ),
        patch(
            "simulate.services.harness_agent_versions.version_definition_id",
            return_value="agent-123",
        ),
        patch(
            "simulate.services.harness_agent_versions.stored_version_values",
        ) as stored_mock,
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], [], 7),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is True
    stored_mock.assert_not_called()


def _secret_ref(name: str) -> dict[str, str]:
    return {
        "manager": "platform-vault",
        "key": f"harness-agent-version:{name}",
        "version": "1",
        "purpose": "target_provider",
    }


@pytest.mark.parametrize(
    (
        "secret_refs",
        "environment_values",
        "required_api_keys",
        "optional_api_keys",
        "nullable_api_keys",
        "waived",
    ),
    [
        pytest.param(
            {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
            {},
            [],
            ["OPENAI_API_KEY"],
            [],
            True,
            id="optional-model-key-via-secret-refs",
        ),
        pytest.param(
            {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
            {},
            ["OPENAI_API_KEY"],
            [],
            [],
            True,
            id="required-model-key-via-secret-refs",
        ),
        pytest.param(
            {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
            {},
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            [],
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            True,
            id="nullable-multi-llm-choice-waives-vertex",
        ),
        pytest.param(
            {},
            {"OPENAI_API_KEY": "sk-test"},
            [],
            ["OPENAI_API_KEY"],
            [],
            False,
            id="model-key-via-environment-values-does-not-waive",
        ),
        pytest.param(
            {},
            {},
            [],
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            [],
            False,
            id="no-model-key-given",
        ),
        pytest.param(
            {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
            {},
            [],
            [],
            [],
            False,
            id="model-key-not-read-by-code",
        ),
        pytest.param(
            {"DEEPGRAM_API_KEY": _secret_ref("DEEPGRAM_API_KEY")},
            {},
            [],
            ["DEEPGRAM_API_KEY"],
            [],
            False,
            id="voice-key-does-not-waive-vertex",
        ),
    ],
)
def test_preflight_vertex_adc_waiver(
    settings,
    secret_refs,
    environment_values,
    required_api_keys,
    optional_api_keys,
    nullable_api_keys,
    waived,
):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    if environment_values:
        payload["source"]["environment_values"] = environment_values
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": secret_refs,
    }
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(
            [],
            ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
            7,
            required_api_keys,
            optional_api_keys,
            nullable_api_keys,
        ),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is waived
    file_check = next(
        item for item in response.data["checks"] if item["id"] == "credential_files"
    )
    requirement = next(
        item
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] == "GOOGLE_APPLICATION_CREDENTIALS_JSON"
    )
    if waived:
        assert file_check["status"] == "skipped"
        assert requirement["required"] is False
        assert requirement["status"] == "optional"
    else:
        assert file_check["status"] == "failed"
        assert file_check["missing"] == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]
        assert requirement["required"] is True
        assert requirement["status"] == "missing"
    assert response.data["credential_files"] == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]


def test_preflight_vertex_off_and_other_llm_key_compose_cleanly(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
    }
    payload["credential_values"] = {"GOOGLE_GENAI_USE_VERTEXAI": "false"}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(
            [],
            ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
            7,
            [],
            ["OPENAI_API_KEY"],
            [],
        ),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is True
    assert response.data["credential_files"] == []
    file_check = next(
        item for item in response.data["checks"] if item["id"] == "credential_files"
    )
    assert file_check["status"] == "skipped"


@pytest.mark.parametrize(
    ("secret_refs", "available_names"),
    [
        pytest.param(
            {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
            (),
            id="via-secret-refs",
        ),
        pytest.param(
            {},
            ("OPENAI_API_KEY",),
            id="via-available-names",
        ),
    ],
)
def test_launch_guard_accepts_vertex_source_when_a_read_model_key_is_given(
    secret_refs, available_names
):
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": secret_refs}

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(
            [],
            ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
            7,
            [],
            ["OPENAI_API_KEY"],
            [],
        ),
    ):
        _validate_required_credential_files(
            SimpleNamespace(), payload, available_names=available_names
        )


def test_launch_guard_does_not_waive_vertex_on_source_environment_values():
    payload = _v1_payload()
    payload["source"]["environment_values"] = {"OPENAI_API_KEY": "sk-test"}
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=(
                [],
                ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
                7,
                [],
                ["OPENAI_API_KEY"],
                [],
            ),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _validate_required_credential_files(SimpleNamespace(), payload)

    assert exc_info.value.code == "credential_file_required"
    assert exc_info.value.status_code == 422


def test_launch_guard_waives_vertex_file_on_a_scan_required_model_key():
    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
    }
    asked = {}

    def scan_names(_organization, _payload, workspace_id=None):
        asked["workspace"] = workspace_id
        return ["OPENAI_API_KEY"], []

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7, [], [], []),
        ),
        patch(
            "simulate.services.harness_provider._scan_required_env_spec",
            side_effect=scan_names,
        ),
    ):
        _validate_required_credential_files(
            SimpleNamespace(id="org-1"), payload, workspace_id="ws-1"
        )

    assert asked == {"workspace": "ws-1"}


def test_launch_guard_keeps_vertex_file_when_the_scan_names_no_model_key():
    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
    }

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7, [], [], []),
        ),
        patch(
            "simulate.services.harness_provider._scan_required_env_spec",
            return_value=(["SUPPORT_DB_URL"], []),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _validate_required_credential_files(SimpleNamespace(id="org-1"), payload)

    assert exc_info.value.code == "credential_file_required"


def test_launch_guard_waives_vertex_file_on_a_model_key_from_a_scan_choice():
    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {
            "ANTHROPIC_API_KEY": agent_version_secret_ref("ANTHROPIC_API_KEY")
        },
    }

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 7, [], [], []),
        ),
        patch(
            "simulate.services.harness_provider._scan_required_env_spec",
            return_value=([], [["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]]),
        ),
    ):
        _validate_required_credential_files(SimpleNamespace(id="org-1"), payload)


def test_launch_guard_still_rejects_vertex_source_without_a_model_key():
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=(
                [],
                ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
                7,
                [],
                ["OPENAI_API_KEY"],
                [],
            ),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _validate_required_credential_files(SimpleNamespace(), payload)

    assert exc_info.value.code == "credential_file_required"
    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    (
        "required_api_keys",
        "optional_api_keys",
        "nullable_api_keys",
        "expected_required",
    ),
    [
        pytest.param([], ["OPENAI_API_KEY"], [], [], id="optional-key"),
        pytest.param(["OPENAI_API_KEY"], [], [], ["OPENAI_API_KEY"], id="required-key"),
        pytest.param(
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            [],
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            ["OPENAI_API_KEY"],
            id="nullable-multi-llm-choice",
        ),
    ],
)
def test_check_creation_credentials_omits_waived_vertex_file_from_required_names(
    required_api_keys, optional_api_keys, nullable_api_keys, expected_required
):
    from simulate.services.harness_agent_versions import (
        CredentialSet,
        SubmittedCredentials,
        check_creation_credentials,
    )

    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
    }
    submitted = SubmittedCredentials(
        secret_set=CredentialSet(env={"OPENAI_API_KEY": "sk-test"}),
        provider_secrets={},
    )
    source_analysis = (
        [],
        ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
        7,
        required_api_keys,
        optional_api_keys,
        nullable_api_keys,
    )

    with patch(
        "simulate.services.harness_provider._preflight_credential_probe",
        return_value=[],
    ):
        result = check_creation_credentials(
            SimpleNamespace(), payload, submitted, source_analysis
        )

    assert "GOOGLE_APPLICATION_CREDENTIALS_JSON" not in result.required_variable_names
    assert result.required_variable_names == expected_required


def test_check_creation_credentials_omits_vertex_file_when_vertex_is_off():
    from simulate.services.harness_agent_versions import (
        CredentialSet,
        SubmittedCredentials,
        check_creation_credentials,
    )

    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    submitted = SubmittedCredentials(
        secret_set=CredentialSet(env={"GOOGLE_GENAI_USE_VERTEXAI": "false"}),
        provider_secrets={},
    )
    source_analysis = (
        [],
        ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
        7,
        [],
        [],
        [],
    )

    with patch(
        "simulate.services.harness_provider._preflight_credential_probe",
        return_value=[],
    ):
        result = check_creation_credentials(
            SimpleNamespace(), payload, submitted, source_analysis
        )

    assert result.required_variable_names == []


def test_check_creation_credentials_rejects_missing_vertex_file_without_model_key():
    from simulate.services.harness_agent_versions import (
        CredentialSet,
        SubmittedCredentials,
        check_creation_credentials,
    )

    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    submitted = SubmittedCredentials(
        secret_set=CredentialSet(),
        provider_secrets={},
    )
    source_analysis = (
        [],
        ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
        7,
        [],
        ["OPENAI_API_KEY"],
        [],
    )

    with (
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        check_creation_credentials(
            SimpleNamespace(), payload, submitted, source_analysis
        )

    assert exc_info.value.code == "agent_preflight_failed"
    assert exc_info.value.status_code == 422


def test_auto_source_submission_does_not_require_unrelated_voice_credentials():
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}

    serializer = HarnessJobCreateSerializer(data=payload)

    assert serializer.is_valid(), serializer.errors


def test_explicit_livekit_submission_still_requires_target_credentials():
    payload = _v1_payload()
    payload["agent"] = {"connector": "livekit", "config": {}, "secret_refs": {}}

    serializer = HarnessJobCreateSerializer(data=payload)

    assert not serializer.is_valid()
    assert "LIVEKIT_URL" in str(serializer.errors)


def test_connected_provider_agent_is_a_valid_source_without_repository_upload():
    payload = _v1_payload()
    payload.pop("source")
    payload["agent"] = {
        "connector": "retell",
        "mode": "connect_only",
        "config": {"agent_id": "agent-123"},
        "secret_refs": {
            "RETELL_API_KEY": {
                "manager": "platform-vault",
                "key": "retell-run-secret",
                "version": "1",
                "purpose": "target_provider",
            }
        },
    }

    serializer = HarnessJobCreateSerializer(data=payload)

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["source"] == {
        "kind": "provider",
        "visibility": "public",
    }

    # Standalone provider_import without a repository is refused up front;
    # compositions and adaptations supply the release tool server instead.
    import_payload = {
        **payload,
        "agent": {**payload["agent"], "mode": "provider_import"},
    }
    standalone = HarnessJobCreateSerializer(data=import_payload)
    assert not standalone.is_valid()
    assert "source" in standalone.errors
    composition = HarnessJobCreateSerializer(
        data=import_payload, context={"composition": True}
    )
    assert composition.is_valid(), composition.errors
    assert composition.validated_data["source"] == {
        "kind": "provider",
        "visibility": "public",
    }


def test_provider_connection_value_satisfies_preflight_without_extra_env_source():
    payload = _v1_payload()
    payload.pop("source")
    payload["agent"] = {
        "connector": "retell_chat",
        "mode": "connect_only",
        "config": {"agent_id": "agent-123"},
        "secret_refs": {
            "RETELL_API_KEY": {
                "manager": "platform-vault",
                "key": "pending:retell_api_key",
                "version": "pending",
                "purpose": "target_provider",
            }
        },
    }
    payload["credential_values"] = {"RETELL_API_KEY": "test-provider-value"}

    serializer = HarnessPreflightSerializer(data=payload)

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["credential_values"] == {
        "RETELL_API_KEY": "test-provider-value"
    }
    assert serializer.validated_data["source"]["kind"] == "provider"


def test_preflight_rejects_unknown_provider_target_before_run(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["source"] = {"kind": "provider", "visibility": "public"}
    payload["agent"] = {
        "connector": "retell",
        "mode": "connect_only",
        "config": {"agent_id": "not-a-real-agent"},
        "secret_refs": {
            "RETELL_API_KEY": {
                "manager": "platform-vault",
                "key": "pending-retell-api-key",
                "version": "1",
                "purpose": "target_provider",
            }
        },
    }
    payload["credential_values"] = {"RETELL_API_KEY": "valid-key"}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )
    failed_target = SimpleNamespace(
        as_dict=lambda: {
            "provider": "retell_target",
            "label": "Retell voice agent",
            "aliases": ["RETELL_API_KEY"],
            "ok": False,
            "message": (
                "Retell voice agent ID was not found or is not accessible with "
                "RETELL_API_KEY"
            ),
        }
    )

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], [], 0),
        ),
        patch(
            "simulate.services.harness_credential_probes.probe_all",
            return_value=[],
        ),
        patch(
            "simulate.services.harness_credential_probes.probe_provider_target",
            return_value=failed_target,
        ),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.data["ready_to_submit"] is False
    assert response.data["credentials"]["probe"][-1]["provider"] == "retell_target"
    assert "ID was not found" in response.data["credentials"]["probe"][-1]["message"]


def test_repository_source_remains_required_for_environment_backed_provider():
    payload = _v1_payload()
    payload.pop("source")
    payload["agent"] = {
        "connector": "retell",
        "mode": "environment_backed",
        "config": {"lifecycle_manifest": "alk.yaml"},
        "secret_refs": {},
    }

    serializer = HarnessJobCreateSerializer(data=payload)

    assert not serializer.is_valid()
    assert "hosted agent ID or phone number" in str(serializer.errors)


@pytest.mark.django_db
def test_daytona_create_rejects_known_egress_overflow_before_persisting(
    user, workspace, settings
):
    settings.HARNESS_PROVIDER = "daytona"
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = [
        f"base-{index}.example.com" for index in range(19)
    ]
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    client = APIClient()
    client.force_authenticate(user=user)

    with (
        patch("simulate.services.hosted_harness.create_hosted_job") as create,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            _v1_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="known-egress-overflow",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 400
    assert response.json()["error"] == "egress_domain_limit_exceeded"
    create.assert_not_called()
    start.assert_not_called()


@pytest.mark.django_db
def test_daytona_create_returns_structured_usage_limit_response(user, workspace):
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    client = APIClient()
    client.force_authenticate(user=user)
    refusal = CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        dimension="ai_credits",
        reason="Authoring is paused by your budget",
        current_usage=12,
        limit=12,
    )
    with patch(
        "simulate.services.harness_usage.require_harness_run_usage",
        side_effect=UsageLimitExceeded(refusal),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            _v1_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="authoring-limit",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 402
    assert response.json()["error_code"] == "BUDGET_PAUSED"
    assert response.json()["dimension"] == "ai_credits"
    assert response.json()["current_usage"] == 12


def test_harness_create_cors_preflight_allows_idempotency_key():
    response = APIClient().options(
        "/simulate/api/harness-jobs/",
        HTTP_ORIGIN="http://localhost:3000",
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS=(
            "authorization,content-type,idempotency-key,x-workspace-id"
        ),
    )

    assert response.status_code == 200
    allowed = {
        header.strip().lower()
        for header in response["Access-Control-Allow-Headers"].split(",")
    }
    assert "idempotency-key" in allowed


@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_provider_selected_by_setting():
    assert isinstance(get_harness_provider(), SandboxHarnessProvider)


_SANDBOX_URL = "http://alk-sandbox.test:8788"


def _token_checking_sandbox(token, seen):
    """ALK's sandbox server: /health is open, every other route needs the token."""

    def answer(method, url, **kwargs):
        path = url.removeprefix(_SANDBOX_URL)
        seen.append((method, path))
        if path == "/health":
            return SimpleNamespace(status_code=200, json=lambda: {"status": "ok"})
        if kwargs["headers"].get("Authorization") == f"Bearer {token}":
            return SimpleNamespace(status_code=200, json=lambda: [])
        return SimpleNamespace(
            status_code=401, json=lambda: {"detail": "invalid token"}
        )

    return answer


@pytest.mark.parametrize(
    ("platform_token", "configured"),
    [(None, False), ("not-the-token", False), ("sandbox-token", True)],
)
def test_sandbox_health_is_configured_only_when_the_token_is_accepted(
    monkeypatch, platform_token, configured
):
    monkeypatch.setenv("ALK_HARNESS_SANDBOX_URL", _SANDBOX_URL)
    if platform_token is None:
        monkeypatch.delenv("ALK_HARNESS_SANDBOX_TOKEN", raising=False)
    else:
        monkeypatch.setenv("ALK_HARNESS_SANDBOX_TOKEN", platform_token)
    seen: list[tuple[str, str]] = []

    with patch(
        "simulate.services.harness_sandbox.requests.request",
        side_effect=_token_checking_sandbox("sandbox-token", seen),
    ):
        health = SandboxHarnessProvider().health()

    assert health == {
        "configured": configured,
        "provider": "sandbox",
        "url": _SANDBOX_URL,
    }
    # /health answers without the token, so only the authenticated read can tell.
    assert seen == [("GET", "/health"), ("GET", "/v1/jobs")]


def test_sandbox_flatten_maps_github_source():
    flat = SandboxHarnessProvider._flatten_source(
        {
            "source": {
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "commit_sha": "a" * 40,
                "subfolder": "agents/support",
                "visibility": "public",
            },
            "agent": {
                "connector": "livekit",
                "config": {"room": "r1"},
                "secret_refs": {},
            },
            "scenario_count": 7,
            "seed": 42,
            "metadata": {"k": "v"},
        }
    )
    assert flat["github_repository"] == "acme/agent"
    assert flat["github_ref"] == "main"
    assert flat["github_commit_sha"] == "a" * 40
    assert flat["github_subfolder"] == "agents/support"
    assert flat["metadata"] == {"k": "v", "generic_harness_v1": True}
    assert flat["github_visibility"] == "public"
    assert flat["connector"] == "livekit"
    assert flat["connector_config"] == {"room": "r1"}
    assert flat["scenario_count"] == 7
    assert flat["seed"] == 42
    assert "source_path" not in flat and "source_id" not in flat


def test_sandbox_flatten_asks_for_the_generic_harness_only_with_a_subfolder():
    flat = SandboxHarnessProvider._flatten_source(
        {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "auto"},
            "metadata": {"k": "v"},
        }
    )
    assert "github_subfolder" not in flat
    assert flat["metadata"] == {"k": "v"}


def test_sandbox_flatten_maps_archive_source():
    flat = SandboxHarnessProvider._flatten_source(
        {
            "source": {
                "kind": "archive",
                "archive_artifact_id": "63ef3598-a84d-4ce0-a7a1-53c4e27f69f7",
            },
            "agent": {"connector": "auto"},
        }
    )
    assert flat["source_id"] == "63ef3598-a84d-4ce0-a7a1-53c4e27f69f7"
    assert "github_repository" not in flat


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_create_forwards_mapped_flat_payload(user):
    client = APIClient()
    client.force_authenticate(user=user)
    expected = {"job": {"job_id": "job-1"}, "status": {"stage": "queued"}}

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="b" * 40,
        ),
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
            return_value=expected,
        ) as submit,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/", _v1_payload(), format="json"
        )

    assert response.status_code == 202
    assert response.json() == expected
    forwarded = submit.call_args.args[0]
    assert forwarded["github_repository"] == "acme/agent"
    assert forwarded["github_commit_sha"] == "b" * 40
    assert forwarded["connector"] == "auto"
    assert "source" not in forwarded  # v1.6 nesting was flattened


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
@pytest.mark.parametrize(
    "url", ["/simulate/api/harness-jobs/", "/simulate/api/harness-jobs/preflight/"]
)
@pytest.mark.parametrize(
    "extra",
    [
        {"browser": {"allowed_sites": ["shop.example.com"]}},
        {"metadata": {"browser_allowed_sites": ["shop.example.com"]}},
    ],
)
def test_the_sandbox_provider_refuses_a_browser_environment(user, url, extra):
    # It has none, and it sends metadata on as it came: refused, never dropped in silence.
    client = APIClient()
    client.force_authenticate(user=user)

    with (
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit"
        ) as submit,
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.preflight"
        ) as preflight,
    ):
        response = client.post(url, {**_v1_payload(), **extra}, format="json")

    assert response.status_code == 400, response.content
    assert response.json()["error"] == "browser_environment_unsupported"
    submit.assert_not_called()
    preflight.assert_not_called()


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_source_upload_is_forwarded(user):
    client = APIClient()
    client.force_authenticate(user=user)
    expected = {
        "source_id": "63ef3598-a84d-4ce0-a7a1-53c4e27f69f7",
        "name": "agent",
        "file_count": 2,
        "total_bytes": 23,
    }
    files = [
        SimpleUploadedFile("agent.py", b"print('ready')\n"),
        SimpleUploadedFile("requirements.txt", b"fastapi\n"),
    ]

    with patch(
        "simulate.services.harness_sandbox.HarnessSandboxClient.upload_source",
        return_value=expected,
    ) as upload:
        response = client.post(
            "/simulate/api/harness-jobs/sources/",
            {
                "files": files,
                "paths": ["agent.py", "requirements.txt"],
                "name": "agent",
            },
            format="multipart",
        )

    assert response.status_code == 201
    assert response.json() == expected
    assert upload.call_args.args[1] == ["agent.py", "requirements.txt"]


@pytest.mark.django_db
@override_settings(
    HARNESS_PROVIDER="daytona",
    HOSTED_SANDBOX_PROVIDER="daytona",
    HARNESS_VERSIONING_ENABLED=False,
)
def test_daytona_create_starts_gateway_workflow(user, workspace):
    client = APIClient()
    client.force_authenticate(user=user)

    class _Job:
        id = "11111111-1111-1111-1111-111111111111"
        state = "queued"
        payload = {
            "retry": {
                "max_infrastructure_attempts": 2,
                "initial_backoff_seconds": 1,
                "max_backoff_seconds": 15,
            }
        }

    serialized = {"job": {"job_id": str(_Job.id)}, "status": {"state": "queued"}}
    with (
        patch(
            "simulate.services.hosted_harness.create_hosted_job",
            return_value=(_Job(), True),
        ) as create,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch(
            "simulate.services.harness_provider.serialize_job", return_value=serialized
        ),
        patch("simulate.services.harness_provider._validate_required_credential_files"),
        patch("simulate.services.harness_usage.require_harness_run_usage") as usage,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            _v1_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="key-1",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 202
    assert response.json() == serialized
    assert create.call_args.kwargs["idempotency_key"] == "key-1"
    assert create.call_args.kwargs["workspace"] == workspace
    assert start.call_args.args[0] == str(_Job.id)
    usage.assert_called_once()
    assert usage.call_args.args[0] == str(user.organization.id)
    assert usage.call_args.args[1]["agent"]["connector"] == "auto"


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
def test_a_browser_environment_is_created_with_its_sites_apart_from_egress(
    user, workspace
):
    client = APIClient()
    client.force_authenticate(user=user)

    class _Job:
        id = "11111111-1111-1111-1111-111111111111"
        state = "queued"
        payload = {
            "retry": {
                "max_infrastructure_attempts": 2,
                "initial_backoff_seconds": 1,
                "max_backoff_seconds": 15,
            }
        }

    payload = _v1_payload()
    payload["browser"] = {"allowed_sites": ["shop.example.com", "docs.example.org"]}
    with (
        patch(
            "simulate.services.hosted_harness.create_hosted_job",
            return_value=(_Job(), True),
        ) as create,
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
        patch(
            "simulate.services.harness_provider.serialize_job",
            return_value={"job": {"job_id": _Job.id}},
        ),
        patch("simulate.services.harness_provider._validate_required_credential_files"),
        patch("simulate.services.harness_usage.require_harness_run_usage"),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY="browser-key",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 202, response.content
    stored = create.call_args.args[1]
    assert stored["browser"] == {
        "allowed_sites": ["shop.example.com", "docs.example.org"]
    }
    assert "shop.example.com" not in stored["security"]["allowed_egress_domains"]


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
@pytest.mark.parametrize(
    ("sites", "code"),
    [
        ([], "browser_sites_required"),
        (
            ["shop.example.com", "https://docs.example.org/path"],
            "browser_sites_invalid",
        ),
        (["localhost"], "browser_sites_invalid"),
        (["*.example.com"], "browser_sites_invalid"),
        (
            [f"site{index}.example.com" for index in range(11)],
            "browser_sites_limit_exceeded",
        ),
    ],
)
def test_a_wrong_site_list_is_refused_at_create(user, workspace, sites, code):
    client = APIClient()
    client.force_authenticate(user=user)
    payload = _v1_payload()
    payload["browser"] = {"allowed_sites": sites}

    with (
        patch("simulate.services.hosted_harness.create_hosted_job") as create,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"browser-{code}",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 400, response.content
    assert response.json()["error"] == code
    create.assert_not_called()
    start.assert_not_called()


@pytest.mark.django_db
@override_settings(
    HARNESS_PROVIDER="daytona",
    HOSTED_SANDBOX_PROVIDER="daytona",
    HARNESS_VERSIONING_ENABLED=False,
)
@pytest.mark.parametrize(
    ("length", "expected_status"), [(255, 202), (256, 400), (300, 400)]
)
def test_daytona_create_refuses_an_idempotency_key_too_long_to_store(
    user, workspace, length, expected_status
):
    key = "k" * length
    client = APIClient()
    client.force_authenticate(user=user)

    class _Job:
        id = "11111111-1111-1111-1111-111111111111"
        state = "queued"
        payload = {
            "retry": {
                "max_infrastructure_attempts": 2,
                "initial_backoff_seconds": 1,
                "max_backoff_seconds": 15,
            }
        }

    with (
        patch(
            "simulate.services.hosted_harness.create_hosted_job",
            return_value=(_Job(), True),
        ) as create,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch("simulate.services.harness_provider.serialize_job", return_value={}),
        patch("simulate.services.harness_provider._validate_required_credential_files"),
        patch("simulate.services.harness_usage.require_harness_run_usage"),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            _v1_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == expected_status
    if expected_status == 202:
        assert create.call_args.kwargs["idempotency_key"] == key
        return
    detail = response.json()["detail"]
    assert "Idempotency-Key" in detail
    assert "255" in detail
    create.assert_not_called()
    start.assert_not_called()
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=user.organization
    ).exists()


@pytest.mark.django_db
@override_settings(
    HARNESS_PROVIDER="daytona",
    HOSTED_SANDBOX_PROVIDER="daytona",
    HARNESS_VERSIONING_ENABLED=False,
)
@pytest.mark.parametrize(
    "detected, alias, stored",
    [
        pytest.param(["vapi"], "VAPI_API_KEY", "vapi", id="vapi"),
        pytest.param(["retell"], "RETELL_API_KEY", "retell", id="retell"),
        # The key's name alone leaves the job on ``auto``.
        pytest.param([], "VAPI_API_KEY", "auto", id="names-only"),
    ],
)
def test_create_stores_the_provider_connector_the_source_scan_settles(
    user, workspace, detected, alias, stored
):
    client = APIClient()
    client.force_authenticate(user=user)
    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {
            alias: {
                "key": "harness-provider-key",
                "manager": "platform-vault",
                "purpose": "target_provider",
                "version": "1",
            }
        },
    }

    class _Job:
        id = "11111111-1111-1111-1111-111111111111"
        state = "queued"
        payload = {"retry": _v1_payload()["retry"]}

    with (
        patch(
            "simulate.services.hosted_harness.create_hosted_job",
            return_value=(_Job(), True),
        ) as create,
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
        patch(
            "simulate.services.harness_provider.serialize_job",
            return_value={"job": {"job_id": _Job.id}},
        ),
        patch(
            "simulate.services.harness_provider._validate_required_credential_files",
            return_value=(detected, [], 3, []),
        ),
        patch("simulate.services.harness_usage.require_harness_run_usage"),
        patch("simulate.services.harness_usage.require_harness_source_call_usage"),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"settle-{stored}",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 202, response.content
    # Stored on the job as admitted, before its agent version is made from it.
    assert create.call_args.args[1]["agent"]["connector"] == stored


@pytest.mark.django_db
@override_settings(
    HARNESS_PROVIDER="daytona",
    HARNESS_PUBLIC_BASE_URL="https://harness.example.test",
)
def test_daytona_saved_rerun_creates_new_run_and_preserves_prior_history(
    user, workspace
):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="daytona-rerun",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Saved hosted environment",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "saved-scenario",
                    "name": "Saved",
                    "role": "customer",
                    "situation": "Saved situation",
                    "outcome": "Saved outcome",
                    "persona": {"name": "Saved"},
                }
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload.setdefault("metadata", {})["authoring_object_key"] = (
        "harness/jobs/saved/authoring.tar.gz"
    )
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow"
    ) as start:
        result = HostedHarnessProvider().rerun_saved(
            str(environment.id),
            organization=user.organization,
            workspace=workspace,
            environment_values={"LIVEKIT_URL": "wss://customer.example.test"},
        )

    environment.refresh_from_db()
    child = HostedHarnessJob.no_workspace_objects.get(id=result["job"]["job_id"])
    assert child.id != environment.id
    assert child.environment_id == environment.id
    assert environment.state == environment.State.COMPLETED
    assert child.state == child.State.QUEUED
    assert child.test_execution_id is not None
    livekit_ref = child.payload["agent"]["secret_refs"]["LIVEKIT_URL"]
    assert livekit_ref["manager"] == "platform-vault"
    assert "customer.example.test" not in json.dumps(child.payload)
    start.assert_called_once()


@pytest.mark.django_db
@override_settings(
    HARNESS_PROVIDER="daytona",
    HARNESS_PUBLIC_BASE_URL="https://harness.example.test",
)
def test_daytona_saved_rerun_rejects_legacy_run_without_authoring_snapshot(
    user, workspace
):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key="daytona-legacy-rerun",
        workspace=workspace,
    )
    job.run_test = RunTest.objects.create(
        name="Legacy hosted run",
        organization=user.organization,
        workspace=workspace,
    )
    job.state = job.State.COMPLETED
    job.current_stage = "completed"
    job.save(update_fields=["run_test", "state", "current_stage", "updated_at"])

    with pytest.raises(HostedHarnessError) as exc_info:
        HostedHarnessProvider().rerun_saved(
            str(job.id),
            organization=user.organization,
            workspace=workspace,
            environment_values={},
        )

    assert exc_info.value.code == "environment_snapshot_missing"
    assert exc_info.value.status_code == 409
    job.refresh_from_db()
    assert job.state == job.State.COMPLETED


@pytest.mark.django_db
def test_secret_file_upload_returns_only_opaque_reference(user):
    # Daytona receives a normal platform-vault ref. The guest recreates the
    # credential file from the JSON alias; no host-local path crosses the seam.
    client = APIClient()
    client.force_authenticate(user=user)
    raw = (
        b'{"type":"service_account","project_id":"test-project",'
        b'"client_email":"svc@test-project.iam.gserviceaccount.com",'
        b'"private_key":"must-not-be-echoed"}'
    )
    response = client.post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile(
                "customer-google.json", raw, content_type="application/json"
            ),
            "environment_name": "GOOGLE_APPLICATION_CREDENTIALS",
        },
        format="multipart",
    )

    assert response.status_code == 201
    result = response.json()
    assert result["environment_name"] == "GOOGLE_APPLICATION_CREDENTIALS_JSON"
    assert result["size"] == len(raw)
    assert result["secret_ref"]["manager"] == "platform-vault"
    assert result["secret_ref"]["purpose"] == "target_provider"
    assert result["secret_ref"]["key"]
    assert raw.decode() not in response.content.decode()

    from simulate.models import HostedHarnessSecret

    record = HostedHarnessSecret.objects.get(name=result["secret_ref"]["key"])
    assert raw.decode() not in record.encrypted_value
    assert json.loads(record.get_value()) == json.loads(raw)


@pytest.mark.django_db
def test_secret_file_upload_rejects_incomplete_google_service_account(user):
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile(
                "customer-google.json",
                b'{"type":"service_account","private_key":"incomplete"}',
                content_type="application/json",
            ),
            "environment_name": "GOOGLE_APPLICATION_CREDENTIALS",
        },
        format="multipart",
    )

    assert response.status_code == 400
    assert "project_id, client_email, and private_key" in response.json()["detail"]

    from simulate.models import HostedHarnessSecret

    assert not HostedHarnessSecret.objects.filter(
        organization=user.organization,
        name__startswith="harness-google-adc-",
    ).exists()


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_secret_file_upload_keeps_local_sandbox_file_reference(user):
    client = APIClient()
    client.force_authenticate(user=user)
    raw = b'{"type":"service_account"}'

    response = client.post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile("google.json", raw),
            "environment_name": "GOOGLE_APPLICATION_CREDENTIALS",
        },
        format="multipart",
    )

    assert response.status_code == 201
    result = response.json()
    assert result["environment_name"] == "GOOGLE_APPLICATION_CREDENTIALS"
    assert result["secret_ref"]["manager"] == "harness_environment_file"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reserved_name",
    [
        "HARNESS_OBSERVABILITY_API_KEY",
        "HARNESS_PLATFORM_API_KEY",
        "HARNESS_WEBHOOK_HOST",
        "harness_observability_api_key",
        "alk_internal_flag",
    ],
)
def test_secret_values_reject_runner_owned_names(user, reserved_name):
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.post(
        "/simulate/api/harness-jobs/secret-values/",
        {
            "environment_id": str(uuid4()),
            "environment_values": {reserved_name: "customer-value"},
        },
        format="json",
    )

    assert response.status_code == 400
    assert reserved_name in response.content.decode()


def test_secret_values_accept_customer_fi_variables():
    from simulate.serializers.harness_job import HarnessSecretValuesSerializer

    serializer = HarnessSecretValuesSerializer(
        data={
            "environment_id": str(uuid4()),
            "environment_values": {
                "FI_API_KEY": "customer-fi-key",
                "FI_SECRET_KEY": "customer-fi-secret",
                "FI_BASE_URL": "https://fi.acme.example",
            },
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["environment_values"] == {
        "FI_API_KEY": "customer-fi-key",
        "FI_SECRET_KEY": "customer-fi-secret",
        "FI_BASE_URL": "https://fi.acme.example",
    }


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_secret_files_endpoint_accepts_fi_alias_and_rejects_harness_observability(user):
    client = APIClient()
    client.force_authenticate(user=user)

    ok_response = client.post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile("fi-cred.txt", b"customer-fi-payload"),
            "environment_name": "FI_API_KEY",
        },
        format="multipart",
    )
    assert ok_response.status_code == 201
    assert ok_response.json()["environment_name"] == "FI_API_KEY"

    bad_response = client.post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile("obs-cred.txt", b"attempt"),
            "environment_name": "harness_observability_api_key",
        },
        format="multipart",
    )
    assert bad_response.status_code == 400


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_harness_job_adjustment_is_validated_and_forwarded(user):
    # Kept endpoint (base): a validated adjustment is forwarded to the sandbox
    # client verbatim.
    client = APIClient()
    client.force_authenticate(user=user)
    expected = {
        "job": {"job_id": "job-1"},
        "status": {"stage": "generating_scenarios"},
        "adjustments": [{"status": "pending"}],
    }
    payload = {
        "instruction": "Add 10 more scenarios covering payment failures",
        "client_request_id": "browser-1",
    }

    # The job belongs to this caller: it was created through the same API.
    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="b" * 40,
        ),
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
            return_value={"job": {"job_id": "job-1"}, "status": {"stage": "queued"}},
        ),
    ):
        created = client.post(
            "/simulate/api/harness-jobs/", _v1_payload(), format="json"
        )
    assert created.status_code == 202

    with patch(
        "simulate.services.harness_sandbox.HarnessSandboxClient.adjust",
        return_value=expected,
    ) as adjust:
        response = client.post(
            "/simulate/api/harness-jobs/job-1/adjust/", payload, format="json"
        )

    assert response.status_code == 200
    assert response.json() == expected
    adjust.assert_called_once_with("job-1", payload)


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
def test_harness_job_adjustment_routes_to_daytona_provider(user):
    client = APIClient()
    client.force_authenticate(user=user)
    job_id = "11111111-1111-1111-1111-111111111111"
    payload = {
        "instruction": "Create 1 more scenario covering discounts",
        "client_request_id": "browser-1",
    }
    expected = {"adjustments": [{"status": "pending"}]}

    with patch.object(
        HostedHarnessProvider, "adjust", return_value=Response(expected)
    ) as adjust:
        response = client.post(
            f"/simulate/api/harness-jobs/{job_id}/adjust/", payload, format="json"
        )

    assert response.status_code == 200
    assert response.json() == expected
    assert adjust.call_args.args[1] == job_id


@pytest.mark.django_db
def test_harness_job_adjustment_rejects_empty_instruction(user):
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.post(
        "/simulate/api/harness-jobs/job-1/adjust/",
        {"instruction": "   "},
        format="json",
    )

    assert response.status_code == 400


@override_settings(HARNESS_PROVIDER="daytona")
def test_daytona_preflight_source_failure_keeps_status_and_reports_check(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )
    clone_failed = HostedHarnessError(
        "github_clone_failed",
        "fatal: repository not found",
        status_code=502,
        retryable=True,
    )

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        side_effect=clone_failed,
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 502
    assert response.data["error"] == "github_clone_failed"
    assert response.data["state"] == "failed"
    assert response.data["ready_to_submit"] is False
    source = next(item for item in response.data["checks"] if item["id"] == "source")
    assert source["status"] == "failed"
    assert source["detail"] == "fatal: repository not found"
    assert "GitHub App" in source["fix"]


def test_daytona_preflight_lists_six_checks_in_order(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )

    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(["livekit"], [], 12),
    ):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 200
    assert response.data["ready_to_submit"] is False
    assert response.data["state"] == "connected"
    assert response.data["verdict"] == "warn"
    assert [item["id"] for item in response.data["checks"]] == [
        "source",
        "credentials_present",
        "credential_files",
        "credentials_valid",
        "provider_target",
        "platform_dialer",
    ]
    by_id = {item["id"]: item for item in response.data["checks"]}
    assert by_id["source"]["status"] == "passed"
    assert by_id["credentials_present"]["status"] == "warn"
    assert by_id["credentials_present"]["missing"] == [
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
    ]
    assert by_id["credentials_valid"]["status"] == "skipped"


def _preflight_with_api_keys(
    secret_refs,
    api_keys,
    source=None,
    optional_api_keys=(),
    nullable_api_keys=(),
):
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": secret_refs}
    if source is not None:
        payload["source"] = source
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )
    with patch(
        "simulate.services.harness_provider._preflight_source_connectors",
        return_value=(
            [],
            [],
            4,
            api_keys,
            list(optional_api_keys),
            list(nullable_api_keys),
        ),
    ):
        response = HostedHarnessProvider().preflight(request)
    return response, {item["id"]: item for item in response.data["checks"]}


def test_preflight_warns_on_an_api_key_the_code_reads_but_was_not_given(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys({}, ["ANTHROPIC_API_KEY", "FI_API_KEY"])

    assert response.data["ready_to_submit"] is False
    assert response.data["state"] == "connected"
    assert response.data["verdict"] == "warn"
    assert by_id["credentials_present"]["status"] == "warn"
    assert by_id["credentials_present"]["missing"] == ["ANTHROPIC_API_KEY"]
    requirements = {
        item["environment_name"]: item
        for item in response.data["credentials"]["requirements"]
        if item["required"]
    }
    assert {name: item["status"] for name, item in requirements.items()} == {
        "ANTHROPIC_API_KEY": "missing",
    }
    assert requirements["ANTHROPIC_API_KEY"]["purpose"] == (
        "Anthropic key for the agent's LLM"
    )


def test_a_validated_key_read_only_through_getenv_is_optional(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {}, [], optional_api_keys=["OPENAI_API_KEY", "WEATHER_API_KEY"]
    )

    assert by_id["credentials_present"]["status"] == "passed"
    assert response.data["credentials"]["credential_choices"] == []
    assert [
        item
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] in ("OPENAI_API_KEY", "WEATHER_API_KEY")
    ] == [
        {
            "environment_name": "OPENAI_API_KEY",
            "provider": "OpenAI",
            "purpose": "OpenAI key for the agent's LLM",
            "required": False,
            "status": "optional",
        }
    ]


def test_preflight_passes_once_every_api_key_is_given(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    refs = {
        name: agent_version_secret_ref(name)
        for name in ("ANTHROPIC_API_KEY", "FI_API_KEY")
    }

    response, by_id = _preflight_with_api_keys(
        refs, ["ANTHROPIC_API_KEY", "FI_API_KEY"]
    )

    assert by_id["credentials_present"]["status"] == "passed"


def test_only_keys_the_platform_can_verify_are_required(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {}, ["OPENAI_API_KEY", "WEATHER_API_KEY", "FI_API_KEY"]
    )

    assert by_id["credentials_present"]["missing"] == ["OPENAI_API_KEY"]


def test_a_voice_provider_key_keeps_its_own_rule(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys({}, ["VAPI_API_KEY"])

    assert by_id["credentials_present"]["status"] == "passed"
    assert [
        item
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] == "VAPI_API_KEY"
    ] == [
        {
            "environment_name": "VAPI_API_KEY",
            "provider": "Vapi",
            "purpose": "Vapi credentials to reach the agent",
            "required": False,
            "status": "optional",
        }
    ]


def test_preflight_enforces_llm_scan_required_envs_and_strips_reserved():
    from simulate.services.harness_provider import _connector_credential_readiness

    payload = {
        "source": {
            "kind": "github",
            "repository": "acme/agent",
        },
        "agent": {
            "connector": "auto",
            "config": {},
            "secret_refs": {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
        },
    }
    readiness = _connector_credential_readiness(
        payload,
        scan_required_envs=[
            "OPENAI_API_KEY",
            "SUPPORT_DB_URL",
            "SLACK_BOT_TOKEN",
            "FI_API_KEY",
            "FI_SECRET_KEY",
            "HARNESS_OBSERVABILITY_API_KEY",
            "harness_observability_url",
            "HARNESS_PLATFORM_URL",
            "harness_platform_api_key",
            "SIMULATOR_TOKEN",
            "simulator_token",
            "ALK_HARNESS_MODEL",
            "alk_internal",
            "VAPI_API_KEY",
        ],
    )
    assert readiness["missing"] == [
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "SLACK_BOT_TOKEN",
        "SUPPORT_DB_URL",
    ]
    by_name = {
        item["environment_name"]: item
        for item in readiness["report"]["requirements"]
        if item["required"]
    }
    assert sorted(by_name) == [
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "OPENAI_API_KEY",
        "SLACK_BOT_TOKEN",
        "SUPPORT_DB_URL",
    ]
    assert by_name["OPENAI_API_KEY"]["status"] == "configured"
    assert by_name["OPENAI_API_KEY"]["purpose"] == "OpenAI key for the agent's LLM"
    assert by_name["SUPPORT_DB_URL"]["status"] == "missing"
    assert by_name["SUPPORT_DB_URL"]["purpose"] == "API key the agent's code reads"
    assert "provider" not in by_name["SUPPORT_DB_URL"]
    assert by_name["SLACK_BOT_TOKEN"]["status"] == "missing"
    assert by_name["FI_API_KEY"]["status"] == "missing"
    assert by_name["FI_SECRET_KEY"]["status"] == "missing"
    for forbidden in (
        "HARNESS_OBSERVABILITY_API_KEY",
        "harness_observability_url",
        "HARNESS_PLATFORM_URL",
        "harness_platform_api_key",
        "SIMULATOR_TOKEN",
        "simulator_token",
        "ALK_HARNESS_MODEL",
        "alk_internal",
        "VAPI_API_KEY",
    ):
        assert forbidden not in by_name


def test_run_preflight_checks_uses_scan_required_env_names_from_matching_scan(
    monkeypatch,
):
    from simulate.services import harness_provider

    monkeypatch.setattr(
        harness_provider,
        "_scan_required_env_spec",
        lambda *_a, **_k: (["OPENAI_API_KEY", "SUPPORT_DB_URL"], []),
    )
    monkeypatch.setattr(
        harness_provider,
        "_preflight_credential_probe",
        lambda *_a, **_k: [],
    )
    payload = {
        "source": {
            "kind": "github",
            "repository": "acme/multi",
            "subfolder": "agents/support",
            "environment_values": {},
        },
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }
    checks, readiness, _probe, _err, _analysis = harness_provider.run_preflight_checks(
        SimpleNamespace(id="org-1"),
        payload,
        analysis=([], [], 3, [], []),
    )
    by_id = {check["id"]: check for check in checks}
    assert by_id["credentials_present"]["status"] == "warn"
    assert by_id["credentials_present"]["missing"] == [
        "OPENAI_API_KEY",
        "SUPPORT_DB_URL",
    ]
    assert readiness["verdict"] == "warn"
    assert any(w["code"] == "missing_env_values" for w in readiness["warnings"])
    assert not any(n["code"] == "missing_env_values" for n in readiness["info_notes"])
    assert readiness["missing"] == ["OPENAI_API_KEY", "SUPPORT_DB_URL"]


def _two_agent_scan(organization, source):
    return AgentScan.no_workspace_objects.create(
        organization=organization,
        status=AgentScan.Status.FOUND,
        source=source,
        report={
            "agents": [
                {"subfolder": "", "entry": "a.py", "required_env_names": ["A_KEY"]},
                {"subfolder": "", "entry": "b.py", "required_env_names": ["B_KEY"]},
            ]
        },
    )


_ARCHIVE_SOURCE = {"kind": "archive", "archive_artifact_id": "artifact-1"}
_GITHUB_SOURCE = {"kind": "github", "repository": "acme/agents"}


@pytest.mark.django_db
@pytest.mark.parametrize("source", [_ARCHIVE_SOURCE, _GITHUB_SOURCE])
def test_scan_required_names_follow_the_entry_the_build_picked(organization, source):
    _two_agent_scan(organization, source)
    payload = {
        "source": source,
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {"agent_entry": "b.py"},
    }

    assert harness_provider._scan_required_env_names(organization, payload) == ["B_KEY"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("metadata", "config"),
    [({}, {"entry": "b.py"}), ({"agent_entry": "b.py"}, {"entry": "a.py"})],
)
def test_scan_required_names_fall_back_to_the_agent_config_entry(
    organization, metadata, config
):
    _two_agent_scan(organization, _ARCHIVE_SOURCE)
    payload = {
        "source": _ARCHIVE_SOURCE,
        "agent": {"connector": "auto", "config": config, "secret_refs": {}},
        "metadata": metadata,
    }

    assert harness_provider._scan_required_env_names(organization, payload) == ["B_KEY"]


@pytest.mark.django_db
def test_scan_required_names_skip_a_scan_of_another_branch(organization):
    def scan(ref, commit, names):
        AgentScan.no_workspace_objects.create(
            organization=organization,
            status=AgentScan.Status.FOUND,
            source={**_GITHUB_SOURCE, "ref": ref, "commit_sha": commit},
            report={
                "commit_sha": commit,
                "agents": [
                    {"subfolder": "", "entry": "a.py", "required_env_names": names}
                ],
            },
        )

    payload = {
        "source": {**_GITHUB_SOURCE, "ref": "main", "commit_sha": "a" * 40},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {"agent_entry": "a.py"},
    }
    scan("feature", "b" * 40, ["FEATURE_KEY"])

    assert harness_provider._scan_required_env_names(organization, payload) == []

    scan("main", "c" * 40, ["MAIN_KEY"])

    assert harness_provider._scan_required_env_names(organization, payload) == [
        "MAIN_KEY"
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("source", [_ARCHIVE_SOURCE, _GITHUB_SOURCE])
def test_scan_required_names_take_no_agent_when_several_share_a_folder(
    organization, source
):
    _two_agent_scan(organization, source)
    payload = {
        "source": source,
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }

    assert harness_provider._scan_required_env_names(organization, payload) == []


@pytest.mark.django_db
def test_scan_required_names_find_the_branch_scan_past_ten_newer_scans(organization):
    def scan(ref, commit, names):
        return AgentScan.no_workspace_objects.create(
            organization=organization,
            status=AgentScan.Status.FOUND,
            source={**_GITHUB_SOURCE, "ref": ref, "commit_sha": commit},
            report={
                "commit_sha": commit,
                "agents": [
                    {"subfolder": "", "entry": "a.py", "required_env_names": names}
                ],
            },
        )

    main = scan("main", "a" * 40, ["MAIN_DB_URL"])
    AgentScan.no_workspace_objects.filter(id=main.id).update(
        created_at=timezone.now() - timedelta(hours=1)
    )
    for index in range(10):
        scan(f"feature-{index}", f"{index:040x}", [f"FEATURE_KEY_{index}"])
    payload = {
        "source": {**_GITHUB_SOURCE, "ref": "main", "commit_sha": "a" * 40},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {"agent_entry": "a.py"},
    }

    assert harness_provider._scan_required_env_names(organization, payload) == [
        "MAIN_DB_URL"
    ]


@pytest.mark.django_db
def test_scan_required_names_match_nothing_when_the_named_entry_is_not_listed(
    organization,
):
    AgentScan.no_workspace_objects.create(
        organization=organization,
        status=AgentScan.Status.FOUND,
        source=_GITHUB_SOURCE,
        report={
            "agents": [
                {
                    "subfolder": "agents/support",
                    "entry": "agents/support/v1.py",
                    "required_env_names": ["LEGACY_V1_KEY"],
                }
            ]
        },
    )
    payload = {
        "source": {**_GITHUB_SOURCE, "subfolder": "agents/support"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {"agent_entry": "agents/support/v2.py"},
    }

    assert harness_provider._scan_required_env_names(organization, payload) == []


@pytest.mark.django_db
def test_scan_required_names_follow_an_entry_the_scan_offered(organization):
    AgentScan.no_workspace_objects.create(
        organization=organization,
        status=AgentScan.Status.FOUND,
        source=_ARCHIVE_SOURCE,
        report={
            "agents": [
                {
                    "subfolder": "",
                    "entry": "src/main.ts",
                    "entry_options": [
                        {"path": "src/main.ts", "reason": "picked"},
                        {"path": "src/server.ts", "reason": "start_command"},
                    ],
                    "required_env_names": ["SERVER_KEY"],
                }
            ]
        },
    )
    payload = {
        "source": _ARCHIVE_SOURCE,
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {"agent_entry": "src/server.ts"},
    }

    assert harness_provider._scan_required_env_names(organization, payload) == [
        "SERVER_KEY"
    ]


@pytest.mark.django_db
def test_scan_required_names_prefer_the_entry_in_the_picked_folder(organization):
    AgentScan.no_workspace_objects.create(
        organization=organization,
        status=AgentScan.Status.FOUND,
        source=_GITHUB_SOURCE,
        report={
            "agents": [
                {
                    "subfolder": "agents/billing",
                    "entry": "agent.py",
                    "required_env_names": ["BILLING_DB_URL"],
                },
                {
                    "subfolder": "agents/support",
                    "entry": "agent.py",
                    "required_env_names": ["SUPPORT_DB_URL"],
                },
            ]
        },
    )
    payload = {
        "source": {**_GITHUB_SOURCE, "subfolder": "agents/support"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {"agent_entry": "agent.py"},
    }

    assert harness_provider._scan_required_env_names(organization, payload) == [
        "SUPPORT_DB_URL"
    ]


def test_a_failed_scan_lookup_is_logged(monkeypatch, caplog):
    class _BrokenManager:
        def filter(self, *_args, **_kwargs):
            raise DatabaseError("connection lost")

    monkeypatch.setattr(
        harness_provider.AgentScan, "no_workspace_objects", _BrokenManager()
    )
    payload = {
        "source": _GITHUB_SOURCE,
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }

    with caplog.at_level("WARNING", logger=harness_provider.logger.name):
        names = harness_provider._scan_required_env_names(
            SimpleNamespace(id="org-1"), payload
        )

    assert names == []
    [record] = [
        r
        for r in caplog.records
        if r.getMessage().startswith("harness_scan_required_names_lookup_failed")
    ]
    assert record.exc_info is not None


def test_the_creation_check_requires_and_records_the_scan_names(monkeypatch):
    asked = {"scans": 0}

    def scan_names(_organization, _payload, workspace_id=None):
        asked["scan"] = workspace_id
        asked["scans"] += 1
        return ["SUPPORT_DB_URL"], []

    def preflight(*_args, workspace_id=None, scan_required_envs=None, **_kwargs):
        asked["preflight"] = workspace_id
        asked["handed"] = scan_required_envs
        return True, {}

    monkeypatch.setattr(harness_provider, "_scan_required_env_spec", scan_names)
    monkeypatch.setattr(harness_agent_versions, "_run_preflight", preflight)
    submitted = SimpleNamespace(secret_set=SimpleNamespace(env={}), provider_secrets={})

    check = harness_agent_versions.check_creation_credentials(
        SimpleNamespace(id="org-1"),
        {
            "source": _GITHUB_SOURCE,
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        submitted,
        ([], [], 3, [], []),
        workspace=SimpleNamespace(id="ws-1"),
    )

    assert check.required_variable_names == ["SUPPORT_DB_URL"]
    assert asked == {
        "scans": 1,
        "scan": "ws-1",
        "preflight": "ws-1",
        "handed": ["SUPPORT_DB_URL"],
    }


def test_the_environment_maker_checks_the_creation_in_its_workspace(monkeypatch):
    seen = {}

    def check(*_args, workspace=None):
        seen["workspace"] = workspace
        return harness_agent_versions.CreationCheck(
            report={}, required_variable_names=[]
        )

    monkeypatch.setattr(harness_agent_versions, "check_creation_credentials", check)
    monkeypatch.setattr(
        harness_agent_versions,
        "submitted_credentials",
        lambda *_a, **_k: SimpleNamespace(),
    )
    monkeypatch.setattr(harness_provider, "_builds_connected_agent", lambda *_a: False)
    workspace = SimpleNamespace(id="ws-1")

    harness_provider._environment_agent_maker(
        SimpleNamespace(id="org-1"),
        {
            "source": _GITHUB_SOURCE,
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        {},
        None,
        None,
        workspace=workspace,
    )

    assert seen["workspace"] is workspace


def test_one_model_key_satisfies_code_that_reads_several(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        nullable_api_keys=["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
    )

    assert response.data["ready_to_submit"] is True
    assert by_id["credentials_present"]["status"] == "passed"
    requirements = {
        item["environment_name"]: item
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    }
    assert requirements["OPENAI_API_KEY"] == {
        "environment_name": "OPENAI_API_KEY",
        "provider": "OpenAI",
        "purpose": "OpenAI key for the agent's LLM",
        "required": True,
        "status": "configured",
    }
    assert requirements["ANTHROPIC_API_KEY"] == {
        "environment_name": "ANTHROPIC_API_KEY",
        "provider": "Anthropic",
        "purpose": "Anthropic key for the agent's LLM",
        "required": False,
        "status": "optional",
    }
    assert response.data["credentials"]["credential_choices"] == [
        {
            "id": "model_provider",
            "purpose": "Model provider API key",
            "satisfied": True,
            "options": [["ANTHROPIC_API_KEY"], ["OPENAI_API_KEY"]],
        }
    ]


def test_code_reading_several_model_keys_warns_until_one_is_given(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {},
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        nullable_api_keys=["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
    )

    assert response.data["ready_to_submit"] is False
    assert response.data["verdict"] == "warn"
    assert by_id["credentials_present"]["status"] == "warn"
    assert by_id["credentials_present"]["missing"] == [
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
    ]
    assert (
        by_id["credentials_present"]["detail"]
        == "Provide one of ANTHROPIC_API_KEY or OPENAI_API_KEY"
    )
    assert (
        by_id["credentials_present"]["fix"]
        == "Add one of ANTHROPIC_API_KEY or OPENAI_API_KEY under target credentials"
    )
    api_rows = [
        item
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    ]
    assert all(
        item["required"] is False and item["status"] == "optional" for item in api_rows
    )
    assert response.data["credentials"]["credential_choices"] == [
        {
            "id": "model_provider",
            "purpose": "Model provider API key",
            "satisfied": False,
            "options": [["ANTHROPIC_API_KEY"], ["OPENAI_API_KEY"]],
        }
    ]


def test_hard_python_reads_of_several_model_keys_stay_strictly_required(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        nullable_api_keys=[],
    )

    assert response.data["ready_to_submit"] is False
    assert response.data["verdict"] == "warn"
    assert by_id["credentials_present"]["status"] == "warn"
    assert by_id["credentials_present"]["missing"] == ["ANTHROPIC_API_KEY"]
    assert response.data["credentials"]["credential_choices"] == []
    requirements = {
        item["environment_name"]: item
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    }
    assert requirements["ANTHROPIC_API_KEY"]["required"] is True
    assert requirements["ANTHROPIC_API_KEY"]["status"] == "missing"


def test_gemini_and_agentcc_nullable_keys_form_an_or_choice(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {"GEMINI_API_KEY": agent_version_secret_ref("GEMINI_API_KEY")},
        ["AGENTCC_API_KEY", "GEMINI_API_KEY"],
        nullable_api_keys=["AGENTCC_API_KEY", "GEMINI_API_KEY"],
    )

    assert response.data["ready_to_submit"] is True
    assert by_id["credentials_present"]["status"] == "passed"
    assert response.data["credentials"]["credential_choices"] == [
        {
            "id": "model_provider",
            "purpose": "Model provider API key",
            "satisfied": True,
            "options": [["AGENTCC_API_KEY"], ["GEMINI_API_KEY"]],
        }
    ]


def test_a_voice_service_key_stays_required_beside_model_alternatives(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
        ["ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY", "OPENAI_API_KEY"],
        nullable_api_keys=["ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY", "OPENAI_API_KEY"],
    )

    assert response.data["ready_to_submit"] is False
    assert response.data["verdict"] == "warn"
    assert by_id["credentials_present"]["status"] == "warn"
    assert by_id["credentials_present"]["missing"] == ["DEEPGRAM_API_KEY"]

    empty_response, empty_by_id = _preflight_with_api_keys(
        {},
        ["ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY", "OPENAI_API_KEY"],
        nullable_api_keys=["ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY", "OPENAI_API_KEY"],
    )

    assert empty_response.data["ready_to_submit"] is False
    assert empty_response.data["verdict"] == "warn"
    assert empty_by_id["credentials_present"]["status"] == "warn"
    assert (
        empty_by_id["credentials_present"]["detail"]
        == "Missing required credentials: DEEPGRAM_API_KEY, one of ANTHROPIC_API_KEY or OPENAI_API_KEY"
    )
    assert (
        empty_by_id["credentials_present"]["fix"]
        == "Add DEEPGRAM_API_KEY, one of ANTHROPIC_API_KEY or OPENAI_API_KEY under target credentials"
    )


def test_a_model_key_the_code_does_not_read_does_not_satisfy_the_choice(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {"GEMINI_API_KEY": agent_version_secret_ref("GEMINI_API_KEY")},
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        nullable_api_keys=["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
    )

    assert response.data["ready_to_submit"] is False
    assert response.data["verdict"] == "warn"
    assert by_id["credentials_present"]["status"] == "warn"
    assert by_id["credentials_present"]["missing"] == [
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
    ]


def test_check_creation_credentials_enforces_nullable_choice_and_hard_reads(settings):
    from simulate.services.harness_agent_versions import (
        CredentialSet,
        SubmittedCredentials,
        check_creation_credentials,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    def _payload(refs):
        payload = _v1_payload()
        payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": refs}
        return payload

    nullable_scan = (
        [],
        [],
        4,
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
    )
    hard_scan = (
        [],
        [],
        4,
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        [],
    )
    with patch(
        "simulate.services.harness_provider._preflight_credential_probe",
        return_value=[],
    ):
        # Supplying one nullable LLM key passes creation and records only that key as required.
        ok = check_creation_credentials(
            None,
            _payload({"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}),
            SubmittedCredentials(
                secret_set=CredentialSet(env={"OPENAI_API_KEY": "sk-test"}),
                provider_secrets={},
            ),
            nullable_scan,
        )
        assert ok.required_variable_names == ["OPENAI_API_KEY"]
        assert ok.report["source_scan"]["nullable_api_keys"] == [
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
        ]

        # Supplying no LLM key fails creation with OR-phrased 422 error.
        with pytest.raises(HostedHarnessError) as missing_choice:
            check_creation_credentials(
                None,
                _payload({}),
                SubmittedCredentials(
                    secret_set=CredentialSet(env={}),
                    provider_secrets={},
                ),
                nullable_scan,
            )
        assert missing_choice.value.status_code == 422
        assert (
            missing_choice.value.message
            == "Missing credentials: one of ANTHROPIC_API_KEY or OPENAI_API_KEY"
        )

        # Hard Python reads still require both LLM keys at creation.
        with pytest.raises(HostedHarnessError) as missing_hard:
            check_creation_credentials(
                None,
                _payload(
                    {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
                ),
                SubmittedCredentials(
                    secret_set=CredentialSet(env={"OPENAI_API_KEY": "sk-test"}),
                    provider_secrets={},
                ),
                hard_scan,
            )
        assert missing_hard.value.status_code == 422
        assert missing_hard.value.message == "Missing credentials: ANTHROPIC_API_KEY"


def test_preflight_is_ready_for_a_selector_repo_when_the_agent_scan_lists_every_provider(
    settings,
):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    all_providers = [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
    ]
    selector_alternatives = [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GROQ_API_KEY",
    ]
    with patch(
        "simulate.services.harness_provider._scan_required_env_spec",
        return_value=(all_providers, []),
    ):
        response, by_id = _preflight_with_api_keys(
            {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
            all_providers,
            nullable_api_keys=selector_alternatives,
        )

    assert response.data["ready_to_submit"] is True
    assert by_id["credentials_present"]["status"] == "passed"
    assert by_id["credentials_present"]["missing"] == []
    assert response.data["missing_env_prompt"]["required"] == []


def test_creation_accepts_one_hard_model_key_beside_scan_listed_alternatives(settings):
    from simulate.services.harness_agent_versions import check_creation_credentials
    from simulate.services.hosted_harness import HostedHarnessError

    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    all_providers = [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
    ]
    selector_alternatives = [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GROQ_API_KEY",
    ]
    toolkit_scan = ([], [], 4, all_providers, [], selector_alternatives)

    with (
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
        patch(
            "simulate.services.harness_provider._scan_required_env_spec",
            return_value=(all_providers, []),
        ),
    ):
        ok = check_creation_credentials(
            None,
            _creation_payload(
                {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
            ),
            _submitted({"OPENAI_API_KEY": "sk-test"}),
            toolkit_scan,
        )
        with pytest.raises(HostedHarnessError) as refused:
            check_creation_credentials(
                None,
                _creation_payload({}),
                _submitted({}),
                toolkit_scan,
            )

    assert ok.required_variable_names == ["OPENAI_API_KEY"]
    assert refused.value.code == "agent_preflight_failed"
    assert refused.value.status_code == 422
    assert refused.value.message == "Missing credentials: OPENAI_API_KEY"


def test_scan_listed_alternatives_never_relax_hard_or_service_keys(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    source_keys = [
        "ANTHROPIC_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
        "TAVILY_API_KEY",
    ]
    nullable_keys = ["ANTHROPIC_API_KEY", "GROQ_API_KEY"]
    scan_required = [
        "ANTHROPIC_API_KEY",
        "DATABASE_URL",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
        "TAVILY_API_KEY",
    ]
    with patch(
        "simulate.services.harness_provider._scan_required_env_spec",
        return_value=(scan_required, []),
    ):
        response, by_id = _preflight_with_api_keys(
            {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
            source_keys,
            nullable_api_keys=nullable_keys,
        )

    assert response.data["ready_to_submit"] is False
    assert by_id["credentials_present"]["missing"] == [
        "DATABASE_URL",
        "TAVILY_API_KEY",
    ]


_FALLBACK_MODEL_KEYS = ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
_MODEL_PROVIDER_CHOICE = {
    "id": "model_provider",
    "purpose": "Model provider API key",
    "options": [["ANTHROPIC_API_KEY"], ["OPENAI_API_KEY"]],
}


def _creation_payload(refs):
    payload = _v1_payload()
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": refs}
    return payload


def _submitted(values):
    from simulate.services.harness_agent_versions import (
        CredentialSet,
        SubmittedCredentials,
    )

    return SubmittedCredentials(
        secret_set=CredentialSet(env=values), provider_secrets={}
    )


def test_model_keys_read_with_a_fallback_form_one_choice(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    given, given_by_id = _preflight_with_api_keys(
        {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
        [],
        optional_api_keys=_FALLBACK_MODEL_KEYS,
    )
    none, none_by_id = _preflight_with_api_keys(
        {}, [], optional_api_keys=_FALLBACK_MODEL_KEYS
    )

    assert given.data["ready_to_submit"] is True
    assert given_by_id["credentials_present"]["status"] == "passed"
    assert given.data["credentials"]["credential_choices"] == [
        {**_MODEL_PROVIDER_CHOICE, "satisfied": True}
    ]
    assert none.data["ready_to_submit"] is False
    assert none.data["verdict"] == "warn"
    assert none_by_id["credentials_present"]["status"] == "warn"
    assert none_by_id["credentials_present"]["missing"] == _FALLBACK_MODEL_KEYS
    assert none_by_id["credentials_present"]["detail"] == (
        "Provide one of ANTHROPIC_API_KEY or OPENAI_API_KEY"
    )
    assert none.data["credentials"]["credential_choices"] == [
        {**_MODEL_PROVIDER_CHOICE, "satisfied": False}
    ]
    assert all(
        item["required"] is False and item["status"] == "optional"
        for item in none.data["credentials"]["requirements"]
        if item["environment_name"] in _FALLBACK_MODEL_KEYS
    )


def test_creation_passes_with_one_fallback_model_key_and_fails_with_none(settings):
    from simulate.services.harness_agent_versions import check_creation_credentials
    from simulate.services.hosted_harness import HostedHarnessError

    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    fallback_scan = ([], [], 4, [], _FALLBACK_MODEL_KEYS, [])

    with patch(
        "simulate.services.harness_provider._preflight_credential_probe",
        return_value=[],
    ):
        ok = check_creation_credentials(
            None,
            _creation_payload(
                {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
            ),
            _submitted({"OPENAI_API_KEY": "sk-test"}),
            fallback_scan,
        )
        with pytest.raises(HostedHarnessError) as refused:
            check_creation_credentials(
                None, _creation_payload({}), _submitted({}), fallback_scan
            )

    assert ok.required_variable_names == ["OPENAI_API_KEY"]
    assert refused.value.code == "agent_preflight_failed"
    assert refused.value.status_code == 422
    assert refused.value.message == (
        "Missing credentials: one of ANTHROPIC_API_KEY or OPENAI_API_KEY"
    )


def test_a_lone_fallback_model_key_stays_optional_beside_a_hard_read(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    response, by_id = _preflight_with_api_keys(
        {}, ["ANTHROPIC_API_KEY"], optional_api_keys=["OPENAI_API_KEY"]
    )

    assert by_id["credentials_present"]["missing"] == ["ANTHROPIC_API_KEY"]
    assert response.data["credentials"]["credential_choices"] == []
    rows = {
        item["environment_name"]: (item["required"], item["status"])
        for item in response.data["credentials"]["requirements"]
        if item["environment_name"] in _FALLBACK_MODEL_KEYS
    }
    assert rows == {
        "ANTHROPIC_API_KEY": (True, "missing"),
        "OPENAI_API_KEY": (False, "optional"),
    }


def test_a_scan_required_key_the_code_reads_with_a_fallback_is_not_required():
    from simulate.services.harness_provider import _connector_credential_readiness

    payload = {
        "source": {"kind": "github", "repository": "acme/agent"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }
    choice = _connector_credential_readiness(
        payload,
        optional_source_api_keys=_FALLBACK_MODEL_KEYS,
        scan_required_envs=_FALLBACK_MODEL_KEYS,
    )
    lone = _connector_credential_readiness(
        payload,
        optional_source_api_keys=["DEEPGRAM_API_KEY"],
        scan_required_envs=["DEEPGRAM_API_KEY"],
    )

    assert choice["missing"] == _FALLBACK_MODEL_KEYS
    assert choice["report"]["credential_choices"] == [
        {**_MODEL_PROVIDER_CHOICE, "satisfied": False}
    ]
    assert not [item for item in choice["report"]["requirements"] if item["required"]]
    assert lone["missing"] == []
    assert [
        (item["environment_name"], item["required"], item["status"])
        for item in lone["report"]["requirements"]
        if item["environment_name"] == "DEEPGRAM_API_KEY"
    ] == [("DEEPGRAM_API_KEY", False, "optional")]


@pytest.mark.parametrize("read", ["optional", "nullable"])
def test_a_scan_required_model_key_stays_required_over_a_fallback_read(read):
    from simulate.services.harness_provider import _connector_credential_readiness

    payload = {
        "source": {"kind": "github", "repository": "acme/agent"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }
    reads = {f"{read}_source_api_keys": ["ANTHROPIC_API_KEY"]}

    missing = _connector_credential_readiness(
        payload, scan_required_envs=["ANTHROPIC_API_KEY"], **reads
    )
    held = _connector_credential_readiness(
        {
            **payload,
            "agent": {
                **payload["agent"],
                "secret_refs": {"ANTHROPIC_API_KEY": _secret_ref("ANTHROPIC_API_KEY")},
            },
        },
        scan_required_envs=["ANTHROPIC_API_KEY"],
        **reads,
    )

    def row(readiness):
        return [
            (item["required"], item["status"])
            for item in readiness["report"]["requirements"]
            if item["environment_name"] == "ANTHROPIC_API_KEY"
        ]

    assert missing["missing"] == ["ANTHROPIC_API_KEY"]
    assert missing["report"]["credential_choices"] == []
    assert row(missing) == [(True, "missing")]
    assert held["missing"] == []
    assert row(held) == [(True, "configured")]


def test_a_scan_required_non_model_key_read_with_a_fallback_stays_optional():
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        nullable_source_api_keys=["DEEPGRAM_API_KEY"],
        scan_required_envs=["DEEPGRAM_API_KEY"],
    )

    assert readiness["missing"] == []
    assert [
        (item["required"], item["status"])
        for item in readiness["report"]["requirements"]
        if item["environment_name"] == "DEEPGRAM_API_KEY"
    ] == [(False, "optional")]


def test_the_scan_still_decides_a_key_the_code_does_not_read_with_a_fallback():
    from simulate.services.harness_provider import _connector_credential_readiness

    payload = {
        "source": {"kind": "github", "repository": "acme/agent"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }
    readiness = _connector_credential_readiness(
        payload,
        source_api_keys=["ANTHROPIC_API_KEY"],
        optional_source_api_keys=["WEATHER_API_KEY"],
        scan_required_envs=["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "WEATHER_API_KEY"],
    )

    assert readiness["missing"] == [
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "WEATHER_API_KEY",
    ]
    assert readiness["report"]["credential_choices"] == []
    assert all(
        item["required"]
        for item in readiness["report"]["requirements"]
        if item["environment_name"] in readiness["missing"]
    )


def test_a_rejected_optional_key_still_fails_the_creation(settings):
    from simulate.services.harness_agent_versions import check_creation_credentials
    from simulate.services.hosted_harness import HostedHarnessError

    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    rejected = {
        "provider": "openai",
        "label": "OpenAI",
        "aliases": ["OPENAI_API_KEY"],
        "ok": False,
        "rejected": True,
        "message": "OpenAI rejected the key",
    }

    with patch(
        "simulate.services.harness_provider._preflight_credential_probe",
        return_value=[rejected],
    ):
        with pytest.raises(HostedHarnessError) as refused:
            check_creation_credentials(
                None,
                _creation_payload(
                    {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
                ),
                _submitted({"OPENAI_API_KEY": "sk-bad"}),
                ([], [], 4, [], ["OPENAI_API_KEY"], []),
            )

    assert refused.value.code == "agent_preflight_failed"
    assert refused.value.status_code == 422
    report = refused.value.details["preflight_report"]
    assert report["missing"] == []
    assert report["rejected"] == ["OPENAI_API_KEY"]


@pytest.mark.django_db
def test_source_upload_rejects_a_lone_archive(user):
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.post(
        "/simulate/api/harness-jobs/sources/",
        {
            "files": [SimpleUploadedFile("agent.zip", b"PK\x03\x04")],
            "paths": ["agent.zip"],
            "name": "agent",
        },
        format="multipart",
    )

    assert response.status_code == 400
    assert "archives are not supported" in response.json()["detail"]


def test_source_upload_reports_the_request_limit_including_framing():
    limit = (
        harness_provider._SOURCE_UPLOAD_MAX_BYTES
        + harness_provider._SOURCE_UPLOAD_FRAMING_BYTES
    )
    request = SimpleNamespace(META={"CONTENT_LENGTH": str(limit)})
    assert harness_provider._oversized_upload(request) is None

    request.META["CONTENT_LENGTH"] = str(limit + 1)
    response = harness_provider._oversized_upload(request)
    assert response is not None
    assert response.status_code == 413
    assert response.data["detail"] == (
        f"source upload request may not exceed {limit // (1024 * 1024)} MiB"
    )


def test_source_upload_reports_the_configured_field_limit(rf, settings):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 64
    request = rf.post("/simulate/api/harness-jobs/sources/", {"paths": "x" * 65})

    response = harness_provider._unparsable_upload(request)
    assert response is not None
    assert response.status_code == 413
    assert response.data["detail"] == "source upload fields may not exceed 64 bytes"


_SOURCE_STORES = [
    ("hosted", "simulate.services.hosted_harness_gateway.store_source_archive"),
    ("sandbox", "simulate.services.harness_sandbox.HarnessSandboxClient.upload_source"),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("provider", "store"), _SOURCE_STORES)
def test_source_upload_accepts_exactly_the_file_limit(user, provider, store):
    """1000 files, as the frontend's MAX_UPLOAD_FILES allows, each with its path."""
    client = APIClient()
    client.force_authenticate(user=user)
    paths = [f"src/f{i}.py" for i in range(1000)]
    expected = {"source_id": str(uuid4()), "name": "agent", "file_count": 1000}

    with (
        override_settings(HARNESS_PROVIDER=provider),
        patch(store, return_value={**expected, "source_fingerprint": None}) as put,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/sources/",
            {
                "files": [SimpleUploadedFile(f"f{i}.py", b"x") for i in range(1000)],
                "paths": paths,
                "name": "agent",
            },
            format="multipart",
        )

    assert response.status_code == 201, response.content[:200]
    assert response.json()["file_count"] == 1000
    assert put.call_args.args[-2:] == (paths, "agent")


@pytest.mark.django_db
@pytest.mark.parametrize(("provider", "store"), _SOURCE_STORES)
@pytest.mark.parametrize("over", ["files", "fields"])
def test_source_upload_over_the_part_limits_is_a_json_error(
    user, settings, provider, store, over
):
    client = APIClient()
    client.force_authenticate(user=user)
    if over == "files":
        count = settings.DATA_UPLOAD_MAX_NUMBER_FILES + 1
        files = [SimpleUploadedFile(f"f{i}.py", b"x") for i in range(count)]
    else:
        count = settings.DATA_UPLOAD_MAX_NUMBER_FIELDS + 10
        files = [SimpleUploadedFile("f0.py", b"x")]

    with override_settings(HARNESS_PROVIDER=provider), patch(store) as put:
        response = client.post(
            "/simulate/api/harness-jobs/sources/",
            {
                "files": files,
                "paths": [f"src/f{i}.py" for i in range(count)],
                "name": "agent",
            },
            format="multipart",
        )

    assert response.status_code == 400
    assert response["Content-Type"].startswith("application/json")
    body = response.json()
    assert {"status", "type", "code", "detail", "message"} <= set(body)
    assert body["status"] is False
    assert body["code"] == "source_file_limit_exceeded"
    assert "at most 1000 files" in body["detail"]
    put.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("error", "expected_code", "expected_retryable"),
    [
        (
            PrivateStorageConfigurationError("https://storage.example.test/bucket/key"),
            "storage_configuration_error",
            False,
        ),
        (
            S3Error(
                None,
                "AccessDenied",
                "denied at https://storage.example.test/bucket/key",
                "resource",
                "request",
                "host",
            ),
            "storage_unavailable",
            True,
        ),
        (
            MaxRetryError(None, "https://storage.example.test/bucket/key"),
            "storage_unavailable",
            True,
        ),
    ],
    ids=["misconfigured", "s3-error", "transport-retry-exhausted"],
)
@pytest.mark.parametrize("shape", ["folder", "zip"])
def test_source_upload_storage_failure_is_a_json_503(
    user, caplog, error, expected_code, expected_retryable, shape
):
    """Storage outages and private-bucket misconfiguration return a 503 JSON error, not HTML 500."""
    client = APIClient()
    client.force_authenticate(user=user)
    if shape == "folder":
        payload = {
            "files": [SimpleUploadedFile("hello.py", b"print('hi')\n")],
            "paths": ["hello.py"],
            "name": "agent",
        }
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("hello.py", "print('hi')\n")
        payload = {
            "archive": SimpleUploadedFile(
                "agent.zip", buf.getvalue(), content_type="application/zip"
            ),
        }

    with (
        override_settings(HARNESS_PROVIDER="hosted"),
        patch(
            "simulate.services.hosted_harness_gateway.put_private_object",
            side_effect=error,
        ) as put,
        caplog.at_level(logging.ERROR, logger="simulate.services.harness_provider"),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/sources/",
            payload,
            format="multipart",
        )

    assert response.status_code == 503
    assert response["Content-Type"].startswith("application/json")
    body = response.json()
    assert body["error"] == expected_code
    assert body["retryable"] is expected_retryable
    assert body["message"]
    assert b"storage.example.test" not in response.content
    put.assert_called_once()
    error_records = [
        r
        for r in caplog.records
        if r.name == "simulate.services.harness_provider" and r.levelno == logging.ERROR
    ]
    assert len(error_records) == 1
    assert type(error).__name__ in error_records[0].getMessage()
    assert "storage.example.test" not in error_records[0].getMessage()
    if isinstance(error, S3Error):
        assert "code=AccessDenied" in error_records[0].getMessage()


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
def test_environments_list_reports_absent_contract_as_null(user, workspace):
    create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key="env-list-1",
        workspace=workspace,
    )
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(
        "/simulate/api/harness-environments/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200
    row = response.json()["results"][0]
    assert row["name"] == "agent"
    assert row["source_kind"] == "github"
    assert row["status"] == "building"
    assert row["tools_count"] is None
    assert row["description"] is None
    assert row["scenario_count"] == 10


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
def test_environment_detail_preserves_data_schema_for_contract_ui(user, workspace):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key="env-detail-schema",
        workspace=workspace,
    )
    job.stage_outputs = [
        {
            "kind": "contract",
            "data": {
                "agent": "support-agent",
                "one_liner": "Looks orders up",
                "modality": "chat",
                "domain": {"id": "order-support", "label": "Order Support"},
                "tools": [
                    {
                        "name": "lookup_order",
                        "args": ["order_id"],
                        "origin": {
                            "kind": "code",
                            "path": "support/tools.py",
                            "line": 4,
                        },
                    }
                ],
                "tool_entrypoints": [
                    {
                        "tool": "lookup_order",
                        "mode": "import",
                        "module": "support.tools",
                        "callable": "lookup_order",
                        "source": {
                            "path": "support/tools.py",
                            "line_start": 4,
                            "line_end": 5,
                            "code": "def lookup_order(order_id):\n    return orders[order_id]",
                        },
                    }
                ],
                "data_store": {
                    "kind": "postgres",
                    "host": "orders-db",
                    "database": "support",
                },
                "data_schema": {
                    "orders": {
                        "id": "TEXT PRIMARY KEY",
                        "status": "TEXT NOT NULL",
                    }
                },
                "data_schema_columns": {
                    "orders": [
                        {"name": "id", "type": "TEXT", "pk": True, "nullable": False}
                    ]
                },
            },
        }
    ]
    job.state = job.State.COMPLETED
    job.current_stage = "completed"
    job.save(update_fields=["stage_outputs", "state", "current_stage", "updated_at"])
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(
        f"/simulate/api/harness-environments/{job.id}/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200, response.content
    contract = response.json()["contract"]
    assert contract["data_store"]["database"] == "support"
    assert contract["data_schema"] == {
        "orders": {"id": "TEXT PRIMARY KEY", "status": "TEXT NOT NULL"}
    }
    assert contract["domain"]["label"] == "Order Support"
    assert contract["data_schema_columns"]["orders"][0]["pk"] is True
    assert contract["tools"][0]["origin"]["path"] == "support/tools.py"
    assert contract["tool_entrypoints"][0]["source"]["line_start"] == 4
    assert contract["tool_entrypoints"][0]["callable"] == "lookup_order"


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
def test_environments_list_sorts_undated_rows_last(user, workspace):
    undated, _ = create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key="env-list-undated",
        workspace=workspace,
    )
    dated, _ = create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key="env-list-dated",
        workspace=workspace,
    )
    undated.content_updated_at = None
    undated.save(update_fields=["content_updated_at", "updated_at"])
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(
        "/simulate/api/harness-environments/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert [row["id"] for row in response.json()["results"]] == [
        str(dated.id),
        str(undated.id),
    ]


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
def test_environments_delete_hides_the_row(user, workspace):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key="env-delete",
        workspace=workspace,
    )
    job.state = job.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])
    client = APIClient()
    client.force_authenticate(user=user)

    deleted = client.delete(
        f"/simulate/api/harness-environments/{job.id}/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    listed = client.get(
        "/simulate/api/harness-environments/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert deleted.status_code == 204
    assert listed.json()["count"] == 0


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="daytona")
def test_deleting_environment_cancels_active_selected_run(user, workspace):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="delete-selected-run-environment",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Selected Run suite",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "scenario-a",
                    "name": "A",
                    "role": "customer",
                    "situation": "A customer needs help.",
                    "outcome": "The customer gets help.",
                    "persona": {"name": "A"},
                }
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    metadata = dict(payload.get("metadata") or {})
    metadata["authoring_object_key"] = "harness/environments/authored.tar.gz"
    payload["metadata"] = metadata
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    child, created = create_selected_harness_run(
        environment,
        scenario_keys=["scenario-a"],
        trials=1,
        idempotency_key="active-selected-run",
    )
    assert created is True
    child.state = HostedHarnessJob.State.RUNNING
    child.current_stage = "running"
    child.save(update_fields=["state", "current_stage", "updated_at"])
    child.test_execution.status = SimulationTestExecution.ExecutionStatus.RUNNING
    child.test_execution.save(update_fields=["status", "updated_at"])

    client = APIClient()
    client.force_authenticate(user=user)
    with patch(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
    ) as cancel:
        deleted = client.delete(
            f"/simulate/api/harness-environments/{environment.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    environment.refresh_from_db()
    child.refresh_from_db()
    assert deleted.status_code == 204
    assert environment.deleted is True
    assert child.state == HostedHarnessJob.State.CLEANING_UP
    assert child.cancel_reason == "environment_deleted"
    assert child.cancel_requested_at is not None
    cancel.assert_called_once_with(str(child.id))

    with pytest.raises(HostedHarnessError) as error:
        create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="submission-after-delete",
        )
    assert error.value.code == "environment_not_ready"
    assert environment.simulation_runs.count() == 1


@pytest.mark.django_db
def test_selected_run_returns_structured_usage_limit_response(
    user, workspace, auth_client
):
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="authored-environment-at-limit",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Limit suite",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": "scenario-a",
                    "name": "A",
                    "role": "customer",
                    "situation": "First situation",
                    "outcome": "First outcome",
                    "persona": {"name": "A"},
                }
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/authored.tar.gz",
    }
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    refusal = CheckResult(
        allowed=False,
        error_code="ENTITLEMENT_LIMIT",
        dimension="voice_minutes",
        reason="No voice minutes left this cycle",
        current_usage=120,
        limit=120,
    )
    with (
        patch(
            "simulate.services.harness_usage.require_harness_call_usage",
            side_effect=UsageLimitExceeded(refusal),
        ) as usage,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        response = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="submission-at-limit",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 402, response.content
    assert response.json()["error_code"] == "ENTITLEMENT_LIMIT"
    assert response.json()["dimension"] == "voice_minutes"
    assert response.json()["current_usage"] == 120
    assert usage.call_args.args[0].id == environment.id
    start.assert_not_called()
    assert environment.simulation_runs.count() == 0

    # A refused submission consumes nothing: the same key launches once the
    # limit lifts.
    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow"
    ) as start:
        retried = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="submission-at-limit",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert retried.status_code == 202, retried.content
    assert start.call_count == 1
    assert environment.simulation_runs.count() == 1


@pytest.mark.django_db
def test_selected_run_size_cap_comes_from_settings(user, workspace):
    """``HARNESS_MAX_EXECUTIONS_PER_RUN`` bounds selected scenarios × trials."""

    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=2),
        idempotency_key="capped-environment",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Capped Run suite",
            "modality": "text",
            "personas": [
                {"scenario_key": "scenario-a", "name": "A", "persona": {"name": "A"}},
                {"scenario_key": "scenario-b", "name": "B", "persona": {"name": "B"}},
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    metadata = dict(payload.get("metadata") or {})
    metadata["authoring_object_key"] = "harness/environments/authored.tar.gz"
    payload["metadata"] = metadata
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    with override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=3):
        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=["scenario-a", "scenario-b"],
                trials=2,
                idempotency_key="four-executions",
            )
    assert refused.value.code == "run_too_large"
    assert refused.value.status_code == 400
    assert "3" in refused.value.message
    assert "4" in refused.value.message
    assert "select fewer scenarios" in refused.value.message

    with override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=4):
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a", "scenario-b"],
            trials=2,
            idempotency_key="four-executions",
        )
    assert created is True
    assert run.test_execution.trials == 2


def test_max_executions_per_run_reads_the_setting_with_no_fallback(settings):
    settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 1234
    assert max_executions_per_run() == 1234


@pytest.mark.django_db
def test_selected_run_rejects_duration_over_e2b_lifetime(user, workspace):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=3),
        idempotency_key="e2b-lifetime-environment",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "E2B lifetime suite",
            "modality": "text",
            "personas": [
                {"scenario_key": "scenario-a", "name": "A", "persona": {"name": "A"}},
                {"scenario_key": "scenario-b", "name": "B", "persona": {"name": "B"}},
                {"scenario_key": "scenario-c", "name": "C", "persona": {"name": "C"}},
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    metadata = dict(payload.get("metadata") or {})
    metadata["authoring_object_key"] = "harness/environments/authored.tar.gz"
    payload["metadata"] = metadata
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    with override_settings(
        HOSTED_SANDBOX_PROVIDER="e2b",
        ALK_E2B_MAX_TTL_SECONDS=7200,
        ALK_E2B_TEMPLATE_CPU_UNITS=4,
        ALK_E2B_TEMPLATE_MEMORY_MB=8192,
        ALK_E2B_TEMPLATE_DISK_GB=10,
    ):
        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=["scenario-a", "scenario-b", "scenario-c"],
                trials=7,
                idempotency_key="overlong-e2b-run",
            )

        assert not environment.simulation_runs.exists()
        assert not environment.run_test.executions.exists()
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a", "scenario-b"],
            trials=10,
            idempotency_key="exact-lifetime-run",
        )

    assert created
    assert run.payload["runtime"]["max_duration_seconds"] == 7200
    assert refused.value.code == "run_too_large"
    assert refused.value.status_code == 400
    assert "20 executions" in refused.value.message


_E2B_PARALLEL: dict[str, object] = {
    "HOSTED_SANDBOX_PROVIDER": "e2b",
    "ALK_E2B_MAX_TTL_SECONDS": 1800,
    "ALK_E2B_TEMPLATE_REFERENCE": "alk-hosted-e2b:build-1",
    "ALK_E2B_TEMPLATE_BUILD_ID": "build-1",
    "ALK_E2B_TEMPLATE_CPU_UNITS": 4,
    "ALK_E2B_TEMPLATE_MEMORY_MB": 8192,
    "ALK_E2B_TEMPLATE_DISK_GB": 10,
    "HARNESS_RESOURCE_PROFILES": [],
    "HARNESS_PARALLELISM_ENABLED": True,
    "HARNESS_PARALLEL_SNAPSHOT_DIGESTS": ["build-1"],
}


def _authored_three_scenarios(user, workspace, key: str, parallelism: int = 1):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=3),
        idempotency_key=key,
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "E2B lifetime suite",
            "modality": "text",
            "personas": [
                {"scenario_key": "scenario-a", "name": "A", "persona": {"name": "A"}},
                {"scenario_key": "scenario-b", "name": "B", "persona": {"name": "B"}},
                {"scenario_key": "scenario-c", "name": "C", "persona": {"name": "C"}},
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["runtime"] = {**payload["runtime"], "parallelism": parallelism}
    metadata = dict(payload.get("metadata") or {})
    metadata["authoring_object_key"] = "harness/environments/authored.tar.gz"
    payload["metadata"] = metadata
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    return environment


@pytest.mark.django_db
def test_selected_run_duration_counts_admitted_parallel_slots(user, workspace):
    environment = _authored_three_scenarios(
        user, workspace, "e2b-parallel-slots-env", parallelism=4
    )

    with override_settings(**_E2B_PARALLEL):
        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=["scenario-a", "scenario-b", "scenario-c"],
                trials=7,
                idempotency_key="overlong-parallel-e2b-run",
            )

        assert not environment.simulation_runs.exists()
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a", "scenario-b"],
            trials=10,
            idempotency_key="exact-parallel-e2b-run",
        )

    assert refused.value.code == "run_too_large"
    assert refused.value.status_code == 400
    assert "20 executions" in refused.value.message
    assert created is True
    assert run.payload["runtime"]["max_duration_seconds"] == 1800
    assert run.payload["runtime"]["parallelism"] == 4


@pytest.mark.django_db
def test_selected_run_parallelism_argument_counts_before_the_estimate(user, workspace):
    environment = _authored_three_scenarios(
        user, workspace, "e2b-parallel-arg-env", parallelism=1
    )

    with override_settings(**_E2B_PARALLEL):
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a", "scenario-b"],
            trials=10,
            parallelism=4,
            idempotency_key="parallel-arg-run",
        )

    assert created is True
    assert run.payload["runtime"]["max_duration_seconds"] == 1800
    assert run.payload["runtime"]["parallelism"] == 4


@pytest.mark.django_db
@pytest.mark.parametrize(
    "denial",
    [
        {"HARNESS_PARALLELISM_ENABLED": False},
        {"HARNESS_PARALLEL_SNAPSHOT_DIGESTS": ["other-build"]},
    ],
)
def test_selected_run_estimate_uses_one_slot_when_parallelism_is_not_admitted(
    user, workspace, denial
):
    environment = _authored_three_scenarios(
        user, workspace, "e2b-parallel-denied-env", parallelism=4
    )

    with override_settings(**{**_E2B_PARALLEL, **denial}):
        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=["scenario-a", "scenario-b"],
                trials=10,
                idempotency_key="denied-parallel-run",
            )

    assert refused.value.code == "run_too_large"
    assert refused.value.status_code == 400
    assert "5 executions" in refused.value.message
    assert not environment.simulation_runs.exists()


@pytest.mark.django_db
def test_selected_run_refuses_when_sandbox_capacity_is_unavailable(user, workspace):
    environment = _authored_three_scenarios(
        user, workspace, "e2b-no-capacity-env", parallelism=4
    )
    vapi_only_profile = [
        {
            "name": "p",
            "connectors": ["vapi"],
            "cpu_units": 4,
            "memory_mb": 8192,
            "disk_gb": 10,
            "max_parallelism": 4,
            "snapshot_name": "s",
            "snapshot_digest": "build-1",
        }
    ]

    with override_settings(
        **{**_E2B_PARALLEL, "HARNESS_RESOURCE_PROFILES": vapi_only_profile}
    ):
        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=["scenario-a"],
                trials=1,
                idempotency_key="unavailable-capacity-run",
            )

    assert refused.value.code == "sandbox_capacity_unavailable"
    assert refused.value.status_code == 503
    assert not environment.simulation_runs.exists()


def test_sandbox_preflight_answers_every_declared_field():
    from simulate.serializers.harness_job import HarnessPreflightResponseSerializer
    from simulate.services.harness_provider import _sandbox_preflight_body

    body = _sandbox_preflight_body(
        {
            "source": {"kind": "github"},
            "agent": {"connector": "auto"},
            "runtime": {"parallelism": 1},
        },
        {
            "ready_to_submit": True,
            "credentials": {
                "requirements": [
                    {
                        "environment_name": "GOOGLE_APPLICATION_CREDENTIALS",
                        "kind": "file",
                        "required": True,
                        "status": "configured",
                    }
                ]
            },
            "packaging": {},
        },
    )

    declared = {
        name
        for name, field in HarnessPreflightResponseSerializer().fields.items()
        if field.required
    }
    assert declared <= set(body)
    assert body["rejected"] == []
    assert body["credential_files"] == ["GOOGLE_APPLICATION_CREDENTIALS"]


def test_readiness_names_the_provider_and_purpose_of_each_key():
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "livekit", "config": {}, "secret_refs": {}},
        },
        source_api_keys=["OPENAI_API_KEY", "DEEPGRAM_API_KEY", "WEATHER_API_KEY"],
        optional_source_api_keys=[
            "AGENTCC_API_KEY",
            "CARTESIA_API_KEY",
            "ELEVEN_API_KEY",
        ],
        scan_required_envs=["ANTHROPIC_API_KEY", "GEMINI_API_KEY", "CRM_TOKEN"],
    )

    labels = {
        item["environment_name"]: (item.get("provider"), item["purpose"])
        for item in readiness["report"]["requirements"]
    }
    assert labels == {
        "LIVEKIT_URL": ("LiveKit", "LiveKit credentials to reach the agent"),
        "LIVEKIT_API_KEY": ("LiveKit", "LiveKit credentials to reach the agent"),
        "LIVEKIT_API_SECRET": ("LiveKit", "LiveKit credentials to reach the agent"),
        "AGENTCC_API_KEY": (
            "Agent Command Center",
            "Agent Command Center key for the agent's LLM",
        ),
        "ANTHROPIC_API_KEY": ("Anthropic", "Anthropic key for the agent's LLM"),
        "CARTESIA_API_KEY": ("Cartesia", "Cartesia key for text-to-speech"),
        "CRM_TOKEN": (None, "API key the agent's code reads"),
        "DEEPGRAM_API_KEY": ("Deepgram", "Deepgram key for speech-to-text"),
        "ELEVEN_API_KEY": ("ElevenLabs", "ElevenLabs key for text-to-speech"),
        "GEMINI_API_KEY": ("Gemini", "Gemini key for the agent's LLM"),
        "OPENAI_API_KEY": ("OpenAI", "OpenAI key for the agent's LLM"),
    }
    optional = {"AGENTCC_API_KEY", "CARTESIA_API_KEY", "ELEVEN_API_KEY"}
    assert {
        item["environment_name"]
        for item in readiness["report"]["requirements"]
        if not item["required"]
    } == optional
    assert sorted(readiness["missing"]) == sorted(set(labels) - optional)
    messages = {
        item["environment_name"]: item.get("message")
        for item in readiness["report"]["requirements"]
    }
    assert messages["CARTESIA_API_KEY"] is None
    assert messages["DEEPGRAM_API_KEY"] == (
        "Deepgram key for speech-to-text is missing. Add it to connect and build."
    )
    assert messages["LIVEKIT_URL"] == (
        "LiveKit credentials to reach the agent are missing."
        " Add them to connect and build."
    )
    assert messages["CRM_TOKEN"] == (
        "CRM_TOKEN is missing. Add it to connect and build."
    )


def test_a_provided_key_carries_no_missing_message():
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        {
            "source": {
                "kind": "github",
                "repository": "acme/agent",
            },
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {"OPENAI_API_KEY": _secret_ref("OPENAI_API_KEY")},
            },
        },
        source_api_keys=["OPENAI_API_KEY"],
    )

    [row] = [
        item
        for item in readiness["report"]["requirements"]
        if item["environment_name"] == "OPENAI_API_KEY"
    ]
    assert row == {
        "environment_name": "OPENAI_API_KEY",
        "provider": "OpenAI",
        "purpose": "OpenAI key for the agent's LLM",
        "required": True,
        "status": "configured",
    }

    inline_only = _connector_credential_readiness(
        {
            "source": {
                "kind": "github",
                "repository": "acme/agent",
                "environment_values": {"OPENAI_API_KEY": "sk-test"},
            },
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=["OPENAI_API_KEY"],
    )
    assert inline_only["missing"] == ["OPENAI_API_KEY"]


def test_hosted_lifetimes_fit_a_limit_between_the_two_defaults():
    lifetimes = resolve_hosted_lifetimes({"ALK_E2B_MAX_TTL_SECONDS": "10000"})

    assert lifetimes.authoring_max_duration_seconds == 4850
    assert lifetimes.authoring_timeout_seconds == 5150
    assert lifetimes.sandbox_ttl_seconds == 7200


def test_hosted_lifetimes_keep_an_authoring_timeout_set_alone():
    lifetimes = resolve_hosted_lifetimes(
        {"ALK_E2B_MAX_TTL_SECONDS": "3600", "ALK_HOSTED_AUTHORING_TIMEOUT": "3000"}
    )

    assert lifetimes.authoring_max_duration_seconds == 1650
    assert lifetimes.authoring_timeout_seconds == 3000
    assert lifetimes.sandbox_ttl_seconds == 3600


def test_all_hosted_intake_serializers_accept_fi_vars_and_reject_reserved_case_insensitively():
    from simulate.serializers.harness_environment import HarnessSecretCompareSerializer
    from simulate.serializers.harness_job import (
        HarnessAgentSerializer,
        HarnessSourceSerializer,
    )
    from simulate.serializers.requests.agent_connect import (
        AgentConnectRequestSerializer,
    )
    from simulate.serializers.requests.agent_version import (
        AgentVersionChangeRequestSerializer,
    )
    from simulate.serializers.requests.test_execution import (
        CallExecutionRerunSerializer,
    )

    fi_values = {
        "FI_API_KEY": "customer-fi-key",
        "FI_SECRET_KEY": "customer-fi-secret",
        "FI_BASE_URL": "https://fi.acme.example",
    }

    connect_ok = AgentConnectRequestSerializer(
        data={
            "kind": "github",
            "repository": "acme/agent",
            "name": "agent",
            "env_values": fi_values,
        }
    )
    assert connect_ok.is_valid(), connect_ok.errors

    connect_bad = AgentConnectRequestSerializer(
        data={
            "kind": "github",
            "repository": "acme/agent",
            "name": "agent",
            "env_values": {"harness_observability_api_key": "x"},
        }
    )
    assert not connect_bad.is_valid()
    assert "env_values" in connect_bad.errors

    version_ok = AgentVersionChangeRequestSerializer(
        data={"kind": "credentials", "secret_values": fi_values}
    )
    assert version_ok.is_valid(), version_ok.errors

    version_bad = AgentVersionChangeRequestSerializer(
        data={
            "kind": "credentials",
            "secret_values": {"HARNESS_OBSERVABILITY_URL": "https://x.invalid"},
        }
    )
    assert not version_bad.is_valid()
    assert "secret_values" in version_bad.errors

    source_ok = HarnessSourceSerializer(
        data={
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "environment_values": {
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "https://traces.acme.example",
                "LOG_LEVEL": "info",
            },
        }
    )
    assert source_ok.is_valid(), source_ok.errors

    for bad_name in (
        "HARNESS_OBSERVABILITY_API_KEY",
        "harness_platform_url",
        "alk_secret",
    ):
        source_bad = HarnessSourceSerializer(
            data={
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "environment_values": {bad_name: "attempt"},
            }
        )
        assert not source_bad.is_valid(), bad_name
        assert "environment_values" in source_bad.errors

    for secret_name in (
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "fi_api_key",
        "OPENAI_API_KEY",
        "API_TOKEN",
        "DATABASE_PASSWORD",
    ):
        source_secret = HarnessSourceSerializer(
            data={
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "environment_values": {secret_name: "plaintext-secret-value"},
            }
        )
        assert not source_secret.is_valid(), secret_name
        assert "environment_values" in source_secret.errors
        err_text = str(source_secret.errors["environment_values"])
        assert "secret_values" in err_text
        assert secret_name in err_text
        assert "plaintext-secret-value" not in err_text

    ref = {
        "manager": "platform-vault",
        "key": "secret-id",
        "purpose": "target_provider",
    }
    agent_ok = HarnessAgentSerializer(
        data={"connector": "auto", "secret_refs": dict.fromkeys(fi_values, ref)}
    )
    assert agent_ok.is_valid(), agent_ok.errors

    for bad_alias in (
        "HARNESS_OBSERVABILITY_API_KEY",
        "harness_observability_url",
        "alk_internal",
        "simulator_llm_model",
    ):
        agent_bad = HarnessAgentSerializer(
            data={"connector": "auto", "secret_refs": {bad_alias: ref}}
        )
        assert not agent_bad.is_valid(), bad_alias
        assert "secret_refs" in agent_bad.errors

    compare_ok = HarnessSecretCompareSerializer(
        data={"values": {**fi_values, "FI_BASE_URL": ""}}
    )
    assert compare_ok.is_valid(), compare_ok.errors

    compare_bad = HarnessSecretCompareSerializer(
        data={"values": {"harness_observability_project": "p"}}
    )
    assert not compare_bad.is_valid()

    rerun_ok = CallExecutionRerunSerializer(
        data={
            "rerun_type": "call_and_eval",
            "select_all": True,
            "environment_values": {**fi_values, "FI_BASE_URL": ""},
        }
    )
    assert rerun_ok.is_valid(), rerun_ok.errors

    for bad_rerun_name in ("harness_observability_api_key", "alk_token"):
        rerun_bad = CallExecutionRerunSerializer(
            data={
                "rerun_type": "call_and_eval",
                "select_all": True,
                "environment_values": {bad_rerun_name: "x"},
            }
        )
        assert not rerun_bad.is_valid(), bad_rerun_name
        assert "environment_values" in rerun_bad.errors


@pytest.mark.parametrize(
    "name",
    [
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "DEEPSEEK_API_KEY",
        "MOONSHOT_API_KEY",
        "OPENROUTER_API_KEY",
        "TOGETHER_API_KEY",
        "FIREWORKS_API_KEY",
        "XAI_API_KEY",
        "CEREBRAS_API_KEY",
        "PERPLEXITY_API_KEY",
    ],
)
def test_an_unprobed_model_key_groups_with_model_keys_and_waives_no_vertex_file(name):
    from simulate.services.harness_credential_probes import (
        LLM_API_KEYS,
        MODEL_PROVIDER_API_KEYS,
        VALIDATED_API_KEYS,
        probed_names,
    )
    from simulate.services.harness_provider import (
        _connector_credential_readiness,
        _required_credential_files,
    )

    assert name in MODEL_PROVIDER_API_KEYS
    assert name not in LLM_API_KEYS
    assert name not in VALIDATED_API_KEYS
    assert name not in probed_names("gemini")
    assert _required_credential_files(
        {"GOOGLE_APPLICATION_CREDENTIALS_JSON"}, [name], {name}
    ) == {"GOOGLE_APPLICATION_CREDENTIALS_JSON"}

    payload = {
        "source": {"kind": "github", "repository": "acme/agent"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }
    lone = _connector_credential_readiness(payload, optional_source_api_keys=[name])
    either = _connector_credential_readiness(
        payload, optional_source_api_keys=[name, "OPENAI_API_KEY"]
    )

    assert lone["missing"] == []
    assert lone["report"]["credential_choices"] == []
    assert either["report"]["credential_choices"] == [
        {
            **_MODEL_PROVIDER_CHOICE,
            "satisfied": False,
            "options": sorted([[name], ["OPENAI_API_KEY"]]),
        }
    ]


def test_a_google_key_is_asked_for_as_the_agents_llm_key():
    from simulate.services.harness_credential_probes import CREDENTIAL_PURPOSES

    assert CREDENTIAL_PURPOSES["GOOGLE_API_KEY"][:2] == (
        "Google",
        "Google key for the agent's LLM",
    )


def _source_tarball(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"source/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("payload", "entry"),
    [
        ({"source": {"entry": " src/server.ts "}}, "src/server.ts"),
        ({"metadata": {"agent_entry": "../outside.ts"}}, "../outside.ts"),
        ({"agent": {"config": {"entry": "main.py"}}}, "main.py"),
        ({"metadata": {"agent_entry": "  "}, "source": {"entry": "app.py"}}, "app.py"),
        ({"metadata": {"agent_entry": "a.py"}, "source": {"entry": "b.py"}}, "a.py"),
        ({"source": {}, "metadata": {}}, ""),
    ],
)
def test_the_picked_entry_is_read_as_written(payload, entry):
    assert harness_provider._picked_entry_text(payload) == entry


def test_the_entry_check_blocks_a_picked_file_missing_from_the_source(monkeypatch):
    archive = _source_tarball({"src/server.ts": "export const s = 1;\n"})
    monkeypatch.setattr(
        harness_provider,
        "_acquire_preflight_source_archive",
        lambda *_args: archive,
    )

    check = harness_provider._entry_check(
        None, {"source": {"kind": "archive"}}, "src/missing.ts"
    )

    assert check["status"] == "block"
    assert check["detail"] == "We can't find src/missing.ts in the source."


def test_the_entry_check_passes_a_picked_file_in_the_source(monkeypatch):
    archive = _source_tarball({"src/server.ts": "export const s = 1;\n"})
    monkeypatch.setattr(
        harness_provider,
        "_acquire_preflight_source_archive",
        lambda *_args: archive,
    )

    check = harness_provider._entry_check(
        None, {"source": {"kind": "archive"}}, "src/server.ts"
    )

    assert check["status"] == "pass"


def test_the_entry_check_is_skipped_when_the_source_cannot_be_read(monkeypatch):
    def unreadable(*_args):
        raise HostedHarnessError("source_unavailable", "gone")

    monkeypatch.setattr(
        harness_provider, "_acquire_preflight_source_archive", unreadable
    )

    assert (
        harness_provider._entry_check(
            None, {"source": {"kind": "archive"}}, "src/server.ts"
        )
        is None
    )


def _auto_readiness_payload(*, environment_values=None, secret_refs=None):
    return {
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            **(
                {"environment_values": environment_values} if environment_values else {}
            ),
        },
        "agent": {"connector": "auto", "config": {}, "secret_refs": secret_refs or {}},
    }


def _readiness_rows(readiness, names):
    return {
        item["environment_name"]: (item["required"], item["status"])
        for item in readiness["report"]["requirements"]
        if item["environment_name"] in names
    }


@pytest.mark.parametrize("vertex_file", [False, True])
def test_a_lone_model_key_read_with_a_fallback_stays_optional(vertex_file):
    from simulate.services.harness_provider import _connector_credential_readiness

    adc = "GOOGLE_APPLICATION_CREDENTIALS_JSON"
    readiness = _connector_credential_readiness(
        _auto_readiness_payload(
            secret_refs={adc: agent_version_secret_ref(adc)} if vertex_file else None
        ),
        required_credential_files=[adc] if vertex_file else [],
        optional_source_api_keys=["OPENAI_API_KEY"],
    )

    assert readiness["missing"] == []
    assert readiness["report"]["credential_choices"] == []
    assert _readiness_rows(readiness, ["OPENAI_API_KEY"]) == {
        "OPENAI_API_KEY": (False, "optional")
    }


def test_nullable_model_keys_beside_a_scan_choice_join_that_one_choice():
    from simulate.services.harness_provider import _connector_credential_readiness

    keys = ["ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"]
    readiness = _connector_credential_readiness(
        _auto_readiness_payload(
            secret_refs={"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
        ),
        source_api_keys=keys,
        nullable_source_api_keys=keys,
        scan_required_choices=[["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]],
    )

    assert readiness["missing"] == []
    assert readiness["report"]["credential_choices"] == [
        {
            **_MODEL_PROVIDER_CHOICE,
            "satisfied": True,
            "options": [[name] for name in keys],
        }
    ]
    assert _readiness_rows(readiness, keys) == {
        "ANTHROPIC_API_KEY": (False, "optional"),
        "GEMINI_API_KEY": (False, "optional"),
        "OPENAI_API_KEY": (True, "configured"),
    }


@pytest.mark.parametrize("waived", [False, True])
def test_a_scan_choice_naming_the_vertex_file_makes_no_one_key_choice(waived):
    from simulate.services.harness_provider import _connector_credential_readiness

    adc = "GOOGLE_APPLICATION_CREDENTIALS_JSON"
    readiness = _connector_credential_readiness(
        _auto_readiness_payload(
            secret_refs={"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
            if waived
            else None
        ),
        required_credential_files=[adc],
        scan_required_choices=[[adc, "OPENAI_API_KEY"]],
    )

    assert readiness["report"]["credential_choices"] == []
    assert [
        item["environment_name"] for item in readiness["report"]["requirements"]
    ].count(adc) == 1
    assert readiness["missing"] == ([] if waived else [adc])


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("raw_names", "raw_choices", "expected"),
    [
        pytest.param(
            "OPENAI_API_KEY",
            [["ANTHROPIC_API_KEY", "GEMINI_API_KEY"]],
            ([], [["ANTHROPIC_API_KEY", "GEMINI_API_KEY"]]),
            id="string-names",
        ),
        pytest.param(
            ["OPENAI_API_KEY"], 123, (["OPENAI_API_KEY"], []), id="number-choices"
        ),
        pytest.param(
            123,
            [["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]],
            ([], [["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]]),
            id="number-names",
        ),
    ],
)
def test_scan_required_env_spec_reads_only_list_fields(
    organization, raw_names, raw_choices, expected
):
    AgentScan.no_workspace_objects.create(
        organization=organization,
        status=AgentScan.Status.FOUND,
        source=_ARCHIVE_SOURCE,
        report={
            "agents": [
                {
                    "subfolder": "",
                    "entry": "agent.py",
                    "required_env_names": raw_names,
                    "required_env_choices": raw_choices,
                }
            ]
        },
    )
    payload = {
        "source": _ARCHIVE_SOURCE,
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }

    assert harness_provider._scan_required_env_spec(organization, payload) == expected


@pytest.mark.parametrize(
    ("optional_keys", "scan_choices"),
    [
        pytest.param(
            ["ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"],
            [],
            id="three-fallback-keys",
        ),
        pytest.param(
            [],
            [["ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"]],
            id="three-way-scan-choice",
        ),
    ],
)
def test_the_creation_check_keeps_no_choice_its_given_key_satisfies(
    optional_keys, scan_choices
):
    from simulate.services.harness_agent_versions import (
        CredentialSet,
        SubmittedCredentials,
        check_creation_credentials,
    )

    payload = _creation_payload(
        {"ANTHROPIC_API_KEY": agent_version_secret_ref("ANTHROPIC_API_KEY")}
    )
    submitted = SubmittedCredentials(
        secret_set=CredentialSet(env={"ANTHROPIC_API_KEY": "test-anthropic-key"}),
        provider_secrets={},
    )

    with (
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
        patch(
            "simulate.services.harness_provider._scan_required_env_spec",
            return_value=([], scan_choices),
        ),
    ):
        result = check_creation_credentials(
            SimpleNamespace(id="org-1"),
            payload,
            submitted,
            ([], [], 4, [], optional_keys, []),
            workspace=SimpleNamespace(id="ws-1"),
        )

    assert result.required_variable_names == ["ANTHROPIC_API_KEY"]
    assert result.required_variable_choices is None


def test_a_google_generative_ai_key_read_by_the_code_is_a_required_gemini_key():
    from simulate.services.harness_provider import (
        _connector_credential_readiness,
        _required_credential_files,
    )

    name = "GOOGLE_GENERATIVE_AI_API_KEY"
    readiness = _connector_credential_readiness(
        _auto_readiness_payload(secret_refs={}), source_api_keys=[name]
    )

    (row,) = [
        item
        for item in readiness["report"]["requirements"]
        if item["environment_name"] == name
    ]
    assert (row["provider"], row["purpose"], row["required"]) == (
        "Gemini",
        "Gemini key for the agent's LLM",
        True,
    )
    assert name in readiness["missing"]
    assert (
        _required_credential_files(
            {"GOOGLE_APPLICATION_CREDENTIALS_JSON"}, [name], {name}
        )
        == set()
    )


def test_non_catalog_agent_service_api_keys_are_surfaced_as_unverifiable(settings):
    from simulate.services.harness_provider import _connector_credential_readiness

    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = True
    readiness = _connector_credential_readiness(
        _auto_readiness_payload(),
        source_api_keys=[
            "CARTESIA_API_KEY",
            "CEREBRAS_API_KEY",
            "DEEPGRAM_API_KEY",
            "EXA_SEARCH_API_KEY",
            "NIM_API_KEY",
            "QDRANT_API_KEY",
        ],
    )

    assert readiness["missing"] == [
        "CARTESIA_API_KEY",
        "CEREBRAS_API_KEY",
        "DEEPGRAM_API_KEY",
    ]
    rows = _readiness_rows(readiness, readiness["missing"])
    assert all(val == (True, "missing") for val in rows.values())
    assert readiness["unverifiable"] == [
        "EXA_SEARCH_API_KEY",
        "NIM_API_KEY",
        "QDRANT_API_KEY",
    ]
    rows = _readiness_rows(readiness, readiness["unverifiable"])
    assert all(val == (False, "warn") for val in rows.values())


@pytest.mark.parametrize("listed_by_the_agent_reading", [False, True])
def test_a_newer_model_key_only_the_code_reads_is_optional_beside_a_given_one(
    listed_by_the_agent_reading,
):
    from simulate.services.harness_provider import _connector_credential_readiness

    name = "PERPLEXITY_API_KEY"
    readiness = _connector_credential_readiness(
        _auto_readiness_payload(
            secret_refs={"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
        ),
        source_api_keys=["OPENAI_API_KEY", name],
        scan_required_envs=[name] if listed_by_the_agent_reading else [],
    )

    if listed_by_the_agent_reading:
        assert readiness["missing"] == [name]
        assert _readiness_rows(readiness, [name]) == {name: (True, "missing")}
    else:
        assert readiness["missing"] == []
        assert _readiness_rows(readiness, [name]) == {name: (False, "optional")}


@pytest.mark.parametrize(
    "reads",
    [
        {"optional_source_api_keys": ["OPENAI_API_KEY", "PERPLEXITY_API_KEY"]},
        {
            "source_api_keys": ["PERPLEXITY_API_KEY", "XAI_API_KEY"],
            "nullable_source_api_keys": ["PERPLEXITY_API_KEY", "XAI_API_KEY"],
        },
    ],
)
def test_newer_model_keys_form_no_choice_beside_a_given_one(reads):
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        _auto_readiness_payload(
            secret_refs={
                "ANTHROPIC_API_KEY": agent_version_secret_ref("ANTHROPIC_API_KEY")
            }
        ),
        **reads,
    )

    assert readiness["missing"] == []
    assert readiness["report"]["credential_choices"] == []


@pytest.mark.parametrize("listed_by_the_agent_reading", [False, True])
def test_a_newer_model_key_only_the_code_reads_is_optional_beside_a_given_one(
    listed_by_the_agent_reading,
):
    from simulate.services.harness_provider import _connector_credential_readiness

    name = "PERPLEXITY_API_KEY"
    readiness = _connector_credential_readiness(
        _auto_readiness_payload(
            secret_refs={"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")}
        ),
        source_api_keys=["OPENAI_API_KEY", name],
        scan_required_envs=[name] if listed_by_the_agent_reading else [],
    )

    if listed_by_the_agent_reading:
        assert readiness["missing"] == [name]
        assert _readiness_rows(readiness, [name]) == {name: (True, "missing")}
    else:
        assert readiness["missing"] == []
        assert _readiness_rows(readiness, [name]) == {name: (False, "optional")}


@pytest.mark.parametrize(
    "reads",
    [
        {"optional_source_api_keys": ["OPENAI_API_KEY", "PERPLEXITY_API_KEY"]},
        {
            "source_api_keys": ["PERPLEXITY_API_KEY", "XAI_API_KEY"],
            "nullable_source_api_keys": ["PERPLEXITY_API_KEY", "XAI_API_KEY"],
        },
    ],
)
def test_newer_model_keys_form_no_choice_beside_a_given_one(reads):
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        _auto_readiness_payload(
            secret_refs={
                "ANTHROPIC_API_KEY": agent_version_secret_ref("ANTHROPIC_API_KEY")
            }
        ),
        **reads,
    )

    assert readiness["missing"] == []
    assert readiness["report"]["credential_choices"] == []


def test_required_wins_when_merging_scan_gate_and_gateway_detectors():
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        _auto_readiness_payload(),
        source_api_keys=["CEREBRAS_API_KEY", "OPENAI_API_KEY"],
        optional_source_api_keys=["OPENROUTER_API_KEY", "ANTHROPIC_API_KEY"],
        scan_required_envs=["SUPPORT_DB_URL"],
        gate_required_envs=["OPENROUTER_API_KEY", "EXA_SEARCH_API_KEY"],
        gate_optional_envs=[
            "CEREBRAS_API_KEY",
            "SUPPORT_DB_URL",
            "OPTIONAL_FLAG",
        ],
    )

    assert readiness["missing"] == [
        "CEREBRAS_API_KEY",
        "OPENAI_API_KEY",
        "SUPPORT_DB_URL",
    ]
    prompt = readiness["missing_env_prompt"]
    assert prompt["required"] == readiness["missing"]
    assert "CEREBRAS_API_KEY" not in prompt["optional"]
    assert "SUPPORT_DB_URL" not in prompt["optional"]
    assert "OPENROUTER_API_KEY" in prompt["optional"]
    assert "EXA_SEARCH_API_KEY" in prompt["optional"]
    assert "OPTIONAL_FLAG" in prompt["optional"]
    assert readiness["report"]["credential_choices"] == []


def test_resolve_preflight_verdict_places_missing_envs_in_warnings_and_blocks_rejected():
    from simulate.services.harness_provider import _resolve_preflight_verdict

    warn_verdict, warn_list, warn_blocks, warn_notes = _resolve_preflight_verdict(
        checks=[
            {
                "id": "credentials_present",
                "label": "Target credentials",
                "status": "warn",
                "detail": "1 required credential(s) not provided",
                "missing": ["OPENAI_API_KEY"],
                "fix": "Add OPENAI_API_KEY under target credentials",
                "reason_code": "missing_env_values",
            }
        ],
        probe=[],
        source_error=None,
        prebuild_gate={
            "archive_inspected": True,
            "blocks": [],
            "warnings": [],
            "info_notes": [
                {
                    "code": "missing_env_values",
                    "message": "duplicate from gate",
                    "fix_suggestion": "add",
                }
            ],
        },
        rejected=[],
        missing_env_prompt={
            "required": ["OPENAI_API_KEY"],
            "either_or_groups": [],
        },
    )
    assert warn_verdict == "warn"
    assert warn_blocks == []
    assert [w["code"] for w in warn_list] == ["missing_env_values"]
    assert "non-blocking" in warn_list[0]["message"]
    assert warn_notes == []

    block_verdict, _bw, block_list, _bn = _resolve_preflight_verdict(
        checks=[
            {
                "id": "credentials_valid",
                "label": "Credentials accepted by provider",
                "status": "failed",
                "detail": "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
                "missing": ["OPENAI_API_KEY"],
            }
        ],
        probe=[
            {
                "provider": "openai",
                "aliases": ["OPENAI_API_KEY"],
                "ok": False,
                "rejected": True,
                "message": "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
            }
        ],
        source_error=None,
        prebuild_gate=None,
        rejected=["OPENAI_API_KEY"],
        missing_env_prompt={"required": [], "either_or_groups": []},
    )
    assert block_verdict == "block"
    assert [b["code"] for b in block_list] == ["credentials_rejected"]

    pass_verdict, pw, pb, pn = _resolve_preflight_verdict(
        checks=[
            {
                "id": "credentials_present",
                "status": "passed",
                "detail": "ok",
            }
        ],
        probe=[],
        source_error=None,
        prebuild_gate=None,
        rejected=[],
        missing_env_prompt={"required": [], "either_or_groups": []},
    )
    assert (pass_verdict, pw, pb, pn) == ("pass", [], [], [])


def test_preflight_warns_on_missing_env_but_blocks_on_401_rejected_key(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    missing_resp, missing_by_id = _preflight_with_api_keys({}, ["OPENAI_API_KEY"])
    assert missing_resp.data["ready_to_submit"] is False
    assert missing_resp.data["verdict"] == "warn"
    assert missing_by_id["credentials_present"]["status"] == "warn"
    assert any(w["code"] == "missing_env_values" for w in missing_resp.data["warnings"])
    assert missing_resp.data["blocks"] == []

    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
    }
    payload["credential_values"] = {"OPENAI_API_KEY": "sk-bad"}
    request = SimpleNamespace(
        validated_data=payload,
        headers={},
        build_absolute_uri=lambda _path: "https://harness.example.test/",
    )
    rejected_probe = [
        {
            "provider": "openai",
            "label": "OpenAI",
            "aliases": ["OPENAI_API_KEY"],
            "ok": False,
            "rejected": True,
            "message": "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
        }
    ]
    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], [], 4, ["OPENAI_API_KEY"], [], []),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=rejected_probe,
        ),
    ):
        rejected_resp = HostedHarnessProvider().preflight(request)

    assert rejected_resp.data["ready_to_submit"] is False
    assert rejected_resp.data["verdict"] == "block"
    assert rejected_resp.data["state"] == "failed"
    assert any(
        b["code"] == "credentials_rejected" for b in rejected_resp.data["blocks"]
    )


def test_probe_check_keeps_non_key_and_blocking_transient_failures_failed():
    from simulate.services.harness_provider import (
        _preflight_checks,
        _resolve_preflight_verdict,
    )

    transient_key = {
        "provider": "anthropic",
        "aliases": ["ANTHROPIC_BASE_URL"],
        "ok": False,
        "retryable": True,
        "rejected": False,
        "message": "gateway refused connection",
    }
    transient_target = {
        "provider": "vapi_target",
        "aliases": ["VAPI_API_KEY"],
        "ok": False,
        "retryable": True,
        "rejected": False,
        "message": "vapi target unreachable",
    }
    transient_routing = {
        "provider": "livekit_routing",
        "aliases": ["LIVEKIT_URL"],
        "ok": False,
        "retryable": True,
        "rejected": False,
        "message": "sip trunk unreachable",
    }

    blocking_checks = {
        c["id"]: c
        for c in _preflight_checks(
            "github",
            None,
            4,
            ["OPENAI_API_KEY"],
            [],
            [transient_key, transient_target, transient_routing],
            block_missing_credentials=True,
        )
    }
    assert blocking_checks["credentials_valid"]["status"] == "failed"
    assert blocking_checks["provider_target"]["status"] == "failed"
    assert blocking_checks["phone_routing"]["status"] == "failed"
    assert blocking_checks["credentials_present"]["status"] == "failed"

    blocking_verdict, blocking_warnings, blocking_blocks, _ = (
        _resolve_preflight_verdict(
            list(blocking_checks.values()),
            [transient_key, transient_target, transient_routing],
            None,
            None,
            [],
            {"required": ["OPENAI_API_KEY"], "either_or_groups": []},
        )
    )
    assert blocking_verdict == "block"
    assert any(b["code"] == "missing_env_values" for b in blocking_blocks)
    assert any(b["code"] == "unreachable" for b in blocking_blocks)
    unverified_warnings = [
        w for w in blocking_warnings if w["code"] == "credentials_unverified"
    ]
    assert len(unverified_warnings) == 1
    assert unverified_warnings[0]["evidence"] == ["ANTHROPIC_BASE_URL"]

    non_blocking_checks = {
        c["id"]: c
        for c in _preflight_checks(
            "github",
            None,
            4,
            [],
            [],
            [transient_key, transient_target],
            prebuild_gate={
                "archive_inspected": True,
                "verdict": "warn",
                "warnings": [
                    {
                        "code": "missing_manifest",
                        "message": "No manifest",
                        "fix_suggestion": "Add manifest",
                    }
                ],
                "blocks": [],
            },
            block_missing_credentials=False,
        )
    }
    assert non_blocking_checks["credentials_valid"]["status"] == "warn"
    assert non_blocking_checks["provider_target"]["status"] == "failed"
    assert non_blocking_checks["prebuild_gate"]["status"] == "warn"


def test_resolve_preflight_verdict_blocks_failed_credential_files_and_non_rejected_probes():
    from simulate.services.harness_provider import _resolve_preflight_verdict

    file_verdict, _fw, file_blocks, _fn = _resolve_preflight_verdict(
        checks=[
            {
                "id": "credential_files",
                "label": "Credential files",
                "status": "failed",
                "detail": "missing vertex file",
                "missing": ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
                "reason_code": "missing_credential_files",
            }
        ],
        probe=[],
        source_error=None,
        prebuild_gate=None,
        rejected=[],
        missing_env_prompt={"required": [], "either_or_groups": []},
    )
    assert file_verdict == "block"
    assert [b["code"] for b in file_blocks] == ["missing_credential_files"]

    mixed_verdict, _mw, mixed_blocks, _mn = _resolve_preflight_verdict(
        checks=[
            {
                "id": "credentials_valid",
                "label": "Credentials accepted by provider",
                "status": "failed",
                "detail": "bad openai key; gateway down",
                "missing": ["OPENAI_API_KEY", "ANTHROPIC_BASE_URL"],
                "reason_code": "unreachable",
            }
        ],
        probe=[
            {
                "provider": "openai",
                "aliases": ["OPENAI_API_KEY"],
                "ok": False,
                "rejected": True,
                "message": "bad openai key",
            },
            {
                "provider": "anthropic",
                "aliases": ["ANTHROPIC_BASE_URL"],
                "ok": False,
                "rejected": False,
                "retryable": True,
                "message": "gateway down",
            },
        ],
        source_error=None,
        prebuild_gate=None,
        rejected=["OPENAI_API_KEY"],
        missing_env_prompt={"required": [], "either_or_groups": []},
    )
    assert mixed_verdict == "block"
    assert {b["code"] for b in mixed_blocks} == {"credentials_rejected", "unreachable"}


def test_preflight_no_agent_bypass_matches_read_version_predicate():
    from simulate.services.harness_provider import (
        _preflight_checks,
        _resolve_preflight_verdict,
    )

    gate_low = {
        "archive_inspected": True,
        "verdict": "block",
        "agent_confidence": "low",
        "blocks": [
            {
                "code": "no_agent",
                "message": "No agent detected",
                "fix_suggestion": "Pick an entry",
            }
        ],
        "warnings": [],
    }
    low_checks = {
        c["id"]: c
        for c in _preflight_checks(
            "github", None, 4, [], [], [], prebuild_gate=gate_low
        )
    }
    assert low_checks["prebuild_gate"]["status"] == "warn"
    low_verdict, low_warnings, low_blocks, _ = _resolve_preflight_verdict(
        list(low_checks.values()), [], None, gate_low, [], None
    )
    assert low_verdict == "warn"
    assert low_blocks == []
    assert any(w["code"] == "no_agent" for w in low_warnings)

    gate_high = {**gate_low, "agent_confidence": "high"}
    picked_checks = {
        c["id"]: c
        for c in _preflight_checks(
            "github",
            None,
            4,
            [],
            [],
            [],
            prebuild_gate=gate_high,
            picked_entry="custom.py",
        )
    }
    assert picked_checks["prebuild_gate"]["status"] == "warn"
    picked_verdict, _pw, picked_blocks, _ = _resolve_preflight_verdict(
        list(picked_checks.values()),
        [],
        None,
        gate_high,
        [],
        None,
        picked_entry="custom.py",
    )
    assert picked_verdict == "warn"
    assert picked_blocks == []


def test_env_detector_merge_handles_gate_conditional_mixed_choices_and_auto_connectors():
    from simulate.services.harness_provider import _connector_credential_readiness

    cond_readiness = _connector_credential_readiness(
        _auto_readiness_payload(),
        optional_source_api_keys=["ELEVENLABS_API_KEY"],
        gate_required_envs=["ELEVENLABS_API_KEY"],
    )
    assert "ELEVENLABS_API_KEY" not in cond_readiness["missing"]

    mixed_readiness = _connector_credential_readiness(
        _auto_readiness_payload(),
        source_api_keys=["OPENAI_API_KEY"],
        scan_required_choices=[
            ["OPENAI_API_KEY", "GEMINI_API_KEY"],
            ["ANTHROPIC_API_KEY", "CUSTOM_LLM_TOKEN"],
        ],
    )
    assert mixed_readiness["report"]["credential_choices"] == [
        {
            "id": "env_choice_1",
            "purpose": "Required environment choice",
            "satisfied": False,
            "options": [["ANTHROPIC_API_KEY"], ["CUSTOM_LLM_TOKEN"]],
        }
    ]
    assert mixed_readiness["missing_env_prompt"]["required"] == ["OPENAI_API_KEY"]
    assert mixed_readiness["missing_env_prompt"]["either_or_groups"] == [
        ["ANTHROPIC_API_KEY", "CUSTOM_LLM_TOKEN"]
    ]

    auto_conn_readiness = _connector_credential_readiness(
        _auto_readiness_payload(),
        detected_connectors=["livekit", "vapi"],
    )
    assert auto_conn_readiness["missing_env_prompt"]["required"] == []
    assert auto_conn_readiness["missing_env_prompt"]["all_required"] == []
    assert len(auto_conn_readiness["missing_env_prompt"]["either_or_groups"]) == 1
    assert (
        "VAPI_API_KEY"
        in (auto_conn_readiness["missing_env_prompt"]["either_or_groups"][0])
    )
    assert (
        "LIVEKIT_API_KEY"
        in (auto_conn_readiness["missing_env_prompt"]["either_or_groups"][0])
    )


def test_source_upload_empty_after_skip_dirs_uses_common_error_envelope():
    from django.http import QueryDict
    from django.utils.datastructures import MultiValueDict

    files = MultiValueDict({"files": [SimpleUploadedFile("idx.js", b"export {}")]})
    data = QueryDict("", mutable=True)
    data.setlist("paths", ["node_modules/pkg/idx.js"])
    data["name"] = "agent"
    org = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        META={},
        FILES=files,
        data=data,
        organization=org,
        user=SimpleNamespace(organization=org),
    )

    response = HostedHarnessProvider().source_upload(request)

    assert response.status_code == 400
    assert response.data["status"] is False
    assert response.data["code"] == "empty_source_upload"
    assert {"status", "type", "code", "detail", "message"} <= set(response.data)


def test_source_upload_keeps_source_in_build_dist_and_target_folders():
    from django.http import QueryDict
    from django.utils.datastructures import MultiValueDict

    kept = [
        "agent/build/prompts.py",
        "dist/index.js",
        "lib/site-packages/tool.py",
        "target/main.py",
    ]
    sent = [*kept, "node_modules/pkg/idx.js"]
    data = QueryDict("", mutable=True)
    data.setlist("paths", sent)
    data["name"] = "agent"
    request = SimpleNamespace(
        META={},
        FILES=MultiValueDict(
            {"files": [SimpleUploadedFile(f"f{i}", b"x") for i in range(len(sent))]}
        ),
        data=data,
        user=SimpleNamespace(organization=SimpleNamespace(id="org-1")),
    )

    with patch(
        "simulate.services.hosted_harness_gateway.store_source_archive",
        return_value={"source_id": "src-1", "source_fingerprint": None},
    ) as put:
        response = HostedHarnessProvider().source_upload(request)

    assert response.status_code == 201
    assert put.call_args.args[-2:] == (kept, "agent")


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_create_forwards_typed_credentials_as_environment_values(user):
    from simulate.models import HarnessEnvironmentCredentials, HostedHarnessSecret

    client = APIClient()
    client.force_authenticate(user=user)
    expected = {"job": {"job_id": "job-creds-1"}, "status": {"stage": "queued"}}
    body = {
        **_v1_payload(),
        "credential_values": {"OPENAI_API_KEY": "sk-sandbox-test-key"},
        "agent": {
            "connector": "auto",
            "secret_refs": {
                "OPENAI_API_KEY": {
                    "manager": "platform-vault",
                    "key": "OPENAI_API_KEY",
                    "purpose": "target_provider",
                },
                "OTHER_REF": {
                    "manager": "platform-vault",
                    "key": "OTHER_REF",
                    "purpose": "target_provider",
                },
            },
        },
    }

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="b" * 40,
        ),
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
            return_value=expected,
        ) as submit,
    ):
        response = client.post("/simulate/api/harness-jobs/", body, format="json")

    assert response.status_code == 202, response.content
    forwarded = submit.call_args.args[0]
    assert forwarded["environment_values"] == {"OPENAI_API_KEY": "sk-sandbox-test-key"}
    assert set(forwarded["secret_refs"]) == {"OTHER_REF"}
    assert set(forwarded["environment_values"]).isdisjoint(forwarded["secret_refs"])
    assert forwarded["secret_refs"]["OTHER_REF"] == {
        "manager": "platform-vault",
        "key": "OTHER_REF",
        "purpose": "target_provider",
    }
    assert not HostedHarnessSecret.all_objects.filter(
        organization=user.organization
    ).exists()
    stored = HarnessEnvironmentCredentials.no_workspace_objects.get(
        harness_job_id="job-creds-1"
    )
    assert stored.get_environment() == {"OPENAI_API_KEY": "sk-sandbox-test-key"}


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_create_drops_seeded_names_only_refs_without_overlap(user):
    from simulate.models import HarnessEnvironmentCredentials, HostedHarnessSecret

    client = APIClient()
    client.force_authenticate(user=user)
    expected = {"job": {"job_id": "job-creds-seeded"}, "status": {"stage": "queued"}}
    body = {
        **_v1_payload(),
        "credential_values": {"OPENAI_API_KEY": "sk-seeded-only"},
        "agent": {"connector": "auto"},
    }

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="b" * 40,
        ),
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
            return_value=expected,
        ) as submit,
    ):
        response = client.post("/simulate/api/harness-jobs/", body, format="json")

    assert response.status_code == 202, response.content
    forwarded = submit.call_args.args[0]
    assert forwarded["environment_values"] == {"OPENAI_API_KEY": "sk-seeded-only"}
    assert forwarded["secret_refs"] == {}
    assert set(forwarded["environment_values"]).isdisjoint(forwarded["secret_refs"])
    assert not HostedHarnessSecret.all_objects.filter(
        organization=user.organization
    ).exists()
    stored = HarnessEnvironmentCredentials.no_workspace_objects.get(
        harness_job_id="job-creds-seeded"
    )
    assert stored.get_environment() == {"OPENAI_API_KEY": "sk-seeded-only"}


def test_sandbox_flatten_source_excludes_env_aliases_from_secret_refs():
    base = {
        "source": {"kind": "github", "repository": "acme/agent"},
        "agent": {
            "connector": "auto",
            "secret_refs": {
                "OPENAI_API_KEY": {
                    "manager": "platform-vault",
                    "key": "OPENAI_API_KEY",
                    "purpose": "target_provider",
                },
                "KEEP_REF": {
                    "manager": "platform-vault",
                    "key": "KEEP_REF",
                    "purpose": "target_provider",
                },
            },
        },
    }

    without_env = SandboxHarnessProvider._flatten_source(base)
    assert "environment_values" not in without_env
    assert set(without_env["secret_refs"]) == {"OPENAI_API_KEY", "KEEP_REF"}

    with_env = SandboxHarnessProvider._flatten_source(
        base, environment_values={"OPENAI_API_KEY": "sk-test"}
    )
    assert with_env["environment_values"] == {"OPENAI_API_KEY": "sk-test"}
    assert set(with_env["secret_refs"]) == {"KEEP_REF"}
    assert set(with_env["environment_values"]).isdisjoint(with_env["secret_refs"])


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_create_resolves_github_ref_to_commit_sha_before_submit(user):
    client = APIClient()
    client.force_authenticate(user=user)
    resolved_sha = "c" * 40
    expected = {"job": {"job_id": "job-sha-1"}, "status": {"stage": "queued"}}

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value=resolved_sha,
        ) as resolve_head,
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
            return_value=expected,
        ) as submit,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/", _v1_payload(), format="json"
        )

    assert response.status_code == 202, response.content
    resolve_head.assert_called_once()
    org_id, workspace_id, source = resolve_head.call_args.args
    assert org_id == user.organization_id
    assert workspace_id is None
    assert source["repository"] == "acme/agent"
    assert source["ref"] == "main"
    forwarded = submit.call_args.args[0]
    assert forwarded["github_repository"] == "acme/agent"
    assert forwarded["github_ref"] == "main"
    assert forwarded["github_commit_sha"] == resolved_sha


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_create_preserves_explicit_github_commit_sha_without_lookup(user):
    client = APIClient()
    client.force_authenticate(user=user)
    explicit_sha = "a" * 40
    body = _v1_payload()
    body["source"]["commit_sha"] = explicit_sha
    expected = {"job": {"job_id": "job-sha-2"}, "status": {"stage": "queued"}}

    with (
        patch("simulate.services.agent_versions.branch_head_of") as resolve_head,
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
            return_value=expected,
        ) as submit,
    ):
        response = client.post("/simulate/api/harness-jobs/", body, format="json")

    assert response.status_code == 202, response.content
    resolve_head.assert_not_called()
    forwarded = submit.call_args.args[0]
    assert forwarded["github_commit_sha"] == explicit_sha


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_create_surfaces_github_resolution_error_without_submitting(user):
    from simulate.services.hosted_harness import HostedHarnessError

    client = APIClient()
    client.force_authenticate(user=user)

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            side_effect=HostedHarnessError(
                "github_source_not_found",
                "That GitHub repository or branch wasn't found.",
                status_code=422,
            ),
        ),
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
        ) as submit,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/", _v1_payload(), format="json"
        )

    assert response.status_code == 422, response.content
    assert response.json()["error"] == "github_source_not_found"
    submit.assert_not_called()


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_preflight_resolves_github_ref_to_commit_sha_before_forwarding(user):
    client = APIClient()
    client.force_authenticate(user=user)
    resolved_sha = "d" * 40

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value=resolved_sha,
        ) as resolve_head,
        patch(
            "simulate.services.harness_sandbox.HarnessSandboxClient.preflight",
            return_value={},
        ) as preflight,
        patch(
            "simulate.services.harness_provider._sandbox_preflight_body",
            return_value={"ok": True},
        ),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/preflight/", _v1_payload(), format="json"
        )

    assert response.status_code == 200, response.content
    resolve_head.assert_called_once()
    forwarded = preflight.call_args.args[0]
    assert forwarded["github_repository"] == "acme/agent"
    assert forwarded["github_ref"] == "main"
    assert forwarded["github_commit_sha"] == resolved_sha


def test_multi_provider_nullable_keys_satisfied_by_single_openai_key():
    """Mindgenius-style repos with ANTHROPIC/DEEPSEEK/MOONSHOT/OPENAI nullable keys
    join the model_provider OR-group and are satisfied when OPENAI_API_KEY is given."""
    from simulate.services.harness_provider import _connector_credential_readiness

    payload = {
        "source": {"kind": "github", "repository": "acme/mindgenius"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }
    nullable = [
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "MOONSHOT_API_KEY",
        "OPENAI_API_KEY",
    ]
    unsatisfied = _connector_credential_readiness(
        payload,
        nullable_source_api_keys=nullable,
    )
    assert unsatisfied["report"]["credential_choices"] == [
        {
            **_MODEL_PROVIDER_CHOICE,
            "satisfied": False,
            "options": [[key] for key in nullable],
        }
    ]
    assert unsatisfied["missing"] == nullable

    payload_with_openai = {
        "source": {"kind": "github", "repository": "acme/mindgenius"},
        "agent": {
            "connector": "auto",
            "config": {},
            "secret_refs": {"OPENAI_API_KEY": "ref-openai"},
        },
    }
    readiness = _connector_credential_readiness(
        payload_with_openai,
        nullable_source_api_keys=nullable,
    )
    assert readiness["missing"] == []
    choices = readiness["report"]["credential_choices"]
    assert len(choices) == 1
    assert choices[0]["satisfied"] is True
    assert choices[0]["options"] == [[key] for key in nullable]
