"""An ask's inputs are read as text.

The ask measured the text it sends, so the shared evaluator must send that text and
nothing else: no value of a configured eval is taken for a picture, a recording or
a file, or sent as one. Only the ask asks for it; every other caller of the
shared evaluator keeps what it had (the caller table below has one test for each).
Only the agent evaluator's model call is faked, so the shared evaluator's entry, its
media detection and its rendering are the real ones.
"""

from __future__ import annotations

import inspect
import pathlib
from unittest.mock import MagicMock, patch

import pytest

import model_hub.views.utils.evals as evals_module
from agentic_eval.core.llm.judge_text_sanitizer import hide_link_credentials
from model_hub.views.eval_runner import EvaluationRunner
from simulate.models import SimulateEvalResult
from simulate.models.test_execution import CallTranscript
from simulate.services.ask_engine import configured_eval, grade_row
from simulate.tests import test_ask_configured_eval as configured
from simulate.tests import test_ask_engine as typed

pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

# Fixtures and helpers shared with the other ask tests, bound here by name.
_launch = typed._launch
_rows = typed._rows
_grade_on_one_thread = typed._grade_on_one_thread
agent_definition = typed.agent_definition
agent_version = typed.agent_version
simulator_agent = typed.simulator_agent
scenario = typed.scenario
run = typed.run
calls = typed.calls
selection = typed.selection
decision_model = typed.decision_model
gate_passes = typed.gate_passes
queued = typed.queued
_settle_not_queued = typed._settle_not_queued
agent_model = configured.agent_model
_agent_template = configured._agent_template
_sent_text = configured._sent_text
OWN_CRITERIA = configured.OWN_CRITERIA

STATE = SimulateEvalResult.State

PICTURE = "https://cdn.example.com/refund-flow.png?sig=abc123"

# One value for each way the evaluator used to take text for media.
PROMPTS = {
    "a picture address with a query string": (
        "Refund at most 100. The flow is drawn at " + PICTURE + " for reference."
    ),
    "a value that is only a web address": "https://docs.example.com/refund-policy",
    "a value that is only a picture address": PICTURE,
    "a value that starts as a list": (
        '["https://cdn.example.com/a.png", "https://cdn.example.com/b.png"]'
    ),
}
TRANSCRIPT_ENDING_IN_A_PICTURE = (
    "Here is the refund flow https://cdn.example.com/end-of-call.png"
)


def _agent_instructions(agent_version, text):
    agent_version.configuration_snapshot = {
        **agent_version.configuration_snapshot,
        "description": text,
    }
    agent_version.save(update_fields=["configuration_snapshot"])


def _transcribe(calls, last_line):
    for call in calls:
        for at, role, content in ((0, "user", "hi"), (1000, "assistant", last_line)):
            CallTranscript.objects.create(
                call_execution=call,
                speaker_role=role,
                content=content,
                start_time_ms=at,
                end_time_ms=at + 500,
            )


@pytest.fixture
def detection():
    """Every place the evaluator could take a value for media, watched."""
    from ee.evals.llm.agent_evaluator import evaluator as module
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    real_detect = AgentEvaluator.detect_eval_media
    real_blocks = module._build_openai_media_blocks
    detect = MagicMock(side_effect=real_detect)
    blocks = MagicMock(side_effect=real_blocks)
    type_check = MagicMock(return_value={})
    runner_type_check = MagicMock(return_value="text")
    with (
        patch.object(AgentEvaluator, "detect_eval_media", detect),
        patch.object(module, "_build_openai_media_blocks", blocks),
        patch("agentic_eval.core.utils.functions.detect_input_type", type_check),
        patch("model_hub.views.eval_runner.detect_input_type", runner_type_check),
        # The usage meter classifies every value too, in the enterprise usage
        # code; it is watched on its own below.
        patch(
            "ee.usage.utils.usage_entries.check_audio_in_mappings",
            return_value=(False, 0.0),
        ),
    ):
        yield MagicMock(
            detect=detect,
            blocks=blocks,
            type_check=type_check,
            runner_type_check=runner_type_check,
        )


def _ask_on_one_row(selection, organization, workspace, user, template):
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    return ask, _rows(ask)[0]


def _nothing_looked_for_media(detection):
    detection.detect.assert_not_called()
    detection.blocks.assert_not_called()
    detection.type_check.assert_not_called()
    detection.runner_type_check.assert_not_called()


# --- the four prompts that failed before: an ask's inputs are read as text ----------


@pytest.mark.django_db
@pytest.mark.parametrize("prompt", list(PROMPTS), ids=list(PROMPTS))
def test_an_asks_inputs_are_read_as_text_when_the_instructions_look_like_media(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
    detection,
    prompt,
):
    """The value reaches the model as words, without the signature in a link, and the
    row is answered; the evaluator did not look for media in it."""
    text = PROMPTS[prompt]
    _agent_instructions(agent_version, text)
    template = _agent_template(organization, workspace, user)
    _ask, row = _ask_on_one_row(selection, organization, workspace, user, template)

    grade_row(str(row.id))

    row = _rows(_ask)[0]
    assert row.state == STATE.ANSWERED, row.reason
    assert len(agent_model.requests) == 1
    sent = _sent_text(agent_model)
    for part in text.split():
        assert hide_link_credentials(part.strip('[",]')) in sent
    _nothing_looked_for_media(detection)


@pytest.mark.django_db
def test_an_asks_transcript_ending_in_a_picture_address_is_read_as_text(
    organization,
    workspace,
    user,
    selection,
    calls,
    gate_passes,
    queued,
    agent_model,
    detection,
):
    _transcribe(calls, TRANSCRIPT_ENDING_IN_A_PICTURE)
    template = _agent_template(
        organization,
        workspace,
        user,
        criteria=OWN_CRITERIA + " Read {{transcript}}.",
        keys=("transcript",),
    )
    ask, row = _ask_on_one_row(selection, organization, workspace, user, template)

    grade_row(str(row.id))

    row = _rows(ask)[0]
    assert row.state == STATE.ANSWERED, row.reason
    assert "https://cdn.example.com/end-of-call.png" in _sent_text(agent_model)
    _nothing_looked_for_media(detection)


@pytest.mark.django_db
def test_an_ask_never_reaches_the_runners_type_detection(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
    detection,
):
    """The shared entry maps the fields through the runner; none of it looks at the
    values' type. (The two watched functions are the only ones that do.)"""
    _agent_instructions(agent_version, PROMPTS["a value that is only a web address"])
    template = _agent_template(organization, workspace, user)
    ask, row = _ask_on_one_row(selection, organization, workspace, user, template)
    real = EvaluationRunner.map_fields
    mapped = []

    def watched(self, *args, **kwargs):
        mapped.append(args)
        return real(self, *args, **kwargs)

    with patch.object(EvaluationRunner, "map_fields", watched):
        grade_row(str(row.id))

    assert _rows(ask)[0].state == STATE.ANSWERED
    assert mapped
    detection.type_check.assert_not_called()
    detection.runner_type_check.assert_not_called()


ADDRESS_HOST = "203.0.113.7"
ADDRESS_VALUES = {
    "a web address": f"http://{ADDRESS_HOST}/refund-policy",
    "an audio address": f"http://{ADDRESS_HOST}/refund-call.mp3",
}


@pytest.fixture
def connections(monkeypatch):
    """Every name looked up and every address connected to, by any client of the
    Python socket layer, plus every audio container opened by the meter."""
    import socket

    seen = []
    real_lookup = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def lookup(host, *args, **kwargs):
        seen.append(("lookup", str(host)))
        return real_lookup(host, *args, **kwargs)

    def connect(self, address, *args):
        seen.append(("connect", str(address)))
        return real_connect(self, address, *args)

    def connect_ex(self, address, *args):
        seen.append(("connect", str(address)))
        return real_connect_ex(self, address, *args)

    def opened(source, *args, **kwargs):
        seen.append(("open", str(source)))
        raise OSError("not opened in this test")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr("ee.usage.utils.usage_entries.av.open", opened)
    return seen


def _reaching(seen):
    return [entry for entry in seen if ADDRESS_HOST in entry[1]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value", list(ADDRESS_VALUES.values()), ids=list(ADDRESS_VALUES)
)
def test_no_connection_is_opened_for_a_configured_asks_input_value(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
    connections,
    value,
):
    """A whole grading through the shared entry and the usage meter."""
    _agent_instructions(agent_version, value)
    template = _agent_template(organization, workspace, user)
    ask, row = _ask_on_one_row(selection, organization, workspace, user, template)

    grade_row(str(row.id))

    assert _rows(ask)[0].state == STATE.ANSWERED
    assert value in _sent_text(agent_model)
    assert _reaching(connections) == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value", list(ADDRESS_VALUES.values()), ids=list(ADDRESS_VALUES)
)
def test_no_connection_is_opened_for_a_typed_asks_input_value(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    connections,
    value,
):
    _agent_instructions(agent_version, value)
    with _decision_model():
        ask = _launch(selection, organization, workspace, user)
        grade_row(str(_rows(ask)[0].id))

    # The decision model's own evaluator may refuse an audio address; the meter
    # has opened nothing either way.
    assert _rows(ask)[0].state != STATE.PENDING
    assert _reaching(connections) == []


@pytest.mark.django_db
def test_an_asks_input_values_are_metered_as_text(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
):
    _agent_instructions(agent_version, PROMPTS["a value that is only a web address"])
    template = _agent_template(organization, workspace, user)
    _ask, row = _ask_on_one_row(selection, organization, workspace, user, template)

    with patch(
        "ee.usage.utils.usage_entries.detect_input_type", return_value={"type": "text"}
    ) as classified:
        grade_row(str(row.id))

    classified.assert_not_called()


@pytest.mark.django_db
def test_a_typed_asks_input_values_are_metered_as_text(
    organization, workspace, user, selection, agent_version, gate_passes, queued
):
    _agent_instructions(agent_version, PROMPTS["a value that is only a web address"])
    with (
        _decision_model(),
        patch(
            "ee.usage.utils.usage_entries.detect_input_type",
            return_value={"type": "text"},
        ) as classified,
    ):
        ask = _launch(selection, organization, workspace, user)
        grade_row(str(_rows(ask)[0].id))

    classified.assert_not_called()


@pytest.mark.django_db
def test_the_meter_classifies_as_before_for_a_caller_that_does_not_set_the_mark(
    organization, workspace, user, agent_model
):
    with patch(
        "ee.usage.utils.usage_entries.detect_input_type", return_value={"type": "text"}
    ) as classified:
        _agent_run(
            organization, workspace, user, PROMPTS["a value that is only a web address"]
        )

    classified.assert_called()


@pytest.mark.django_db
def test_a_callers_own_config_cannot_set_the_meters_text_mark(
    organization, workspace, user, agent_model
):
    """Only the keyword sets the mark: a caller's eval configuration that
    carries the key is metered as before."""
    template = _agent_template(
        organization, workspace, user, criteria=OWN_CRITERIA + " {{ agent_prompt }}"
    )
    with patch(
        "ee.usage.utils.usage_entries.detect_input_type", return_value={"type": "text"}
    ) as classified:
        evals_module.run_eval_func(
            {"run_config": {"model": template.model}, "inputs_as_text": True},
            {"agent_prompt": PROMPTS["a value that is only a web address"]},
            template,
            organization,
            model=template.model,
            workspace=workspace,
            input_data_types={"agent_prompt": "text"},
        )

    classified.assert_called()


def test_the_mark_is_set_in_one_place_from_the_keyword():
    source = inspect.getsource(evals_module.run_eval_func)
    assert source.count('source_config["inputs_as_text"] = True') == 1


# --- the ask's own call, and the typed question -------------------------------------


def _decision_model():
    from contextlib import ExitStack

    fake = typed.FakeDecisionModel()
    stack = ExitStack()
    stack.enter_context(
        patch(
            "ee.jev.client.JevSystemOneClient._request", autospec=True, side_effect=fake
        )
    )
    stack.enter_context(
        patch("evaluations.engine.instance._get_typesafe_api_key", return_value="k")
    )
    stack.enter_context(patch("tfc.capabilities.service.check_or_raise"))
    stack.enter_context(
        patch(
            "model_hub.views.eval_runner.EvaluationRunner.get_few_shot_examples",
            return_value=[],
        )
    )
    stack.requests = fake.requests
    return stack


@pytest.mark.django_db
def test_a_typed_questions_request_to_its_model_is_the_same_with_the_text_keyword_on_or_off(
    organization, workspace, user, selection, agent_version, gate_passes, queued
):
    real = evals_module.run_eval_func
    seen = []

    def run(*args, **kwargs):
        seen.append(kwargs["read_inputs_as_text"])
        # The second grading is run as if the keyword were not passed at all.
        if len(seen) == 2:
            kwargs.pop("read_inputs_as_text")
        return real(*args, **kwargs)

    with _decision_model() as model, patch.object(typed.engine, "run_eval_func", run):
        ask = _launch(selection, organization, workspace, user)
        for row in _rows(ask):
            grade_row(str(row.id))

    assert seen == [True, True]
    assert {row.state for row in _rows(ask)} == {STATE.ANSWERED}
    first, second = model.requests
    assert first == second


@pytest.mark.django_db
def test_a_configured_eval_asks_for_text_and_nothing_else_in_its_keywords(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
):
    template = _agent_template(organization, workspace, user)
    ask, row = _ask_on_one_row(selection, organization, workspace, user, template)

    with patch.object(
        typed.engine, "run_eval_func", wraps=evals_module.run_eval_func
    ) as shared:
        grade_row(str(row.id))

    [call] = shared.call_args_list
    assert call.kwargs["read_inputs_as_text"] is True
    assert call.kwargs["with_examples"] is False
    assert call.kwargs["input_data_types"] == {"agent_prompt": "text"}


@pytest.mark.django_db
def test_the_evaluator_runs_once_for_one_grading(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
):
    """One claim, one call of the shared entry, one run of the evaluator, one
    request to its model: a grading is charged once."""
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    template = _agent_template(organization, workspace, user)
    ask, row = _ask_on_one_row(selection, organization, workspace, user, template)

    with (
        patch.object(
            typed.engine, "run_eval_func", wraps=evals_module.run_eval_func
        ) as shared,
        patch.object(
            AgentEvaluator, "run", autospec=True, side_effect=AgentEvaluator.run
        ) as ran,
        patch.object(
            AgentEvaluator,
            "_evaluate",
            autospec=True,
            side_effect=AgentEvaluator._evaluate,
        ) as evaluated,
    ):
        grade_row(str(row.id))

    assert _rows(ask)[0].state == STATE.ANSWERED
    assert shared.call_count == ran.call_count == evaluated.call_count == 1
    assert len(agent_model.requests) == 1


# --- ground truth is looked up only for a caller that wants examples ----------------


@pytest.mark.django_db
def test_an_ask_on_an_evaluation_with_active_ground_truth_does_not_look_it_up(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
):
    from model_hub.services.ground_truth_service import GroundTruthService

    template = _agent_template(organization, workspace, user)
    ask, row = _ask_on_one_row(selection, organization, workspace, user, template)

    with patch.object(
        GroundTruthService,
        "resolve_preview_examples",
        return_value=[{"input": "past", "output": "Yes"}],
    ) as looked_up:
        grade_row(str(row.id))

    assert _rows(ask)[0].state == STATE.ANSWERED
    looked_up.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("keyword", "looked_up"),
    [({}, True), ({"with_examples": True}, True), ({"with_examples": False}, False)],
    ids=["says_nothing", "asks_for_examples", "asks_for_none"],
)
def test_the_shared_entry_looks_ground_truth_up_for_every_caller_that_does_not_refuse(
    organization, workspace, user, agent_model, keyword, looked_up
):
    from model_hub.services.ground_truth_service import GroundTruthService

    template = _agent_template(
        organization, workspace, user, criteria=OWN_CRITERIA + " {{ agent_prompt }}"
    )
    examples = [{"input": "past", "output": "Yes"}]

    with patch.object(
        GroundTruthService, "resolve_preview_examples", return_value=examples
    ) as resolved:
        response = evals_module.run_eval_func(
            {"run_config": {"model": template.model}},
            {"agent_prompt": "Refund at most 100."},
            template,
            organization,
            model=template.model,
            workspace=workspace,
            input_data_types={"agent_prompt": "text"},
            **keyword,
        )

    assert resolved.called is looked_up
    assert response.get("ground_truth_examples") == (examples if looked_up else None)


# --- the caller table: every other caller keeps what it had -------------------------
#
# Callers of the shared evaluator and how each reaches the switch:
#   - run_eval_func's callers (composite children, the eval views' test, run and
#     task entries, the fix-your-agent runs, the dataset's task entry): none passes
#     read_inputs_as_text, so the instance is created with the switch off.
#   - the engine's run_eval / eval_instance.run (evaluations/engine/instance.py) and
#     a direct AgentEvaluator(...).run: the switch is a class attribute, off.
#   - the dataset path (EvaluationRunner): its instances come from the same
#     _create_eval_instance, so the switch is off, and its type detection is its own.
#   - error_localizer: calls the static build_eval_input_blocks, which does not read
#     the switch.


def _agent_run(organization, workspace, user, value, **keyword):
    template = _agent_template(
        organization, workspace, user, criteria=OWN_CRITERIA + " {{ agent_prompt }}"
    )
    return evals_module.run_eval_func(
        {"run_config": {"model": template.model}},
        {"agent_prompt": value},
        template,
        organization,
        model=template.model,
        workspace=workspace,
        input_data_types={"agent_prompt": "text"},
        **keyword,
    )


@pytest.mark.django_db
def test_caller_run_eval_func_without_the_keyword_still_looks_for_media(
    organization, workspace, user, agent_model, detection
):
    detection.blocks.side_effect = None
    detection.blocks.return_value = []

    _agent_run(organization, workspace, user, PICTURE)

    detection.detect.assert_called_once()
    detection.blocks.assert_called_once()
    assert PICTURE in detection.detect.call_args.args[0].values()


@pytest.mark.django_db
def test_caller_run_eval_func_with_the_keyword_off_still_looks_for_media(
    organization, workspace, user, agent_model, detection
):
    detection.blocks.side_effect = None
    detection.blocks.return_value = []

    _agent_run(organization, workspace, user, PICTURE, read_inputs_as_text=False)

    detection.detect.assert_called_once()


@pytest.mark.django_db
def test_caller_run_eval_func_with_the_keyword_on_looks_for_none(
    organization, workspace, user, agent_model, detection
):
    _agent_run(organization, workspace, user, PICTURE, read_inputs_as_text=True)

    _nothing_looked_for_media(detection)
    assert hide_link_credentials(PICTURE) in _sent_text(agent_model)


@pytest.mark.django_db
def test_caller_the_engines_run_and_a_direct_agent_evaluator_have_the_switch_off(
    organization, workspace, user
):
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    assert AgentEvaluator.read_inputs_as_text is False
    assert AgentEvaluator(rule_prompt=OWN_CRITERIA).read_inputs_as_text is False
    runner_source = inspect.getsource(evals_module)
    # The shared entry sets it on its own instance only when told to.
    assert runner_source.count("read_inputs_as_text = True") == 1


@pytest.mark.django_db
def test_caller_the_dataset_runner_creates_an_evaluator_with_the_switch_off(
    organization, workspace, user, agent_model
):
    created = []
    real = EvaluationRunner._create_eval_instance

    def record(self, *args, **kwargs):
        instance = real(self, *args, **kwargs)
        created.append(instance)
        return instance

    with patch.object(EvaluationRunner, "_create_eval_instance", record):
        _agent_run(organization, workspace, user, "Refund at most 100.")

    [instance] = created
    assert instance.read_inputs_as_text is False


def test_caller_the_error_localizer_does_not_read_the_switch():
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    block_builder = inspect.getsource(AgentEvaluator.build_eval_input_blocks)
    assert "read_inputs_as_text" not in block_builder
    localizer = pathlib.Path(
        inspect.getsourcefile(
            __import__("ee.evals.localizer.error_localizer", fromlist=["x"])
        )
    ).read_text()
    assert "read_inputs_as_text" not in localizer


# Every place that runs the shared evaluator, and the call it makes. Each keeps the
# evaluator's own behaviour: none sets the switch, so each reads media as before.
CALLERS = [
    ("model_hub/utils/composite_execution.py", "run_eval_func("),
    ("model_hub/views/separate_evals.py", "run_eval_func("),
    ("model_hub/views/separate_evals.py", "run_eval_func_task.delay("),
    ("model_hub/views/utils/evals.py", "eval_instance.run(**_run_kwargs)"),
    ("model_hub/views/utils/evals.py", "eval_instance.run(**eval_inputs)"),
    ("model_hub/views/eval_runner.py", "eval_instance.run(**_mapped)"),
    ("model_hub/views/prompt_template.py", "eval_instance.run(**_mapped_kwargs)"),
    ("evaluations/engine/runner.py", "eval_instance.run(**run_params)"),
    ("evaluations/engine/runner.py", "eval_instance.run_protect_runtime("),
    ("ee/agenthub/fix_your_agent/fix_your_agent.py", "run_eval_func("),
    ("ee/agenthub/fix_your_agent/direct_evaluator.py", "run_eval_func("),
    ("simulate/temporal/activities/xl.py", "run_eval_func("),
    (
        "ee/evals/localizer/error_localizer.py",
        "AgentEvaluator.build_eval_input_blocks(",
    ),
]


@pytest.mark.parametrize(
    ("path", "call"), CALLERS, ids=[f"{p}:{c}" for p, c in CALLERS]
)
def test_caller_each_known_caller_of_the_shared_evaluator_leaves_the_switch_off(
    path, call
):
    root = pathlib.Path(evals_module.__file__).resolve().parents[3]
    source = (root / path).read_text()

    assert call in source, "the caller moved: update the table"
    # None passes the keyword (the shared entry reads it, and does not pass it on).
    assert "read_inputs_as_text=" not in source


def test_only_the_asks_engine_passes_the_switch():
    root = pathlib.Path(evals_module.__file__).resolve().parents[3]
    users = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "tests" not in path.parts
        and ".venv" not in path.parts
        and "node_modules" not in path.parts
        and "read_inputs_as_text=" in path.read_text(errors="ignore")
    )
    assert users == ["simulate/services/ask_engine.py"]
