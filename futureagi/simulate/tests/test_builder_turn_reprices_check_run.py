"""Tests that billing a builder chat turn reprices a fix check run."""

from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import AgentFixRun, HostedHarnessJob
from simulate.services import harness_usage
from simulate.services.hosted_harness_conversation import enqueue_message

_TURN_USAGE = {
    "tokens_in": 1200,
    "tokens_out": 300,
    "tokens_cached": 100,
    "models": ["gemini-3.7-flash"],
}


def _create_check_run_job(organization, workspace) -> HostedHarnessJob:
    environment = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key="env-reprice-check-run",
        payload={"source": {"kind": "github", "repository": "acme/agent"}},
    )
    source_run = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=environment,
        run_id=uuid.uuid4(),
        idempotency_key="source-reprice-check-run",
        payload={"metadata": {"simulation_only": True}},
    )
    fix_run = AgentFixRun.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=environment,
        source_run=source_run,
        state=AgentFixRun.State.RUNNING,
        request={},
        started_at=timezone.now(),
    )
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=environment,
        fix_run=fix_run,
        run_id=uuid.uuid4(),
        idempotency_key="check-run-reprice-turn",
        payload={"metadata": {"simulation_only": True}},
        fix_cost_usd=Decimal("0.0920"),
        final_usd=Decimal("0.0920"),
        cost_final_at=timezone.now(),
    )


@pytest.mark.django_db
def test_bill_builder_turn_reprices_sealed_check_run_fix_cost_usd(
    organization, workspace, django_capture_on_commit_callbacks, monkeypatch
) -> None:
    from ee.usage.services import emitter

    billed = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", billed.append)
    monkeypatch.setattr(
        harness_usage,
        "dimension_unit_usd",
        lambda dimension, **_kwargs: (
            Decimal("0.000002") if dimension == "text_sim_tokens" else Decimal(0)
        ),
    )

    check_run = _create_check_run_job(organization, workspace)
    conversation, command, _ = enqueue_message(
        check_run,
        content="Inspect the check run failure",
        client_request_id="check-run-turn-1",
    )

    real_consumption = harness_usage.harness_consumption

    def _consumption_with_sealed_sim(job, **kwargs):
        used = dict(real_consumption(job, **kwargs) or {})
        used["text_sim_tokens"] = 46_000
        return used

    monkeypatch.setattr(
        harness_usage, "harness_consumption", _consumption_with_sealed_sim
    )

    ending = {
        "command_message_id": str(command.id),
        "outcome": "completed",
        "usage": dict(_TURN_USAGE),
    }
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.bill_builder_turn(str(conversation.id), ending)

    expected_record = harness_usage._authoring_stage_record(
        {
            "stage": harness_usage.BUILDER_TURN_STAGE,
            **_TURN_USAGE,
        }
    )
    assert expected_record is not None
    expected_turn_usd = (
        Decimal(str(expected_record["credits"])) * Decimal("0.01")
    ).quantize(Decimal("0.0001"))
    expected_total = (Decimal("0.0920") + expected_turn_usd).quantize(Decimal("0.0001"))

    check_run.refresh_from_db()
    assert len(billed) == 1
    assert expected_turn_usd > Decimal("0.0000")
    assert check_run.fix_cost_usd == expected_total
    assert check_run.cost_adjusted_at is not None
    assert check_run.final_usd == Decimal("0.0920")

    # Replaying the same turn ending stays idempotent.
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.bill_builder_turn(str(conversation.id), ending)

    check_run.refresh_from_db()
    assert check_run.fix_cost_usd == expected_total


@pytest.mark.django_db
def test_bill_builder_turn_does_not_reprice_non_check_run_job(
    organization, workspace, django_capture_on_commit_callbacks, monkeypatch
) -> None:
    from ee.usage.services import emitter

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", lambda _event: None)

    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key="plain-job-builder-turn",
        payload={"source": {"kind": "github", "repository": "acme/agent"}},
    )
    conversation, command, _ = enqueue_message(
        job,
        content="Adjust the environment",
        client_request_id="plain-job-turn-1",
    )
    ending = {
        "command_message_id": str(command.id),
        "outcome": "completed",
        "usage": dict(_TURN_USAGE),
    }

    with (
        patch.object(harness_usage, "price_run") as mock_price_run,
        django_capture_on_commit_callbacks(execute=True),
    ):
        harness_usage.bill_builder_turn(str(conversation.id), ending)

    mock_price_run.assert_not_called()
    job.refresh_from_db()
    assert job.fix_cost_usd is None
