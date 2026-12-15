"""A run shows one pass rate: the runs list, the agent's runs and an environment's last run read the run page's.

The run page (and compare) read ``execution.summary.pass_rate`` from the v3 calls endpoint: calls passed over calls
that passed or failed, where an errored call counts as failed unless it is an environment error on its own linked hosted
run. The run page's analytics headline serves the same number as its ``pass_rate`` metric. The lists serve it as
``graded_pass_rate``; ``trial_pass_rate`` stays in their payloads as the run's trial reliability.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.models import HostedHarnessAttempt, Scenarios
from simulate.tests.test_agent_overview_api import (
    AGENTS,
    ENVIRONMENTS,
    _agent,
    _environment,
    _execution,
    _job,
)
from simulate.tests.test_run_failure_attribution import _call, _seal

# A failed trial that did not start from the seeded records: the trial reliability leaves it out, the pass rate
# counts it.
NOT_COMPARABLE_FAILED = {
    "harness_outcome_status": "failed",
    TRIAL_STATE_KEY: {"start": {"state": "differs", "tables": ["orders"]}},
}
# A trial that ended on the agent's own failure: an error the agent is held to, so it counts as failed.
AGENT_ERROR = {
    "harness_outcome_status": "errored",
    "hosted_harness_receipt": {
        "failure": {"domain": "agent", "message": "The agent stopped replying."}
    },
}
# An errored trial no hosted run holds: like any unlinked error, it counts as failed.
ERRORED_WITHOUT_RECEIPT = {"harness_outcome_status": "errored"}
GRADED_KEYS = ("graded_pass_rate", "graded_measured", "graded_passed")


def _worked_example(organization, workspace, *extra):
    """Two passes, one world error on the linked hosted run and one unlinked error, then any ``extra`` calls.

    The calls are built as the run-failure attribution tests build theirs: the world error is sealed and registered on
    the run's own hosted job, and the unlinked error is a copy of it that no registration or allocation holds.
    """
    agent = _agent(organization, workspace, "Northwind")
    environment = _environment(agent, 1)
    execution = _execution(environment.run_test, 10)
    job = _job(
        environment.run_test, minutes=10, environment=environment, execution=execution
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    scenario = Scenarios.objects.create(
        name="Refund",
        source="seed",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    calls = (execution, scenario)
    hosted = (job, attempt)
    for key in ("first", "second"):
        _seal(calls, hosted, key, None, sealed="passed")
    linked, _ = _seal(calls, hosted, "world", "world")
    # Unlinked: the same world-error record, on a call no hosted registration or allocation holds.
    _call(calls, metadata=linked.call_metadata)
    for metadata in extra:
        _call(calls, metadata=metadata)
    return agent, execution


def _surfaces(auth_client, workspace, agent, execution):
    """The run page's summary, its analytics pass-rate headline, and the run as each list serves it."""
    detail = auth_client.get(f"/simulate/v3/test-executions/{execution.id}/calls/")
    analytics = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/analytics/"
    )
    listed = auth_client.get(f"/simulate/run-tests/{execution.run_test_id}/executions/")
    agent_runs = auth_client.get(f"{AGENTS}{agent.id}/runs/")
    environments = auth_client.get(
        ENVIRONMENTS,
        {"agent_definition_id": agent.id},
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    performance = auth_client.get(
        f"/simulate/test-executions/{execution.id}/performance-summary/"
    )
    for response in (detail, analytics, listed, agent_runs, environments, performance):
        assert response.status_code == status.HTTP_200_OK, response.content
    # The legacy performance summary serves the run page's rate too.
    assert (
        performance.json()["test_run_performance_metrics"]["pass_rate"]
        == detail.json()["execution"]["summary"]["pass_rate"]
    )
    run_id = str(execution.id)
    rows = {
        "runs list": next(
            row for row in listed.json()["results"] if row["id"] == run_id
        ),
        "agent runs": next(
            row
            for row in agent_runs.json()["results"]
            if row["test_execution_id"] == run_id
        ),
        "environment last run": next(
            row["last_run"]
            for row in environments.json()["results"]
            if row["last_run"] and row["last_run"]["test_execution_id"] == run_id
        ),
    }
    headline = next(
        metric
        for metric in analytics.json()["dashboard"]["metrics"]
        if metric["key"] == "pass_rate"
    )
    return detail.json()["execution"]["summary"], headline, rows


def _graded(summary):
    return (summary["pass_rate"], summary["measured"], summary["outcomes"]["passed"])


def _assert_one_rate(summary, headline, rows):
    # The run page's analytics headline reads the run page's summary.
    assert (headline["value"], headline["measured"]) == (
        summary["pass_rate"],
        summary["measured"],
    )
    for name, row in rows.items():
        assert tuple(row[key] for key in GRADED_KEYS) == _graded(summary), name


@pytest.mark.django_db
def test_the_worked_example_reads_the_run_pages_pass_rate_on_every_list(
    auth_client, organization, workspace
):
    agent, execution = _worked_example(organization, workspace)

    summary, headline, rows = _surfaces(auth_client, workspace, agent, execution)

    # The world error on the linked hosted run is the environment's, outside the base; the unlinked error counts as
    # failed: two passes over three.
    assert (summary["pass_rate"], summary["measured"]) == (66.67, 3)
    _assert_one_rate(summary, headline, rows)
    for name, row in rows.items():
        # The trial reliability leaves both errors out, so it reads higher; it is kept, but not as the rate.
        assert row["trial_pass_rate"] == 100.0, name


@pytest.mark.django_db
def test_an_error_the_agent_caused_counts_against_the_pass_rate_on_every_list(
    auth_client, organization, workspace
):
    agent, execution = _worked_example(
        organization, workspace, AGENT_ERROR, ERRORED_WITHOUT_RECEIPT
    )

    summary, headline, rows = _surfaces(auth_client, workspace, agent, execution)

    # The agent's own error is a failure, and so is the errored trial no hosted run holds: two passes over five.
    assert (summary["pass_rate"], summary["measured"]) == (40.0, 5)
    _assert_one_rate(summary, headline, rows)


@pytest.mark.django_db
def test_a_trial_not_started_from_the_seed_counts_in_the_pass_rate_but_not_in_the_reliability(
    auth_client, organization, workspace
):
    agent, execution = _worked_example(organization, workspace, NOT_COMPARABLE_FAILED)

    summary, headline, rows = _surfaces(auth_client, workspace, agent, execution)

    # Two passes over the four calls that passed or failed (the unlinked error and the failed trial), as the run page
    # reads it.
    assert (summary["pass_rate"], summary["measured"]) == (50.0, 4)
    _assert_one_rate(summary, headline, rows)
    for name, row in rows.items():
        # The trial reliability leaves the errors and the failed trial out, so it reads higher: it is kept, but not
        # as the rate.
        assert (row["trial_pass_rate"], row["trials_evaluated"]) == (100.0, 2), name
        assert row["trials_excluded_not_comparable"] == 1, name
