"""A Skills test keeps the prices its plan was accepted at.

The plan reads the pricing clock once and freezes that instant beside the
connections it priced. Every model call of the job resolves its connection at
that instant, so a job that crosses a price change runs at the accepted price
instead of stopping. The pricing clock is moved; the wall clock is not, so the
job's deadline is real.
"""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import litellm
import pytest
from django.utils import timezone

from model_hub.models.api_key import ApiKey
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.jobs import start_job
from model_hub.tests.skills_hub.test_v11_jobs import accepted
from model_hub.tests.skills_hub.test_v11_jobs import execution as execution

pytestmark = pytest.mark.django_db(transaction=True)

MODEL = "gemini/gemini-3.7-flash"
DECEMBER_1 = datetime(2026, 12, 1, tzinfo=UTC)
DECEMBER_2 = datetime(2026, 12, 2, tzinfo=UTC)
LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)


@pytest.fixture
def pricing_clock(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    now = {"at": LAST_2026}
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: now["at"])
    return now


@pytest.fixture
def scheduled_execution(execution, settings, monkeypatch, pricing_clock):  # noqa: F811
    """The execution fixture on a model whose price changes on 1 Jan 2027."""
    principal, skill, config, dispatch = execution
    settings.SKILLS_VERIFIED_MODELS = [MODEL]
    # The package table at the 2026 rates, so the result does not depend on
    # the installed litellm.
    monkeypatch.setitem(
        litellm.model_cost,
        MODEL,
        {
            "input_cost_per_token": 7.5e-07,
            "output_cost_per_token": 3.75e-06,
            "litellm_provider": "gemini",
            "mode": "chat",
            "max_input_tokens": 1_048_576,
            "supports_function_calling": True,
        },
    )
    ApiKey.no_workspace_objects.create(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        provider="gemini",
        key="synthetic-test-value",
    )
    config["model"]["model_id"] = MODEL
    return principal, skill, config, dispatch


def _answer(content):
    return litellm.ModelResponse(
        id="recorded",
        model=MODEL,
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        usage={"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    )


def _run_task_after_the_change(
    run, principal, pricing_clock, monkeypatch, *, at=FIRST_2027
):
    from model_hub.services.skills_hub.v11.runner import execute_test_attempt

    start_job(scope=principal.scope, job_id=run.pk)
    attempt = run.hub_skill_attempts.get(variant="without_target")
    pricing_clock["at"] = at
    transport = AsyncMock(return_value=_answer('{"refund":20}'))
    monkeypatch.setattr(litellm, "acompletion", transport)
    asyncio.run(execute_test_attempt(scope=principal.scope, attempt_id=attempt.id))
    attempt.refresh_from_db()
    return attempt, transport


def test_a_turn_after_a_price_change_runs_at_the_accepted_price(
    scheduled_execution, pricing_clock, monkeypatch
):
    run, _, _ = accepted(scheduled_execution)

    attempt, transport = _run_task_after_the_change(
        run, scheduled_execution[0], pricing_clock, monkeypatch
    )

    assert attempt.error is None, attempt.error
    assert attempt.status == "completed"
    assert transport.call_count == 1


def test_a_plan_without_a_pricing_instant_resolves_at_the_clock(
    scheduled_execution, pricing_clock, monkeypatch
):
    run, _, _ = accepted(scheduled_execution)
    # A plan accepted before the instant was frozen.
    snapshot = dict(run.snapshot)
    snapshot.pop("priced_at", None)
    type(run).objects.filter(pk=run.pk).update(snapshot=snapshot)
    run.refresh_from_db()

    attempt, transport = _run_task_after_the_change(
        run, scheduled_execution[0], pricing_clock, monkeypatch
    )

    assert attempt.error["code"] == "test_plan_changed"
    assert transport.call_count == 0


def test_the_pricing_instant_stays_out_of_the_plan_fingerprint(
    scheduled_execution, pricing_clock
):
    from model_hub.services.skills_hub.v11.test_runs import (
        create_test_run,
        preview_test_run,
    )

    principal, skill, config, _ = scheduled_execution
    pricing_clock["at"] = DECEMBER_1
    preview = preview_test_run(
        principal=principal, skill_id=skill.id, configuration=config
    )
    # Accepted a day later, inside the same price period.
    pricing_clock["at"] = DECEMBER_2
    run = create_test_run(
        principal=principal,
        skill_id=skill.id,
        idempotency_key="b6d7a9a0-4d8e-4c3c-9d2c-2f0c6b1f5a11",
        request={
            "configuration": config,
            "expected_fingerprint": preview["fingerprint"],
            "acknowledge_provider_processing": True,
            "inventory_review": {
                "fingerprint": preview["fingerprint"],
                "reviewed_all_files": True,
                "no_known_answer_keys": True,
                "classifications": [],
                "false_positive_secret_findings": [],
            },
        },
    )

    assert run.plan_fingerprint == preview["fingerprint"]
    assert run.snapshot["priced_at"] == DECEMBER_2.isoformat()


def test_the_judge_resolves_at_the_plans_pricing_instant(
    scheduled_execution, monkeypatch
):
    from model_hub.services.skills_hub.v11 import jobs
    from model_hub.services.skills_hub.v11.grading import grade_semantic

    run, _, _ = accepted(scheduled_execution)
    principal = scheduled_execution[0]
    start_job(scope=principal.scope, job_id=run.pk)
    attempt = run.hub_skill_attempts.get(variant="candidate")
    snapshot = dict(run.snapshot)
    snapshot["configuration"] = {
        **snapshot["configuration"],
        "judge": dict(snapshot["configuration"]["model"]),
    }
    snapshot["connections"] = {
        **snapshot["connections"],
        "judge": snapshot["connections"]["task"],
    }
    case = next(c for c in snapshot["cases"] if c["id"] == str(attempt.case_id))
    case["checks"] = [
        *case["checks"],
        {
            "id": "semantic-check",
            "kind": "semantic",
            "critical": False,
            "config": {"requirement": "Use only supplied facts."},
        },
    ]
    type(run).objects.filter(pk=run.pk).update(snapshot=snapshot)
    type(attempt).objects.filter(pk=attempt.pk).update(
        answer='{"refund":20}', started_at=timezone.now()
    )
    judge_call = AsyncMock(
        side_effect=SkillsHubError("provider_timeout", "stop", status=422)
    )
    monkeypatch.setattr(jobs, "perform_model_call", judge_call)

    asyncio.run(grade_semantic(scope=principal.scope, attempt_id=attempt.id))

    judge_call.assert_awaited_once()
    assert judge_call.await_args.kwargs["kind"] == "judge"
    assert judge_call.await_args.kwargs.get("priced_at") == snapshot["priced_at"]


@pytest.mark.parametrize(
    "priced_at",
    ["not-a-time", "2026-12-31T23:59:59", ""],
    ids=["malformed", "naive", "empty"],
)
def test_an_unreadable_pricing_instant_is_a_changed_plan(
    scheduled_execution, pricing_clock, monkeypatch, priced_at
):
    run, _, _ = accepted(scheduled_execution)
    snapshot = {**run.snapshot, "priced_at": priced_at}
    type(run).objects.filter(pk=run.pk).update(snapshot=snapshot)
    run.refresh_from_db()

    # Before the price change, so the clock's connection is the accepted one
    # and only the unreadable instant can stop the turn.
    attempt, transport = _run_task_after_the_change(
        run, scheduled_execution[0], pricing_clock, monkeypatch, at=LAST_2026
    )

    assert attempt.error["code"] == "test_plan_changed"
    assert transport.call_count == 0
