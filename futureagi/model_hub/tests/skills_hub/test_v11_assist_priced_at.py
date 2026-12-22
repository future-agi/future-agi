"""An assist proposal keeps the price it was accepted at.

The plan prices the connection at one pricing instant and freezes it beside
the connection, so a worker that claims the proposal after a price change
resolves the same connection instead of stopping with 409.
"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from asgiref.sync import async_to_sync

from model_hub.tests.skills_hub.test_v11_assist import (
    accept_proposal,
    assist_files,
    assist_principal,
    assist_request,
    no_dispatch,
    provider_stub,
)

__all__ = [
    "accept_proposal",
    "assist_files",
    "assist_principal",
    "assist_request",
    "no_dispatch",
    "provider_stub",
]

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, tzinfo=UTC)


@pytest.fixture
def pricing_clock(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    now = {"at": LAST_2026}
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: now["at"])
    return now


@pytest.fixture
def assist_connection(
    monkeypatch, organization, workspace, user, workspace_spend_policy, pricing_clock
):
    """A model whose input price doubles on 1 Jan 2027, read at ``at`` or,
    without one, at the pricing clock."""
    from agentic_eval.core_evals.run_prompt.model_pricing import pricing_now
    from model_hub.models.api_key import ApiKey
    from model_hub.services.skills_hub.v11 import model_calls

    def spec(model_id, at=None):
        when = at or pricing_now()
        return {
            "provider": "openai",
            "context_limit": 128000,
            "input_price": Decimal("0.000002" if when >= FIRST_2027 else "0.000001"),
            "output_price": Decimal("0.000002"),
            "pricing_source": "synthetic-dated-v1",
        }

    monkeypatch.setattr(model_calls, "_model_spec", spec)
    return ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        provider="openai",
        key="synthetic-offline-transport",
    )


@pytest.mark.django_db(transaction=True)
def test_a_proposal_claimed_after_a_price_change_runs_at_the_accepted_price(
    accept_proposal, assist_request, assist_principal, provider_stub, pricing_clock
):
    from model_hub.services.skills_hub.v11.assist import generate_assist_proposal

    proposal, _, _ = accept_proposal(assist_request)
    assert proposal.input["priced_at"]
    pricing_clock["at"] = FIRST_2027

    result = async_to_sync(generate_assist_proposal)(
        scope=assist_principal.scope, proposal_id=proposal.pk
    )

    assert result["status"] == "completed", result
    provider_stub[0].assert_awaited_once()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "priced_at",
    ["not-a-time", "2026-12-31T23:59:59", ""],
    ids=["malformed", "naive", "empty"],
)
def test_a_claim_with_an_unreadable_pricing_instant_is_a_changed_plan(
    accept_proposal,
    assist_request,
    assist_principal,
    provider_stub,
    pricing_clock,
    priced_at,
):
    from model_hub.services.skills_hub.errors import SkillsHubError
    from model_hub.services.skills_hub.v11.assist import generate_assist_proposal

    proposal, _, _ = accept_proposal(assist_request)
    proposal.input = {**proposal.input, "priced_at": priced_at}
    proposal.save(update_fields=["input"])

    with pytest.raises(SkillsHubError) as error:
        async_to_sync(generate_assist_proposal)(
            scope=assist_principal.scope, proposal_id=proposal.pk
        )

    assert error.value.code == "test_plan_changed"
    assert error.value.status == 409
    assert error.value.message == "The accepted plan's pricing instant cannot be read."
    provider_stub[0].assert_not_awaited()
