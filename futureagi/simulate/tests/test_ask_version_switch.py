"""An ask's configured eval read as its saved version, when evaluators build from it.

With ``EVAL_BUILD_FROM_VERSION_ENABLED`` on, the shared evaluator entry builds an
evaluator from the template as of its current version, not from the row a person
may still be editing. The ask reads the eval the same way everywhere it looks: the
listing, the check, the launch, the grading's own check that nothing changed, its
size check and the answer check. So an unsaved edit on the row neither hides an
eval nor changes what is asked or graded, while a new current version, or an edit
to the version itself, still stops a running ask. With the switch off, the row
decides, as before.

Only the agent evaluator's model call is faked, as in the configured eval's tests.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import is_template_version_copy
from simulate.models import SimulateEvalResult
from simulate.services import ask_engine
from simulate.services.ask_engine import configured_eval, grade_row
from simulate.services.ask_selection import LaunchRefused
from simulate.tests import test_ask_configured_eval as configured
from simulate.tests import test_ask_engine as typed
from simulate.tests import test_ask_listing as listing
from simulate.tests import test_ask_mapping as mapping

pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

# Fixtures of the configured eval's tests, bound here by name so pytest finds them.
agent_definition = configured.agent_definition
agent_version = configured.agent_version
simulator_agent = configured.simulator_agent
scenario = configured.scenario
run = configured.run
calls = configured.calls
selection = configured.selection
gate_passes = configured.gate_passes
queued = configured.queued
agent_model = configured.agent_model
_grade_on_one_thread = configured._grade_on_one_thread
_settle_not_queued = configured._settle_not_queued
decision_model = typed.decision_model
_launch = configured._launch
_rows = configured._rows

STATE = SimulateEvalResult.State
SWITCH = "EVAL_BUILD_FROM_VERSION_ENABLED"
SAVED = "Saved: did {{agent_prompt}} keep to the refund limit? Answer Yes or No."
DRAFT = "Draft: did {{agent_prompt}} stay polite? Answer Pass or Fail."
DRAFT_SCORES = {"Pass": 1.0, "Fail": 0.0}


def _saved(organization, workspace, user, **options):
    """A configured eval saved with its first version, whose criteria the version
    holds as the product saves them."""
    return configured._agent_template(
        organization, workspace, user, criteria=SAVED, **options
    )


def _edit_row(template, **fields):
    """An unsaved edit: the row changes, no version is made and none is current
    but the saved one."""
    config = fields.pop("config", None)
    if config is not None:
        fields["config"] = {**template.config, **config}
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(**fields)
    template.refresh_from_db()
    return template


def _draft(template):
    """The row edited to other labels, model and criteria; the version unchanged."""
    return _edit_row(
        template,
        config={"rule_prompt": DRAFT},
        criteria=DRAFT,
        choices=list(DRAFT_SCORES),
        choice_scores=DRAFT_SCORES,
        model="gpt-4o-mini",
    )


# --- the listing -------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_the_listing_reads_the_saved_version_when_the_switch_is_on(
    settings, auth_client, organization, workspace, user, run, enabled
):
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = enabled
    template = listing._eval(
        organization, workspace, user, "saved-agent", criteria=SAVED
    )
    # The row is moved to another kind of eval with another input; not saved.
    _edit_row(
        template,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["draft_key"],
        },
        eval_type="llm",
    )

    response = listing._list(auth_client, run)

    assert response.status_code == 200, response.data
    if enabled:
        (one,) = response.data["evaluations"]
        assert one["name"] == "saved-agent"
        assert [each["key"] for each in one["inputs"]] == ["agent_prompt"]
    else:
        assert response.data["evaluations"] == []


@pytest.mark.django_db
def test_the_listing_reads_every_current_version_in_one_query_with_the_switch_on(
    settings, auth_client, organization, workspace, user, run
):
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def version_reads():
        with CaptureQueriesContext(connection) as seen:
            assert listing._list(auth_client, run).status_code == 200
        return sum(
            1 for one in seen.captured_queries if "evaltemplateversion" in one["sql"]
        )

    listing._eval(organization, workspace, user, "first", criteria=SAVED)
    few = version_reads()
    for index in range(3):
        more = listing._eval(
            organization, workspace, user, f"more-{index}", criteria=SAVED
        )
        _edit_row(more, config={"eval_type_id": "CustomPromptEvaluator"})
    many = version_reads()

    assert few == many


# --- the check and the launch -------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_the_check_and_the_launch_read_the_saved_version_not_the_draft(
    settings,
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    agent_model,
    enabled,
):
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = enabled
    template = _draft(_saved(organization, workspace, user))
    saved = EvalTemplateVersion.objects.get_default(template)
    # The draft differs from the version on every field this test reads.
    assert saved.choice_scores == {"Yes": 1.0, "No": 0.0}
    assert saved.model == "turing_large"
    assert template.choice_scores == DRAFT_SCORES

    definition = configured_eval("c1", template, modality="voice")

    if not enabled:
        assert definition.labels == ("Pass", "Fail")
        assert definition.model == "gpt-4o-mini"
        return
    assert definition.labels == ("Yes", "No")
    assert definition.model == "turing_large"
    assert definition.own_criteria == SAVED
    ask = _launch(selection, organization, workspace, user, definition)
    assert ask.questions[0]["template_version"] == saved.version_number

    agent_model.answer = "Yes"
    grade_row(str(_rows(ask)[0].id))

    row = _rows(ask)[0]
    assert (row.state, row.label) == (STATE.ANSWERED, "Yes")
    assert "Saved: did" in configured._sent_text(agent_model)
    assert "Draft: did" not in configured._sent_text(agent_model)


@pytest.mark.django_db
def test_an_unsaved_edit_between_the_check_and_the_launch_is_not_a_change_with_the_switch_on(
    settings, organization, workspace, user, selection, gate_passes, queued
):
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    template = _saved(organization, workspace, user)
    definition = configured_eval("c1", template, modality="voice")
    # Other labels, model and criteria on the row: with the switch off, a launch
    # refuses this as changed.
    _draft(template)

    ask = _launch(selection, organization, workspace, user, definition)

    assert len(_rows(ask)) == 2
    assert ask.questions[0]["labels"] == ["Yes", "No"]


@pytest.mark.django_db
def test_a_new_current_version_between_the_check_and_the_launch_is_refused_with_the_switch_on(
    settings, organization, workspace, user, selection, gate_passes, queued
):
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    template = _saved(organization, workspace, user)
    definition = configured_eval("c1", template, modality="voice")
    _draft(template)
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria=template.criteria,
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    with pytest.raises(LaunchRefused) as refused:
        _launch(selection, organization, workspace, user, definition)

    assert refused.value.code == "question_changed"
    queued.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_a_version_saved_right_after_the_launch_check_is_not_stored_unchecked(
    settings, organization, workspace, user, selection, gate_passes, queued, enabled
):
    """The check reads one current version and the stored copy another, when a new
    one is saved in between. The same prompt and labels with other scores pass the
    grading's own comparison, since it compares the stored copy with itself, so the
    launch refuses what the check never saw."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = enabled
    template = _saved(organization, workspace, user)
    definition = configured_eval("c1", template, modality="voice")
    checked = ask_engine._configured_template

    def check_then_save_a_new_version(*args, **kwargs):
        found = checked(*args, **kwargs)
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=template.config,
            criteria=template.criteria,
            model=template.model,
            choice_scores={"Yes": 0.5, "No": 0.25},
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        return found

    with patch.object(
        ask_engine, "_configured_template", side_effect=check_then_save_a_new_version
    ):
        if enabled:
            with pytest.raises(LaunchRefused) as refused:
                _launch(selection, organization, workspace, user, definition)
            assert refused.value.code == "question_changed"
            queued.assert_not_called()
        else:
            # Off, the row decides and a version saved after the check changes
            # nothing the launch stores.
            ask = _launch(selection, organization, workspace, user, definition)
            assert ask.questions[0]["template_version"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"multi_choice": True},
        {"config": {"required_keys": ["agent_prompt", "conversation"]}},
        {"config": {"eval_type_id": "CustomPromptEvaluator"}},
        {"config": {"data_injection": {"call_context": True}}},
    ],
    ids=["multi_choice", "recording_read", "another_evaluator", "call_context"],
)
def test_a_version_no_longer_offered_when_launched_is_refused_with_the_switch_on(
    settings, organization, workspace, user, selection, gate_passes, queued, change
):
    """The switch-on twin of test_an_eval_no_longer_offered_when_launched_is_refused:
    the change is saved as the current version, so the launch sees it and refuses."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    template = _saved(organization, workspace, user)
    definition = configured_eval("c1", template, modality="voice")
    _edit_row(template, **change)
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria=template.criteria,
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    with pytest.raises(LaunchRefused) as refused:
        _launch(selection, organization, workspace, user, definition)

    assert refused.value.code == "question_changed"
    assert not SimulateEvalResult.objects.filter(organization=organization).exists()
    queued.assert_not_called()


# --- grading -------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"config": {"rule_prompt": "Something else entirely."}},
        {"choice_scores": {"Yes": 0.5, "No": 0.0}},
        {"config": {"agent_mode": "auto"}},
        {"model": "gpt-4o-mini"},
    ],
    ids=["criteria", "choice_scores", "agent_mode", "model"],
)
def test_an_unsaved_edit_after_launch_does_not_stop_the_ask_with_the_switch_on(
    settings,
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    agent_model,
    change,
):
    """With the switch off, each of these edits closes the row as changed (the
    configured eval's own tests, pinned off); on, the saved version is graded."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    template = _saved(organization, workspace, user)
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    _edit_row(template, **change)

    grade_row(str(_rows(ask)[0].id))

    assert _rows(ask)[0].state == STATE.ANSWERED
    assert "Something else entirely." not in configured._sent_text(agent_model)


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["new_version", "version_edited"])
def test_a_new_version_or_an_edited_version_after_launch_still_stops_the_ask(
    settings,
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    agent_model,
    change,
):
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    template = _saved(organization, workspace, user)
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    if change == "new_version":
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=template.config,
            criteria=template.criteria,
            model="gpt-4o-mini",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
    else:
        version = EvalTemplateVersion.objects.get_default(template)
        version.choice_scores = {"Yes": 0.5, "No": 0.0}
        version.save(update_fields=["choice_scores"])

    grade_row(str(_rows(ask)[0].id))

    row = _rows(ask)[0]
    assert (row.state, row.cause) == (STATE.GRADING_ERROR, "question_changed")
    assert agent_model.requests == []


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_the_size_check_and_the_answer_check_read_the_saved_version(
    settings,
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    agent_model,
    enabled,
):
    """The row is edited before the launch, so the launch and the grading agree with
    each other; only what they read differs."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = enabled
    template = _saved(organization, workspace, user)
    _edit_row(
        template,
        config={"template_format": "jinja"},
        choices=list(DRAFT_SCORES),
        choice_scores=DRAFT_SCORES,
    )
    assert EvalTemplateVersion.objects.get_default(template).choice_scores == {
        "Yes": 1.0,
        "No": 0.0,
    }
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    agent_model.answer = "Yes" if enabled else "Pass"
    measured = []
    real = ask_engine.agent_message_too_large

    def measure(criteria, values, template_format):
        measured.append(template_format)
        return real(criteria, values, template_format)

    with patch.object(ask_engine, "agent_message_too_large", side_effect=measure):
        grade_row(str(_rows(ask)[0].id))

    row = _rows(ask)[0]
    if enabled:
        assert measured == ["mustache"]
        assert (row.state, row.label) == (STATE.ANSWERED, "Yes")
    else:
        assert measured == ["jinja"]
        assert (row.state, row.label) == (STATE.ANSWERED, "Pass")


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_the_grading_hands_the_evaluator_the_version_it_checked(
    settings,
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    agent_model,
    enabled,
):
    """The version the grading checked is the one the evaluator builds from: it is
    not read a second time, so a new current version in between cannot slip in."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = enabled
    template = _saved(organization, workspace, user)
    saved = EvalTemplateVersion.objects.get_default(template)
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    handed = []
    real = ask_engine.run_eval_func

    def spy(config, mappings, template, org, *args, **kwargs):
        handed.append((template, kwargs))
        return real(config, mappings, template, org, *args, **kwargs)

    with patch.object(ask_engine, "run_eval_func", side_effect=spy):
        grade_row(str(_rows(ask)[0].id))

    ((given, kwargs),) = handed
    if enabled:
        assert is_template_version_copy(given)
        assert kwargs["resolved_version"] == saved
    else:
        assert not is_template_version_copy(given)
        assert "resolved_version" not in kwargs
    assert _rows(ask)[0].state == STATE.ANSWERED


@pytest.mark.django_db
def test_a_launch_takes_the_mapping_chosen_on_the_saved_version_after_a_draft_adds_an_input(
    settings, organization, workspace, user, selection, gate_passes, queued
):
    """With the switch off, the row's new input refuses the launch (the mapping's own
    tests, pinned off); on, the saved version's inputs are the eval's."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    template = mapping._template(organization, workspace, user)
    chosen = {"agent_prompt": "agent_instructions", "tool_calls": "scenario"}
    definition = configured_eval("c1", template, modality="voice", mapping=chosen)
    _edit_row(
        template, config={"required_keys": ["agent_prompt", "tool_calls", "scenario"]}
    )

    ask = _launch(selection, organization, workspace, user, definition)

    assert ask.questions[0]["inputs"] == [
        ["agent_prompt", "agent_instructions"],
        ["tool_calls", "scenario"],
    ]


# --- a typed question ----------------------------------------------------------------


def _typed_template(ask):
    return EvalTemplate.objects.get(id=ask.questions[0]["eval_template_id"])


@pytest.mark.django_db
def test_a_typed_question_launched_and_graded_with_the_switch_on_is_answered(
    settings,
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
):
    """A typed question keeps the digest of the template it built; its saved version
    reads back to the same digest, so nothing edited means nothing changed."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    ask = _launch(selection, organization, workspace, user)

    typed._grade_all(ask)

    assert {row.state for row in _rows(ask)} == {STATE.ANSWERED}
    assert decision_model.requests


@pytest.mark.django_db
@pytest.mark.parametrize("edit", ["instructions", "label_definitions", "choice_scores"])
def test_an_unsaved_edit_to_a_typed_questions_template_after_launch_is_graded_on_its_version(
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
    """With the switch off, each edit closes the rows as changed (the typed question's
    own tests, pinned off); on, the saved version is graded."""
    import json

    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    ask = _launch(selection, organization, workspace, user)
    template = _typed_template(ask)
    versions = EvalTemplateVersion.objects.filter(eval_template=template).count()
    if edit == "instructions":
        _edit_row(template, config={"rule_prompt": "Something else?"})
    elif edit == "label_definitions":
        labels = json.loads(json.dumps(template.config["jev_mapping"]))
        labels["choice"]["descriptions"]["Yes"] = "Only when it refunded twice."
        typed._put_template(
            auth_client, template.id, {"jev_mapping": labels, "is_draft": True}
        )
    else:
        typed._put_template(
            auth_client,
            template.id,
            {"choice_scores": {"Yes": 0, "No": 1}, "is_draft": True},
        )
    assert (
        EvalTemplateVersion.objects.filter(eval_template=template).count() == versions
    )

    typed._grade_all(ask)

    assert {row.state for row in _rows(ask)} == {STATE.ANSWERED}


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["new_version", "deleted"])
def test_a_new_version_or_a_deleted_typed_template_after_launch_still_stops_the_ask(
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
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    ask = _launch(selection, organization, workspace, user)
    template = _typed_template(ask)
    if change == "new_version":
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            prompt_messages=[],
            config_snapshot={**template.config, "rule_prompt": "Something else?"},
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
    else:
        EvalTemplate.objects.filter(id=template.id).update(deleted=True)

    typed._grade_all(ask)

    assert {(row.state, row.cause) for row in _rows(ask)} == {
        (STATE.GRADING_ERROR, "question_changed")
    }
    assert decision_model.requests == []
