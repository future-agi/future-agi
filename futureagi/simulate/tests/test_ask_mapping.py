"""A person's mapping for a configured eval: each of its inputs reads one kind.

The engine has one path for a configured eval and it takes a mapping. One function
validates it, for the check and for the launch: the keys are exactly the eval's own,
each value is a kind the step can send. The mapping is stored on the ask's question
(its inputs) and is part of the question's version. What the person sends never
reaches the criteria: only the eval's own keys do.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.models import SimulateEvalResult
from simulate.services import ask_engine
from simulate.services.ask_engine import (
    SENDABLE_KINDS,
    configured_eval,
    proposed_mapping,
    question_version,
    validate_mapping,
)
from simulate.services.ask_selection import LaunchRefused
from simulate.services.call_evidence import Kind
from simulate.tests import test_ask_configured_eval as configured
from simulate.tests import test_ask_engine as typed

pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

# Fixtures of the configured eval's tests, bound here by name so pytest finds them.
agent_definition = typed.agent_definition
agent_version = typed.agent_version
simulator_agent = typed.simulator_agent
scenario = typed.scenario
run = typed.run
calls = typed.calls
selection = typed.selection
gate_passes = typed.gate_passes
queued = typed.queued
_settle_not_queued = typed._settle_not_queued
_grade_on_one_thread = typed._grade_on_one_thread
_launch = typed._launch
_agent_template = configured._agent_template
agent_model = configured.agent_model
_sent_text = configured._sent_text

# Criteria that name every input, so no block naming the rest is added after them and
# the question's text is the same whatever the mapping reads.
NAMES_BOTH = "Compare {{agent_prompt}} with {{tool_calls}}. Answer Yes or No."


def _template(organization, workspace, user):
    return _agent_template(
        organization,
        workspace,
        user,
        criteria=NAMES_BOTH,
        keys=("agent_prompt", "tool_calls"),
    )


# --- the one validator ------------------------------------------------------------


def test_each_input_of_the_eval_must_be_mapped_and_none_other():
    own = ["agent_prompt", "tool_calls"]

    assert validate_mapping(
        own, {"tool_calls": "tool_calls", "agent_prompt": "transcript"}
    ) == (("agent_prompt", Kind.TRANSCRIPT), ("tool_calls", Kind.TOOL_CALLS))

    with pytest.raises(LaunchRefused) as unknown:
        validate_mapping(own, {**dict.fromkeys(own, "transcript"), "extra": "scenario"})
    assert unknown.value.code == "mapping_unknown_key"

    with pytest.raises(LaunchRefused) as missing:
        validate_mapping(own, {"agent_prompt": "transcript"})
    assert missing.value.code == "mapping_missing_key"
    assert "tool_calls" in missing.value.message


def test_an_unknown_key_and_a_missing_key_are_told_apart():
    # One key swapped for another is both; the key sent that is not the eval's
    # is what is refused first.
    with pytest.raises(LaunchRefused) as refused:
        validate_mapping(["a", "b"], {"a": "transcript", "c": "transcript"})
    assert refused.value.code == "mapping_unknown_key"


@pytest.mark.parametrize(
    "value",
    [
        "audio",
        "conversation_tools",
        "conversation",
        "",
        "Transcript",
        None,
        ["transcript"],
        {"kind": "transcript"},
        3,
    ],
)
def test_a_value_that_is_not_a_kind_the_step_can_send_is_refused(value):
    with pytest.raises(LaunchRefused) as refused:
        validate_mapping(["agent_prompt"], {"agent_prompt": value})

    assert refused.value.code == "mapping_kind_invalid"


# The kinds an input cannot read, each with the reason it is left out. Every kind is
# either sendable in a mapping or named here, so a new kind has to be put on one side.
LEFT_OUT = {Kind.AUDIO: "the step sends text only"}


def test_every_kind_is_sendable_in_a_mapping_or_named_as_left_out():
    assert set(Kind) == set(SENDABLE_KINDS) | set(LEFT_OUT)
    assert not set(SENDABLE_KINDS) & set(LEFT_OUT)
    for kind in Kind:
        if kind in LEFT_OUT:
            with pytest.raises(LaunchRefused) as refused:
                validate_mapping(["k"], {"k": kind.value})
            assert refused.value.code == "mapping_kind_invalid"
        else:
            assert validate_mapping(["k"], {"k": kind.value}) == (("k", kind),)


@pytest.mark.parametrize(
    "key", ["{{x}}", "a{% if 1 %}b", "{# c #}", "x}}", "agent_prompt}}"]
)
@pytest.mark.django_db
def test_a_key_holding_template_marks_is_an_unknown_key_and_reaches_no_criteria(
    organization, workspace, user, key
):
    template = _template(organization, workspace, user)

    with pytest.raises(LaunchRefused) as refused:
        configured_eval(
            "c1",
            template,
            modality="voice",
            mapping={
                "agent_prompt": "transcript",
                "tool_calls": "tool_calls",
                key: "scenario",
            },
        )

    assert refused.value.code == "mapping_unknown_key"


@pytest.mark.django_db
def test_only_the_evals_own_keys_name_inputs_in_the_criteria(
    organization, workspace, user
):
    template = _agent_template(
        organization,
        workspace,
        user,
        criteria="Judge it. Answer Yes or No.",
        keys=("agent_prompt", "tool_calls"),
    )

    definition = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "scenario", "tool_calls": "tool_calls"},
    )

    assert definition.inputs == (
        ("agent_prompt", Kind.SCENARIO),
        ("tool_calls", Kind.TOOL_CALLS),
    )
    named = definition.criteria.split(ask_engine.CONFIGURED_BLOCK_HEAD)[1]
    assert "{{agent_prompt}}" in named and "{{tool_calls}}" in named
    assert definition.criteria.count("{{") == 2


# --- the mapping is the one source of the kinds --------------------------------------


@pytest.mark.django_db
def test_a_mapping_that_is_not_the_proposed_one_decides_what_each_input_reads(
    organization, workspace, user
):
    template = _template(organization, workspace, user)
    assert proposed_mapping(template, "voice") == {
        "agent_prompt": Kind.AGENT_INSTRUCTIONS,
        "tool_calls": Kind.TOOL_CALLS,
    }

    proposed = configured_eval("c1", template, modality="voice")
    chosen = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "transcript", "tool_calls": "world_changes"},
    )

    assert proposed.inputs == (
        ("agent_prompt", Kind.AGENT_INSTRUCTIONS),
        ("tool_calls", Kind.TOOL_CALLS),
    )
    assert chosen.inputs == (
        ("agent_prompt", Kind.TRANSCRIPT),
        ("tool_calls", Kind.WORLD_CHANGES),
    )
    assert chosen.kinds == (Kind.TRANSCRIPT, Kind.WORLD_CHANGES)


@pytest.mark.django_db
def test_an_input_the_table_has_no_kind_for_can_be_read_when_the_person_chooses(
    organization, workspace, user
):
    template = _agent_template(
        organization,
        workspace,
        user,
        criteria="Judge {{odd_input}}. Answer Yes or No.",
        keys=("odd_input",),
    )

    # The check proposes nothing for it, so with no mapping it is not offered...
    with pytest.raises(LaunchRefused) as proposed:
        configured_eval("c1", template, modality="voice")
    assert proposed.value.code == "eval_not_offered"
    # ... and with the person's mapping it is.
    definition = configured_eval(
        "c1", template, modality="voice", mapping={"odd_input": "scenario"}
    )
    assert definition.inputs == (("odd_input", Kind.SCENARIO),)


@pytest.mark.django_db
def test_one_eval_with_two_mappings_is_never_one_question(
    organization, workspace, user
):
    template = _template(organization, workspace, user)
    first = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "transcript", "tool_calls": "tool_calls"},
    )
    second = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "scenario", "tool_calls": "tool_calls"},
    )

    # The same criteria and the same keys: only the mapping differs.
    assert first.criteria == second.criteria
    assert first.as_json() != second.as_json()
    assert question_version(first, str(template.id), 1) != question_version(
        second, str(template.id), 1
    )
    # A mapping given in another order is the same question.
    reordered = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"tool_calls": "tool_calls", "agent_prompt": "transcript"},
    )
    assert question_version(reordered, str(template.id), 1) == question_version(
        first, str(template.id), 1
    )


@pytest.mark.django_db
def test_a_launch_stores_the_mapping_on_the_question_and_its_version(
    organization, workspace, user, selection, gate_passes, queued
):
    template = _template(organization, workspace, user)
    first = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions", "tool_calls": "scenario"},
    )
    second = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "scenario", "tool_calls": "agent_instructions"},
    )

    # A mapping that is not the table's proposal is not "changed" at the launch.
    ask_one = _launch(selection, organization, workspace, user, first)
    ask_two = _launch(selection, organization, workspace, user, second)

    stored_one, stored_two = ask_one.questions[0], ask_two.questions[0]
    assert stored_one["inputs"] == [
        ["agent_prompt", "agent_instructions"],
        ["tool_calls", "scenario"],
    ]
    assert stored_two["inputs"] == [
        ["agent_prompt", "scenario"],
        ["tool_calls", "agent_instructions"],
    ]
    assert stored_one["version"] != stored_two["version"]
    row = SimulateEvalResult.objects.filter(ask=ask_two).first()
    assert row is not None and row.question_definition["inputs"] == stored_two["inputs"]


@pytest.mark.django_db
def test_a_launch_refuses_a_mapping_the_eval_can_no_longer_take(
    settings, organization, workspace, user, selection, gate_passes, queued
):
    # Switch off: the row decides. Switch on: test_ask_version_switch.py.
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 0
    template = _template(organization, workspace, user)
    definition = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions", "tool_calls": "scenario"},
    )
    # The eval gained an input after the person chose.
    template.config = {
        **template.config,
        "required_keys": ["agent_prompt", "tool_calls", "scenario"],
    }
    template.save(update_fields=["config"])

    with pytest.raises(LaunchRefused) as refused:
        _launch(selection, organization, workspace, user, definition)

    assert refused.value.code == "question_changed"
    assert not SimulateEvalResult.objects.filter(organization=organization).exists()
    queued.assert_not_called()


NOT_OFFERED = {
    "not an agent evaluator": {"eval_type_id": "CustomPromptEvaluator"},
    "a pass/fail answer": {"output": "Pass/Fail"},
    "a decision model": {"model": "jev-latest"},
    "criteria that read context": {
        "criteria": "Judge {{agent_prompt}} on {{call.id}}. Answer Yes or No."
    },
    "no choices": {"choice_scores": {}},
}


@pytest.mark.parametrize("reason", NOT_OFFERED)
@pytest.mark.django_db
def test_every_other_reason_an_eval_is_not_offered_still_refuses_with_a_mapping(
    organization, workspace, user, reason
):
    # The criteria name the input, so the reason under test is the only one.
    options = {
        "criteria": "Judge {{agent_prompt}}. Answer Yes or No.",
        **NOT_OFFERED[reason],
    }
    template = _agent_template(organization, workspace, user, **options)

    with pytest.raises(LaunchRefused) as refused:
        configured_eval(
            "c1", template, modality="voice", mapping={"agent_prompt": "transcript"}
        )

    assert refused.value.code == "eval_not_offered"


@pytest.mark.django_db
def test_an_eval_that_names_every_input_in_its_criteria_is_offered_with_a_mapping(
    organization, workspace, user
):
    template = _agent_template(
        organization,
        workspace,
        user,
        criteria="Judge {{agent_prompt}}. Answer Yes or No.",
    )

    definition = configured_eval(
        "c1", template, modality="voice", mapping={"agent_prompt": "transcript"}
    )

    assert definition.inputs == (("agent_prompt", Kind.TRANSCRIPT),)


# --- the agent evaluator's code is in the build -------------------------------------


@pytest.mark.django_db
def test_the_gate_asks_for_the_agent_evaluators_code_before_anything_else(
    organization, workspace, user
):
    from unittest.mock import patch

    from simulate.services.ask_selection import launch_gate

    template = _template(organization, workspace, user)
    configured_question = configured_eval(
        "c1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions", "tool_calls": "scenario"},
    ).as_question()

    with (
        patch("simulate.ee_boundary.agent_evaluator_present", return_value=False),
        patch("simulate.services.ask_selection._agent_evals_allowed") as plan,
        patch("simulate.services.ask_selection._usage_check") as usage,
        pytest.raises(LaunchRefused) as refused,
    ):
        # No answers either: the code is asked before the ask is found empty.
        launch_gate(
            organization=organization,
            workspace_id=workspace.id,
            questions=[configured_question],
            answers=0,
        )

    assert refused.value.code == "AGENT_EVALUATOR_UNAVAILABLE"
    assert "enterprise folder" in refused.value.message
    plan.assert_not_called()
    usage.assert_not_called()


@pytest.mark.django_db
def test_a_typed_question_does_not_ask_for_the_agent_evaluators_code(
    organization, workspace, gate_passes
):
    from unittest.mock import patch

    from simulate.services.ask_selection import launch_gate

    with patch(
        "simulate.ee_boundary.agent_evaluator_present", return_value=False
    ) as present:
        launch_gate(
            organization=organization,
            workspace_id=workspace.id,
            questions=[typed._question().as_question()],
            answers=2,
        )

    present.assert_not_called()


# --- the kinds read from a hosted run's own records are graded like the others -------

MARKER = "REFUND-LIMIT-MARKER-250"
READ_FROM_THE_RUN = {
    Kind.WORLD_STATE_START: {
        "schema": "futureagi.world-state.v1",
        "tables": {"orders": [{"id": 1, "note": MARKER}]},
    },
    Kind.CHECK_RESULTS: [{"check": "refund_limit", "passed": False, "why": MARKER}],
    Kind.AGENT_TRACES: "span: lookup_order -> refund(250) " + MARKER,
}


def _present(kind, content):
    from simulate.services.call_evidence import Evidence, State
    from simulate.services.canonical_json import canonical_digest

    return Evidence(
        kind=kind,
        state=State.PRESENT,
        source="test",
        content=content,
        digest=canonical_digest(content),
    )


def _reading(kind, content):
    """The reader's answer for the one kind an input is mapped to."""

    def read(call, kinds, **_scope):
        return {one: _present(one, content) for one in kinds}

    from contextlib import ExitStack

    stack = ExitStack()
    for module in ("ask_engine", "ask_selection"):
        stack.enter_context(
            patch(f"simulate.services.{module}.read_call_evidence", side_effect=read)
        )
    return stack


@pytest.mark.django_db
@pytest.mark.parametrize("kind", list(READ_FROM_THE_RUN), ids=lambda kind: kind.value)
def test_a_kind_read_from_the_runs_own_records_is_sent_as_text_to_the_evaluator(
    organization, workspace, user, selection, gate_passes, queued, agent_model, kind
):
    template = _agent_template(organization, workspace, user)
    with _reading(kind, READ_FROM_THE_RUN[kind]):
        ask = _launch(
            selection,
            organization,
            workspace,
            user,
            configured_eval(
                "c1", template, modality="voice", mapping={"agent_prompt": kind}
            ),
        )
        assert ask.questions[0]["inputs"] == [["agent_prompt", kind.value]]
        ask_engine.grade_row(str(typed._rows(ask)[0].id))

    row = typed._rows(ask)[0]
    assert row.state == SimulateEvalResult.State.ANSWERED, row.reason
    assert MARKER in _sent_text(agent_model)


def _the_runs_own_record(kind, calls):
    """Each call's own record of ``kind``, read by the real evidence reader: only
    the stores it reads from (the environment's seed files, the trace store) are
    stood in for, as the reader's own tests do."""
    import json
    import uuid
    from contextlib import ExitStack
    from dataclasses import replace

    from simulate.services import call_evidence as reader
    from simulate.services.run_traces_v3 import RunTrace
    from simulate.tests.test_call_evidence import HOSTED

    stack = ExitStack()
    if kind == Kind.CHECK_RESULTS:
        for call in calls:
            call.eval_outputs = {
                "refund_limit": {
                    "status": "completed",
                    "output": "Failed",
                    "why": MARKER,
                }
            }
            call.save(update_fields=["eval_outputs"])
    elif kind == Kind.WORLD_STATE_START:
        trial = {
            "recorded": True,
            "start": {
                "state": "seeded",
                "against": "sealed_seed",
                "tables": ["orders"],
            },
        }
        for call in calls:
            call.call_metadata = {
                **(call.call_metadata or {}),
                "harness_trial_state": trial,
            }
            call.save(update_fields=["call_metadata"])
        seed = {
            "store.json": json.dumps(
                {"rows": {"orders": [{"id": 1, "note": MARKER}]}}
            ).encode()
        }
        stack.enter_context(
            patch.object(
                reader,
                "hosted_trial",
                return_value=replace(HOSTED, environment_version_id=uuid.uuid4()),
            )
        )
        stack.enter_context(
            patch.object(reader, "_environment_files", return_value=seed)
        )
    elif kind == Kind.AGENT_TRACES:

        def traces(source, *, call_execution_id, since=None):
            return [
                RunTrace(
                    trace_id=f"t-{call_execution_id}",
                    name=f"lookup_order {MARKER}",
                    start_time=None,
                    status="OK",
                    latency_ms=12,
                    call_execution_id=call_execution_id,
                )
            ]

        stack.enter_context(
            patch.object(reader, "run_traces_source", return_value=object())
        )
        stack.enter_context(patch.object(reader, "read_run_traces", side_effect=traces))
    return stack


@pytest.mark.django_db
@pytest.mark.parametrize("kind", list(READ_FROM_THE_RUN), ids=lambda kind: kind.value)
def test_a_kind_read_by_the_real_reader_from_the_runs_own_records_reaches_the_evaluator(
    organization,
    workspace,
    user,
    calls,
    selection,
    gate_passes,
    queued,
    agent_model,
    kind,
):
    template = _agent_template(organization, workspace, user)
    with _the_runs_own_record(kind, calls):
        ask = _launch(
            selection,
            organization,
            workspace,
            user,
            configured_eval(
                "c1", template, modality="voice", mapping={"agent_prompt": kind}
            ),
        )
        ask_engine.grade_row(str(typed._rows(ask)[0].id))

    row = typed._rows(ask)[0]
    assert row.state == SimulateEvalResult.State.ANSWERED, row.reason
    assert MARKER in _sent_text(agent_model)


@pytest.mark.django_db
@pytest.mark.parametrize("kind", list(READ_FROM_THE_RUN), ids=lambda kind: kind.value)
def test_a_kind_read_from_the_runs_own_records_is_size_checked_before_it_is_sent(
    organization, workspace, user, selection, gate_passes, queued, agent_model, kind
):
    template = _agent_template(organization, workspace, user)
    with _reading(kind, "x" * 200_001):
        ask = _launch(
            selection,
            organization,
            workspace,
            user,
            configured_eval(
                "c1", template, modality="voice", mapping={"agent_prompt": kind}
            ),
        )
        ask_engine.grade_row(str(typed._rows(ask)[0].id))

    row = typed._rows(ask)[0]
    assert (row.state, row.cause) == (
        SimulateEvalResult.State.UNMEASURED,
        "too_large",
    )
    assert agent_model.requests == []
