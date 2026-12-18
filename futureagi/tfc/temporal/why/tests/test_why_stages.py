"""Change explanations on Temporal: the stages run in order and end with the
saved snapshot; every stage checks the Insights licence before it reads, so a
licence that lapses mid-run fails the run as a licence problem; an
entitlement service that can't answer is retried; the page shows only text
written for people; and a run starts on the queue its worker serves, with a
time limit.

No database: the explanation's organization lookup is stubbed, and the
workflow runs against a patched ``execute_activity``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from temporalio.exceptions import ActivityError, ApplicationError

from tfc.capabilities.errors import CapabilityDenied
from tfc.ee_gating import ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE, FeatureUnavailable
from tfc.temporal.why import activities, workflows
from tfc.temporal.why.types import QUEUE, WhyFailInput, WhyRunInput

STAGE_ACTIVITIES = [
    activities.why_series,
    activities.why_events,
    activities.why_compare,
    activities.why_decompose,
    activities.why_explain,
    activities.why_behaviour,
    activities.why_save,
]
# The service function each stage activity runs.
STAGE_FUNCTIONS = {
    "why_series": "read_series",
    "why_events": "collect_events",
    "why_compare": "compare_candidates",
    "why_decompose": "split_change",
    "why_explain": "decide",
    "why_behaviour": "summarise_behaviour",
    "why_save": "save",
}


@pytest.fixture
def explanation_org():
    """Every explanation belongs to one organization, without a database."""
    from tracer.models.why import WhyExplanation

    rows = MagicMock()
    rows.filter.return_value.values_list.return_value.first.return_value = uuid.uuid4()
    with patch.object(WhyExplanation, "no_workspace_objects", rows):
        yield


@pytest.fixture
def in_loop(monkeypatch):
    """Stages run in the test's own thread."""

    def to_async(fn, **_):
        async def run(*args):
            return fn(*args)

        return run

    monkeypatch.setattr("channels.db.database_sync_to_async", to_async)


@pytest.fixture
def stage_calls(monkeypatch):
    """Records each service stage that runs, instead of running it."""
    from tracer.services.why import explanations

    calls: list[tuple] = []
    for name in {*STAGE_FUNCTIONS.values(), "fail"}:
        monkeypatch.setattr(
            explanations,
            name,
            lambda *args, name=name: calls.append((name, *args)),
        )
    return calls


def _activity_error(name: str, cause: BaseException) -> ActivityError:
    try:
        raise ActivityError(
            "activity failed",
            scheduled_event_id=1,
            started_event_id=2,
            identity="w",
            activity_type=name,
            activity_id="1",
            retry_state=None,
        ) from cause
    except ActivityError as error:
        return error


def _run_workflow(failing: str | None = None, cause: BaseException | None = None):
    """The activities a run schedules, in order, and the failures it records,
    when ``failing`` fails with ``cause``."""
    ran: list[str] = []
    recorded: list[tuple[str, str]] = []

    async def execute_activity(name, arg, **_):
        if name == "why_fail":
            recorded.append((arg.message, arg.code))
            return None
        ran.append(name)
        if name == failing:
            assert cause is not None
            raise _activity_error(name, cause)
        return None

    with patch.object(workflows.workflow, "execute_activity", execute_activity):
        run = workflows.WhyExplanationWorkflow().run(WhyRunInput(explanation_id="e-1"))
        if failing is None:
            result = asyncio.run(run)
            assert result == {"explanation_id": "e-1"}
        else:
            with pytest.raises(ActivityError):
                asyncio.run(run)
    return ran, recorded


# ─── The run ─────────────────────────────────────────────────────────────────
def test_the_stages_run_in_order_and_end_with_the_saved_snapshot():
    ran, recorded = _run_workflow()
    assert ran == list(workflows.STAGES)
    assert ran[-1] == "why_save"
    assert recorded == []


def test_every_scheduled_activity_is_one_the_worker_registers():
    names = {fn.__name__ for fn in activities.ACTIVITIES}
    assert names == {*workflows.STAGES, "why_fail"}
    assert set(STAGE_FUNCTIONS) == set(workflows.STAGES)


@pytest.mark.parametrize("failing", workflows.STAGES)
def test_a_licence_lapse_at_any_stage_fails_the_run_as_a_licence_problem(failing):
    """The refusal stops the run where it lapsed and is recorded with its
    code, so the page offers the License settings, not a Retry."""
    refusal = ApplicationError(
        "Insights isn't included in this Enterprise license.",
        activities.LICENSE_CODE,
        type="CapabilityDenied",
        non_retryable=True,
    )
    ran, recorded = _run_workflow(failing, refusal)
    assert ran == list(workflows.STAGES[: workflows.STAGES.index(failing) + 1])
    assert recorded == [(refusal.message, "license")]


@pytest.mark.parametrize(
    "cause",
    [
        ApplicationError("Apps aren't loaded yet.", type="AppRegistryNotReady"),
        ApplicationError("Failed decoding arguments"),
        RuntimeError("worker lost"),
    ],
    ids=["sdk-converted", "untyped", "not-an-application-error"],
)
def test_internal_failure_text_never_reaches_the_page(cause):
    _, recorded = _run_workflow("why_compare", cause)
    assert recorded == [(workflows.FAILED_MESSAGE, "")]


@pytest.mark.parametrize(
    "cause",
    [
        ApplicationError(activities.NOT_CONNECTED_MESSAGE, type="WhyReadError"),
        ApplicationError(activities.BUSY_MESSAGE, type="WhyReadError"),
        ApplicationError(activities.STOPPED_MESSAGE, type="WhyStopped"),
        ApplicationError(
            ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE, type="CapabilityUnavailable"
        ),
    ],
    ids=["not-connected", "busy", "stopped", "entitlements-down"],
)
def test_the_stages_own_failures_reach_the_page(cause):
    _, recorded = _run_workflow("why_series", cause)
    assert recorded == [(cause.message, "")]


# ─── The licence, in every stage ─────────────────────────────────────────────
@pytest.mark.parametrize("stage", STAGE_ACTIVITIES, ids=lambda fn: fn.__name__)
def test_every_stage_checks_the_licence_before_it_reads(
    stage, explanation_org, in_loop, stage_calls
):
    denied = CapabilityDenied(
        feature_id="insights", reason_code="LICENSE_FEATURE_MISSING"
    )
    with patch("tfc.ee_gating.check_ee_feature", side_effect=denied):
        with pytest.raises(ApplicationError) as refused:
            asyncio.run(stage(WhyRunInput(explanation_id="e-1")))
    assert refused.value.type == "CapabilityDenied"
    assert refused.value.non_retryable
    assert refused.value.details == (activities.LICENSE_CODE,)
    assert stage_calls == []

    with patch("tfc.ee_gating.check_ee_feature"):
        asyncio.run(stage(WhyRunInput(explanation_id="e-1")))
    assert stage_calls == [(STAGE_FUNCTIONS[stage.__name__], "e-1")]


def test_recording_a_failure_needs_no_licence(explanation_org, in_loop, stage_calls):
    denied = CapabilityDenied(
        feature_id="insights", reason_code="LICENSE_FEATURE_MISSING"
    )
    with patch("tfc.ee_gating.check_ee_feature", side_effect=denied):
        asyncio.run(
            activities.why_fail(
                WhyFailInput(explanation_id="e-1", message="Refused.", code="license")
            )
        )
    assert stage_calls == [("fail", "e-1", "Refused.", "license")]


@pytest.mark.parametrize(
    "denial",
    [
        CapabilityDenied(feature_id="insights", reason_code="RESOLVER_UNAVAILABLE"),
        FeatureUnavailable(
            "insights", detail="Feature entitlement service is unavailable."
        ),
    ],
    ids=["resolver-unavailable", "service-unavailable"],
)
def test_an_unanswerable_entitlement_check_is_retried_not_a_denial(
    explanation_org, denial
):
    with patch("tfc.ee_gating.check_ee_feature", side_effect=denial):
        with pytest.raises(ApplicationError) as raised:
            activities.require_license("e-1")
    assert raised.value.type == "CapabilityUnavailable"
    assert not raised.value.non_retryable
    assert raised.value.message == ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE


# ─── Service failures, as the page reads them ────────────────────────────────
def _raises(exc):
    def stage(*_):
        raise exc

    return stage


def test_service_failures_become_errors_written_for_people(in_loop):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
    from tracer.services.why.events import NotConnected
    from tracer.services.why.explanations import Stopped

    def failure(exc) -> ApplicationError:
        with pytest.raises(ApplicationError) as raised:
            asyncio.run(activities._run("x", _raises(exc), "e-1", licensed=False))
        return raised.value

    missing = failure(NotConnected())
    assert (missing.type, missing.non_retryable) == ("WhyReadError", True)
    assert missing.message == activities.NOT_CONNECTED_MESSAGE
    # A read over its budget may answer on the next attempt.
    busy = failure(ReadDeadlineExceeded("budget"))
    assert (busy.type, busy.non_retryable) == ("WhyReadError", False)
    assert busy.message == activities.BUSY_MESSAGE
    stopped = failure(Stopped())
    assert (stopped.type, stopped.non_retryable) == ("WhyStopped", True)
    internal = failure(KeyError("points"))
    assert internal.message == activities.FAILED_MESSAGE
    assert "points" not in internal.message


# ─── Starting a run ──────────────────────────────────────────────────────────
def test_an_explanation_starts_on_the_registered_queue_with_a_limit():
    from tfc.temporal.common import registry
    from tfc.temporal.why import client

    started = {}

    def start_workflow_sync(workflow_class, workflow_input, **options):
        started.update(options, workflow=workflow_class, input=workflow_input)

    with patch.object(client, "start_workflow_sync", start_workflow_sync):
        assert client.start_why_explanation("e-1") == "why-explanation-e-1"
    assert started["workflow"] is workflows.WhyExplanationWorkflow
    assert started["input"] == WhyRunInput(explanation_id="e-1")
    assert started["task_queue"] == QUEUE
    assert started["execution_timeout"] == client.RUN_TIMEOUT
    assert started["cancel_existing"] is False

    assert workflows.WhyExplanationWorkflow in registry.get_workflows_for_queue(QUEUE)
    registered = registry.get_activities_for_queue(QUEUE)
    assert all(fn in registered for fn in activities.ACTIVITIES)


def test_the_time_limit_covers_every_retry_of_every_stage():
    """A stage that fails on every attempt still reaches why_fail before
    Temporal closes the run, unless the activities waited on the queue for
    longer than the margin (not bounded; the lost-run sweep fails such a
    run); the view stops joining a run by then."""
    from tfc.temporal.why import client
    from tracer.services.why import explanations

    # Three attempts of 3 minutes with 5 s and then 10 s between them, for
    # each of seven stages, and 30 s to record the failure.
    assert workflows.STAGE_BUDGET == timedelta(minutes=9, seconds=15)
    assert workflows.RUN_BUDGET == timedelta(minutes=65, seconds=15)
    assert workflows.STAGE_RETRY.maximum_attempts == workflows.STAGE_ATTEMPTS
    assert client.RUN_TIMEOUT >= workflows.RUN_BUDGET
    assert client.RUN_TIMEOUT <= explanations.ACTIVE_RUN_WINDOW


@pytest.mark.parametrize(
    ("schedule_id", "sweep", "every"),
    [
        ("sweep-lost-why-explanations", activities.sweep_lost_why_explanations, 60),
        ("recheck-why-explanations", activities.recheck_why_explanations, 300),
    ],
)
def test_the_sweeps_are_scheduled_on_the_explanations_worker(schedule_id, sweep, every):
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules import ALL_SCHEDULES

    (config,) = [
        schedule for schedule in ALL_SCHEDULES if schedule.schedule_id == schedule_id
    ]
    assert (config.activity_name, config.interval_seconds, config.queue) == (
        sweep._activity_name,
        every,
        QUEUE,
    )
    assert sweep._metadata["max_retries"] == 0
    registered = registry.get_activities_for_queue(QUEUE)
    assert _ACTIVITY_WRAPPERS[sweep._activity_name] in registered
