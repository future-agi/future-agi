"""Stored Epoch budgets written when 1 credit was $0.01 are read in $1.00 credits.

Simulate migration 0175 converts the stored dicts and tags them; the readers
also convert an untagged dict (one an older process wrote during a rolling
deploy), and the writers tag what they store, so nothing is converted twice.
"""

from __future__ import annotations

import importlib

import pytest
from django.apps import apps

from simulate.models import AgentEpochConstraint
from simulate.pydantic_schemas.agent_fix import (
    BUDGET_CREDIT_UNIT_KEY,
    BUDGET_CREDIT_UNIT_USD,
    BUDGET_CREDITS_MAX,
    LEGACY_BUDGET_CREDITS_MAX,
    legacy_cent_credits_to_usd_credits,
    mark_budget_in_usd_credits,
    stored_budget_in_usd_credits,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueLaunch
from simulate.serializers.agent_epoch_constraints import (
    AgentEpochConstraintsPatchSerializer,
    BudgetCreditsField,
)
from simulate.serializers.agent_fix import (
    AgentFixContinueSerializer,
    AgentFixLaunchSerializer,
)
from simulate.services.agent_epoch_constraints import (
    read_epoch_constraints,
    set_epoch_constraints,
    stored_epoch_constraints,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - pytest fixtures
    environment as environment,
)

migration = importlib.import_module(
    "simulate.migrations.0175_epoch_budget_credits_to_usd_credits"
)


@pytest.mark.parametrize(
    ("cents", "credits"),
    [(1500, 15), (25000, 250), (150, 1), (50, 1), (1, 1), (0, 0), (-1, -1)],
)
def test_legacy_cents_round_down_but_keep_a_positive_budget(cents, credits):
    assert legacy_cent_credits_to_usd_credits(cents) == credits
    assert migration._to_usd_credits(cents) == credits


def test_untagged_dict_is_converted_once_and_tagged_dict_is_left_alone():
    legacy = {"budget_credits": 300, "surfaces": ["prompt"]}
    upgraded = stored_budget_in_usd_credits(legacy)
    assert upgraded["budget_credits"] == 3
    assert upgraded[BUDGET_CREDIT_UNIT_KEY] == BUDGET_CREDIT_UNIT_USD
    assert legacy["budget_credits"] == 300  # the input is not mutated
    assert stored_budget_in_usd_credits(upgraded) == upgraded

    fresh = mark_budget_in_usd_credits({"budget_credits": 300})
    assert stored_budget_in_usd_credits(fresh)["budget_credits"] == 300


def test_legacy_issue_launch_reads_in_dollars_not_cents():
    stored = {"surfaces": ["prompt"], "budget_credits": 300}
    launch = IssueLaunch.model_validate(stored_budget_in_usd_credits(stored))
    assert launch.budget_credits == 3

    # The 0.01-unit default (1500) failed the new 500 maximum before conversion.
    default = {"surfaces": ["prompt"], "budget_credits": 1500}
    assert (
        IssueLaunch.model_validate(stored_budget_in_usd_credits(default)).budget_credits
        == 15
    )


@pytest.mark.parametrize(
    ("sent", "credits"),
    [
        (1, 1),
        (15, 15),
        (BUDGET_CREDITS_MAX, BUDGET_CREDITS_MAX),
        (BUDGET_CREDITS_MAX + 1, 5),
        (1500, 15),
        ("1500", 15),
        (25000, 250),
        (LEGACY_BUDGET_CREDITS_MAX, 500),
    ],
)
def test_request_budget_above_the_dollar_maximum_reads_as_legacy_cents(sent, credits):
    """API callers sent budget_credits in $0.01 credits before Billing V2 (up to
    50,000). A value above today's 500 maximum can only be one of those."""
    for serializer in (
        AgentFixContinueSerializer(data={"budget_credits": sent}),
        AgentEpochConstraintsPatchSerializer(data={"budget_credits": sent}),
    ):
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["budget_credits"] == credits


@pytest.mark.parametrize("sent", [0, LEGACY_BUDGET_CREDITS_MAX + 1, "abc"])
def test_request_budget_outside_both_ranges_is_still_refused(sent):
    for serializer in (
        AgentFixContinueSerializer(data={"budget_credits": sent}),
        AgentEpochConstraintsPatchSerializer(data={"budget_credits": sent}),
    ):
        assert not serializer.is_valid()
        assert "budget_credits" in serializer.errors


def test_request_budget_schema_keeps_the_dollar_maximum():
    for field in (
        AgentFixLaunchSerializer().fields["budget_credits"],
        AgentFixContinueSerializer().fields["budget_credits"],
        AgentEpochConstraintsPatchSerializer().fields["budget_credits"],
    ):
        assert isinstance(field, BudgetCreditsField)
        assert field.max_value == BUDGET_CREDITS_MAX


@pytest.mark.django_db
class TestStoredConstraints:
    def test_untagged_row_reads_in_dollars(self, environment):
        agent = environment.agent_version.agent_definition
        AgentEpochConstraint.objects.update_or_create(
            agent_definition=agent, defaults={"constraints": {"budget_credits": 1500}}
        )
        agent._state.fields_cache.pop("epoch_constraints_record", None)
        assert read_epoch_constraints(agent).budget_credits == 15

    def test_saved_row_is_tagged_and_not_converted_again(self, environment):
        agent = environment.agent_version.agent_definition
        set_epoch_constraints(agent, {"budget_credits": 40})
        row = AgentEpochConstraint.objects.get(agent_definition=agent)
        assert row.constraints["budget_credits"] == 40
        assert row.constraints[BUDGET_CREDIT_UNIT_KEY] == BUDGET_CREDIT_UNIT_USD
        agent._state.fields_cache.pop("epoch_constraints_record", None)
        assert stored_epoch_constraints(agent)["budget_credits"] == 40
        assert read_epoch_constraints(agent).budget_credits == 40

        # A partial edit on a legacy row converts the old budget first.
        AgentEpochConstraint.objects.filter(agent_definition=agent).update(
            constraints={"budget_credits": 2500, "max_minutes": 60}
        )
        agent._state.fields_cache.pop("epoch_constraints_record", None)
        set_epoch_constraints(agent, {"max_minutes": 90})
        row.refresh_from_db()
        assert row.constraints["budget_credits"] == 25
        assert row.constraints["max_minutes"] == 90

    def test_migration_converts_tags_reruns_and_reverses(self, environment):
        agent = environment.agent_version.agent_definition
        AgentEpochConstraint.objects.update_or_create(
            agent_definition=agent, defaults={"constraints": {"budget_credits": 1500}}
        )
        migration.forwards(apps, None)
        row = AgentEpochConstraint.objects.get(agent_definition=agent)
        assert row.constraints == {
            "budget_credits": 15,
            BUDGET_CREDIT_UNIT_KEY: BUDGET_CREDIT_UNIT_USD,
        }

        migration.forwards(apps, None)
        row.refresh_from_db()
        assert row.constraints["budget_credits"] == 15

        migration.backwards(apps, None)
        row.refresh_from_db()
        assert row.constraints == {"budget_credits": 1500}
