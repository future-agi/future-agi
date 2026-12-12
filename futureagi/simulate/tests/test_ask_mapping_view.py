"""Asking with a configured eval from the run page: the request, the check, the launch
and the summary.

A question is a typed one or ``{configured_eval, mapping}``, never both. The mapping
(each input of the eval to the one kind it reads) is the one source of the eval's
kinds. The check and the launch validate it with the same function, and the launch
is held to what the check showed.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.test import TestCase
from rest_framework import status

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from simulate.models.ask import SimulateAsk
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.test_execution import CallTranscript
from simulate.tests import test_ask_configured_eval as configured
from simulate.tests import test_run_asks_view as view

pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

# Fixtures of the run page's tests, bound here by name so pytest finds them.
agent_definition = view.agent_definition
agent_version = view.agent_version
simulator_agent = view.simulator_agent
scenario = view.scenario
run = view.run
calls = view.calls
gate_passes = view.gate_passes
queued = view.queued
_settle_not_queued = view._settle_not_queued

_check = view._check
_nothing_written = view._nothing_written
_agent_template = configured._agent_template

# Names every input, so the question's text is the same whatever the mapping reads.
NAMES_BOTH = "Compare {{agent_prompt}} with {{tool_calls}}. Answer Yes or No."
DEFAULT_MAPPING = {"agent_prompt": "agent_instructions", "tool_calls": "scenario"}


@pytest.fixture
def template(organization, workspace, user):
    return _agent_template(
        organization,
        workspace,
        user,
        criteria=NAMES_BOTH,
        keys=("agent_prompt", "tool_calls"),
    )


@pytest.fixture
def by_use():
    """The grader's own rules pass for a configured eval: agent evals are allowed
    and usage is left."""
    allowed = type("Check", (), {"allowed": True})()
    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch("simulate.services.ask_selection._usage_check", return_value=allowed),
    ):
        yield


def _launch(
    client, run, *, requested, answers=None, fingerprints=None, launch_key=None, **body
):
    """The run page's launch, with the number of answers accepted when it is given."""
    accepted = {"requested": requested, "credits_estimate": None}
    if answers is not None:
        accepted["answers"] = answers
    if fingerprints is not None:
        accepted["fingerprints"] = fingerprints
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client.post(
            view.ASKS.format(run.id),
            view._body(
                accepted=accepted, launch_key=str(launch_key or uuid.uuid4()), **body
            ),
            format="json",
        )


def _eval(template, mapping=None, **reference):
    return {
        "configured_eval": {"name": template.name, **reference},
        "mapping": DEFAULT_MAPPING if mapping is None else mapping,
    }


@pytest.fixture
def single(organization, workspace, user):
    """An eval with one input."""
    return _agent_template(
        organization,
        workspace,
        user,
        criteria="Judge {{agent_prompt}}. Answer Yes or No.",
        keys=("agent_prompt",),
    )


def _spoken(call):
    for at, role, content in (
        (0, CallTranscript.SpeakerRole.USER, "I want a refund."),
        (1000, CallTranscript.SpeakerRole.ASSISTANT, "Refunded."),
    ):
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=role,
            content=content,
            start_time_ms=at,
            end_time_ms=at + 500,
        )


# --- the request ------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_configured_eval_is_checked_with_its_mapping_and_no_typed_fields(
    auth_client, run, calls, template, gate_passes, by_use
):
    response = _check(auth_client, run, questions=[_eval(template)])

    assert response.status_code == status.HTTP_200_OK, response.data
    (one,) = response.data["questions"]
    assert one["name"] == template.name
    assert one["kinds"] == ["agent_instructions", "scenario"]
    assert response.data["priced_by_use"] == [template.name]
    assert response.data["refusal"] is None


@pytest.mark.django_db
def test_a_list_of_kinds_sent_with_a_configured_eval_is_refused_with_its_own_code(
    auth_client, run, calls, template, gate_passes, by_use
):
    body = {**_eval(template), "kinds": ["transcript"]}

    checked = _check(auth_client, run, questions=[body])
    launched = _launch(auth_client, run, requested=3, questions=[body])

    for response in (checked, launched):
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert response.data["code"] == "mapping_kinds_sent"
    assert SimulateAsk.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "extra",
    [
        {"question": "Is it fine?"},
        {"answer_type": "yes_no"},
        {"labels": ["A", "B"]},
        {"descriptions": {"A": "a"}},
    ],
)
def test_a_configured_eval_carries_no_typed_question_field(
    auth_client, run, calls, template, gate_passes, by_use, extra
):
    response = _check(auth_client, run, questions=[{**_eval(template), **extra}])

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert SimulateAsk.objects.count() == 0


@pytest.mark.django_db
def test_a_configured_eval_without_its_mapping_is_refused(
    auth_client, run, calls, template, gate_passes, by_use
):
    body = {"configured_eval": {"name": template.name}}

    response = _check(auth_client, run, questions=[body])

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data


@pytest.mark.django_db
def test_a_typed_question_still_needs_its_question_and_its_kinds_and_has_no_mapping(
    auth_client, run, calls, gate_passes
):
    typed = view.QUESTION

    for body in (
        {"answer_type": "yes_no", "kinds": ["transcript"]},
        {"question": "Is it fine?"},
        {**typed, "mapping": {"a": "transcript"}},
    ):
        response = _check(auth_client, run, questions=[body])
        assert response.status_code == status.HTTP_400_BAD_REQUEST, (
            body,
            response.data,
        )
    assert _check(auth_client, run).status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_a_typed_question_and_a_configured_eval_can_be_asked_together(
    auth_client, run, calls, template, gate_passes, by_use
):
    response = _check(auth_client, run, questions=[view.QUESTION, _eval(template)])

    assert response.status_code == status.HTTP_200_OK, response.data
    assert [q["name"] for q in response.data["questions"]] == [
        view.QUESTION["question"],
        template.name,
    ]
    assert response.data["priced_by_use"] == [template.name]


# --- the validator at the check and at the launch -------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("mapping", "code"),
    [
        ({**DEFAULT_MAPPING, "extra": "transcript"}, "mapping_unknown_key"),
        ({"{{agent_prompt}}": "transcript", **DEFAULT_MAPPING}, "mapping_unknown_key"),
        ({"agent_prompt": "agent_instructions"}, "mapping_missing_key"),
        ({**DEFAULT_MAPPING, "agent_prompt": "audio"}, "mapping_kind_invalid"),
        (
            {**DEFAULT_MAPPING, "agent_prompt": "conversation_tools"},
            "mapping_kind_invalid",
        ),
    ],
    ids=["unknown", "template marks", "missing", "recording", "combined name"],
)
def test_a_mapping_the_validator_refuses_is_refused_at_the_check_and_the_launch(
    auth_client, run, calls, template, gate_passes, by_use, queued, mapping, code
):
    questions = [_eval(template, mapping)]
    before = _nothing_written()

    checked = _check(auth_client, run, questions=questions)
    launched = _launch(auth_client, run, requested=3, questions=questions)

    for response in (checked, launched):
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert response.data["code"] == code
    assert _nothing_written() == before
    queued.assert_not_called()


@pytest.mark.django_db
def test_the_check_counts_what_the_mapping_reads(
    auth_client, run, calls, single, gate_passes, by_use
):
    _spoken(calls[0])

    def checked(kind):
        return _check(
            auth_client, run, questions=[_eval(single, {"agent_prompt": kind})]
        )

    instructions = checked("agent_instructions")
    transcript = checked("transcript")

    # The instructions are on every call; only one call has spoken turns.
    assert instructions.data["answers"] == 3
    assert transcript.data["answers"] == 1
    assert transcript.data["questions"][0]["kinds"] == ["transcript"]
    assert transcript.data["questions"][0]["by_kind"]["transcript"]["present"] == 1


# --- what is offered ----------------------------------------------------------------------


@pytest.mark.django_db
def test_an_eval_the_run_does_not_offer_is_not_found_and_nothing_is_written(
    auth_client, run, calls, template, organization, gate_passes, by_use, queued
):
    from accounts.models.organization import Organization

    other = Organization.objects.create(name="Someone else")
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(organization=other)
    before = _nothing_written()

    checked = _check(auth_client, run, questions=[_eval(template)])
    launched = _launch(auth_client, run, requested=3, questions=[_eval(template)])

    for response in (checked, launched):
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
        assert response.data["code"] == "not_found"
    assert _nothing_written() == before
    queued.assert_not_called()


NOT_OFFERED = {
    "not an agent evaluator": {"eval_type_id": "CustomPromptEvaluator"},
    "a pass/fail answer": {"output": "Pass/Fail"},
    "a decision model": {"model": "jev-latest"},
    "criteria that read context": {
        "criteria": "Judge {{agent_prompt}} on {{call.id}}. Answer Yes or No."
    },
}


@pytest.mark.parametrize("reason", NOT_OFFERED)
@pytest.mark.django_db
def test_every_other_reason_an_eval_is_not_offered_refuses_at_the_check_and_the_launch(
    auth_client,
    run,
    calls,
    organization,
    workspace,
    user,
    gate_passes,
    by_use,
    queued,
    reason,
):
    # The criteria name the input, so the reason under test is the only one.
    options = {
        "criteria": "Judge {{agent_prompt}}. Answer Yes or No.",
        **NOT_OFFERED[reason],
    }
    broken = _agent_template(
        organization, workspace, user, keys=("agent_prompt",), **options
    )
    questions = [_eval(broken, {"agent_prompt": "agent_instructions"})]
    before = _nothing_written()

    checked = _check(auth_client, run, questions=questions)
    launched = _launch(auth_client, run, requested=3, questions=questions)

    for response in (checked, launched):
        assert response.status_code == status.HTTP_409_CONFLICT, response.data
        assert response.data["code"] == "eval_not_offered"
    assert _nothing_written() == before
    queued.assert_not_called()


@pytest.mark.django_db
def test_an_eval_config_of_another_run_test_is_not_found(
    auth_client, run, calls, template, gate_passes, by_use
):
    from simulate.models.run_test import RunTest

    other_test = RunTest.objects.create(
        name="Other",
        agent_definition=run.agent_definition,
        simulator_agent=run.simulator_agent,
        organization=run.run_test.organization,
        workspace=run.run_test.workspace,
    )
    config = SimulateEvalConfig.objects.create(
        eval_template=template, run_test=other_test, name=template.name
    )

    response = _check(
        auth_client,
        run,
        questions=[_eval(template, eval_config_id=str(config.id))],
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data


@pytest.mark.django_db
def test_an_eval_config_of_this_run_is_resolved_and_must_name_the_same_eval(
    auth_client,
    run,
    calls,
    template,
    organization,
    workspace,
    user,
    gate_passes,
    by_use,
):
    config = SimulateEvalConfig.objects.create(
        eval_template=template, run_test=run.run_test, name=template.name
    )

    ok = _check(
        auth_client, run, questions=[_eval(template, eval_config_id=str(config.id))]
    )
    wrong = _check(
        auth_client,
        run,
        questions=[
            {
                **_eval(template, eval_config_id=str(config.id)),
                "configured_eval": {
                    "name": "some-other-eval",
                    "eval_config_id": str(config.id),
                },
            }
        ],
    )

    assert ok.status_code == status.HTTP_200_OK, ok.data
    assert wrong.status_code == status.HTTP_404_NOT_FOUND, wrong.data


@pytest.mark.django_db
def test_a_name_two_evals_share_resolves_to_the_organisations_own(
    auth_client,
    run,
    calls,
    template,
    organization,
    workspace,
    user,
    gate_passes,
    by_use,
):
    from model_hub.models.choices import OwnerChoices

    # The library refuses two evals of one name at save, but nothing holds it after:
    # the system's eval has two inputs and no organisation, the organisation's one.
    own = _agent_template(
        organization,
        workspace,
        user,
        criteria="Judge {{agent_prompt}}. Answer Yes or No.",
        keys=("agent_prompt",),
        output="choice",
    )
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(
        owner=OwnerChoices.SYSTEM.value, organization=None
    )
    EvalTemplate.no_workspace_objects.filter(id=own.id).update(name=template.name)

    response = _check(
        auth_client,
        run,
        questions=[_eval(template, {"agent_prompt": "agent_instructions"})],
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The organisation's own eval has one input; the system's has two.
    assert response.data["questions"][0]["kinds"] == ["agent_instructions"]


# --- the launch ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_launch_with_a_chosen_mapping_stores_it_and_the_summary_shows_it_by_kind(
    auth_client, run, calls, template, gate_passes, by_use, queued
):
    mapping = {"agent_prompt": "scenario", "tool_calls": "agent_instructions"}
    config = SimulateEvalConfig.objects.create(
        eval_template=template, run_test=run.run_test, name=template.name
    )

    questions = [
        view.QUESTION,
        _eval(template, mapping, eval_config_id=str(config.id)),
    ]
    checked = _check(auth_client, run, questions=questions)
    assert checked.status_code == status.HTTP_200_OK, checked.data
    response = _launch(
        auth_client,
        run,
        requested=3,
        questions=questions,
        # The typed question's three and the eval's three.
        answers=6,
        fingerprints=[q["fingerprint"] for q in checked.data["questions"]],
    )

    assert response.status_code == status.HTTP_201_CREATED, response.data
    ask = SimulateAsk.objects.get(id=response.data["id"])
    typed_stored, stored = ask.questions
    assert stored["inputs"] == [
        ["agent_prompt", "scenario"],
        ["tool_calls", "agent_instructions"],
    ]
    # Read for the run's modality, so the launch offers it again on the same terms.
    assert stored["modality"] == "voice"
    listed = auth_client.get(view.ASKS.format(run.id))
    assert listed.status_code == status.HTTP_200_OK, listed.data
    typed_summary, summary = listed.data["results"][0]["questions"]
    assert summary["configured_eval"] == {
        "name": template.name,
        "eval_config_id": str(config.id),
        "mapping": mapping,
        "applied_settings": {"model": None},
    }
    assert summary["kinds"] == ["scenario", "agent_instructions"]
    assert typed_summary["configured_eval"] is None
    detail = auth_client.get(view.ASK.format(run.id, ask.id))
    assert detail.data["questions"][1]["configured_eval"]["mapping"] == mapping
    assert detail.data["questions"][1]["configured_eval"]["eval_config_id"] == str(
        config.id
    )
    assert typed_stored["configured"] is False
    queued.assert_called_once()


@pytest.mark.django_db
def test_a_runs_config_id_is_served_together_with_its_applied_settings(
    auth_client, run, calls, template, gate_passes, by_use, queued
):
    """A config id sent with the eval applies the run config's carried settings and
    serves the config id together with those applied settings in the summary."""
    config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=run.run_test,
        name=template.name,
        model="gpt-4o",
        config={"run_config": {"agent_mode": "deep", "check_internet": True}},
    )
    questions = [_eval(template, eval_config_id=str(config.id))]
    checked = _check(auth_client, run, questions=questions)
    assert checked.status_code == status.HTTP_200_OK, checked.data
    response = _launch(
        auth_client,
        run,
        requested=3,
        questions=questions,
        answers=3,
        fingerprints=[q["fingerprint"] for q in checked.data["questions"]],
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    ask = SimulateAsk.objects.get(id=response.data["id"])
    listed = auth_client.get(view.ASKS.format(run.id))
    detail = auth_client.get(view.ASK.format(run.id, ask.id))
    expected_configured = {
        "name": template.name,
        "eval_config_id": str(config.id),
        "mapping": DEFAULT_MAPPING,
        "applied_settings": {
            "model": "gpt-4o",
            "agent_mode": "deep",
            "check_internet": True,
        },
    }
    assert (
        listed.data["results"][0]["questions"][0]["configured_eval"]
        == expected_configured
    )
    assert detail.data["questions"][0]["configured_eval"] == expected_configured


@pytest.mark.django_db
def test_an_eval_chosen_by_name_alone_shows_no_config_id(
    auth_client, run, calls, template, gate_passes, by_use, queued
):
    response = _launch(
        auth_client,
        run,
        requested=3,
        questions=[_eval(template)],
        answers=3,
    )

    assert response.status_code == status.HTTP_201_CREATED, response.data
    listed = auth_client.get(view.ASKS.format(run.id))
    (summary,) = listed.data["results"][0]["questions"]
    assert summary["configured_eval"] == {
        "name": template.name,
        "eval_config_id": None,
        "mapping": DEFAULT_MAPPING,
        "applied_settings": None,
    }


@pytest.mark.django_db
def test_the_same_launch_key_with_another_mapping_starts_no_second_ask_and_no_charge(
    auth_client, run, calls, template, gate_passes, by_use, queued
):
    key = uuid.uuid4()
    other = {"agent_prompt": "scenario", "tool_calls": "tool_calls"}

    first = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template)],
        answers=3,
    )
    second = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template, other)],
        answers=3,
    )
    again = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template)],
        answers=3,
    )

    assert first.status_code == status.HTTP_201_CREATED, first.data
    assert second.status_code == status.HTTP_409_CONFLICT, second.data
    assert second.data["code"] == "launch_key_reused"
    assert again.status_code == status.HTTP_200_OK, again.data
    assert again.data["id"] == first.data["id"]
    assert SimulateAsk.objects.count() == 1
    queued.assert_called_once()


@pytest.mark.django_db
def test_the_same_launch_key_with_a_config_of_another_same_named_eval_is_refused(
    auth_client,
    run,
    calls,
    template,
    gate_passes,
    by_use,
    queued,
    organization,
    workspace,
    user,
):
    """A repeat must match both the eval config id and the eval it picks: a config
    id of another same-named eval, or omitting the config id on a config-backed
    launch, is refused rather than answered with the first ask, while repeating
    the same config id returns the first ask."""
    # A system eval of the same name: an organisation can't hold two, so the
    # organisation's own is renamed while the other is made, then named back.
    templates = EvalTemplate.no_workspace_objects
    templates.filter(id=template.id).update(name=f"{template.name}-aside")
    other = _agent_template(
        organization,
        workspace,
        user,
        criteria=NAMES_BOTH,
        keys=("agent_prompt", "tool_calls"),
    )
    templates.filter(id=other.id).update(
        owner=OwnerChoices.SYSTEM.value, organization=None, workspace=None
    )
    templates.filter(id=template.id).update(name=other.name)
    assert other.name == template.name
    theirs = SimulateEvalConfig.objects.create(
        eval_template=other, run_test=run.run_test, name="theirs"
    )
    ours = SimulateEvalConfig.objects.create(
        eval_template=template, run_test=run.run_test, name="ours"
    )
    key = uuid.uuid4()

    ours_questions = [_eval(template, eval_config_id=str(ours.id))]
    ours_checked = _check(auth_client, run, questions=ours_questions)
    assert ours_checked.status_code == status.HTTP_200_OK, ours_checked.data
    ours_fps = [q["fingerprint"] for q in ours_checked.data["questions"]]

    first = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=ours_questions,
        answers=3,
        fingerprints=ours_fps,
    )
    swapped = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template, eval_config_id=str(theirs.id))],
        answers=3,
        fingerprints=ours_fps,
    )
    by_name = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template)],
        answers=3,
    )
    same = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=ours_questions,
        answers=3,
        fingerprints=ours_fps,
    )

    assert first.status_code == status.HTTP_201_CREATED, first.data
    assert swapped.status_code == status.HTTP_409_CONFLICT, swapped.data
    assert swapped.data["code"] == "launch_key_reused"
    assert by_name.status_code == status.HTTP_409_CONFLICT, by_name.data
    assert by_name.data["code"] == "launch_key_reused"
    assert same.status_code == status.HTTP_200_OK, same.data
    assert same.data["id"] == first.data["id"]
    assert SimulateAsk.objects.count() == 1
    queued.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_a_repeated_launch_returns_its_ask_after_the_eval_changed(
    auth_client, run, calls, template, gate_passes, by_use, queued, change
):
    """The repeat is looked up before the eval is read again: an eval edited or
    deleted since the first launch doesn't turn the repeat into a 404 or 409."""
    key = uuid.uuid4()
    first = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template)],
        answers=3,
    )
    assert first.status_code == status.HTTP_201_CREATED, first.data
    edits = {"edited": {"model": "turing_small"}, "deleted": {"deleted": True}}
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(**edits[change])

    again = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template)],
        answers=3,
    )

    assert again.status_code == status.HTTP_200_OK, again.data
    assert again.data["id"] == first.data["id"]
    assert SimulateAsk.objects.count() == 1
    queued.assert_called_once()


@pytest.mark.django_db
def test_a_repeat_of_an_ask_stored_without_the_new_keys_returns_it(
    auth_client, run, calls, template, gate_passes, by_use, queued
):
    """An ask stored before the stored question gained configured is still the
    same launch: the missing key reads as it did."""
    key = uuid.uuid4()
    first = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template)],
        answers=3,
    )
    assert first.status_code == status.HTTP_201_CREATED, first.data
    ask = SimulateAsk.objects.get(id=first.data["id"])
    for question in ask.questions:
        question.pop("configured")
    SimulateAsk.objects.filter(id=ask.id).update(questions=ask.questions)

    again = _launch(
        auth_client,
        run,
        requested=3,
        launch_key=key,
        questions=[_eval(template)],
        answers=3,
    )

    assert again.status_code == status.HTTP_200_OK, again.data
    assert again.data["id"] == first.data["id"]


def test_a_typed_question_stored_without_the_new_keys_is_the_same_question():
    from simulate.services import ask_engine
    from simulate.services.run_asks import same_question, sent_questions

    sent = {
        "question": "Did the agent confirm the refund?",
        "kinds": ["transcript"],
        "answer_type": "yes_no",
        "labels": [],
    }
    (wanted,) = sent_questions([sent])
    stored = ask_engine.typed_question(
        "q1", sent["question"], kinds=sent["kinds"], answer_type="yes_no"
    ).as_json()
    stored.pop("configured")
    assert same_question(stored, wanted)
    assert not same_question({**stored, "configured": True}, wanted)


# --- which sources a run offers --------------------------------------------------------


@pytest.mark.django_db
def test_a_voice_run_and_a_text_run_are_offered_their_own_sources(run):
    from simulate.models import AgentDefinition
    from simulate.services.run_asks import run_modality

    assert run_modality(run) == "voice"

    run.agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
    assert run_modality(run) == "text"


# --- the launch is held to the number of answers that was shown ------------------------


def _spoken_on(*calls):
    for call in calls:
        _spoken(call)


def _about(single, kind):
    return [_eval(single, {"agent_prompt": kind})]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "typed_too", [False, True], ids=["alone", "with a typed question"]
)
def test_a_launch_of_a_question_priced_by_use_without_the_number_of_answers_is_refused_unspent(
    auth_client, run, calls, single, gate_passes, by_use, queued, typed_too
):
    questions = _about(single, "agent_instructions")
    if typed_too:
        questions = [view.QUESTION, *questions]
    before = _nothing_written()

    response = _launch(auth_client, run, requested=3, questions=questions)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["code"] == "answers_required"
    assert _nothing_written() == before
    queued.assert_not_called()


@pytest.mark.django_db
def test_a_launch_with_the_number_of_answers_that_was_shown_starts(
    auth_client, run, calls, single, gate_passes, by_use, queued
):
    questions = _about(single, "agent_instructions")
    shown = _check(auth_client, run, questions=questions).data["answers"]

    response = _launch(
        auth_client, run, requested=3, answers=shown, questions=questions
    )

    assert shown == 3
    assert response.status_code == status.HTTP_201_CREATED, response.data
    queued.assert_called_once()


@pytest.mark.django_db
def test_a_mapping_that_reads_fewer_calls_than_the_one_checked_is_refused_unspent(
    auth_client, run, calls, single, gate_passes, by_use, queued
):
    _spoken_on(calls[0])
    checked = _check(auth_client, run, questions=_about(single, "agent_instructions"))
    before = _nothing_written()

    # The same number of calls and no estimate to differ: only the answers hold it.
    response = _launch(
        auth_client,
        run,
        requested=3,
        answers=checked.data["answers"],
        questions=_about(single, "transcript"),
    )

    assert checked.data["answers"] == 3
    assert response.status_code == status.HTTP_409_CONFLICT, response.data
    assert response.data["code"] == "answers_changed"
    assert response.data["answers"] == 1
    assert _nothing_written() == before
    queued.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["a call lost its turns", "a call gained turns"])
def test_calls_that_became_readable_or_unreadable_since_the_check_refuse_the_launch(
    auth_client, run, calls, single, gate_passes, by_use, queued, change
):
    from simulate.models.test_execution import CallTranscript

    _spoken_on(calls[0], calls[1])
    questions = _about(single, "transcript")
    checked = _check(auth_client, run, questions=questions)
    if change == "a call lost its turns":
        CallTranscript.objects.filter(call_execution=calls[1]).delete()
    else:
        _spoken(calls[2])
    before = _nothing_written()

    response = _launch(
        auth_client,
        run,
        requested=3,
        answers=checked.data["answers"],
        questions=questions,
    )

    assert checked.data["answers"] == 2
    assert response.status_code == status.HTTP_409_CONFLICT, response.data
    assert response.data["code"] == "answers_changed"
    assert response.data["answers"] == (1 if change == "a call lost its turns" else 3)
    assert _nothing_written() == before
    queued.assert_not_called()


@pytest.mark.django_db
def test_a_launch_of_typed_questions_only_needs_no_number_of_answers(
    auth_client, run, calls, gate_passes, queued
):
    response = _launch(auth_client, run, requested=3)

    assert response.status_code == status.HTTP_201_CREATED, response.data
    queued.assert_called_once()


@pytest.mark.django_db
def test_a_number_of_answers_sent_with_typed_questions_only_is_held_too(
    auth_client, run, calls, gate_passes, queued
):
    wrong = _launch(auth_client, run, requested=3, answers=2)
    right = _launch(auth_client, run, requested=3, answers=3)

    assert wrong.status_code == status.HTTP_409_CONFLICT, wrong.data
    assert wrong.data["code"] == "answers_changed"
    assert right.status_code == status.HTTP_201_CREATED, right.data
    assert SimulateAsk.objects.count() == 1


# --- the agent evaluator's code is not in the build ---------------------------------


@pytest.mark.django_db
def test_without_the_ee_folder_a_configured_eval_is_refused_at_the_check_and_the_launch(
    auth_client, run, calls, template, queued
):
    from django.urls import get_resolver

    questions = [_eval(template)]
    # The URLconf is loaded with the app, not under the missing folder.
    list(get_resolver().url_patterns)
    with (
        patch("simulate.services.ask_selection._credits", return_value=None),
        patch("simulate.services.ask_selection._agent_evals_allowed") as plan,
        patch("simulate.services.ask_selection._usage_check") as usage,
    ):
        before = _nothing_written()
        with view._ee_taken_away():
            checked = _check(auth_client, run, questions=questions)
            launched = _launch(
                auth_client, run, requested=3, answers=3, questions=questions
            )

    for response in (checked, launched):
        assert response.status_code == status.HTTP_409_CONFLICT, response.data
        assert response.data["code"] == "AGENT_EVALUATOR_UNAVAILABLE"
        assert "enterprise folder" in response.data["message"]
    assert _nothing_written() == before
    plan.assert_not_called()
    usage.assert_not_called()
    queued.assert_not_called()


@pytest.mark.django_db
def test_with_the_ee_folder_a_configured_eval_is_checked_and_launched_as_before(
    auth_client, run, calls, template, gate_passes, by_use, queued
):
    questions = [_eval(template)]

    checked = _check(auth_client, run, questions=questions)
    launched = _launch(auth_client, run, requested=3, answers=3, questions=questions)

    assert checked.status_code == status.HTTP_200_OK, checked.data
    assert checked.data["refusal"] is None
    assert launched.status_code == status.HTTP_201_CREATED, launched.data


@pytest.mark.django_db
def test_without_the_ee_folder_a_typed_question_keeps_its_own_refusal(
    auth_client, run, calls, queued
):
    from django.urls import get_resolver

    list(get_resolver().url_patterns)
    with (
        patch("simulate.services.ask_selection._credits", return_value=None),
        patch("simulate.services.ask_selection._check_key"),
        view._ee_taken_away(),
    ):
        checked = _check(auth_client, run)

    assert checked.status_code == status.HTTP_200_OK, checked.data
    assert checked.data["refusal"]["code"] == "JEV_UNAVAILABLE"


# --- a refusal names the question it is about ---------------------------------------


def _envelope_keys():
    from tfc.utils.api_errors import build_error_envelope

    return set(build_error_envelope("x", status_code=400, code="x"))


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("second", "code", "http"),
    [
        (
            lambda template: _eval(template, {"agent_prompt": "agent_instructions"}),
            "mapping_missing_key",
            status.HTTP_400_BAD_REQUEST,
        ),
        (
            lambda template: {**_eval(template), "kinds": ["transcript"]},
            "mapping_kinds_sent",
            status.HTTP_400_BAD_REQUEST,
        ),
        (
            lambda template: _eval(
                template, {**DEFAULT_MAPPING, "agent_prompt": "audio"}
            ),
            "mapping_kind_invalid",
            status.HTTP_400_BAD_REQUEST,
        ),
        (
            lambda template: {**view.QUESTION, "question": "Is {{ it }} fine?"},
            "question_invalid",
            status.HTTP_400_BAD_REQUEST,
        ),
    ],
    ids=["mapping", "kinds beside a mapping", "kind", "typed question"],
)
def test_a_refusal_raised_while_a_question_is_built_names_that_question(
    auth_client, run, calls, template, gate_passes, by_use, queued, second, code, http
):
    """The second question is the one refused, at the check and at the launch, and
    the body says so, whatever kind of question it is. A typed question's body gains
    that one field and no other."""
    questions = [view.QUESTION, second(template)]
    second_is_typed = "configured_eval" not in questions[1]
    before = _nothing_written()

    checked = _check(auth_client, run, questions=questions)
    launched = _launch(auth_client, run, requested=3, questions=questions)

    for response in (checked, launched):
        assert response.status_code == http, response.data
        assert response.data["code"] == code
        assert response.data["question"] == "q2"
        # The refusal's own facts may come with it; the key is one more.
        assert set(response.data) >= _envelope_keys() | {"question"}
        if second_is_typed:
            assert set(response.data) == _envelope_keys() | {"question"}
    assert _nothing_written() == before
    queued.assert_not_called()


@pytest.mark.django_db
def test_an_eval_not_found_or_not_offered_names_its_question(
    auth_client, run, calls, template, organization, gate_passes, by_use
):
    missing = {"configured_eval": {"name": "No such eval"}, "mapping": DEFAULT_MAPPING}

    not_found = _check(auth_client, run, questions=[_eval(template), missing])

    assert not_found.status_code == status.HTTP_404_NOT_FOUND, not_found.data
    assert not_found.data["code"] == "not_found"
    assert not_found.data["question"] == "q2"


@pytest.mark.django_db
def test_a_refusal_of_the_whole_ask_names_no_question(
    auth_client, run, calls, template, gate_passes, by_use
):
    """Only a question's own refusal carries a question key: a launch that is held
    for the number of answers is about the ask."""
    response = _launch(auth_client, run, requested=3, questions=[_eval(template)])

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["code"] == "answers_required"
    assert "question" not in response.data


# --- the field errors of the request, word for word ---------------------------------

TYPED_ONLY = "A configured eval has no typed question fields."


def _field_error(message, *, code="invalid"):
    """The one body a request's field error has: the envelope with the field's
    message once in each of its places and once under ``details``."""
    return {
        "status": False,
        "type": "validation_error",
        "code": code,
        "detail": f"questions: {message}",
        "message": f"questions: {message}",
        "error": f"questions: {message}",
        "result": f"questions: {message}",
        "attr": "questions",
        "details": {"questions": [message]},
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            lambda template: {"configured_eval": {"name": template.name}},
            _field_error("0: mapping: Say what each input of the eval reads."),
        ),
        (
            lambda template: {
                **_eval(template),
                "question": "Is it fine?",
                "answer_type": "yes_no",
                "labels": ["A", "B"],
            },
            _field_error(
                f"0: question: {TYPED_ONLY}; answer_type: {TYPED_ONLY}; "
                f"labels: {TYPED_ONLY}"
            ),
        ),
        (
            lambda template: _eval(
                template, {f"input_{n}": "transcript" for n in range(51)}
            ),
            _field_error("0: mapping: At most 50 inputs."),
        ),
        (
            lambda template: {**view.QUESTION, "kinds": ["transcrip"]},
            _field_error(
                '0: kinds: 0: "transcrip" is not a valid choice.', code="invalid_choice"
            ),
        ),
    ],
    ids=["no mapping", "typed fields beside an eval", "51 inputs", "not a kind"],
)
def test_a_field_the_request_gets_wrong_is_refused_with_this_exact_body(
    auth_client, run, calls, template, gate_passes, by_use, body, expected
):
    for response in (
        _check(auth_client, run, questions=[body(template)]),
        _launch(auth_client, run, requested=3, questions=[body(template)]),
    ):
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == expected
