"""Direct terminal decisions, against real processing rows and local stage doubles."""

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4, uuid5

import pytest
from asgiref.sync import async_to_sync

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from ee.agenthub.prompt_generate_agent.prompt_generate import PromptGenerator
from ee.usage.models.usage import APICallLog
from model_hub.utils import direct_prompt_settlement as terminal
from model_hub.utils.prompt_generate_llm import PromptGenerateCredentialsError


def job_for(kind):
    return SimpleNamespace(
        kind=kind,
        job_id=f"{kind}_{uuid4()}",
        calls=[],
        partial_text=None,
        ensure_live=AsyncMock(return_value=True),
        denied=False,
        stop_requested=False,
        outcome=None,
    )


def log_for(job, organization, workspace=None):
    return APICallLog.objects.create(
        log_id=terminal._job_uuid(job),
        organization=organization,
        workspace=workspace,
        status="processing",
        cost=0,
        config='{"input_tokens": 17}',
        source=terminal._source(job.kind),
    )


def call(ordinal, **overrides):
    return dict(
        {
            "ordinal": ordinal,
            "model": "mock",
            "estimated": False,
            "actual_cost": None,
            "input_tokens": 20,
            "output_tokens": 5,
            "input_rate": "0.001",
            "output_rate": "0.002",
        },
        **overrides,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["generate", "improve"])
@pytest.mark.parametrize("final_actual", [None, "0.045"])
def test_stopped_meters_prior_and_interrupted_ordinal_once(
    kind, final_actual, organization, monkeypatch
):
    from accounts.models.workspace import Workspace

    ws = Workspace.no_workspace_objects.create(
        name=f"DirectPromptWS-{uuid4().hex[:8]}", organization=organization
    )
    job = job_for(kind)
    row = log_for(job, organization, workspace=ws)
    job.calls = [
        call(1, actual_cost="0.30"),
        call(
            2, estimated=True, actual_cost=final_actual, delta="never persist content"
        ),
    ]
    event_sink = Mock()
    monkeypatch.setattr(terminal, "_emit", event_sink)
    assert terminal._settle(row.pk, "stopped", job, None, {}) == ("stopped", True)
    assert terminal._settle(row.pk, "done", job, 10, {}) == ("stopped", False)
    row.refresh_from_db()
    config = json.loads(row.config)
    assert row.status == "success" and config["outcome"] == "stopped"
    assert "never persist content" not in row.config
    assert config["input_tokens"] == 17 and len(config["calls"]) == 2
    event_sink.assert_called_once()
    event = event_sink.call_args.args[0]
    assert event.event_id == str(
        uuid5(terminal._EVENT_NAMESPACE, f"{kind}:{row.log_id}")
    )
    assert event.properties["workspace_id"] == str(ws.id)
    assert config["usage_event"] == event.model_dump(mode="json")
    assert Decimal(event.properties["raw_cost_usd"]) == Decimal("0.30") + Decimal(
        final_actual or "0.030"
    )
    from ee.usage.services.config import BillingConfig

    assert event.amount == BillingConfig.get().calculate_ai_credits(
        Decimal(event.properties["raw_cost_usd"])
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("missing", ["output_tokens", "input_rate"])
def test_unresolved_stop_closes_now_alerts_once_never_charges_prior_calls(
    missing, organization, monkeypatch
):
    job = job_for("generate")
    row = log_for(job, organization)
    job.calls = [
        call(1, actual_cost="1.25"),
        call(2, estimated=True, **{missing: None}),
    ]
    job.partial_text = "private partial"
    alert, emit = Mock(), Mock()
    monkeypatch.setattr(terminal, "_alert", alert)
    monkeypatch.setattr(terminal, "_emit", emit)
    assert terminal._settle(row.pk, "stopped", job, None, {}) == (
        "stopped_unresolved",
        True,
    )
    # Even subsequently available evidence cannot reopen an unbound stop.
    job.calls[-1]["actual_cost"] = "0.5"
    assert terminal._settle(row.pk, "stopped", job, None, {}) == (
        "stopped_unresolved",
        False,
    )
    row.refresh_from_db()
    config = json.loads(row.config)
    assert row.status == "error" and config["outcome"] == "stopped_unresolved"
    assert (
        "pending" not in config
        and "usage_event" not in config
        and "private partial" not in row.config
    )
    alert.assert_called_once_with(row.log_id, "stopped_unresolved")
    emit.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("outcome", ["failed", "stopped", "denied"])
def test_no_spend_no_event(outcome, organization, monkeypatch):
    job = job_for("improve")
    row = log_for(job, organization)
    emit = Mock()
    monkeypatch.setattr(terminal, "_emit", emit)
    assert terminal._settle(row.pk, outcome, job, None, {}) == (outcome, True)
    row.refresh_from_db()
    assert row.status == "error" and json.loads(row.config)["outcome"] == outcome
    emit.assert_not_called()


@pytest.mark.parametrize("kind", ["generate", "improve"])
@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize("bad", ["", " \n", None, {"suggested_prompt": ""}])
def test_direct_required_stage_cannot_publish_or_continue(kind, final, bad):
    manager = AsyncMock()
    manager.direct_job = job_for(kind)
    generator: Any = PromptGenerator.__new__(PromptGenerator)
    if kind == "generate":
        generator._get_analysis_and_planning_async = AsyncMock(
            return_value="plan" if final else bad
        )
        last = generator._generate_prompt_content_async = AsyncMock(
            return_value=bad if final else "prompt"
        )
        run = generator._generate_prompt_async(
            description="example", generation_id="test", ws_manager=manager
        )
    else:
        generator._understand_intention_async = AsyncMock(
            return_value="plan" if final else bad
        )
        generator._identify_changes_preservation_async = AsyncMock(
            return_value="change plan"
        )
        last = generator._execute_improvement_async = AsyncMock(
            return_value=bad if final else "prompt"
        )
        run = generator._improve_prompt_async(
            original_prompt="example", improve_id="test", ws_manager=manager
        )
    with pytest.raises(ValueError, match="stage returned no text"):
        asyncio.run(run)
    assert last.await_count == int(final)
    getattr(manager, f"send_{kind}_prompt_completed_message").assert_not_awaited()
    getattr(manager, f"send_{kind}_prompt_error_message").assert_not_awaited()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["generate", "improve"])
@pytest.mark.parametrize(
    "scenario", ["done", "failed", "stopped", "stopped_unresolved", "denied"]
)
def test_runner_publishes_only_after_locked_decision(
    kind, scenario, organization, monkeypatch
):
    job = job_for(kind)
    manager = AsyncMock()
    manager.direct_job = job
    row = log_for(job, organization)
    monkeypatch.setattr(terminal, "_admit", lambda *args: row)
    emit, alert = Mock(), Mock()
    monkeypatch.setattr(terminal, "_emit", emit)
    monkeypatch.setattr(terminal, "_alert", alert)
    monkeypatch.setattr("ee.usage.utils.usage_entries.count_text_tokens", lambda _: 2)

    async def stage(**kwargs):
        manager.announce_started.assert_awaited_once()
        manager.publish_terminal.assert_not_awaited()
        job.calls.append(call(1, actual_cost="0.20"))
        if scenario == "denied":
            job.denied = True
            raise asyncio.CancelledError
        if scenario == "failed":
            return None  # A swallowed provider error is not a success.
        if scenario.startswith("stopped"):
            job.stop_requested = True
            job.partial_text = "partial"
            if scenario == "stopped_unresolved":
                job.calls.append(call(2, estimated=True, input_rate=None))
                raise asyncio.CancelledError
            # Simulate accepted stop racing a late, full response.
        return "final prompt"

    generator = SimpleNamespace(**{f"_{kind}_prompt_async": stage})
    factory = Mock(return_value=generator)
    args = (manager, factory, row.workspace, "test")
    async_to_sync(terminal.run_direct)(*args, organization_id=organization.pk)
    async_to_sync(terminal.run_direct)(*args, organization_id=organization.pk)
    row.refresh_from_db()
    assert json.loads(row.config)["outcome"] == job.outcome == scenario
    factory.assert_called_once()
    manager.publish_terminal.assert_awaited_once_with(
        scenario, prompt={"done": "final prompt", "stopped": "partial"}.get(scenario)
    )
    assert emit.call_count == int(scenario in ("done", "stopped"))
    assert alert.call_count == int(scenario == "stopped_unresolved")


@pytest.mark.django_db(transaction=True)
def test_failed_settlement_refunds_only_the_real_deduction_once(
    organization, monkeypatch
):
    job = job_for("generate")
    row = log_for(job, organization)
    row.deducted_cost = Decimal("0.25")
    row.save(update_fields=["deducted_cost"])
    emit = Mock()
    monkeypatch.setattr(terminal, "_emit", emit)
    for fresh in (True, False):
        assert terminal._settle(row.pk, "failed", job, None, {}) == ("failed", fresh)
    refund = APICallLog.objects.get(refund_parent_id=str(row.pk))
    assert refund.cost == Decimal("0.25")
    emit.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_unknown_settlement_never_republishes_or_reruns(organization, monkeypatch):
    job = job_for("improve")
    row = log_for(job, organization)
    manager = AsyncMock()
    manager.direct_job = job
    factory = Mock(
        return_value=SimpleNamespace(
            _improve_prompt_async=AsyncMock(return_value="real result")
        )
    )
    settle = Mock(side_effect=RuntimeError("commit reply unavailable"))
    emit = Mock()
    monkeypatch.setattr(terminal, "_admit", lambda *args: row)
    monkeypatch.setattr(terminal, "_settle", settle)
    monkeypatch.setattr(terminal, "_emit", emit)
    monkeypatch.setattr("ee.usage.utils.usage_entries.count_text_tokens", lambda _: 2)
    for _ in range(2):
        async_to_sync(terminal.run_direct)(
            manager, factory, None, "test", organization_id=organization.pk
        )
    assert job.outcome == "settlement_unknown"
    settle.assert_called_once()
    emit.assert_not_called()
    factory.assert_called_once()
    manager.publish_terminal.assert_not_awaited()
    manager.notify_outcome_unavailable.assert_awaited_once()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["generate", "improve"])
@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            ProviderRequestRefusalError(
                "Provider rejected request (HTTP 400): not allowed for "
                "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test",
                status_code=400,
            ),
            terminal.PROVIDER_REFUSED_MESSAGE,
        ),
        (PromptGenerateCredentialsError("Connect a key."), "Connect a key."),
        (RuntimeError("internal detail"), None),
    ],
    ids=["refused", "no-credentials", "other"],
)
def test_runner_reports_a_safe_reason_for_a_failed_run(
    kind, error, shown, organization, monkeypatch
):
    job = job_for(kind)
    manager = AsyncMock()
    manager.direct_job = job
    row = log_for(job, organization)
    monkeypatch.setattr(terminal, "_admit", lambda *args: row)
    generator = SimpleNamespace(
        **{f"_{kind}_prompt_async": AsyncMock(side_effect=error)}
    )

    async_to_sync(terminal.run_direct)(
        manager, lambda: generator, None, "test", organization_id=organization.pk
    )

    send = getattr(manager, f"send_{kind}_prompt_error_message")
    if shown is None:
        send.assert_not_awaited()
    else:
        key = "generation_id" if kind == "generate" else "improve_id"
        send.assert_awaited_once_with(**{key: job.job_id, "error": shown})
    assert job.outcome == "failed"
    manager.publish_terminal.assert_awaited_once_with("failed", prompt=None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["generate", "improve"])
@pytest.mark.parametrize(
    "error",
    [
        ProviderRequestRefusalError("refused", status_code=400),
        PromptGenerateCredentialsError("Connect a key."),
    ],
    ids=["refused", "no-credentials"],
)
@pytest.mark.parametrize(
    "send_error",
    [RuntimeError("socket closed"), asyncio.CancelledError()],
    ids=["send-failed", "cancelled"],
)
def test_a_failed_error_report_still_settles_and_refunds(
    kind, error, send_error, organization, monkeypatch
):
    job = job_for(kind)
    manager = AsyncMock()
    manager.direct_job = job
    send = getattr(manager, f"send_{kind}_prompt_error_message")
    send.side_effect = send_error
    row = log_for(job, organization)
    row.deducted_cost = Decimal("0.25")
    row.save(update_fields=["deducted_cost"])
    monkeypatch.setattr(terminal, "_admit", lambda *args: row)
    generator = SimpleNamespace(
        **{f"_{kind}_prompt_async": AsyncMock(side_effect=error)}
    )

    async_to_sync(terminal.run_direct)(
        manager, lambda: generator, None, "test", organization_id=organization.pk
    )

    send.assert_awaited_once()
    row.refresh_from_db()
    assert row.status == "error" and json.loads(row.config)["outcome"] == "failed"
    refund = APICallLog.objects.get(refund_parent_id=str(row.pk))
    assert refund.cost == Decimal("0.25")
    assert job.outcome == "failed"
    manager.publish_terminal.assert_awaited_once_with("failed", prompt=None)


def test_a_refused_admission_still_ends_when_the_report_fails(monkeypatch):
    job = job_for("generate")
    manager = AsyncMock()
    manager.direct_job = job
    manager.send_generate_prompt_error_message.side_effect = RuntimeError("closed")
    monkeypatch.setattr(
        terminal, "_admit", Mock(side_effect=terminal._AdmissionRefused("No credits"))
    )
    monkeypatch.setattr(
        terminal, "database_sync_to_async", lambda call: AsyncMock(side_effect=call)
    )
    factory = Mock()

    asyncio.run(
        terminal.run_direct(manager, factory, None, "test", organization_id="org-1")
    )

    factory.assert_not_called()
    assert job.outcome == "failed"
    manager.publish_terminal.assert_awaited_once_with("failed", prompt=None)
