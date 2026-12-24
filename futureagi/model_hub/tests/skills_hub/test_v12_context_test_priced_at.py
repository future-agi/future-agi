"""An agent-context test keeps the prices its plan was accepted at.

The context test plans its task and judge connections at one pricing instant
and freezes it beside them, as the skill test does, so its attempts resolve
the same connections after a price change instead of stopping with 409.
"""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from model_hub.services.skills_hub.v11 import jobs, runner
from model_hub.services.skills_hub.v11.types import CompletionResult
from model_hub.tests.skills_hub import test_v11_jobs as execution_fixtures
from model_hub.tests.skills_hub.r3_l03 import conftest as context_fixtures
from model_hub.tests.skills_hub.test_v11_plan_priced_at import (
    FIRST_2027,
    pricing_clock,
    scheduled_execution,
)

pytestmark = pytest.mark.django_db(transaction=True)
execution = execution_fixtures.execution
principal = context_fixtures.principal
context_factory = context_fixtures.context_factory
context = context_fixtures.context
publish_context = context_fixtures.publish_context
__all__ = ["pricing_clock", "scheduled_execution"]


def _context_test(execution, context, publish_context, monkeypatch):
    from model_hub.services.skills_hub.v12 import testing

    principal, _, config, _ = execution
    version = publish_context(context).version
    configuration = {
        **config,
        "candidate": {
            "kind": "version",
            "version": version.number,
            "digest": version.digest,
        },
        "baselines": [{"kind": "without_context"}],
        "harness": testing.HARNESS_VERSION,
    }
    configuration["cases"]["cases"][0]["expected_trigger"] = None
    monkeypatch.setattr(
        runner, "SUPPORTED_HARNESSES", (testing.HARNESS_VERSION,), raising=False
    )
    monkeypatch.setattr(testing, "dispatch_job", lambda **kwargs: None)
    preview = testing.preview_context_test(
        principal=principal, context_id=context.pk, configuration=configuration
    )
    run = testing.create_context_test(
        principal=principal,
        context_id=context.pk,
        request={
            "configuration": configuration,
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
        idempotency_key=uuid4(),
    )
    return principal, run


def test_a_context_test_after_a_price_change_runs_at_the_accepted_price(
    scheduled_execution, context, publish_context, pricing_clock, monkeypatch
):
    principal, run = _context_test(
        scheduled_execution, context, publish_context, monkeypatch
    )
    assert run.snapshot["priced_at"]
    transport = AsyncMock(
        return_value=CompletionResult(
            assistant_message={"role": "assistant", "content": '{"refund":20}'},
            finish_reason="stop",
            provider_request_id="synthetic",
            returned_model="gemini-3.7-flash",
            usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            latency_ms=1,
            estimated_cost_usd=Decimal("0.00001"),
            pricing_source="synthetic",
        )
    )
    monkeypatch.setattr(
        "model_hub.services.skills_hub.v11.model_calls.complete_skill_turn", transport
    )

    jobs.start_job(scope=principal.scope, job_id=run.pk)
    pricing_clock["at"] = FIRST_2027
    for attempt in run.hub_skill_attempts.all():
        asyncio.run(
            runner.execute_test_attempt(scope=principal.scope, attempt_id=attempt.pk)
        )
        attempt.refresh_from_db()
        assert attempt.status == "completed", attempt.error

    assert transport.await_count == 2
