"""Typed-question template reuse at launch.

When a typed question is launched and an organisation/workspace template carrying
the ``instant-eval`` tag already grades identically (same grading gate, same
default version 1 content), the launch reuses it under a transaction-scoped
advisory lock rather than creating another library copy.
"""

from __future__ import annotations

import copy
import threading
import uuid
from unittest.mock import patch

import pytest
from django.db import IntegrityError, connections
from django.test import TestCase

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from simulate.models import AgentDefinition, Scenarios, SimulateAsk, SimulateEvalResult
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, CallTranscript, TestExecution
from simulate.services import ask_engine as engine
from simulate.services.ask_engine import (
    TEMPLATE_TAG,
    AnswerType,
    grade_row,
    launch_ask,
    typed_question,
)
from simulate.services.ask_selection import (
    LaunchRefused,
    SelectionKind,
    freeze_selection,
)
from simulate.services.call_evidence import Kind
from tfc.middleware.workspace_context import clear_workspace_context

# The grading runs the real decision-model evaluator, which ships in ee/.
pytest.importorskip("ee.jev.client")

STATE = SimulateEvalResult.State


# --- fixtures (self-contained for this module) -----------------------------------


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
    created = [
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
    for call in created:
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=CallTranscript.SpeakerRole.TOOL_CALLS,
            content="lookup_booking(1)",
            start_time_ms=0,
            end_time_ms=500,
        )
    return created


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


@pytest.fixture
def gate_passes():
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


@pytest.fixture(autouse=True)
def _settle_not_queued():
    with patch.object(engine.settle_ask_later, "apply_async") as later:
        yield later


@pytest.fixture(autouse=True)
def _grade_on_one_thread(monkeypatch):
    monkeypatch.setattr(engine, "GRADING_THREADS", 1)


def _question(
    key="q1",
    text="Did the agent confirm the booking?",
    kinds=(Kind.AGENT_INSTRUCTIONS,),
    answer_type=AnswerType.YES_NO,
    labels=(),
    descriptions=None,
):
    return typed_question(
        key,
        text,
        kinds=kinds,
        answer_type=answer_type,
        labels=labels,
        descriptions=descriptions,
    )


def _launch(selection, organization, workspace, user, *questions, launch_key=None):
    with TestCase.captureOnCommitCallbacks(execute=True):
        return launch_ask(
            selection,
            list(questions) or [_question()],
            organization=organization,
            workspace_id=None if workspace is None else workspace.id,
            asked_by=user,
            accepted_credits=None,
            launch_key=launch_key,
        )


def _rows(ask):
    return list(SimulateEvalResult.objects.filter(ask=ask).order_by("created_at", "id"))


def _put_template(auth_client, template_id, body):
    response = auth_client.put(
        f"/model-hub/eval-templates/{template_id}/update/", body, format="json"
    )
    assert response.status_code == 200, getattr(response, "data", response)


# --- 1. Reuse on matching second launch ------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    [
        "yes_no",
        "categories_with_descriptions",
        "non_ascii",
        "renamed_and_redescribed",
        "library_resave",
        "required_keys_reordered_in_row_and_snapshot",
    ],
)
def test_a_second_launch_of_the_same_question_reuses_its_template(
    organization, workspace, user, auth_client, selection, gate_passes, queued, case
):
    three_inputs = (Kind.AGENT_INSTRUCTIONS, Kind.SCENARIO, Kind.TOOL_CALLS)
    if case == "yes_no":
        question = _question()
    elif case == "categories_with_descriptions":
        question = _question(
            text="How did the agent close the conversation?",
            answer_type=AnswerType.CATEGORY,
            labels=("Resolved", "Escalated", "Dropped"),
            descriptions={
                "Resolved": "Caller confirmed the issue was solved.",
                "Escalated": "Agent handed the call to a human.",
            },
        )
    elif case == "non_ascii":
        question = _question(
            text="¿Confirmó el agente la reserva — 日本語 café?",
        )
    elif case == "renamed_and_redescribed":
        question = _question()
    elif case in ("library_resave", "required_keys_reordered_in_row_and_snapshot"):
        question = _question(
            text="Did the agent follow every step in the booking flow?",
            kinds=three_inputs,
        )
    else:
        raise AssertionError(f"Unhandled case: {case}")

    first = _launch(selection, organization, workspace, user, question)
    template = EvalTemplate.no_workspace_objects.get(
        id=first.questions[0]["eval_template_id"]
    )

    if case == "renamed_and_redescribed":
        _put_template(
            auth_client,
            template.id,
            {
                "name": "booking-confirmation-renamed",
                "description": "Renamed in library",
            },
        )
    elif case == "library_resave":
        _put_template(
            auth_client,
            template.id,
            {
                "instructions": template.config["rule_prompt"],
                "description": "Re-saved through the library view",
            },
        )
    elif case == "required_keys_reordered_in_row_and_snapshot":
        original_keys = list(template.config["required_keys"])
        assert len(original_keys) == 3
        reversed_keys = list(reversed(original_keys))
        assert reversed_keys != original_keys

        row_config = copy.deepcopy(template.config)
        row_config["required_keys"] = reversed_keys
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(
            config=row_config
        )

        version = EvalTemplateVersion.objects.get_default(template)
        snapshot = copy.deepcopy(version.config_snapshot)
        snapshot["required_keys"] = reversed_keys
        EvalTemplateVersion.objects.filter(id=version.id).update(
            config_snapshot=snapshot
        )

    second = _launch(selection, organization, workspace, user, question)

    assert (
        second.questions[0]["eval_template_id"]
        == first.questions[0]["eval_template_id"]
    )
    assert (
        second.questions[0]["template_version"]
        == first.questions[0]["template_version"]
        == 1
    )
    assert (
        EvalTemplate.no_workspace_objects.filter(
            organization=organization, eval_tags__contains=[TEMPLATE_TAG]
        ).count()
        == 1
    )


# --- 2. Two identical questions in one launch ------------------------------------


@pytest.mark.django_db
def test_two_identical_questions_in_one_launch_share_one_template(
    organization, workspace, user, selection, gate_passes, queued
):
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        _question(key="q1"),
        _question(key="q2"),
    )

    assert ask.questions[0]["eval_template_id"] == ask.questions[1]["eval_template_id"]
    assert (
        EvalTemplate.no_workspace_objects.filter(
            organization=organization, eval_tags__contains=[TEMPLATE_TAG]
        ).count()
        == 1
    )


# --- 3. Cases that must never be reused ------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    [
        "draft",
        "deleted",
        "other_workspace",
        "other_organisation",
        "newer_default_version",
        "edit_criteria",
        "edit_model",
        "edit_pass_threshold",
        "edit_output_type",
        "edit_choice_scores",
        "edit_eval_type",
        "version_holds_prompt_messages",
        "tag_removed",
        "system_owned",
        "inputs_in_another_order",
    ],
)
def test_never_reused(
    organization, workspace, user, auth_client, selection, gate_passes, queued, case
):
    if case == "inputs_in_another_order":
        first_question = _question(kinds=(Kind.AGENT_INSTRUCTIONS, Kind.SCENARIO))
        second_question = _question(kinds=(Kind.SCENARIO, Kind.AGENT_INSTRUCTIONS))
    else:
        first_question = _question()
        second_question = _question()

    first = _launch(selection, organization, workspace, user, first_question)
    template = EvalTemplate.no_workspace_objects.get(
        id=first.questions[0]["eval_template_id"]
    )

    if case == "draft":
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(
            visible_ui=False
        )
    elif case == "deleted":
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(deleted=True)
    elif case == "other_workspace":
        other_ws = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(
            workspace=other_ws
        )
    elif case == "other_organisation":
        other_org = Organization.objects.create(name="Other Organization")
        ws_of_other_org = Workspace.objects.create(
            name="Other Org Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(
            organization=other_org, workspace=ws_of_other_org
        )
    elif case == "newer_default_version":
        v1 = EvalTemplateVersion.objects.get_default(template)
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            prompt_messages=copy.deepcopy(v1.prompt_messages),
            config_snapshot=copy.deepcopy(v1.config_snapshot),
            criteria=v1.criteria,
            model=v1.model,
            user=user,
            organization=organization,
            workspace=workspace,
            output_type_normalized=v1.output_type_normalized,
            pass_threshold=v1.pass_threshold,
            choice_scores=copy.deepcopy(v1.choice_scores),
            error_localizer_enabled=v1.error_localizer_enabled,
            eval_tags=list(v1.eval_tags or []),
        )
        assert v2.version_number == 2
    elif case == "edit_criteria":
        _put_template(
            auth_client, template.id, {"instructions": f"{template.criteria} Edited."}
        )
    elif case == "edit_model":
        _put_template(auth_client, template.id, {"model": "turing_flash"})
    elif case == "edit_pass_threshold":
        _put_template(auth_client, template.id, {"pass_threshold": 0.6})
    elif case == "edit_output_type":
        _put_template(auth_client, template.id, {"output_type": "percentage"})
    elif case == "edit_choice_scores":
        _put_template(
            auth_client, template.id, {"choice_scores": {"Yes": 1.0, "No": 0.5}}
        )
    elif case == "edit_eval_type":
        _put_template(auth_client, template.id, {"eval_type": "code"})
    elif case == "version_holds_prompt_messages":
        v1 = EvalTemplateVersion.objects.get_default(template)
        EvalTemplateVersion.objects.filter(id=v1.id).update(
            prompt_messages=[{"role": "system", "content": template.criteria}]
        )
    elif case == "tag_removed":
        _put_template(auth_client, template.id, {"tags": []})
    elif case == "system_owned":
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(
            owner=OwnerChoices.SYSTEM.value
        )
    elif case == "inputs_in_another_order":
        pass
    else:
        raise AssertionError(f"Unhandled case: {case}")

    second = _launch(selection, organization, workspace, user, second_question)

    assert (
        second.questions[0]["eval_template_id"]
        != first.questions[0]["eval_template_id"]
    )


# --- 4. Exhaustive version field placement ---------------------------------------


def test_every_version_field_is_compared_or_placed():
    from simulate.services.ask_engine import (
        _VERSION_FIELDS_COMPARED,
        _VERSION_FIELDS_NOT_COMPARED,
    )

    concrete = {field.name for field in EvalTemplateVersion._meta.concrete_fields}
    compared = set(_VERSION_FIELDS_COMPARED)
    not_compared = set(_VERSION_FIELDS_NOT_COMPARED)

    assert compared.isdisjoint(not_compared)
    assert compared | not_compared == concrete
    assert all(
        isinstance(reason, str) and reason.strip()
        for reason in _VERSION_FIELDS_NOT_COMPARED.values()
    )


# --- 5. Edit committed between match and store never grades ----------------------


@pytest.mark.django_db(transaction=True)
def test_an_edit_between_match_and_store_never_grades(
    settings, organization, workspace, user, selection, gate_passes, queued
):
    # Switch off: the row decides. Switch on: test_ask_version_switch.py.
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 0
    first = _launch(selection, organization, workspace, user)
    matched_id = first.questions[0]["eval_template_id"]

    real_find = getattr(engine, "_find_question_template", None)
    mutated = []

    def edit_on_second_connection(template_id):
        try:
            tmpl = EvalTemplate.no_workspace_objects.get(id=template_id)
            updated_config = copy.deepcopy(tmpl.config)
            updated_config["jev_mapping"]["choice"]["descriptions"]["Yes"] = (
                "Edited while launch transaction was open."
            )
            EvalTemplate.no_workspace_objects.filter(id=template_id).update(
                config=updated_config
            )
            mutated.append(str(template_id))
        finally:
            connections.close_all()

    def find_then_concurrent_edit(*args, **kwargs):
        result = real_find(*args, **kwargs)
        if result is not None:
            matched_template, _ = result
            worker = threading.Thread(
                target=edit_on_second_connection, args=(matched_template.id,)
            )
            worker.start()
            worker.join(timeout=30)
            assert not worker.is_alive()
        return result

    with patch(
        "simulate.services.ask_engine.run_eval_func",
        return_value={
            "output": {"choice": "Yes", "score": 1.0},
            "reason": "stubbed answer",
        },
    ):
        # Control: with no concurrent edit, a reused ask grades to ANSWERED under
        # the exact same stub.
        control = launch_ask(
            selection,
            [_question()],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
        )
        assert control.questions[0]["eval_template_id"] == matched_id
        control_row = _rows(control)[0]
        grade_row(str(control_row.id))
        control_row.refresh_from_db()
        assert control_row.state == STATE.ANSWERED

        with patch(
            "simulate.services.ask_engine._find_question_template",
            side_effect=find_then_concurrent_edit,
        ):
            second = launch_ask(
                selection,
                [_question()],
                organization=organization,
                workspace_id=workspace.id,
                asked_by=user,
                accepted_credits=None,
            )
            for row in _rows(second):
                grade_row(str(row.id))

    assert mutated == [matched_id]
    rows = _rows(second)
    assert rows
    for row in rows:
        if row.question_definition["eval_template_id"] == matched_id:
            assert (row.state, row.cause) == (STATE.GRADING_ERROR, "question_changed")
            assert row.state != STATE.ANSWERED


# --- 6. Observe create-v2 template with the instant-eval tag ---------------------


@pytest.mark.django_db
def test_a_template_saved_by_the_library_create_call_with_the_tag(
    organization, workspace, user, auth_client, selection, gate_passes, queued
):
    """Pin what happens when a template is created via Observe's create-v2 call
    with the instant-eval tag and the typed question's exact content."""
    definition = _question()
    built, _ = engine._build_question_template(
        definition, organization=organization, workspace_id=workspace.id
    )
    choice_scores = engine._choice_scores(definition)
    labels = list(definition.labels)
    payload = {
        "name": "observe-instant-eval-booking",
        "eval_type": "llm",
        "instructions": built.criteria,
        "model": definition.model,
        "output_type": "deterministic",
        "choice_scores": choice_scores,
        "pass_threshold": 0.5,
        "multi_choice": False,
        "description": definition.name,
        "tags": [TEMPLATE_TAG],
        "template_format": "mustache",
        "jev_mapping": {
            "revision": "jev-map-v1",
            "question_type": "choice",
            "pass": None,
            "choice": {
                "labels": labels,
                "descriptions": {
                    label: definition.descriptions.get(label, "") for label in labels
                },
            },
            "score": None,
            "include_messages": False,
        },
    }
    response = auth_client.post(
        "/model-hub/eval-templates/create-v2/", payload, format="json"
    )
    assert response.status_code == 200, getattr(response, "data", response)
    created_id = str(response.data["result"]["id"])
    created = EvalTemplate.no_workspace_objects.get(id=created_id)
    assert created.workspace_id == workspace.id

    ask = _launch(selection, organization, workspace, user, definition)

    # create-v2 coerces choice_scores via Pydantic dict[str, float] (1.0 / 0.0)
    # whereas ask_engine stores ints (1 / 0), so template_digest differs and
    # _as_launched refuses reuse.
    assert all(type(score) is float for score in created.choice_scores.values())
    assert engine.template_digest(created) != engine.template_digest(built)
    assert ask.questions[0]["eval_template_id"] != created_id
    assert (
        EvalTemplate.no_workspace_objects.filter(
            organization=organization, eval_tags__contains=[TEMPLATE_TAG]
        ).count()
        == 2
    )


# --- 7. Invariant: reused rows pass the grading gate -----------------------------


@pytest.mark.django_db
def test_after_a_reuse_every_row_passes_the_grading_gate(
    organization, workspace, user, selection, gate_passes, queued
):
    first = _launch(selection, organization, workspace, user)
    second = _launch(selection, organization, workspace, user)

    assert (
        second.questions[0]["eval_template_id"]
        == first.questions[0]["eval_template_id"]
    )
    template = EvalTemplate.no_workspace_objects.get(
        id=second.questions[0]["eval_template_id"]
    )
    rows = _rows(second)
    assert rows
    for row in rows:
        assert engine._as_launched(
            template, row.question_definition, organization.id, workspace.id
        )


# --- 8. Concurrency: two real connections leave one template ---------------------


@pytest.mark.django_db(transaction=True)
def test_two_connections_launching_the_same_new_question_leave_one_template(
    organization, workspace, user, selection, gate_passes, queued
):
    barrier = threading.Barrier(2)
    asks: list[SimulateAsk] = []
    errors: list[BaseException] = []
    guard = threading.Lock()

    def worker():
        try:
            barrier.wait(timeout=30)
            ask = launch_ask(
                selection,
                [_question()],
                organization=organization,
                workspace_id=workspace.id,
                asked_by=user,
                accepted_credits=None,
            )
            with guard:
                asks.append(ask)
        except BaseException as exc:  # noqa: BLE001
            with guard:
                errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert len(asks) == 2
    assert (
        asks[0].questions[0]["eval_template_id"]
        == asks[1].questions[0]["eval_template_id"]
    )
    assert (
        EvalTemplate.no_workspace_objects.filter(
            organization=organization, eval_tags__contains=[TEMPLATE_TAG]
        ).count()
        == 1
    )


# --- 9. Locks acquired in sorted order before the first write --------------------


@pytest.mark.django_db
def test_locks_are_taken_in_sorted_order_before_the_first_write(
    organization, workspace, user, selection, gate_passes, queued
):
    real_lock = getattr(engine, "advisory_xact_lock", None)
    real_save = EvalTemplate.save
    events: list[tuple[str, str]] = []

    def record_lock(name: str) -> None:
        events.append(("lock", name))
        real_lock(name)

    def record_save(self, *args, **kwargs):
        events.append(("insert", self.name))
        return real_save(self, *args, **kwargs)

    q_alpha = _question(key="q1", text="Did the agent confirm the booking?")
    q_beta = _question(key="q2", text="Did the agent offer a receipt?")

    with (
        patch(
            "simulate.services.ask_engine.advisory_xact_lock",
            side_effect=record_lock,
        ),
        patch.object(EvalTemplate, "save", autospec=True, side_effect=record_save),
    ):
        _launch(selection, organization, workspace, user, q_alpha, q_beta)

    lock_events = [name for kind, name in events if kind == "lock"]
    insert_indices = [i for i, (kind, _) in enumerate(events) if kind == "insert"]
    lock_indices = [i for i, (kind, _) in enumerate(events) if kind == "lock"]

    assert len(lock_events) == 2
    assert len(set(lock_events)) == 2
    assert lock_events == sorted(lock_events)
    assert insert_indices
    assert max(lock_indices) < min(insert_indices)
    assert all(
        str(organization.id) in name and str(workspace.id) in name
        for name in lock_events
    )

    # Reversing input order still acquires the exact same lock names in sorted order.
    reversed_locks: list[str] = []

    def record_reversed_lock(name: str) -> None:
        reversed_locks.append(name)
        real_lock(name)

    with patch(
        "simulate.services.ask_engine.advisory_xact_lock",
        side_effect=record_reversed_lock,
    ):
        _launch(selection, organization, workspace, user, q_beta, q_alpha)

    assert reversed_locks == lock_events


# --- 10. Old asks keep their stored template fields ------------------------------


@pytest.mark.django_db
def test_an_old_ask_keeps_its_template_id_version_and_digest(
    organization, workspace, user, auth_client, selection, gate_passes, queued
):
    first = _launch(selection, organization, workspace, user)
    stored_question = copy.deepcopy(first.questions[0])
    stored_row_defs = [
        (row.id, copy.deepcopy(row.question_definition)) for row in _rows(first)
    ]

    _put_template(
        auth_client,
        stored_question["eval_template_id"],
        {"instructions": f"{stored_question['criteria']} Edited."},
    )
    second = _launch(selection, organization, workspace, user)

    assert (
        second.questions[0]["eval_template_id"] != stored_question["eval_template_id"]
    )
    first.refresh_from_db()
    for field_name in (
        "eval_template_id",
        "template_version",
        "template_digest",
        "version",
    ):
        assert first.questions[0][field_name] == stored_question[field_name]
    for row_id, original_def in stored_row_defs:
        row = SimulateEvalResult.objects.get(id=row_id)
        for field_name in (
            "eval_template_id",
            "template_version",
            "template_digest",
            "version",
        ):
            assert row.question_definition[field_name] == original_def[field_name]


# --- Additional scenario-matrix coverage -----------------------------------------


@pytest.mark.django_db
def test_oldest_matching_duplicate_is_reused_and_duplicates_left_alone(
    organization, workspace, user, selection, gate_passes, queued
):
    """Pre-existing duplicates are never deleted or merged; reuse picks the oldest."""
    from django.utils import timezone

    first = _launch(selection, organization, workspace, user)
    oldest_id = first.questions[0]["eval_template_id"]
    oldest = EvalTemplate.no_workspace_objects.get(id=oldest_id)
    v1 = EvalTemplateVersion.objects.get_default(oldest)

    newer = EvalTemplate.no_workspace_objects.create(
        name=f"{oldest.name}-dup",
        organization=organization,
        workspace=workspace,
        owner=oldest.owner,
        eval_type=oldest.eval_type,
        eval_tags=list(oldest.eval_tags),
        config=copy.deepcopy(oldest.config),
        choices=list(oldest.choices),
        description=oldest.description,
        criteria=oldest.criteria,
        multi_choice=oldest.multi_choice,
        proxy_agi=oldest.proxy_agi,
        visible_ui=True,
        model=oldest.model,
        output_type_normalized=oldest.output_type_normalized,
        pass_threshold=oldest.pass_threshold,
        choice_scores=copy.deepcopy(oldest.choice_scores),
        error_localizer_enabled=oldest.error_localizer_enabled,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=newer,
        prompt_messages=[],
        config_snapshot=copy.deepcopy(v1.config_snapshot),
        criteria=v1.criteria,
        model=v1.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    EvalTemplate.no_workspace_objects.filter(id=oldest.id).update(
        created_at=timezone.now() - timezone.timedelta(minutes=5)
    )

    second = _launch(selection, organization, workspace, user)

    assert second.questions[0]["eval_template_id"] == oldest_id
    assert (
        EvalTemplate.no_workspace_objects.filter(
            organization=organization, eval_tags__contains=[TEMPLATE_TAG]
        ).count()
        == 2
    )


@pytest.mark.django_db
def test_workspace_none_matches_only_workspace_none(
    organization,
    workspace,
    user,
    agent_definition,
    agent_version,
    simulator_agent,
    scenario,
    gate_passes,
    queued,
):
    """Boundary: workspace None equals None and never crosses into a named workspace."""
    clear_workspace_context()
    ws_none_run_test = RunTest.objects.create(
        name="Org-only Run",
        description="Run without workspace",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=None,
    )
    RunTest.no_workspace_objects.filter(id=ws_none_run_test.id).update(workspace=None)
    ws_none_run_test.refresh_from_db()
    ws_none_run_test.scenarios.add(scenario)
    ws_none_run = TestExecution.objects.create(
        run_test=ws_none_run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )
    CallExecution.objects.create(
        test_execution=ws_none_run,
        scenario=scenario,
        phone_number="+15550000099",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        provider_call_data={"vapi": {"id": "v-none"}},
        eval_outputs={"own-eval": {"output": "Passed", "status": "completed"}},
        call_metadata={"eval_started": True, "eval_completed": True},
    )
    none_selection = freeze_selection(
        kind=SelectionKind.RUNS,
        organization_id=organization.id,
        workspace_id=None,
        run_ids=[str(ws_none_run.id)],
        note="No workspace",
        asked_by_id=user.id,
    )

    first_none = _launch(none_selection, organization, None, user)
    second_none = _launch(none_selection, organization, None, user)
    assert (
        second_none.questions[0]["eval_template_id"]
        == first_none.questions[0]["eval_template_id"]
    )

    # A workspace-scoped launch must NOT reuse the workspace=None template.
    ws_run_test = RunTest.objects.create(
        name="WS Run",
        description="Run in workspace",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    ws_run_test.scenarios.add(scenario)
    ws_run = TestExecution.objects.create(
        run_test=ws_run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )
    CallExecution.objects.create(
        test_execution=ws_run,
        scenario=scenario,
        phone_number="+15550000098",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        provider_call_data={"vapi": {"id": "v-ws"}},
        eval_outputs={"own-eval": {"output": "Passed", "status": "completed"}},
        call_metadata={"eval_started": True, "eval_completed": True},
    )
    ws_selection = freeze_selection(
        kind=SelectionKind.RUNS,
        organization_id=organization.id,
        workspace_id=workspace.id,
        run_ids=[str(ws_run.id)],
        note="In workspace",
        asked_by_id=user.id,
    )

    first_ws = _launch(ws_selection, organization, workspace, user)
    assert (
        first_ws.questions[0]["eval_template_id"]
        != first_none.questions[0]["eval_template_id"]
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "version_update",
    [
        {"pass_threshold": None},
        {"choice_scores": None},
        {"choices": None},
        {"choices": ["Drifted"]},
        {"multi_choice": None},
        {"multi_choice": True},
        {"output_type_normalized": None},
        {"error_localizer_enabled": None},
        {"error_localizer_enabled": True},
        {"pass_threshold": 0.9},
        {"model": "turing_flash"},
        {"criteria": "Drifted version criteria"},
        "config_snapshot_rule_prompt",
    ],
)
def test_version_drift_or_null_snapshot_refuses_reuse(
    organization, workspace, user, selection, gate_passes, queued, version_update
):
    """Mismatched or NULL version snapshot columns never match."""
    first = _launch(selection, organization, workspace, user)
    template = EvalTemplate.no_workspace_objects.get(
        id=first.questions[0]["eval_template_id"]
    )
    v1 = EvalTemplateVersion.objects.get_default(template)
    if version_update == "config_snapshot_rule_prompt":
        snapshot = copy.deepcopy(v1.config_snapshot)
        snapshot["rule_prompt"] = f"{snapshot['rule_prompt']} Drifted."
        EvalTemplateVersion.objects.filter(id=v1.id).update(config_snapshot=snapshot)
    else:
        EvalTemplateVersion.objects.filter(id=v1.id).update(**version_update)

    second = _launch(selection, organization, workspace, user)

    assert (
        second.questions[0]["eval_template_id"]
        != first.questions[0]["eval_template_id"]
    )


@pytest.mark.django_db
def test_candidate_cap_saves_new_template_past_limit(
    organization, workspace, user, selection, gate_passes, queued, monkeypatch
):
    """Past MAX_REUSE_CANDIDATES examined candidates, save a new template."""
    from django.utils import timezone

    from simulate.services.ask_engine import MAX_REUSE_CANDIDATES

    assert isinstance(MAX_REUSE_CANDIDATES, int) and MAX_REUSE_CANDIDATES > 0
    monkeypatch.setattr(engine, "MAX_REUSE_CANDIDATES", 2)

    base_ask = _launch(selection, organization, workspace, user)
    match_template = EvalTemplate.no_workspace_objects.get(
        id=base_ask.questions[0]["eval_template_id"]
    )
    base_time = timezone.now()

    # Two older non-matching candidates with the same criteria (version drifted to v2).
    for idx in range(2):
        older = EvalTemplate.no_workspace_objects.create(
            name=f"older-non-match-{idx}",
            organization=organization,
            workspace=workspace,
            owner=match_template.owner,
            eval_type=match_template.eval_type,
            eval_tags=[TEMPLATE_TAG],
            config=copy.deepcopy(match_template.config),
            choices=list(match_template.choices),
            description=match_template.description,
            criteria=match_template.criteria,
            multi_choice=False,
            proxy_agi=True,
            visible_ui=True,
            model=match_template.model,
            output_type_normalized=match_template.output_type_normalized,
            pass_threshold=match_template.pass_threshold,
            choice_scores=copy.deepcopy(match_template.choice_scores),
            error_localizer_enabled=False,
        )
        for _ in range(2):
            EvalTemplateVersion.objects.create_version(
                eval_template=older,
                prompt_messages=[],
                config_snapshot=copy.deepcopy(match_template.config),
                criteria=match_template.criteria,
                model=match_template.model,
                user=user,
                organization=organization,
                workspace=workspace,
            )
        EvalTemplate.no_workspace_objects.filter(id=older.id).update(
            created_at=base_time - timezone.timedelta(minutes=10 - idx)
        )

    EvalTemplate.no_workspace_objects.filter(id=match_template.id).update(
        created_at=base_time
    )

    second = _launch(selection, organization, workspace, user)

    assert (
        second.questions[0]["eval_template_id"]
        != base_ask.questions[0]["eval_template_id"]
    )


@pytest.mark.django_db
def test_reuse_finds_match_among_many_distinct_questions(
    organization, workspace, user, selection, gate_passes, queued
):
    """SQL prefilter skips >100 older unrelated-criteria templates before
    hitting MAX_REUSE_CANDIDATES, while scanning past same-criteria non-matches
    below the cap to find the match."""
    from django.utils import timezone

    first = _launch(selection, organization, workspace, user)
    matched = EvalTemplate.no_workspace_objects.get(
        id=first.questions[0]["eval_template_id"]
    )
    base_time = timezone.now()
    created = EvalTemplate.no_workspace_objects.bulk_create(
        [
            EvalTemplate(
                name=f"unrelated-instant-eval-{idx}",
                organization=organization,
                workspace=workspace,
                owner=matched.owner,
                eval_type="llm",
                eval_tags=[TEMPLATE_TAG],
                config=copy.deepcopy(matched.config),
                choices=["Yes", "No"],
                description=f"Unrelated question {idx}",
                criteria=f"Unrelated question {idx}?\n\nAgent instructions:\n{{{{agent_instructions}}}}",
                multi_choice=False,
                proxy_agi=True,
                visible_ui=True,
                model=matched.model,
                output_type_normalized="deterministic",
                pass_threshold=0.5,
                choice_scores={"Yes": 1, "No": 0},
                error_localizer_enabled=False,
            )
            for idx in range(120)
        ]
    )
    EvalTemplate.no_workspace_objects.filter(id__in=[t.id for t in created]).update(
        created_at=base_time - timezone.timedelta(minutes=20)
    )
    # Two older same-criteria non-matches (version drifted to v2), still below the cap.
    for idx in range(2):
        older = EvalTemplate.no_workspace_objects.create(
            name=f"same-criteria-non-match-{idx}",
            organization=organization,
            workspace=workspace,
            owner=matched.owner,
            eval_type=matched.eval_type,
            eval_tags=[TEMPLATE_TAG],
            config=copy.deepcopy(matched.config),
            choices=list(matched.choices),
            description=matched.description,
            criteria=matched.criteria,
            multi_choice=False,
            proxy_agi=True,
            visible_ui=True,
            model=matched.model,
            output_type_normalized=matched.output_type_normalized,
            pass_threshold=matched.pass_threshold,
            choice_scores=copy.deepcopy(matched.choice_scores),
            error_localizer_enabled=False,
        )
        for _ in range(2):
            EvalTemplateVersion.objects.create_version(
                eval_template=older,
                prompt_messages=[],
                config_snapshot=copy.deepcopy(matched.config),
                criteria=matched.criteria,
                model=matched.model,
                user=user,
                organization=organization,
                workspace=workspace,
            )
        EvalTemplate.no_workspace_objects.filter(id=older.id).update(
            created_at=base_time - timezone.timedelta(minutes=10 - idx)
        )
    EvalTemplate.no_workspace_objects.filter(id=matched.id).update(created_at=base_time)

    second = _launch(selection, organization, workspace, user)

    assert (
        second.questions[0]["eval_template_id"]
        == first.questions[0]["eval_template_id"]
    )


@pytest.mark.django_db
def test_invalid_question_refused_before_lock_or_write(
    organization, workspace, user, selection, gate_passes, queued
):
    """Invalid input refused by validate_jev_template_save takes no lock and writes nothing."""
    with (
        patch(
            "model_hub.utils.jev_templates.validate_jev_template_save",
            return_value=object(),
        ),
        patch("simulate.services.ask_engine.advisory_xact_lock") as lock_spy,
    ):
        with pytest.raises(LaunchRefused) as refused:
            _launch(selection, organization, workspace, user)

    assert refused.value.code == "question_invalid"
    lock_spy.assert_not_called()
    assert not EvalTemplate.no_workspace_objects.filter(
        organization=organization, eval_tags__contains=[TEMPLATE_TAG]
    ).exists()
    assert not SimulateAsk.objects.filter(organization=organization).exists()


@pytest.mark.django_db(transaction=True)
def test_failed_launch_rolls_back_template_and_releases_lock(
    organization, workspace, user, selection, gate_passes, queued
):
    """Rollback: a launch failure rolls back the new template and releases its lock."""
    dup_key = uuid.uuid4()
    first = launch_ask(
        selection,
        [_question(text="First question for launch key?")],
        organization=organization,
        workspace_id=workspace.id,
        asked_by=user,
        accepted_credits=None,
        launch_key=dup_key,
    )
    assert first.id

    new_question = _question(text="Question whose launch rolls back?")
    with pytest.raises(IntegrityError):
        launch_ask(
            selection,
            [new_question],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            launch_key=dup_key,
        )

    assert not EvalTemplate.no_workspace_objects.filter(
        organization=organization, criteria=new_question.criteria
    ).exists()

    # A subsequent launch with a fresh key acquires the lock and succeeds cleanly.
    retry = launch_ask(
        selection,
        [new_question],
        organization=organization,
        workspace_id=workspace.id,
        asked_by=user,
        accepted_credits=None,
        launch_key=uuid.uuid4(),
    )
    assert EvalTemplate.no_workspace_objects.filter(
        id=retry.questions[0]["eval_template_id"]
    ).exists()
