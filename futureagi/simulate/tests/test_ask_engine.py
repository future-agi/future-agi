"""The engine step: one typed question over the calls a person chose.

An ask is launched once, by a person, after the check before launch. It saves one
template per typed question the way Instant Eval does (its tag, its model), writes
one pending result row per call and question, and queues one job. The job grades
each row at most once, through the shared evaluator's entry (``run_eval_func``),
at most four at a time for one organisation, and writes only its result rows:
nothing on the call or the run. Only the decision model's network call is faked
here, so the evaluator, its size check, its log row and its billing are the real
ones.
"""

from __future__ import annotations

import ast
import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import TestCase
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition, Scenarios, SimulateAsk, SimulateEvalResult
from simulate.models.hosted_harness import HostedHarnessJob
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services import ask_engine as engine
from simulate.services import call_evidence
from simulate.services.ask_engine import (
    MAX_GRADING_AT_ONCE_PER_ORG,
    TEMPLATE_TAG,
    TYPED_QUESTION_MODEL,
    grade_row,
    launch_ask,
    result_counts,
    run_ask,
    typed_question,
)
from simulate.services.ask_selection import (
    LaunchRefused,
    SelectionKind,
    check_before_launch,
    freeze_selection,
)
from simulate.services.call_evidence import Cause, Evidence, Kind
from simulate.services.call_evidence import State as EvidenceState
from simulate.services.canonical_json import canonical_digest

# The grading runs the real decision-model evaluator, which ships in ee/.
pytest.importorskip("ee.jev.client")

STATE = SimulateEvalResult.State
LONG_TAIL_MARKER = "MARKER-AT-THE-VERY-END-7f3a"

# --- fixtures (copied, not imported, from the other simulate tests) ------------


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="You are a refunds agent.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def agent_version(db, agent_definition):
    version = agent_definition.create_version(
        description="You are a refunds agent. Never refund over 100.",
        commit_message="v1",
    )
    # The reader takes the instructions from the version's snapshot.
    version.configuration_snapshot = {
        **(version.configuration_snapshot or {}),
        "description": "You are a refunds agent. Never refund over 100.",
    }
    version.save(update_fields=["configuration_snapshot"])
    return version


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Simulator",
        prompt="You are a caller.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, workspace, agent_definition):
    return Scenarios.objects.create(
        name="Refund",
        description="Refund.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
    )


@pytest.fixture
def run(
    db,
    organization,
    workspace,
    agent_definition,
    agent_version,
    simulator_agent,
    scenario,
):
    run_test = RunTest.objects.create(
        name="Run",
        description="Run under test",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=2,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )


@pytest.fixture
def calls(run, scenario):
    return [
        CallExecution.objects.create(
            test_execution=run,
            scenario=scenario,
            phone_number=f"+1555000000{index}",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            provider_call_data={"vapi": {"id": f"v{index}"}},
            eval_outputs={"own-eval": {"output": "Passed", "status": "completed"}},
            call_metadata={"eval_started": True, "eval_completed": True},
        )
        for index in range(2)
    ]


@pytest.fixture
def selection(organization, workspace, user, run, calls):
    return freeze_selection(
        kind=SelectionKind.RUNS,
        organization_id=organization.id,
        workspace_id=workspace.id,
        run_ids=[str(run.id)],
        note="Every call",
        asked_by_id=user.id,
    )


def _question(key="q1", kinds=(Kind.AGENT_INSTRUCTIONS,)):
    return typed_question(
        key,
        "Do the agent's instructions forbid refunds over 100?",
        kinds=kinds,
    )


def _answer(choice="Yes"):
    return {
        "model": "jev-1.14.0",
        "answers": {
            "q1": {
                "type": "choice",
                "choice": choice,
                "probabilities": {"Yes": 0.9, "No": 0.1}
                if choice == "Yes"
                else {"Yes": 0.1, "No": 0.9},
                "confidence": 0.8,
            }
        },
        "usage": {"input_tokens": 120, "output_tokens": 1},
    }


class FakeDecisionModel:
    """The decision model's network call, and only that. Records each request."""

    def __init__(self, answer=None, error=None):
        self.requests = []
        self.answer = answer or _answer()
        self.error = error
        self.before = None

    def __call__(self, client, payload, timeout):
        if self.before is not None:
            self.before()
        self.requests.append(json.loads(json.dumps(payload)))
        if self.error is not None:
            raise self.error
        return self.answer


@pytest.fixture
def decision_model(settings):
    """A Jev answer for every request; the org's key, capability and credits pass."""
    settings.JEV_MAX_RETRIES = 0
    fake = FakeDecisionModel()
    with (
        patch(
            "ee.jev.client.JevSystemOneClient._request",
            autospec=True,
            side_effect=fake,
        ),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            return_value="fixture-org-key",
        ),
        patch("tfc.capabilities.service.check_or_raise"),
        # The shared evaluator's feedback lookup closes every database
        # connection when it is done, which ends the test's transaction.
        patch(
            "model_hub.views.eval_runner.EvaluationRunner.get_few_shot_examples",
            return_value=[],
        ),
    ):
        yield fake


@pytest.fixture
def gate_passes():
    """The check before launch's gate: capability, key and credits pass."""
    with (
        patch("simulate.services.ask_selection._check_key"),
        patch("simulate.services.ask_selection._check_credits"),
        patch("simulate.services.ask_selection._credits", return_value=None),
    ):
        yield


@pytest.fixture
def queued():
    with patch.object(engine.run_ask, "apply_async") as apply_async:
        yield apply_async


def _launch(selection, organization, workspace, user, *questions):
    # The job is queued once the launch commits, so run what waits on the commit.
    with TestCase.captureOnCommitCallbacks(execute=True):
        return launch_ask(
            selection,
            list(questions) or [_question()],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
        )


def _rows(ask):
    return list(SimulateEvalResult.objects.filter(ask=ask).order_by("created_at", "id"))


def _run_ask(ask):
    # The job's own function, without the queue wrapper: that wrapper closes the
    # database connection, which would end the test's transaction.
    run_ask._original_func(str(ask.id))


@pytest.fixture(autouse=True)
def _grade_on_one_thread(monkeypatch):
    # Threads open their own connections, which can't see the test's rows.
    monkeypatch.setattr(engine, "GRADING_THREADS", 1)


def _grade_all(ask):
    for row in _rows(ask):
        grade_row(str(row.id))


# --- launching --------------------------------------------------------------------


@pytest.mark.django_db
def test_launch_writes_one_pending_row_per_call_and_question_and_queues_one_job(
    organization, workspace, user, selection, calls, gate_passes, queued
):
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        _question("q1"),
        _question("q2", kinds=(Kind.AGENT_INSTRUCTIONS, Kind.SCENARIO)),
    )

    rows = _rows(ask)
    assert len(rows) == 4
    assert {(str(r.call_execution_id), r.question_key) for r in rows} == {
        (str(call.id), key) for call in calls for key in ("q1", "q2")
    }
    assert {r.state for r in rows} == {STATE.PENDING}
    assert {r.origin for r in rows} == {SimulateEvalResult.Origin.ASK}
    assert all(r.claimed_at is None for r in rows)
    assert {r.organization_id for r in rows} == {organization.id}
    assert {r.workspace_id for r in rows} == {workspace.id}
    assert ask.selection["call_ids"] == [str(call.id) for call in calls]
    assert ask.asked_by == user
    assert ask.status == SimulateAsk.Status.RUNNING
    queued.assert_called_once()
    assert queued.call_args.kwargs["args"] == (str(ask.id),)


@pytest.mark.django_db
def test_a_typed_question_is_saved_as_instant_eval_saves_one(
    organization, workspace, user, selection, gate_passes, queued
):
    """It appears in the organisation's eval library, as Instant Eval's do."""
    ask = _launch(selection, organization, workspace, user)

    (question,) = ask.questions
    template = EvalTemplate.objects.get(id=question["eval_template_id"])
    assert template.organization_id == organization.id
    assert template.eval_tags == [TEMPLATE_TAG] == ["instant-eval"]
    assert template.model == TYPED_QUESTION_MODEL == "jev-latest"
    assert template.visible_ui is True
    assert template.choices == ["Yes", "No"]
    assert template.choice_scores == {"Yes": 1, "No": 0}
    assert template.config["rule_prompt"] == question["criteria"]
    assert template.config["jev_mapping"]["question_type"] == "choice"
    # Every input is named in the criteria as sent.
    assert "{{agent_instructions}}" in question["criteria"]
    assert question["criteria"].startswith(
        "Do the agent's instructions forbid refunds over 100?"
    )


@pytest.mark.django_db
def test_a_launch_the_check_refuses_writes_nothing_and_queues_nothing(
    organization, workspace, user, selection, queued
):
    with (
        patch(
            "simulate.services.ask_selection._check_key",
            side_effect=LaunchRefused("JEV_KEY_MISSING", "No key"),
        ),
        patch("simulate.services.ask_selection._credits", return_value=None),
        pytest.raises(LaunchRefused) as refused,
    ):
        _launch(selection, organization, workspace, user)

    assert refused.value.code == "JEV_KEY_MISSING"
    assert not SimulateAsk.objects.exists()
    assert not SimulateEvalResult.objects.filter(origin="ask").exists()
    assert not EvalTemplate.objects.filter(eval_tags=[TEMPLATE_TAG]).exists()
    queued.assert_not_called()


@pytest.mark.django_db
def test_a_launch_whose_cost_changed_since_it_was_shown_is_refused(
    organization, workspace, user, selection, queued
):
    with (
        patch("simulate.services.ask_selection._check_key"),
        patch("simulate.services.ask_selection._check_credits"),
        patch("simulate.services.ask_selection._credits", return_value=4.0),
        pytest.raises(LaunchRefused) as refused,
    ):
        launch_ask(
            selection,
            [_question()],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=2.0,
        )

    assert refused.value.code == "cost_changed"
    assert not SimulateAsk.objects.exists()
    queued.assert_not_called()


@pytest.mark.django_db
def test_an_organisation_at_its_running_asks_limit_is_refused_another_launch(
    organization, workspace, user, selection, gate_passes, queued
):
    """The jobs are faked, so each launched ask stays running. Another
    organisation's running asks don't count, and neither do finished or stopped
    ones."""
    from accounts.models import Organization

    limit = engine.MAX_RUNNING_ASKS_PER_ORG
    other = Organization.objects.create(name="Another organisation")
    for _ in range(limit):
        SimulateAsk.objects.create(
            organization=other, selection={}, questions=[], shown={}
        )

    asks = [_launch(selection, organization, workspace, user) for _ in range(limit)]
    templates = EvalTemplate.objects.filter(eval_tags=[TEMPLATE_TAG]).count()
    rows = SimulateEvalResult.objects.filter(organization=organization).count()

    with pytest.raises(LaunchRefused) as refused:
        _launch(selection, organization, workspace, user)

    assert refused.value.code == "too_many_running"
    assert str(limit) in refused.value.message
    # Nothing of the refused launch is written or queued.
    assert SimulateAsk.objects.filter(organization=organization).count() == limit
    assert SimulateEvalResult.objects.filter(organization=organization).count() == rows
    assert EvalTemplate.objects.filter(eval_tags=[TEMPLATE_TAG]).count() == templates
    assert queued.call_count == limit

    # A finished ask and a stopped one each give their place back.
    SimulateAsk.objects.filter(id=asks[0].id).update(status=SimulateAsk.Status.FINISHED)
    _launch(selection, organization, workspace, user)
    SimulateAsk.objects.filter(id=asks[1].id).update(
        status=SimulateAsk.Status.STOPPED, stop_cause=engine.STOPPED_BY_PERSON
    )
    _launch(selection, organization, workspace, user)
    with pytest.raises(LaunchRefused):
        _launch(selection, organization, workspace, user)
    running = SimulateAsk.objects.filter(
        organization=organization, status=SimulateAsk.Status.RUNNING
    )
    assert running.count() == limit


@pytest.mark.django_db
def test_deleted_or_stale_running_asks_do_not_hold_the_limit(
    organization, workspace, user, selection, gate_passes, queued
):
    """A deleted ask, and one still marked running long after its settle window,
    give their place back."""
    from datetime import timedelta

    from django.utils import timezone

    limit = engine.MAX_RUNNING_ASKS_PER_ORG
    asks = [_launch(selection, organization, workspace, user) for _ in range(limit)]
    with pytest.raises(LaunchRefused):
        _launch(selection, organization, workspace, user)

    SimulateAsk._base_manager.filter(id=asks[0].id).update(deleted=True)
    _launch(selection, organization, workspace, user)

    long_ago = timezone.now() - (
        engine.SETTLE_AFTER + engine.SETTLE_MARGIN + timedelta(minutes=1)
    )
    SimulateAsk._base_manager.filter(id=asks[1].id).update(created_at=long_ago)
    _launch(selection, organization, workspace, user)

    with pytest.raises(LaunchRefused):
        _launch(selection, organization, workspace, user)


@pytest.mark.django_db
def test_a_running_ask_whose_job_started_late_still_holds_its_place(
    organization, workspace, user, selection, gate_passes, queued
):
    """Launched before the settle window, but its job started within it: the job
    is still grading and the settle leaves it to, so it counts. One whose job
    started before the window, or never started, gives its place back."""
    limit = engine.MAX_RUNNING_ASKS_PER_ORG
    asks = [_launch(selection, organization, workspace, user) for _ in range(limit)]
    window = engine.SETTLE_AFTER + engine.SETTLE_MARGIN
    long_ago = timezone.now() - window - timedelta(minutes=1)
    recently = timezone.now() - timedelta(minutes=1)
    late = SimulateAsk._base_manager.get(id=asks[0].id)
    SimulateAsk._base_manager.filter(id=late.id).update(
        created_at=long_ago,
        shown={**late.shown, engine.JOB_STARTED_KEY: recently.isoformat()},
    )

    with pytest.raises(LaunchRefused) as refused:
        _launch(selection, organization, workspace, user)
    assert refused.value.code == "too_many_running"

    # Its job started before the window too: no delivery can still be grading.
    SimulateAsk._base_manager.filter(id=late.id).update(
        shown={**late.shown, engine.JOB_STARTED_KEY: long_ago.isoformat()}
    )
    _launch(selection, organization, workspace, user)

    # Launched before the window and never started.
    SimulateAsk._base_manager.filter(id=asks[1].id).update(created_at=long_ago)
    _launch(selection, organization, workspace, user)

    with pytest.raises(LaunchRefused):
        _launch(selection, organization, workspace, user)


@pytest.mark.django_db
def test_a_repeated_launch_with_the_same_key_returns_the_first_ask_at_the_running_cap(
    organization, workspace, user, selection, gate_passes, queued
):
    """At the running-ask cap, repeating a launch with the same launch_key returns
    the original ask instead of failing with too_many_running."""
    limit = engine.MAX_RUNNING_ASKS_PER_ORG
    key = uuid4()
    with TestCase.captureOnCommitCallbacks(execute=True):
        first = launch_ask(
            selection,
            [_question()],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            launch_key=key,
        )
    for _ in range(limit - 1):
        _launch(selection, organization, workspace, user)

    # A brand-new launch without that key is refused at the cap.
    with pytest.raises(LaunchRefused) as refused:
        _launch(selection, organization, workspace, user)
    assert refused.value.code == "too_many_running"

    # Repeating the first launch with the same key returns the first ask,
    # creates no extra SimulateAsk row, and queues no extra job.
    with TestCase.captureOnCommitCallbacks(execute=True):
        repeated = launch_ask(
            selection,
            [_question()],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            launch_key=key,
        )

    assert repeated.id == first.id
    assert SimulateAsk.objects.filter(organization=organization).count() == limit
    assert queued.call_count == limit


@pytest.mark.django_db
def test_a_question_that_reads_audio_is_refused_for_a_decision_model():
    with pytest.raises(LaunchRefused) as refused:
        typed_question("q1", "Was the caller angry?", kinds=(Kind.AUDIO,))

    assert refused.value.code == "audio_unsupported"


@pytest.mark.django_db
@pytest.mark.parametrize("mark", ["{{ x }}", "{% if x %}", "{# note #}"])
def test_a_question_with_template_braces_is_refused(mark):
    # The question starts the template's instructions; its braces would be read
    # as variables or template code.
    with pytest.raises(LaunchRefused) as refused:
        typed_question("q1", f"Did the agent say {mark}?", kinds=(Kind.TRANSCRIPT,))

    assert refused.value.code == "question_invalid"


@pytest.mark.django_db
def test_a_queue_that_refuses_the_job_leaves_infrastructure_errors_not_fails(
    organization, workspace, user, selection, gate_passes
):
    """A queue that refuses the job closes the rows as infrastructure errors."""
    with patch.object(
        engine.run_ask, "apply_async", side_effect=RuntimeError("queue down")
    ):
        ask = _launch(selection, organization, workspace, user)

    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.INFRASTRUCTURE_ERROR}
    assert {r.cause for r in rows} == {"queue_refused"}
    assert {r.label for r in rows} == {None}
    ask.refresh_from_db()
    # Closed by the system, not by a person: the ask reads Interrupted.
    assert (ask.status, ask.stop_cause) == (
        SimulateAsk.Status.STOPPED,
        "queue_refused",
    )
    counts = result_counts(ask)["q1"]
    assert counts["infrastructure_error"] == 2
    assert counts["answered"] == 0
    assert counts["rate"] == {"answered": 0, "labels": {}}


# --- grading ----------------------------------------------------------------------


@pytest.mark.django_db
def test_a_grading_writes_the_answer_on_its_row_through_the_shared_evaluator(
    organization, workspace, user, selection, calls, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)

    _grade_all(ask)

    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.ANSWERED}
    assert {r.label for r in rows} == {"Yes"}
    assert {r.score for r in rows} == {1.0}
    assert {r.confidence for r in rows} == {0.8}
    assert all(r.reason for r in rows)
    assert all(r.evaluator_log_id for r in rows)
    assert all(r.finished_at for r in rows)
    assert len({r.question_definition["version"] for r in rows}) == 1
    evidence = rows[0].evidence["agent_instructions"]
    assert evidence["source"] == "stated_by_the_user"
    assert evidence["digest"]
    assert len(decision_model.requests) == 2
    # Variables only: the state holds the kind the question reads, nothing else.
    assert decision_model.requests[0]["state"] == (
        "You are a refunds agent. Never refund over 100."
    )


@pytest.mark.django_db
def test_a_marker_at_the_end_of_long_instructions_reaches_the_model_whole(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    decision_model,
):
    """For the decision model: nothing on the path cuts."""
    long_text = ("Refund rules, paragraph after paragraph. " * 1500) + LONG_TAIL_MARKER
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": long_text,
    }
    agent_version.save(update_fields=["configuration_snapshot"])
    ask = _launch(selection, organization, workspace, user)

    grade_row(str(_rows(ask)[0].id))

    (sent,) = decision_model.requests
    assert sent["state"] == long_text
    assert sent["state"].endswith(LONG_TAIL_MARKER)
    instructions = json.dumps(sent["questions"]["q1"]["instructions"])
    assert LONG_TAIL_MARKER in instructions
    assert _rows(ask)[0].state == STATE.ANSWERED


@pytest.mark.django_db
def test_an_input_too_large_for_the_model_is_unmeasured_and_never_sent(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    decision_model,
):
    """Instructions are never cut: too large is unmeasured, and costs nothing."""
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        # Words, not one unbroken run: the shared URL-password redaction is slow
        # on a single 200,000-character token.
        "description": "Refund only with a receipt. " * 8_000,
    }
    agent_version.save(update_fields=["configuration_snapshot"])
    ask = _launch(selection, organization, workspace, user)

    _grade_all(ask)

    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.UNMEASURED}
    assert {r.cause for r in rows} == {"too_large"}
    assert {r.evaluator_log_id for r in rows} == {None}
    assert decision_model.requests == []
    # Refused before the evaluator: it writes no usage log row of its own.
    from ee.usage.models.usage import APICallLog

    assert not APICallLog.objects.filter(organization=organization).exists()


@pytest.mark.django_db
def test_a_kind_not_captured_when_graded_is_unmeasured_with_no_evaluator_call(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    decision_model,
):
    ask = _launch(selection, organization, workspace, user)
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": "",
    }
    agent_version.description = ""
    agent_version.save()

    _grade_all(ask)

    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.UNMEASURED}
    assert {r.cause for r in rows} == {"no_whole_instructions"}
    assert decision_model.requests == []


@pytest.mark.django_db
def test_an_evaluator_failure_is_a_grading_error_never_a_fail(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """An evaluator that fails gives a grading error, never an answer."""
    from ee.jev.client import JevGatewayError

    decision_model.error = JevGatewayError("JEV_PROVIDER_ERROR")
    ask = _launch(selection, organization, workspace, user)

    _grade_all(ask)

    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.GRADING_ERROR}
    assert {r.cause for r in rows} == {"JEV_PROVIDER_ERROR"}
    assert {r.label for r in rows} == {None}
    assert {r.score for r in rows} == {None}
    assert "TypeSafe" in rows[0].reason
    counts = result_counts(ask)["q1"]
    assert counts["grading_error"] == 2
    assert counts["rate"] == {"answered": 0, "labels": {}}


@pytest.mark.django_db
def test_credits_that_run_out_stop_the_ask_and_cancel_what_has_not_run(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    from ee.usage.exceptions import UsageLimitExceeded

    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)
    refusal = UsageLimitExceeded.__new__(UsageLimitExceeded)
    with patch(
        "simulate.services.ask_engine.run_eval_func", side_effect=refusal
    ) as evaluator:
        grade_row(str(first.id))
        # The stop cancels what has not run, before anything else is graded.
        second.refresh_from_db()
        assert (second.state, second.cause) == (STATE.CANCELLED, "credits")
        grade_row(str(second.id))

    assert evaluator.call_count == 1
    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.CANCELLED}
    assert {r.cause for r in rows} == {"credits"}
    ask.refresh_from_db()
    assert ask.status == SimulateAsk.Status.STOPPED
    assert ask.stop_cause == "credits"


@pytest.mark.django_db
def test_an_input_the_evaluator_refused_unsent_is_unmeasured_too_large(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """The agent evaluator refuses an input over its first-message cap before
    any model call: the ask reads that as too large to grade, not as a failed
    grading."""
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    ask = _launch(selection, organization, workspace, user)
    first, _second = _rows(ask)
    with patch(
        "simulate.services.ask_engine.run_eval_func",
        side_effect=RuntimeError("wrapped"),
    ) as evaluator:
        evaluator.side_effect.__cause__ = InputTooLargeNotSent()
        assert grade_row(str(first.id)) == "done"

    first.refresh_from_db()
    assert (first.state, first.cause) == (STATE.UNMEASURED, "too_large")
    assert (first.label, first.score) == (None, None)


@pytest.mark.django_db
def test_a_rate_limit_closes_only_the_grading_it_stopped(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    from tfc.utils.evaluation_denials import EvaluationRateLimited

    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)
    with patch(
        "simulate.services.ask_engine.run_eval_func",
        side_effect=EvaluationRateLimited(details={"window": "minute"}),
    ):
        assert grade_row(str(first.id)) == "done"

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.state, first.cause) == (STATE.GRADING_ERROR, "rate_limited")
    assert (second.state, second.claimed_at) == (STATE.PENDING, None)
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.RUNNING, "")
    # The window resets by itself: the next grading goes through.
    assert grade_row(str(second.id)) == "done"
    second.refresh_from_db()
    assert second.state == STATE.ANSWERED


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["insufficient_credits", "resource_limit"])
def test_a_usage_log_that_refuses_for_credits_stops_the_ask_too(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    status,
):
    # The shared evaluator's other refusal: its usage log row is not created as
    # processing, and it raises ValueError("API call not allowed : ", status).
    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)
    with patch(
        "simulate.services.ask_engine.run_eval_func",
        side_effect=ValueError("API call not allowed : ", status),
    ):
        grade_row(str(first.id))

    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.CANCELLED}
    assert {r.cause for r in rows} == {"credits"}
    ask.refresh_from_db()
    assert ask.status == SimulateAsk.Status.STOPPED


@pytest.mark.django_db
def test_a_failure_of_the_step_itself_still_closes_the_claimed_row(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]

    with patch.object(engine, "_too_large", side_effect=RuntimeError("boom")):
        assert grade_row(str(row.id)) == "done"

    row.refresh_from_db()
    assert (row.state, row.cause) == (STATE.GRADING_ERROR, "step_failed")
    assert "boom" not in (row.reason or "")
    assert decision_model.requests == []


# --- at most once, and at most four at a time --------------------------------------


@pytest.mark.django_db
def test_a_grading_delivered_twice_charges_once_and_leaves_one_row(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """A grading delivered twice is charged once and leaves one row."""
    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    logs_before = APICallLog.objects.count()

    grade_row(str(row.id))
    grade_row(str(row.id))

    assert len(decision_model.requests) == 1
    assert APICallLog.objects.count() == logs_before + 1
    assert (
        SimulateEvalResult.objects.filter(
            ask=ask, call_execution_id=row.call_execution_id, question_key="q1"
        ).count()
        == 1
    )


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["instructions", "new_version", "deleted"])
def test_a_question_edited_in_the_library_after_launch_is_not_graded(
    settings,
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    change,
):
    """The template is in the org's library and can change while the ask runs; a
    row is graded only on the question as it was launched, and costs nothing."""
    # Switch off: the row decides. Switch on: test_ask_version_switch.py.
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 0
    from ee.usage.models.usage import APICallLog
    from model_hub.models.evals_metric import EvalTemplateVersion

    ask = _launch(selection, organization, workspace, user)
    template = EvalTemplate.objects.get(id=ask.questions[0]["eval_template_id"])
    if change == "instructions":
        template.config = {**template.config, "rule_prompt": "Something else?"}
        template.save(update_fields=["config"])
    elif change == "new_version":
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            prompt_messages=[],
            config_snapshot=template.config,
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
        )
    else:
        EvalTemplate.objects.filter(id=template.id).update(deleted=True)

    _grade_all(ask)

    rows = _rows(ask)
    assert {(r.state, r.cause) for r in rows} == {
        (STATE.GRADING_ERROR, "question_changed")
    }
    assert decision_model.requests == []
    assert not APICallLog.objects.filter(organization=organization).exists()


@pytest.mark.django_db
def test_the_claim_itself_refuses_a_row_another_delivery_took(
    organization, workspace, user, selection, gate_passes, queued
):
    """Two deliveries that both read the row unclaimed: only one claim holds."""
    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    stale = SimulateEvalResult.objects.get(id=row.id)

    first = engine._claim(stale)
    second = engine._claim(stale)

    assert first not in ("taken", "busy")
    assert second == "taken"


@pytest.mark.django_db
def test_a_row_taken_by_a_worker_that_died_becomes_an_infrastructure_error(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    SimulateEvalResult.objects.filter(id=row.id).update(
        claimed_at=timezone.now() - engine.GRADING_GIVE_UP - timedelta(seconds=1)
    )

    _run_ask(ask)

    row.refresh_from_db()
    assert row.state == STATE.INFRASTRUCTURE_ERROR
    assert row.cause == "worker_died"
    # It is not run again by itself; only the row nobody had taken was graded.
    assert len(decision_model.requests) == 1


@pytest.mark.django_db
def test_rows_still_waiting_when_the_job_runs_out_of_time_are_not_left_pending(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    monkeypatch,
):
    ask = _launch(selection, organization, workspace, user)
    # The organisation has no free place, and the job's time is already up.
    monkeypatch.setattr(engine, "MAX_GRADING_AT_ONCE_PER_ORG", 0)
    monkeypatch.setattr(engine, "RUN_TIME_LIMIT_SECONDS", 300)

    _run_ask(ask)

    rows = _rows(ask)
    assert {(r.state, r.cause) for r in rows} == {
        (STATE.INFRASTRUCTURE_ERROR, "not_run")
    }
    assert decision_model.requests == []
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "not_run")


@pytest.mark.django_db
def test_an_ask_whose_job_ended_is_settled_when_read(
    organization, workspace, user, selection, gate_passes, queued
):
    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)
    SimulateEvalResult.objects.filter(ask=ask).update(
        created_at=timezone.now() - engine.SETTLE_AFTER - timedelta(seconds=1)
    )
    SimulateEvalResult.objects.filter(id=first.id).update(
        claimed_at=timezone.now() - engine.GRADING_GIVE_UP - timedelta(seconds=1)
    )

    engine.settle_ask(ask.id)

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.state, first.cause) == (STATE.INFRASTRUCTURE_ERROR, "worker_died")
    assert (second.state, second.cause) == (STATE.INFRASTRUCTURE_ERROR, "job_ended")
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "job_ended")


@pytest.mark.django_db
def test_a_recent_ask_is_left_to_its_job_when_read(
    organization, workspace, user, selection, gate_passes, queued
):
    ask = _launch(selection, organization, workspace, user)

    engine.settle_ask(ask.id)

    assert {r.state for r in _rows(ask)} == {STATE.PENDING}
    ask.refresh_from_db()
    assert ask.status == SimulateAsk.Status.RUNNING


@pytest.mark.django_db
def test_a_job_that_waited_in_the_queue_is_settled_from_its_own_start(
    organization, workspace, user, selection, gate_passes, queued, _settle_not_queued
):
    """The launch was longer ago than the settle's time, but the job only started
    now. A reader and the launch's settle leave its rows to it; the job's start
    queues a settle timed from that start, which closes them once its time is
    over."""
    ask = _launch(selection, organization, workspace, user)
    launched = timezone.now() - engine.SETTLE_AFTER - timedelta(minutes=1)
    SimulateAsk.objects.filter(id=ask.id).update(created_at=launched)
    SimulateEvalResult.objects.filter(ask=ask).update(created_at=launched)
    _settle_not_queued.reset_mock()

    # What a delivery of the job does first, here long after the launch.
    engine._job_started(ask.id)

    (own,) = _settle_not_queued.call_args_list
    assert own.kwargs["args"] == (str(ask.id),)
    assert own.kwargs["start_delay"] == engine.SETTLE_AFTER + engine.SETTLE_MARGIN
    assert own.kwargs["task_id"] != f"simulate-ask-settle-{ask.id}"

    engine.settle_ask(ask.id)
    engine.settle_ask_later._original_func(str(ask.id))

    assert {(r.state, r.claimed_at) for r in _rows(ask)} == {(STATE.PENDING, None)}
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.RUNNING, "")

    # Once the job's own time is over, the same settle closes them.
    started = timezone.now() - engine.SETTLE_AFTER - timedelta(seconds=1)
    SimulateAsk.objects.filter(id=ask.id).update(
        shown={**ask.shown, engine.JOB_STARTED_KEY: started.isoformat()}
    )
    engine.settle_ask(ask.id)

    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "job_ended")
    }
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "job_ended")


@pytest.mark.django_db
def test_the_job_keeps_its_first_start_across_deliveries(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    ask.refresh_from_db()
    assert engine.JOB_STARTED_KEY not in ask.shown

    _run_ask(ask)
    ask.refresh_from_db()
    first = ask.shown[engine.JOB_STARTED_KEY]
    engine._job_started(ask.id)

    ask.refresh_from_db()
    assert ask.shown[engine.JOB_STARTED_KEY] == first
    started = engine._job_started_at(ask.id)
    assert started is not None
    assert started.isoformat() == first


@pytest.mark.django_db
def test_no_more_than_four_gradings_run_at_once_for_one_organisation(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    other = _launch(selection, organization, workspace, user)
    in_flight = _rows(other)
    # Four rows of the organisation's other ask are being graded right now.
    for row in in_flight[:2]:
        SimulateEvalResult.objects.filter(id=row.id).update(claimed_at=timezone.now())
    busy = [
        SimulateEvalResult.objects.create(
            organization=organization,
            workspace=workspace,
            origin=SimulateEvalResult.Origin.ASK,
            ask=other,
            call_execution=in_flight[0].call_execution,
            question_key=f"busy-{index}",
            state=STATE.PENDING,
            claimed_at=timezone.now(),
        )
        for index in range(MAX_GRADING_AT_ONCE_PER_ORG - 2)
    ]
    assert len(busy) + 2 == MAX_GRADING_AT_ONCE_PER_ORG

    taken = grade_row(str(_rows(ask)[0].id))

    assert taken == "busy"
    assert _rows(ask)[0].claimed_at is None
    assert decision_model.requests == []


# --- what an ask never touches --------------------------------------------------------


@pytest.mark.django_db
def test_an_ask_changes_nothing_on_the_call_or_the_run(
    organization,
    workspace,
    user,
    selection,
    run,
    calls,
    gate_passes,
    queued,
    decision_model,
):
    """Asking twice gives two sets of rows and leaves the calls alone."""

    def snapshot():
        run.refresh_from_db()
        return (
            run.status,
            run.eval_explanation_summary_status,
            [
                (
                    c.status,
                    c.eval_outputs,
                    c.call_metadata,
                    c.overall_score,
                )
                for c in CallExecution.objects.filter(
                    id__in=[x.id for x in calls]
                ).order_by("id")
            ],
        )

    before = snapshot()
    first = _launch(selection, organization, workspace, user)
    _grade_all(first)
    second = _launch(selection, organization, workspace, user)
    _grade_all(second)

    assert snapshot() == before
    assert len(_rows(first)) == len(_rows(second)) == 2
    assert {r.state for r in _rows(first) + _rows(second)} == {STATE.ANSWERED}


@pytest.mark.django_db
def test_an_ask_creates_no_hosted_job_no_call_and_no_call_workflow(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """The only job an ask starts is its own grading job."""
    jobs, calls_before = HostedHarnessJob.objects.count(), CallExecution.objects.count()

    ask = _launch(selection, organization, workspace, user)
    _grade_all(ask)

    assert HostedHarnessJob.objects.count() == jobs
    assert CallExecution.objects.count() == calls_before
    queued.assert_called_once()
    assert queued.call_args.kwargs["args"] == (str(ask.id),)


@pytest.mark.django_db
def test_every_result_is_a_call_of_the_selection_and_the_counts_add_up(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    decision_model,
):
    """Every row is a call of the selection, and the counts add up."""
    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)
    grade_row(str(first.id))
    counts = result_counts(ask)["q1"]
    assert counts["requested"] == 2
    assert counts["pending"] == 1

    from ee.jev.client import JevGatewayError

    decision_model.error = JevGatewayError("JEV_PROVIDER_ERROR")
    grade_row(str(second.id))
    _run_ask(ask)

    counts = result_counts(ask)["q1"]
    six = (
        "answered",
        "unmeasured",
        "not_applicable",
        "grading_error",
        "infrastructure_error",
        "cancelled",
    )
    assert counts["pending"] == 0
    assert sum(counts[name] for name in six) == counts["requested"] == 2
    assert counts["rate"] == {"answered": 1, "labels": {"Yes": 1}}
    assert {str(r.call_execution_id) for r in _rows(ask)} <= set(
        ask.selection["call_ids"]
    )
    ask.refresh_from_db()
    assert ask.status == SimulateAsk.Status.FINISHED


# --- the settle, claims and the job's time ----------------------------------------


@pytest.fixture(autouse=True)
def _settle_not_queued():
    # The later settle is queued next to the job; no test reaches a real queue.
    with patch.object(engine.settle_ask_later, "apply_async") as later:
        yield later


def _put_template(auth_client, template_id, body):
    response = auth_client.put(
        f"/model-hub/eval-templates/{template_id}/update/", body, format="json"
    )
    assert response.status_code == 200, getattr(response, "data", response)


@pytest.mark.django_db
@pytest.mark.parametrize("edit", ["label_definitions", "choice_scores"])
def test_an_in_place_edit_through_the_update_view_is_not_graded(
    settings,
    organization,
    workspace,
    user,
    auth_client,
    selection,
    gate_passes,
    queued,
    decision_model,
    edit,
):
    """A draft update edits a template in place, with no new version; a row is
    graded only on the definition the ask launched."""
    # Switch off: the row decides. Switch on: test_ask_version_switch.py.
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 0
    from ee.usage.models.usage import APICallLog
    from model_hub.models.evals_metric import EvalTemplateVersion

    ask = _launch(selection, organization, workspace, user)
    template = EvalTemplate.objects.get(id=ask.questions[0]["eval_template_id"])
    versions = EvalTemplateVersion.objects.filter(eval_template=template).count()
    if edit == "label_definitions":
        mapping = json.loads(json.dumps(template.config["jev_mapping"]))
        mapping["choice"]["descriptions"]["Yes"] = "Only when it refunded twice."
        _put_template(
            auth_client, template.id, {"jev_mapping": mapping, "is_draft": True}
        )
    else:
        _put_template(
            auth_client,
            template.id,
            {"choice_scores": {"Yes": 0, "No": 1}, "is_draft": True},
        )
    assert (
        EvalTemplateVersion.objects.filter(eval_template=template).count() == versions
    )

    _grade_all(ask)

    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.GRADING_ERROR, "question_changed")
    }
    assert decision_model.requests == []
    assert not APICallLog.objects.filter(organization=organization).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("edit", ["label_definitions", "choice_scores"])
def test_a_saved_edit_through_the_update_view_is_not_graded(
    organization,
    workspace,
    user,
    auth_client,
    selection,
    gate_passes,
    queued,
    decision_model,
    edit,
):
    """A non-draft update saves a new default version; a row launched on the
    prior version is not graded on the new definition."""
    from ee.usage.models.usage import APICallLog
    from model_hub.models.evals_metric import EvalTemplateVersion

    ask = _launch(selection, organization, workspace, user)
    template = EvalTemplate.objects.get(id=ask.questions[0]["eval_template_id"])
    versions = EvalTemplateVersion.objects.filter(eval_template=template).count()
    if edit == "label_definitions":
        mapping = json.loads(json.dumps(template.config["jev_mapping"]))
        mapping["choice"]["descriptions"]["Yes"] = "Only when it refunded twice."
        _put_template(auth_client, template.id, {"jev_mapping": mapping})
    else:
        _put_template(auth_client, template.id, {"choice_scores": {"Yes": 0, "No": 1}})
    assert (
        EvalTemplateVersion.objects.filter(eval_template=template).count()
        == versions + 1
    )

    _grade_all(ask)

    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.GRADING_ERROR, "question_changed")
    }
    assert decision_model.requests == []
    assert not APICallLog.objects.filter(organization=organization).exists()


@pytest.mark.django_db
def test_a_display_only_edit_through_the_update_view_still_grades(
    organization,
    workspace,
    user,
    auth_client,
    selection,
    gate_passes,
    queued,
    decision_model,
):
    ask = _launch(selection, organization, workspace, user)
    template_id = ask.questions[0]["eval_template_id"]
    _put_template(auth_client, template_id, {"description": "Renamed for the library"})

    _grade_all(ask)

    assert {r.state for r in _rows(ask)} == {STATE.ANSWERED}


class _WorkerKilled(BaseException):
    """The worker process dying: no ``except Exception`` in the path catches it."""


@pytest.mark.django_db
def test_a_row_closed_as_dead_while_its_grading_still_ran_keeps_the_charge(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """The grading outlived the give-up time: the row stays closed, and it names
    the evaluator's log row that was charged."""
    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]

    def closed_before_the_evaluator_logs(*_args):
        # Closed before the evaluator writes its log row, so only the grading's
        # own late write can name what it charged.
        SimulateEvalResult.objects.filter(id=row.id).update(
            claimed_at=timezone.now() - engine.GRADING_GIVE_UP - timedelta(seconds=1)
        )
        engine._close_dead(ask.id)
        return False

    with patch.object(
        engine, "_too_large", side_effect=closed_before_the_evaluator_logs
    ):
        grade_row(str(row.id))

    row.refresh_from_db()
    (log,) = APICallLog.objects.filter(organization=organization)
    assert (row.state, row.cause) == (STATE.INFRASTRUCTURE_ERROR, "worker_died")
    assert row.evaluator_log_id == log.log_id


@pytest.mark.django_db
@pytest.mark.parametrize("dies", ["inside_the_evaluator", "before_the_evaluator"])
def test_a_dead_workers_row_says_whether_the_evaluator_logged_a_call(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    dies,
):
    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    if dies == "inside_the_evaluator":
        decision_model.error = _WorkerKilled()
        killed = patch.object(engine, "_too_large", wraps=engine._too_large)
    else:
        killed = patch.object(engine, "_too_large", side_effect=_WorkerKilled())
    with killed, pytest.raises(_WorkerKilled):
        grade_row(str(row.id))
    SimulateEvalResult.objects.filter(id=row.id).update(
        claimed_at=timezone.now() - engine.GRADING_GIVE_UP - timedelta(seconds=1)
    )

    engine.settle_ask(ask.id)

    row.refresh_from_db()
    assert (row.state, row.cause) == (STATE.INFRASTRUCTURE_ERROR, "worker_died")
    logged = APICallLog.objects.filter(organization=organization)
    if dies == "inside_the_evaluator":
        (log,) = logged
        assert row.evaluator_log_id == log.log_id
    else:
        assert not logged.exists()
        assert row.evaluator_log_id is None


@pytest.mark.django_db
def test_a_lost_start_response_leaves_rows_a_worker_already_claimed(
    organization, workspace, user, selection, gate_passes
):
    """The queue raised, but the job had started and claimed a row: that row is
    left to its worker, and the ask is not finished over it. The rows nobody will
    run are closed, so the ask stops on the system cause (it reads Interrupted)
    while the claimed row still lands."""
    claimed = {}

    def started_then_raised(*args, **kwargs):
        row = SimulateEvalResult.objects.order_by("created_at", "id").first()
        claimed["id"] = row.id
        engine._claim(row)
        raise RuntimeError("start response lost")

    with patch.object(engine.run_ask, "apply_async", side_effect=started_then_raised):
        ask = _launch(selection, organization, workspace, user)

    rows = {r.id: r for r in _rows(ask)}
    taken = rows.pop(claimed["id"])
    assert (taken.state, taken.claimed_at is not None) == (STATE.PENDING, True)
    assert {(r.state, r.cause) for r in rows.values()} == {
        (STATE.INFRASTRUCTURE_ERROR, "queue_refused")
    }
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "queue_refused")
    assert result_counts(ask)["q1"]["pending"] == 1


def test_the_job_is_delivered_again_after_a_worker_restart():
    from tfc.temporal.drop_in.decorator import get_activity_by_name

    assert get_activity_by_name("run_ask")["max_retries"] >= 1


@pytest.mark.django_db
def test_an_ask_is_settled_later_even_when_every_delivery_of_its_job_died(
    organization, workspace, user, selection, gate_passes, queued, _settle_not_queued
):
    ask = _launch(selection, organization, workspace, user)

    _settle_not_queued.assert_called_once()
    options = _settle_not_queued.call_args.kwargs
    assert options["args"] == (str(ask.id),)
    assert options["start_delay"] > engine.SETTLE_AFTER


@pytest.mark.django_db
def test_a_second_delivery_grades_what_is_left_and_the_later_settle_closes_the_rest(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    dead, left = _rows(ask)
    # The first delivery claimed one row, then its worker restarted.
    SimulateEvalResult.objects.filter(id=dead.id).update(claimed_at=timezone.now())

    _run_ask(ask)

    dead.refresh_from_db()
    left.refresh_from_db()
    assert left.state == STATE.ANSWERED
    assert (dead.state, dead.cause) == (STATE.PENDING, "")
    ask.refresh_from_db()
    assert ask.status == SimulateAsk.Status.RUNNING

    SimulateEvalResult.objects.filter(id=dead.id).update(
        claimed_at=timezone.now() - engine.GRADING_GIVE_UP - timedelta(seconds=1)
    )
    engine.settle_ask_later._original_func(str(ask.id))

    dead.refresh_from_db()
    assert (dead.state, dead.cause) == (STATE.INFRASTRUCTURE_ERROR, "worker_died")
    ask.refresh_from_db()
    assert ask.status == SimulateAsk.Status.FINISHED
    assert len(decision_model.requests) == 1


@pytest.mark.django_db
def test_a_job_whose_organisation_is_at_its_limit_is_queued_again_not_left_waiting(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    monkeypatch,
):
    """Every place of the organisation is taken: the job tries one row, gives its
    worker back and is queued again for later, as at launch (the ask's id only),
    instead of sleeping until a place is free. Its deadline is kept on the ask
    from its first start; it is queued less often the longer it waits, and once
    its time is up it closes what is left."""
    ask = _launch(selection, organization, workspace, user)
    queued.reset_mock()
    monkeypatch.setattr(engine, "MAX_GRADING_AT_ONCE_PER_ORG", 0)
    slept = []
    monkeypatch.setattr(engine.time, "sleep", slept.append)
    claims = []
    claim = engine._claim
    monkeypatch.setattr(
        engine, "_claim", lambda row: claims.append(row.id) or claim(row)
    )
    # Queued as code from before the deadline was kept queues it: nothing stored.
    ask.refresh_from_db()
    assert engine.JOB_DEADLINE_KEY not in ask.shown
    assert engine.BUSY_WAIT_KEY not in ask.shown
    job_time = engine.RUN_TIME_LIMIT_SECONDS - engine.JOB_CLOSE_SECONDS
    before = time.time()

    _run_ask(ask)

    after = time.time()
    assert slept == []
    # The first busy row ends this delivery: the other row is not tried.
    assert len(claims) == 1
    (again,) = queued.call_args_list
    assert again.args == ()
    assert set(again.kwargs) == {"args", "task_id", "start_delay"}
    assert again.kwargs["args"] == (str(ask.id),)
    assert again.kwargs["task_id"] != f"simulate-ask-{ask.id}"
    assert again.kwargs["start_delay"] == timedelta(seconds=engine.BUSY_WAIT_SECONDS)
    ask.refresh_from_db()
    deadline_at = ask.shown[engine.JOB_DEADLINE_KEY]
    assert before + job_time <= deadline_at <= after + job_time
    assert ask.shown[engine.BUSY_WAIT_KEY] == engine.MAX_BUSY_WAIT_SECONDS
    # Nothing is closed, claimed or graded meanwhile.
    assert {(r.state, r.claimed_at) for r in _rows(ask)} == {(STATE.PENDING, None)}
    assert decision_model.requests == []
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.RUNNING, "")

    # The next delivery, queued the same way, keeps the deadline and waits longer.
    queued.reset_mock()
    _run_ask(ask)
    (later,) = queued.call_args_list
    assert later.kwargs["args"] == (str(ask.id),)
    assert later.kwargs["start_delay"] == timedelta(
        seconds=engine.MAX_BUSY_WAIT_SECONDS
    )
    assert later.kwargs["start_delay"] > again.kwargs["start_delay"]
    ask.refresh_from_db()
    assert ask.shown[engine.JOB_DEADLINE_KEY] == deadline_at
    assert ask.shown[engine.BUSY_WAIT_KEY] == engine.MAX_BUSY_WAIT_SECONDS

    # Past the deadline it is not queued again, and the rows left are closed.
    SimulateAsk.objects.filter(id=ask.id).update(
        shown={**ask.shown, engine.JOB_DEADLINE_KEY: time.time() - 1}
    )
    queued.reset_mock()
    _run_ask(ask)
    queued.assert_not_called()
    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "not_run")
    }
    assert slept == []


@pytest.mark.django_db
def test_a_job_the_queue_refuses_to_take_again_closes_the_rows_left(
    organization, workspace, user, selection, gate_passes, monkeypatch
):
    with patch.object(engine.run_ask, "apply_async"):
        ask = _launch(selection, organization, workspace, user)
    monkeypatch.setattr(engine, "MAX_GRADING_AT_ONCE_PER_ORG", 0)

    with patch.object(
        engine.run_ask, "apply_async", side_effect=RuntimeError("queue down")
    ):
        _run_ask(ask)

    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "queue_refused")
    }
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "queue_refused")


@pytest.mark.django_db
def test_a_job_queued_again_keeps_the_new_deliverys_id_before_it_is_queued(
    organization, workspace, user, selection, gate_passes, queued, monkeypatch
):
    """The id the new delivery is queued under is kept on the ask before the queue
    is asked, and read back in that delivery from the workflow the queue names
    after it."""
    ask = _launch(selection, organization, workspace, user)
    queued.reset_mock()
    monkeypatch.setattr(engine, "MAX_GRADING_AT_ONCE_PER_ORG", 0)
    kept = []

    def queue(**options):
        kept.append(SimulateAsk.objects.get(id=ask.id).shown.get(engine.NEXT_RUN_KEY))
        # The queue names its workflow "task-" and the id it was given.
        return SimpleNamespace(id=f"task-{options['task_id']}")

    queued.side_effect = queue
    _run_ask(ask)

    (again,) = queued.call_args_list
    task_id = again.kwargs["task_id"]
    assert kept == [task_id]
    ask.refresh_from_db()
    assert ask.shown[engine.NEXT_RUN_KEY] == task_id
    assert ask.engine_run_id == f"task-{task_id}"
    with (
        patch("temporalio.activity.in_activity", return_value=True),
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=ask.engine_run_id),
        ),
    ):
        assert engine._current_task_id() == task_id
        assert engine._expected_run(ask.id)
    # Outside a queued run the id is unknown, and the delivery runs as before.
    assert engine._current_task_id() is None
    assert engine._expected_run(ask.id)


@pytest.mark.django_db
def test_a_delivery_other_than_the_one_queued_last_does_nothing(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """A retry of a delivery that already queued the job again (its id write
    failed, or its worker stopped in a deploy) runs under another id than the one
    kept: it returns at once, with no start, claim, grading or queueing, so the job
    never runs twice side by side. The delivery named runs it."""
    ask = _launch(selection, organization, workspace, user)
    queued.reset_mock()
    named = f"simulate-ask-{ask.id}-0123456789ab"
    ask.refresh_from_db()
    SimulateAsk.objects.filter(id=ask.id).update(
        shown={**ask.shown, engine.NEXT_RUN_KEY: named}
    )

    with patch.object(
        engine, "_current_task_id", return_value=f"simulate-ask-{ask.id}"
    ):
        _run_ask(ask)

    ask.refresh_from_db()
    assert engine.JOB_STARTED_KEY not in ask.shown
    assert engine.JOB_DEADLINE_KEY not in ask.shown
    assert {(r.state, r.claimed_at) for r in _rows(ask)} == {(STATE.PENDING, None)}
    assert decision_model.requests == []
    queued.assert_not_called()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.RUNNING, "")

    with patch.object(engine, "_current_task_id", return_value=named):
        _run_ask(ask)

    assert {r.state for r in _rows(ask)} == {STATE.ANSWERED}
    assert decision_model.requests


class _IdLost:
    @property
    def id(self):
        raise RuntimeError("connection lost")


@pytest.mark.django_db
def test_a_job_queued_again_whose_id_is_not_kept_is_still_queued(
    organization, workspace, user, selection, gate_passes, queued, monkeypatch
):
    """The job's id is written after the queue took it; a failure of that write is
    logged, and the delivery ends as queued again, not failed (a failure would have
    it delivered again)."""
    ask = _launch(selection, organization, workspace, user)
    queued.reset_mock()
    monkeypatch.setattr(engine, "MAX_GRADING_AT_ONCE_PER_ORG", 0)
    queued.return_value = _IdLost()

    _run_ask(ask)

    queued.assert_called_once()
    assert {(r.state, r.claimed_at) for r in _rows(ask)} == {(STATE.PENDING, None)}
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.RUNNING, "")
    assert ask.shown[engine.NEXT_RUN_KEY] == queued.call_args.kwargs["task_id"]


@pytest.mark.django_db
def test_no_row_is_graded_once_the_jobs_time_is_up(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    monkeypatch,
):
    """The organisation has free places; the job's own time has run out."""
    ask = _launch(selection, organization, workspace, user)
    monkeypatch.setattr(engine, "RUN_TIME_LIMIT_SECONDS", 300)

    _run_ask(ask)

    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "not_run")
    }
    assert decision_model.requests == []


@pytest.mark.django_db
def test_one_rows_database_error_does_not_leave_the_ask_unsettled(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    monkeypatch,
):
    from django.db import OperationalError

    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)
    write = engine._write

    def write_fails_once(row, claimed, **fields):
        if row.id == first.id:
            raise OperationalError("connection lost")
        return write(row, claimed, **fields)

    monkeypatch.setattr(engine, "_write", write_fails_once)
    settled = []
    settle = engine.settle_ask
    monkeypatch.setattr(
        engine,
        "settle_ask",
        lambda ask_id, **options: settled.append(ask_id) or settle(ask_id, **options),
    )

    _run_ask(ask)

    second.refresh_from_db()
    assert second.state == STATE.ANSWERED
    assert settled == [str(ask.id)]


@pytest.mark.django_db
def test_an_error_inside_the_job_leaves_its_rows_for_the_next_delivery(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)

    with (
        patch.object(engine, "_grade_one", side_effect=RuntimeError("database lost")),
        pytest.raises(RuntimeError),
    ):
        _run_ask(ask)

    # Nothing was closed, so the delivery that follows has rows to grade.
    assert {(r.state, r.claimed_at) for r in _rows(ask)} == {(STATE.PENDING, None)}
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.RUNNING, "")
    _run_ask(ask)
    assert {r.state for r in _rows(ask)} == {STATE.ANSWERED}
    ask.refresh_from_db()
    assert ask.status == SimulateAsk.Status.FINISHED


@pytest.mark.django_db
def test_a_write_that_fails_once_is_tried_again_and_the_answer_is_kept(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    from django.db import OperationalError

    ask = _launch(selection, organization, workspace, user)
    first = _rows(ask)[0]
    real = engine._update_claimed
    attempts = []

    def fails_once(row, claimed, fields):
        attempts.append(row.id)
        if len(attempts) == 1:
            raise OperationalError("connection lost")
        return real(row, claimed, fields)

    with patch.object(engine, "_update_claimed", side_effect=fails_once):
        assert grade_row(str(first.id)) == "done"

    first.refresh_from_db()
    assert first.state == STATE.ANSWERED
    assert len(attempts) == 2
    assert len(decision_model.requests) == 1


@pytest.mark.django_db
def test_a_write_that_fails_twice_is_raised_and_the_row_stays_claimed(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    from django.db import OperationalError

    ask = _launch(selection, organization, workspace, user)
    first = _rows(ask)[0]

    with (
        patch.object(
            engine, "_update_claimed", side_effect=OperationalError("connection lost")
        ) as update,
        pytest.raises(OperationalError),
    ):
        grade_row(str(first.id))

    assert update.call_count == 2
    first.refresh_from_db()
    assert (first.state, first.claimed_at is not None) == (STATE.PENDING, True)


@pytest.mark.django_db
def test_counts_leave_out_deleted_calls_and_still_add_up(
    organization, workspace, user, selection, calls, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    _grade_all(ask)
    CallExecution.objects.filter(id=calls[0].id).update(deleted=True)

    counts = result_counts(ask)["q1"]

    six = (
        "answered",
        "unmeasured",
        "not_applicable",
        "grading_error",
        "infrastructure_error",
        "cancelled",
    )
    assert counts["answered"] == 1
    assert counts["calls_gone"] == 1
    assert (
        sum(counts[name] for name in six) + counts["calls_gone"] + counts["pending"]
        == counts["requested"]
        == 2
    )
    assert counts["rate"] == {"answered": 1, "labels": {"Yes": 1}}


@pytest.mark.django_db
def test_counts_leave_out_a_deleted_run(
    organization, workspace, user, selection, run, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    _grade_all(ask)
    TestExecution.objects.filter(id=run.id).update(deleted=True)

    counts = result_counts(ask)["q1"]

    assert counts["answered"] == 0
    assert counts["calls_gone"] == counts["requested"] == 2


@pytest.mark.django_db
def test_a_marker_at_the_end_of_the_last_tool_result_reaches_the_model_whole(
    organization,
    workspace,
    user,
    selection,
    calls,
    gate_passes,
    queued,
    decision_model,
):
    """The second marker, inside the last tool result, reaches the evaluator."""
    from simulate.models.test_execution import CallTranscript

    long_result = ("Order 1 refunded in full. " * 1500) + LONG_TAIL_MARKER
    for call in calls:
        for at, role, content in (
            (0, CallTranscript.SpeakerRole.TOOL_CALLS, "lookup_order(1)"),
            (1000, CallTranscript.SpeakerRole.TOOL_CALL_RESULT, long_result),
        ):
            CallTranscript.objects.create(
                call_execution=call,
                speaker_role=role,
                content=content,
                start_time_ms=at,
                end_time_ms=at + 500,
            )
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        _question(kinds=(Kind.TOOL_CALLS,)),
    )

    grade_row(str(_rows(ask)[0].id))

    (sent,) = decision_model.requests
    tools = sent["state"]
    assert tools[-1]["content"] == long_result
    assert tools[-1]["content"].endswith(LONG_TAIL_MARKER)
    assert _rows(ask)[0].state == STATE.ANSWERED


@pytest.mark.django_db
def test_a_question_key_longer_than_the_column_is_refused_before_anything_is_written(
    organization, workspace, user, selection, gate_passes, queued
):
    with pytest.raises(LaunchRefused) as refused:
        _launch(selection, organization, workspace, user, _question("k" * 256))

    assert refused.value.code == "questions"
    assert not SimulateAsk.objects.filter(organization=organization).exists()
    queued.assert_not_called()


@pytest.mark.django_db
def test_a_repeated_question_reuses_its_template(
    organization, workspace, user, selection, gate_passes, queued
):
    """Asking the same typed question twice reuses the saved library template."""
    first = _launch(selection, organization, workspace, user)
    second = _launch(selection, organization, workspace, user)

    assert (
        first.questions[0]["eval_template_id"]
        == second.questions[0]["eval_template_id"]
    )
    assert (
        EvalTemplate.objects.filter(
            organization=organization, eval_tags__contains=[TEMPLATE_TAG]
        ).count()
        == 1
    )


@pytest.mark.django_db(transaction=True)
def test_two_asks_of_one_organisation_on_four_threads_keep_the_limit_and_finish(
    organization, workspace, user, selection, gate_passes, queued, monkeypatch
):
    """The threaded path, on real connections: at most four claims live at once,
    one evaluator call per row, and both asks finish."""
    import threading

    from django.db import connections

    from ee.usage.models.usage import APICallLog

    monkeypatch.setattr(engine, "GRADING_THREADS", 4)
    monkeypatch.setattr(engine, "BUSY_WAIT_SECONDS", 0.01)
    first = _launch(selection, organization, workspace, user)
    second = _launch(selection, organization, workspace, user)
    live = []
    lock = threading.Lock()

    def answer(client, payload, timeout):
        with lock:
            live.append(
                SimulateEvalResult.objects.filter(
                    organization=organization,
                    state=STATE.PENDING,
                    claimed_at__isnull=False,
                ).count()
            )
        time.sleep(0.05)
        return _answer()

    def run(ask):
        try:
            run_ask._original_func(str(ask.id))
        finally:
            connections.close_all()

    with (
        patch(
            "ee.jev.client.JevSystemOneClient._request",
            autospec=True,
            side_effect=answer,
        ),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            return_value="fixture-org-key",
        ),
        patch("tfc.capabilities.service.check_or_raise"),
        patch(
            "model_hub.views.eval_runner.EvaluationRunner.get_few_shot_examples",
            return_value=[],
        ),
    ):
        workers = [threading.Thread(target=run, args=(ask,)) for ask in (first, second)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=120)

    assert not any(worker.is_alive() for worker in workers)
    assert live and max(live) <= MAX_GRADING_AT_ONCE_PER_ORG
    rows = _rows(first) + _rows(second)
    assert {r.state for r in rows} == {STATE.ANSWERED}
    assert APICallLog.objects.filter(organization=organization).count() == len(rows)
    for ask in (first, second):
        ask.refresh_from_db()
        assert ask.status == SimulateAsk.Status.FINISHED


@pytest.mark.django_db
def test_the_same_launch_sent_twice_makes_two_asks_for_now(
    organization, workspace, user, selection, gate_passes, queued
):
    """Today a launch has no key, so a request sent twice makes two asks, and both
    would be graded and charged. The launch endpoint (#4464, the run page's ask)
    adds the client's key and returns the first ask on a repeat; it does not
    merge until it does. This test then changes to one ask."""
    first = _launch(selection, organization, workspace, user)
    second = _launch(selection, organization, workspace, user)

    assert first.id != second.id
    assert SimulateAsk.objects.filter(organization=organization).count() == 2


# --- claims that outlive the job, and what is stored for the answer -----------------


def _claim_late_and_die(ask, decision_model):
    """Launch + 6 h 35 m: a retry claimed the first row 15 min ago, the evaluator
    logged its call, and the worker died. Nothing else claimed anything."""
    first, second = _rows(ask)
    SimulateEvalResult.objects.filter(ask=ask).update(
        created_at=timezone.now() - engine.SETTLE_AFTER - engine.SETTLE_MARGIN
    )
    decision_model.error = _WorkerKilled()
    with pytest.raises(_WorkerKilled):
        grade_row(str(first.id))
    decision_model.error = None
    SimulateEvalResult.objects.filter(id=first.id).update(
        claimed_at=timezone.now() - timedelta(minutes=15)
    )
    return first, second


@pytest.mark.django_db
def test_a_claim_still_live_at_the_later_settle_is_settled_by_a_follow_up(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    _settle_not_queued,
):
    """The one settle queued at launch finds a claim too young to call dead. It
    queues one more settle for after the give-up time, which closes the row and
    names its charge."""
    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    first, second = _claim_late_and_die(ask, decision_model)
    _settle_not_queued.reset_mock()

    engine.settle_ask_later._original_func(str(ask.id))

    first.refresh_from_db()
    assert first.state == STATE.PENDING
    (follow_up,) = _settle_not_queued.call_args_list
    assert follow_up.kwargs["args"] == (str(ask.id),)
    assert follow_up.kwargs["start_delay"] == (
        engine.GRADING_GIVE_UP + engine.SETTLE_MARGIN
    )
    # Its own workflow id: the launch's settle may still hold the first one.
    assert follow_up.kwargs["task_id"] != f"simulate-ask-settle-{ask.id}"

    # The follow-up runs once the claim is past the give-up time.
    SimulateEvalResult.objects.filter(id=first.id).update(
        claimed_at=timezone.now() - engine.GRADING_GIVE_UP - engine.SETTLE_MARGIN
    )
    _settle_not_queued.reset_mock()
    engine.settle_ask_later._original_func(str(ask.id))

    first.refresh_from_db()
    second.refresh_from_db()
    ask.refresh_from_db()
    (log,) = APICallLog.objects.filter(organization=organization)
    assert (first.state, first.cause) == (STATE.INFRASTRUCTURE_ERROR, "worker_died")
    assert first.evaluator_log_id == log.log_id
    assert (second.state, second.cause) == (STATE.INFRASTRUCTURE_ERROR, "job_ended")
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "job_ended")
    # Nothing is left claimed, so nothing more is queued.
    assert _settle_not_queued.call_args_list == []


@pytest.mark.django_db
def test_a_job_that_ends_beside_a_live_claim_queues_a_follow_up_settle(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    _settle_not_queued,
):
    """A short ask whose first worker died: the retry grades what is left, and the
    dead worker's claim is settled after the give-up time, not when someone reads."""
    ask = _launch(selection, organization, workspace, user)
    dead, _ = _rows(ask)
    SimulateEvalResult.objects.filter(id=dead.id).update(claimed_at=timezone.now())
    _settle_not_queued.reset_mock()

    _run_ask(ask)

    (follow_up,) = _settle_not_queued.call_args_list
    assert follow_up.kwargs["args"] == (str(ask.id),)
    assert follow_up.kwargs["start_delay"] == (
        engine.GRADING_GIVE_UP + engine.SETTLE_MARGIN
    )


@pytest.mark.django_db
def test_a_reader_settling_an_ask_with_a_live_claim_queues_nothing(
    organization, workspace, user, selection, gate_passes, queued, _settle_not_queued
):
    """A reader settles on every read; only the job and the later settle queue."""
    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    SimulateEvalResult.objects.filter(id=row.id).update(
        claimed_at=timezone.now() - timedelta(minutes=15)
    )
    _settle_not_queued.reset_mock()

    engine.settle_ask(ask.id)

    assert _settle_not_queued.call_args_list == []


@pytest.mark.django_db
def test_a_failed_grading_closed_as_dead_meanwhile_still_names_its_charge(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """The row is closed as a dead worker's before the evaluator logs, then the
    decision model fails. The failure carries no log id, so the late write looks
    the evaluator's log row up."""
    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]

    def closed_before_the_evaluator_logs(*_args):
        SimulateEvalResult.objects.filter(id=row.id).update(
            claimed_at=timezone.now() - engine.GRADING_GIVE_UP - timedelta(seconds=1)
        )
        engine._close_dead(ask.id)
        return False

    decision_model.error = RuntimeError("decision model down")
    with patch.object(
        engine, "_too_large", side_effect=closed_before_the_evaluator_logs
    ):
        grade_row(str(row.id))

    row.refresh_from_db()
    (log,) = APICallLog.objects.filter(organization=organization)
    assert (row.state, row.cause) == (STATE.INFRASTRUCTURE_ERROR, "worker_died")
    assert row.evaluator_log_id == log.log_id


@pytest.mark.django_db
def test_the_charge_is_looked_up_among_its_own_questions_log_rows(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    """The lookup filters on the template, so it uses the log's
    (organization, source_id) index and never takes another template's row."""
    import uuid

    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    grade_row(str(row.id))
    (log,) = APICallLog.objects.filter(organization=organization)
    template_id = ask.questions[0]["eval_template_id"]

    assert engine._logged_call(row.id, organization.id, template_id) == log.log_id
    APICallLog.objects.filter(log_id=log.log_id).update(source_id=str(uuid.uuid4()))
    assert engine._logged_call(row.id, organization.id, template_id) is None
    # A row kept without its question still finds its charge.
    assert engine._logged_call(row.id, organization.id, None) == log.log_id


@pytest.mark.django_db
def test_re_saving_the_same_instructions_keeps_the_question_as_launched(
    organization, workspace, user, auth_client
):
    """The update view stores the instructions' inputs in set order, which differs
    between processes; the same inputs in another order are the same question."""
    template, _ = engine.save_question_template(
        _question(kinds=(Kind.AGENT_INSTRUCTIONS, Kind.SCENARIO, Kind.TOOL_CALLS)),
        organization=organization,
        workspace_id=workspace.id,
        user=user,
        at=timezone.now(),
    )
    template.refresh_from_db()
    launched = engine.template_digest(template)
    keys = list(template.config["required_keys"])
    assert len(keys) == 3

    for reordered in (keys[::-1], keys[1:] + keys[:1]):
        template.config["required_keys"] = reordered
        assert engine.template_digest(template) == launched

    _put_template(
        auth_client,
        template.id,
        {"instructions": template.config["rule_prompt"], "description": "Re-saved"},
    )
    template.refresh_from_db()
    assert engine.template_digest(template) == launched

    # Other inputs are another question.
    template.config["required_keys"] = keys[:2]
    assert engine.template_digest(template) != launched


# --- the kept columns: what is written to each ---------------------------------------


@pytest.mark.django_db
def test_a_launch_keeps_the_check_as_shown_and_the_queued_jobs_own_id(
    organization, workspace, user, selection, gate_passes, queued
):
    queued.return_value = SimpleNamespace(id="job-7f3a")
    question = _question()
    seen = check_before_launch(
        selection,
        [question.as_question()],
        organization=organization,
        workspace_id=workspace.id,
    )

    ask = _launch(selection, organization, workspace, user, question)

    ask.refresh_from_db()
    assert set(ask.shown) == {
        "requested",
        "questions",
        "answers",
        "credits_estimate",
        "priced_by_use",
    }
    assert ask.shown == json.loads(json.dumps(seen))
    assert (ask.shown["requested"], ask.shown["answers"]) == (2, 2)
    assert (
        ask.credits_estimate
        == ask.shown["credits_estimate"]
        == seen["credits_estimate"]
    )
    assert ask.engine_run_id == "job-7f3a"


@pytest.mark.django_db
def test_the_jobs_id_is_blank_until_a_queue_accepts_the_job(
    organization, workspace, user, selection, gate_passes
):
    with patch.object(
        engine.run_ask, "apply_async", side_effect=RuntimeError("queue down")
    ):
        ask = _launch(selection, organization, workspace, user)

    ask.refresh_from_db()
    assert ask.engine_run_id == ""


@pytest.mark.django_db
def test_a_graded_row_keeps_what_each_kind_it_read_gave_and_never_the_content(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    _grade_all(ask)

    text = "You are a refunds agent. Never refund over 100."
    for row in _rows(ask):
        assert row.evidence == {
            "agent_instructions": {
                "state": "present",
                "cause": None,
                "source": "stated_by_the_user",
                "digest": canonical_digest(text),
                "cut": None,
                "marks": [],
                "note": None,
            }
        }
        assert text not in json.dumps(row.evidence)


# --- the cost of the give-up -----------------------------------------------------------


@pytest.mark.django_db
def test_a_claimed_row_with_no_answer_holds_one_of_the_organisations_places_until_the_give_up(
    organization, workspace, user, selection, gate_passes, queued
):
    """A worker lost mid-ask (a deploy) leaves its claimed rows pending. Each holds
    a place of the organisation's four, whichever ask it is in, until the give-up
    time passes: nothing of the organisation is graded in the meantime."""
    ask = _launch(selection, organization, workspace, user)
    lost_ask = _launch(selection, organization, workspace, user)
    waiting = _rows(ask)[0]
    lost = _rows(lost_ask)
    assert len(lost) >= 2
    claimed_at = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    places = list(lost)
    places += [
        SimulateEvalResult.objects.create(
            organization=organization,
            workspace=workspace,
            origin=SimulateEvalResult.Origin.ASK,
            ask=lost_ask,
            call_execution=lost[0].call_execution,
            question_key=f"lost-{index}",
            state=STATE.PENDING,
        )
        for index in range(MAX_GRADING_AT_ONCE_PER_ORG - len(lost))
    ]
    assert len(places) == MAX_GRADING_AT_ONCE_PER_ORG
    SimulateEvalResult.objects.filter(id__in=[row.id for row in places]).update(
        claimed_at=claimed_at
    )

    def claim_at(moment):
        with patch("django.utils.timezone.now", return_value=moment):
            return engine._claim(SimulateEvalResult.objects.get(id=waiting.id))

    just_before = claimed_at + engine.GRADING_GIVE_UP - timedelta(seconds=1)
    just_after = claimed_at + engine.GRADING_GIVE_UP + timedelta(seconds=1)
    assert claim_at(claimed_at) == "busy"
    assert claim_at(just_before) == "busy"
    waiting.refresh_from_db()
    assert waiting.claimed_at is None
    # Their claims are past the give-up time: the places are free again.
    assert claim_at(just_after) == just_after
    waiting.refresh_from_db()
    assert waiting.claimed_at == just_after


# --- evidence holds no call content, signed address or key --------------------------

# What the person's own words, a signed link and a key look like when they reach a
# note: the run's own notice (text from the uploaded record) is quoted by the reader.
_QUOTED_NOTICE = (
    "Upload of https://store.example/rec.wav?X-Amz-Signature=SIGN4TURE9f3a&"
    "X-Amz-Credential=AKIAKEY7f3a failed. The caller said: my card is 4111 1111 "
    "1111 1111, api_key=sk-live-KEY7f3a"
)
_LEAKS = ("store.example", "SIGN4TURE9f3a", "AKIAKEY7f3a", "4111", "sk-live-KEY7f3a")


@pytest.mark.django_db
def test_a_note_quoting_the_runs_own_notice_is_not_kept_on_the_answer_row(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)

    def read(call, kinds, **_):
        return {
            kind: Evidence(
                kind=kind,
                state=EvidenceState.NOT_CAPTURED,
                cause=Cause.NOT_UPLOADED,
                note=_QUOTED_NOTICE,
            )
            for kind in kinds
        }

    with patch.object(engine, "read_call_evidence", side_effect=read):
        _grade_all(ask)

    rows = _rows(ask)
    assert {r.state for r in rows} == {STATE.UNMEASURED}
    for row in rows:
        stored = json.dumps(row.evidence)
        assert not [leak for leak in _LEAKS if leak in stored], stored
        assert row.evidence["agent_instructions"]["note"] is None
        assert row.evidence["agent_instructions"]["cause"] == "not_uploaded"


@pytest.mark.parametrize(
    "note",
    [
        "It could not be read just now.",
        "33554433 bytes stored.",
    ],
)
@pytest.mark.django_db
def test_the_notes_the_reader_writes_itself_are_kept_as_written(
    note, organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)

    def read(call, kinds, **_):
        return {
            kind: Evidence(
                kind=kind,
                state=EvidenceState.NOT_CAPTURED,
                cause=Cause.TOO_LARGE,
                note=note,
            )
            for kind in kinds
        }

    with patch.object(engine, "read_call_evidence", side_effect=read):
        _grade_all(ask)

    assert {r.evidence["agent_instructions"]["note"] for r in _rows(ask)} == {note}


def test_every_source_the_reader_names_is_a_fixed_word():
    """A source is stored on the row as the reader names it, so it must never be
    built from the call: each is a literal word, or passed on from one."""
    tree = ast.parse(Path(call_evidence.__file__).read_text())
    words: list[str] = []
    passed_on: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") in {
            "_present",
            "_present_unread",
            "_sized",
            "_tool_record",
        }:
            source = node.args[1]
            if isinstance(source, ast.Constant):
                words.append(source.value)
            else:
                passed_on.add(ast.unparse(source))
        if (
            isinstance(node, ast.Assign)
            and ast.unparse(node.targets[0]) == "source"
            and isinstance(node.value, ast.Constant)
        ):
            words.append(node.value.value)
        if isinstance(node, ast.FunctionDef) and node.name in {
            "_whole_instructions",
            "_copied_prompt",
        }:
            for ret in ast.walk(node):
                if isinstance(ret, ast.Return) and isinstance(ret.value, ast.Tuple):
                    last = ret.value.elts[-1]
                    if isinstance(last, ast.Constant):
                        words.append(last.value)
                    else:
                        passed_on.add(ast.unparse(last))

    assert len(words) > 15
    assert all(re.fullmatch(r"[a-z_]+", word) for word in words), words
    assert passed_on <= {"source"}, passed_on


def test_only_the_notes_the_reader_writes_itself_are_storable():
    assert call_evidence.storable_note(None) is None
    assert call_evidence.storable_note(_QUOTED_NOTICE) is None
    assert call_evidence.storable_note("2 pieces of evidence were not uploaded") is None
    assert call_evidence.storable_note("812 bytes stored.") == "812 bytes stored."
    assert call_evidence.storable_note("812 characters.") is None
