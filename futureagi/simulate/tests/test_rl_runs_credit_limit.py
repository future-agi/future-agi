"""Unit tests for workspace per-run credit limit enforcement in rl_runs.start_run."""

from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.serializers.rl_runs import RlRunRequestSerializer
from simulate.services import harness_usage, rl_runs
from simulate.services.hosted_harness import HostedHarnessError


def _valid_payload(**overrides) -> dict:
    payload = {
        "env_name": "support-env",
        "trials": 1,
        "policy": {
            "base_url": "https://trainer.example.com/v1",
            "api_key": "sk-test-123",
        },
    }
    payload.update(overrides)
    return payload


def _run_start_with_policy(
    body: dict,
    *,
    workspace_cap: Decimal | None,
) -> tuple[SimpleNamespace, MagicMock]:
    workspace_id = uuid.uuid4()
    org_id = uuid.uuid4()
    environment = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        workspace_id=workspace_id,
        workspace=SimpleNamespace(id=workspace_id),
    )
    lock = SimpleNamespace(
        id=uuid.uuid4(),
        environment=environment,
        agent_version_id=uuid.uuid4(),
        environment_version_id=uuid.uuid4(),
        suite_version_id=uuid.uuid4(),
    )
    request = SimpleNamespace(headers={}, org_api_key=None)
    created_secret = SimpleNamespace(name="rl-policy-secret-1")
    forget_mock = MagicMock()

    def _fake_create_selected_harness_run(
        env,
        *,
        max_credits=None,
        apply_policy=False,
        clamp_to_policy=False,
        **kwargs,
    ):
        resolved = harness_usage.resolve_run_limit(
            env.workspace_id,
            max_credits,
            apply_policy=apply_policy,
            voice=False,
            clamp_to_policy=clamp_to_policy,
            org_id=str(env.organization_id),
        )
        job = SimpleNamespace(
            id=uuid.uuid4(),
            max_credits=resolved,
            payload={
                "retry": {
                    "max_infrastructure_attempts": 1,
                    "initial_backoff_seconds": 1,
                    "max_backoff_seconds": 1,
                }
            },
        )
        return job, True

    with (
        patch.object(rl_runs.rl_sessions, "require_admissions_open"),
        patch.object(rl_runs.rl_sessions, "require_rl_usage"),
        patch.object(rl_runs, "_authored_lock", return_value=lock),
        patch.object(
            rl_runs,
            "locked_version_splits",
            return_value=SimpleNamespace(splits={"task_1": "train"}),
        ),
        patch.object(rl_runs, "_require_eligible"),
        patch.object(
            rl_runs, "public_base_url", return_value="https://platform.example.com"
        ),
        patch.object(rl_runs, "_key_id", return_value="key-1"),
        patch.object(rl_runs, "_forget_policy_key", forget_mock),
        patch.object(
            rl_runs.HostedHarnessSecret,
            "no_workspace_objects",
            SimpleNamespace(create=MagicMock(return_value=created_secret)),
        ),
        patch.object(harness_usage, "is_cloud_billing_active", return_value=True),
        patch.object(
            harness_usage, "workspace_max_run_credits", return_value=workspace_cap
        ),
        patch.object(harness_usage, "dimension_unit_usd", return_value=Decimal("0.01")),
        patch(
            "simulate.services.hosted_harness.create_selected_harness_run",
            side_effect=_fake_create_selected_harness_run,
        ),
        patch("simulate.services.hosted_harness_gateway._validate_egress_host"),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        run, created = rl_runs.start_run(request, body, idempotency_key=None)
    assert created is True
    return run, forget_mock


def test_rl_run_start_applies_workspace_max_credits_by_default():
    serializer = RlRunRequestSerializer(data=_valid_payload())
    assert serializer.is_valid(), serializer.errors

    run, _ = _run_start_with_policy(
        serializer.validated_data,
        workspace_cap=Decimal("50.00"),
    )
    assert run.max_credits == Decimal("50.00")


def test_rl_run_start_honors_explicit_max_credits_below_workspace_cap():
    serializer = RlRunRequestSerializer(data=_valid_payload(max_credits="25.00"))
    assert serializer.is_valid(), serializer.errors

    run, _ = _run_start_with_policy(
        serializer.validated_data,
        workspace_cap=Decimal("50.00"),
    )
    assert run.max_credits == Decimal("25.00")


def test_rl_run_start_refuses_max_credits_above_workspace_cap_and_cleans_secret():
    serializer = RlRunRequestSerializer(data=_valid_payload(max_credits="75.00"))
    assert serializer.is_valid(), serializer.errors

    with pytest.raises(HostedHarnessError) as exc_info:
        _run_start_with_policy(
            serializer.validated_data,
            workspace_cap=Decimal("50.00"),
        )
    assert exc_info.value.code == "run_limit_over_policy"
    assert exc_info.value.status_code == 422


def test_rl_run_request_serializer_validates_max_credits_bounds():
    bad_zero = RlRunRequestSerializer(data=_valid_payload(max_credits="0"))
    assert not bad_zero.is_valid()
    assert "max_credits" in bad_zero.errors

    bad_neg = RlRunRequestSerializer(data=_valid_payload(max_credits="-5"))
    assert not bad_neg.is_valid()
    assert "max_credits" in bad_neg.errors

    null_ok = RlRunRequestSerializer(data=_valid_payload(max_credits=None))
    assert null_ok.is_valid(), null_ok.errors
    assert null_ok.validated_data["max_credits"] is None
