"""Generated cases are billed under an id that a second try of the activity keeps."""

from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from evaluations.tests.activity_usage_support import ids_by_run, in_activity
from tfc.temporal.simulate import activities

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]


@pytest.fixture
def events(monkeypatch):
    from ee.agenthub.scenario_graph.services import case_generator

    seen: list = []
    allowed = SimpleNamespace(allowed=True)
    # It would close the connection of the test's own transaction.
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage", lambda *args, **kwargs: allowed
    )
    monkeypatch.setattr(
        "ee.usage.utils.usage_entries.log_and_deduct_cost_for_api_request",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        activities, "check_synthetic_data_usage", lambda *args, **kwargs: allowed
    )
    monkeypatch.setattr(activities, "_categorize_branches_for_cases", lambda cases: {})
    with (
        patch.object(
            case_generator,
            "_generate_raw_data_from_sda",
            return_value=(pd.DataFrame({"scenario": ["a"]}), 0.01),
        ),
        patch.object(case_generator, "convert_sda_data_to_cases", return_value=[]),
    ):
        yield seen


def _generate(organization, intent_id="intent-1"):
    result = activities._generate_cases_for_intent_sync(
        intent_id,
        "Check a delivery",
        [{"branch_name": "branch"}],
        {},
        1,
        None,
        None,
        "voice",
        "graph-1",
        agent_context={"organization_id": str(organization.id)},
        usage_scope=activities._scenario_usage_scope(),
    )
    assert result["status"] == "COMPLETED", result


def test_the_id_stays_over_a_second_try(organization, events):
    ids = ids_by_run(lambda: _generate(organization), events)
    assert ids.first_try == ids.second_try
    assert len(ids.first_try | ids.scheduled_once_more | ids.new_run) == 3
    assert None not in ids.first_try | ids.scheduled_once_more | ids.new_run
    assert ids.outside == {None}


def test_another_intent_has_another_id(organization, events):
    in_activity(lambda: _generate(organization, "intent-1"))
    in_activity(lambda: _generate(organization, "intent-2"))
    assert len({event.event_id for event in events}) == len(events) == 2
