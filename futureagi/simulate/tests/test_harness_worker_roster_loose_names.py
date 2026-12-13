"""A worker named without its spaces is still the declared worker, as the grader reads it."""

from simulate.services.harness_worker_events import recorded_timeline
from simulate.services.harness_worker_timeline import Roster

RUN = "r"


def _row(framework_name: str) -> dict:
    return {
        "name": "lookup_invoice",
        "ok": True,
        "at": 1_763_000_000.0,
        "worker_id": framework_name,
        "worker_events": [
            {
                "type": "delegated",
                "worker_id": framework_name,
                "by": "coord",
                "id": "e1",
                "relationship": "observed",
                "at": 1_763_000_000.0,
            },
            {
                "type": "tool_call",
                "worker_id": framework_name,
                "id": "e2",
                "relationship": "observed",
                "parent_id": "e1",
                "at": 1_763_000_000.0,
                "status": "ok",
            },
        ],
    }


def _timeline(declared: list[dict], framework_name: str):
    return recorded_timeline(
        [], declared, run_key=RUN, traced_calls=[_row(framework_name)]
    )


def _by_id(timeline) -> dict:
    return {one["worker_id"]: one for one in timeline["workers"]}


def test_a_worker_named_without_spaces_is_the_declared_worker():
    timeline = _timeline([{"id": "billing", "name": "Billing Agent"}], "BillingAgent")

    workers = _by_id(timeline)
    assert set(workers) == {"r/billing"}
    assert workers["r/billing"]["observed"] is True
    assert workers["r/billing"]["undeclared"] is False
    assert "r/billingagent" not in workers
    assert {one["worker_id"] for one in timeline["events"] if one["worker_id"]} == {
        "r/billing"
    }


def test_a_worker_whose_id_differs_only_in_punctuation_is_the_declared_worker():
    roster = Roster([{"id": "billing_agent", "name": "Billing"}], RUN)

    assert roster.match("BillingAgent")["id"] == "billing_agent"


def test_names_that_are_one_loose_key_for_two_declared_workers_stay_undeclared():
    declared = [
        {"id": "a", "name": "Billing Agent"},
        {"id": "b", "name": "billing_agent"},
    ]

    workers = _by_id(_timeline(declared, "BillingAgent"))

    assert workers["r/billingagent"]["undeclared"] is True
    assert workers["r/a"]["observed"] is False
    assert workers["r/b"]["observed"] is False


def test_an_exact_match_still_wins_over_a_loose_one():
    declared = [
        {"id": "a", "name": "Billing Agent"},
        {"id": "b", "name": "BillingAgent"},
    ]

    workers = _by_id(_timeline(declared, "BillingAgent"))

    assert workers["r/b"]["observed"] is True
    assert workers["r/a"]["observed"] is False
    assert "r/billingagent" not in workers


def test_an_id_match_wins_over_a_name_that_is_loosely_the_same():
    roster = Roster(
        [
            {"id": "x", "name": "Billing Agent"},
            {"id": "billingagent", "name": "Other"},
        ],
        RUN,
    )

    assert roster.match("BillingAgent")["id"] == "billingagent"


def test_an_exact_name_wins_over_another_workers_loose_id():
    roster = Roster(
        [
            {"id": "billing_agent", "name": "Billing"},
            {"id": "b", "name": "BillingAgent"},
        ],
        RUN,
    )

    assert roster.match("BillingAgent")["id"] == "b"


def test_a_loose_id_wins_over_another_workers_loose_name():
    roster = Roster(
        [
            {"id": "billing_agent", "name": "Billing"},
            {"id": "b", "name": "Billing Agent"},
        ],
        RUN,
    )

    assert roster.match("BillingAgent")["id"] == "billing_agent"
