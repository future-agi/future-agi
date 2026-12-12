"""A call context sent to the eval playground with no call id.

Such a context names no call, so no environment can be read for it. On the
single playground and on both composite routes it reaches the judge with
every URL left out, the recordings of the call it was copied from included,
where that call's environment keeps no recordings and, with no environment
to read, where it keeps them too. Fields that hold no URL are kept, and an
entry whose key holds a URL is left out.

A call context sent in the mapping or the config names no call either. On
all three routes, and in a composite child's link config, it reaches the
judge and the usage log the same way, checked on the keyword arguments the
judge is run with.

The eval template test route never names a call. A call context sent in its
mapping reaches the judge and the usage log the same way. One sent in its
config, or in the top-level mapping it does not run with, is not among the
judge's keyword arguments, so it is checked in the usage log. A Function
template with no params schema also keeps the config it runs with under
``configuration``, which an empty mapping hands to the judge, so one sent
there is checked in both.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    _create_call,
)
from model_hub.utils.composite_execution import CompositeRunOutcome
from model_hub.views import separate_evals as playground
from model_hub.views.utils import evals as evals_module
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = pytest.mark.django_db

COMPOSITE_ROUTES = ("saved", "adhoc")
# Where a call context is sent below the top level of a run.
MAPPED_PLACES = ("mapping", "config")
# The template test route also logs a top-level mapping it does not run with.
TEMPLATE_TEST_PLACES = (*MAPPED_PLACES, "top-level-mapping")
# No required keys, so the inputs reach the judge as sent.
JUDGED_CONFIG = {"output": "Pass/Fail", "eval_type_id": "CustomPromptEvaluator"}
# No id, a null id and a blank id each name no call.
NO_ID_FIELDS = {"no-id": {}, "null-id": {"id": None}, "blank-id": {"id": "   "}}
NO_IDS = list(NO_ID_FIELDS.values())
NO_ID_NAMES = list(NO_ID_FIELDS)
URL_KEY_SHAPES = ("top-level-key", "nested-key", "key-in-json-text")
TRANSCRIPT = [{"role": "user", "content": "A table for two"}]


@pytest.fixture
def call_execution(organization, workspace):
    return _create_call(organization, workspace)


@pytest.fixture
def artifact_level(monkeypatch):
    """Stand in for every run test's environment at the given artifact level;
    returns the run tests it is asked about."""
    asked = []

    def at(level):
        def lookup(run_test_id):
            asked.append(run_test_id)
            return level

        monkeypatch.setattr(
            "simulate.services.harness_evals.harness_artifact_level", lookup
        )
        return asked

    return at


@pytest.fixture
def playground_post(auth_client, monkeypatch):
    """Post a single playground run that names no call; returns the judge's
    call."""
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", lambda *a, **k: template
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    def post(call_context):
        run_eval.reset_mock()
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(uuid.uuid4()),
                "model": "",
                "config": {"data_injection": {"call_context": True}},
                "call_context": call_context,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        run_eval.assert_called_once()
        return run_eval.call_args

    return post


@pytest.fixture
def composite_post(auth_client, monkeypatch, organization, workspace):
    """Post a composite run, saved or ad hoc; returns the call its children
    are run with."""
    suffix = uuid.uuid4().hex[:8]
    child = EvalTemplate.no_workspace_objects.create(
        name=f"idless-context-child-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        visible_ui=True,
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"idless-context-composite-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
        visible_ui=True,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1.0)
    execute = Mock(
        return_value=CompositeRunOutcome(
            child_results=[],
            aggregate_score=None,
            aggregate_pass=None,
            summary=None,
            error_localizer_results=None,
        )
    )
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        execute,
    )

    def post(route, call_context):
        execute.reset_mock()
        body = {
            "mapping": {},
            "model": "",
            "config": {},
            "call_context": call_context,
        }
        if route == "saved":
            url = f"/model-hub/eval-templates/{parent.id}/composite/execute/"
        else:
            url = "/model-hub/eval-templates/composite/execute-adhoc/"
            body["child_template_ids"] = [str(child.id)]
        response = auth_client.post(url, body, format="json")
        assert response.status_code == 200, response.data
        execute.assert_called_once()
        return execute.call_args

    return post


def _id_less_context(call, id_field):
    """The detail of ``call`` sent whole as call_context, with ``id_field``
    in place of its id."""
    recording, stereo = call.recording_url, call.stereo_recording_url
    return {
        **id_field,
        "status": "completed",
        "recording_url": recording,
        "audio_url": stereo,
        "recordings": {"combined": recording, "stereo": stereo},
        "provider_call_data": call.provider_call_data,
        "call_metadata": call.call_metadata,
        "call_summary": f"Listen at {recording} for the booking",
        "notes": json.dumps({"audio": stereo, "outcome": "booked"}),
        "transcript": TRANSCRIPT,
    }


def _url_key_context(call, shape):
    """A call_context with no id that names a recording of ``call`` in a key."""
    recording, stereo = call.recording_url, call.stereo_recording_url
    return {
        "top-level-key": {"status": "completed", recording: "combined"},
        "nested-key": {"status": "completed", "recordings": {stereo: "stereo"}},
        "key-in-json-text": {
            "status": "completed",
            "notes": json.dumps({recording: "combined"}),
        },
    }[shape]


def _url_key_served(shape):
    """``_url_key_context`` as handed over: each entry whose key holds a URL is
    left out, in JSON text too, and the rest is kept."""
    return {
        "top-level-key": {"status": "completed"},
        "nested-key": {"status": "completed", "recordings": {}},
        "key-in-json-text": {"status": "completed", "notes": "{}"},
    }[shape]


def _judge_context_with_no_url(call_args, call):
    """The call context handed over, once checked to hold no URL, and the
    whole call to hold none of ``call``'s recordings."""
    context = call_args.kwargs["call_context"]
    assert "://" not in json.dumps(context, default=str)
    recordings = playground.call_recording_urls(call)
    assert recordings
    # Re-encoded spellings of a recording are matched too.
    assert not playground.payload_holds_any(context, recordings)
    sent = str(call_args)
    for url in recordings:
        assert url not in sent
    return context


def _assert_recording_fields_hold_no_recording(context):
    # The fields are kept, emptied of the URL they held.
    assert not context["recording_url"]
    assert not context["audio_url"]
    assert not any(context["recordings"].values())


def _assert_fields_without_a_url_are_kept(context):
    assert context["status"] == "completed"
    assert context["transcript"] == TRANSCRIPT
    assert context["call_summary"].startswith("Listen at")
    assert context["call_summary"].endswith("for the booking")
    assert json.loads(context["notes"])["outcome"] == "booked"
    assert context["call_metadata"]["language"] == "en"


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("id_field", NO_IDS, ids=NO_ID_NAMES)
def test_a_single_run_hands_an_id_less_call_context_over_with_no_url(
    playground_post, call_execution, artifact_level, level, id_field
):
    asked = artifact_level(level)

    call_args = playground_post(_id_less_context(call_execution, id_field))

    context = _judge_context_with_no_url(call_args, call_execution)
    _assert_recording_fields_hold_no_recording(context)
    _assert_fields_without_a_url_are_kept(context)
    # No call is named: no environment is read and no call id is logged.
    assert asked == []
    assert call_args.kwargs["playground_call_id"] is None


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
@pytest.mark.parametrize("id_field", NO_IDS, ids=NO_ID_NAMES)
def test_a_composite_run_hands_an_id_less_call_context_on_with_no_url(
    composite_post, call_execution, artifact_level, level, route, id_field
):
    asked = artifact_level(level)

    call_args = composite_post(route, _id_less_context(call_execution, id_field))

    context = _judge_context_with_no_url(call_args, call_execution)
    _assert_recording_fields_hold_no_recording(context)
    _assert_fields_without_a_url_are_kept(context)
    assert asked == []


@pytest.mark.parametrize("level", RECORDING_LEVELS)
def test_an_id_less_call_context_has_no_url_where_recordings_are_kept_too(
    playground_post, call_execution, artifact_level, level
):
    # Without an id no environment can be read, so none is taken to keep
    # the recordings.
    asked = artifact_level(level)

    call_args = playground_post(_id_less_context(call_execution, {}))

    context = _judge_context_with_no_url(call_args, call_execution)
    _assert_recording_fields_hold_no_recording(context)
    _assert_fields_without_a_url_are_kept(context)
    assert asked == []


@pytest.mark.parametrize("shape", ["text", "list"])
def test_a_single_run_hands_a_call_context_that_is_not_a_dict_over_with_no_url(
    playground_post, call_execution, artifact_level, shape
):
    artifact_level("traces")
    recording = call_execution.recording_url
    sent = {
        "text": f"Recording: {recording} (combined)",
        "list": [recording, "A table for two"],
    }[shape]

    call_args = playground_post(sent)

    context = _judge_context_with_no_url(call_args, call_execution)
    if shape == "text":
        assert context.startswith("Recording:")
        assert context.endswith("(combined)")
    else:
        assert context[1] == "A table for two"


@pytest.mark.parametrize("shape", URL_KEY_SHAPES)
def test_a_single_run_hands_over_an_id_less_call_context_without_its_url_key(
    playground_post, call_execution, artifact_level, shape
):
    artifact_level("traces")

    call_args = playground_post(_url_key_context(call_execution, shape))

    context = _judge_context_with_no_url(call_args, call_execution)
    assert context == _url_key_served(shape)


@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
@pytest.mark.parametrize("shape", URL_KEY_SHAPES)
def test_a_composite_run_hands_on_an_id_less_call_context_without_its_url_key(
    composite_post, call_execution, artifact_level, route, shape
):
    artifact_level("traces")

    call_args = composite_post(route, _url_key_context(call_execution, shape))

    context = _judge_context_with_no_url(call_args, call_execution)
    assert context == _url_key_served(shape)


# --- A call context sent in the mapping or config, run up to the judge -------


class _RecordingJudge:
    """The evaluator a run builds; keeps the keyword arguments it is run with."""

    def __init__(self, runs):
        self.runs = runs
        self.cost = {"total_cost": 0}
        self.token_usage = {}

    def run(self, **kwargs):
        self.runs.append(kwargs)
        return SimpleNamespace(
            eval_results=[
                {
                    "data": "Passed",
                    "failure": False,
                    "reason": "model-free capture",
                    "runtime": 0,
                    "model": "turing_large",
                    "metrics": None,
                    "metadata": {},
                }
            ]
        )


@pytest.fixture
def judge(monkeypatch):
    """Run each eval for real up to its judge, which keeps the keyword
    arguments it is run with (``runs``); ``logged`` keeps each usage log
    config as written."""
    seen = SimpleNamespace(runs=[], logged=[])

    def log_run(organization, api_call_type, config=None, **_kwargs):
        logged = json.dumps(config or {}, default=str)
        seen.logged.append(logged)
        return SimpleNamespace(
            log_id="idless-context-log",
            config=logged,
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=Mock(),
        )

    def build_judge(*_args, **_kwargs):
        return _RecordingJudge(seen.runs)

    def map_fields(_runner, required_field, mapping, **_kwargs):
        # The plain path: each mapped key to its value, as sent.
        return dict(zip(required_field, mapping, strict=False))

    monkeypatch.setattr(evals_module, "log_and_deduct_cost_for_api_request", log_run)
    try:
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *_a, **_k: SimpleNamespace(allowed=True),
        )
        monkeypatch.setattr("ee.usage.services.emitter.emit", lambda _event: None)
    except ImportError:
        pass
    monkeypatch.setattr(
        "tfc.ee_gates.ee_model_gate_for_template", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "evaluations.engine.instance.resolve_version", lambda *_a, **_k: None
    )
    runner = "model_hub.views.utils.evals.EvaluationRunner"
    monkeypatch.setattr(f"{runner}._create_eval_instance", build_judge)
    monkeypatch.setattr(f"{runner}.map_fields", map_fields)
    monkeypatch.setattr(f"{runner}.format_output", lambda *_a, **_k: "Passed")
    ground_truth = "model_hub.views.utils.evals.GroundTruthService"
    monkeypatch.setattr(f"{ground_truth}.inject_context", lambda *_a, **_k: None)
    monkeypatch.setattr(f"{ground_truth}.resolve_preview_examples", lambda **_k: None)
    return seen


@pytest.fixture
def playground_run(auth_client, organization, workspace):
    """Post a single playground run with ``body``."""
    template = EvalTemplate.no_workspace_objects.create(
        name=f"idless-context-judged-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(JUDGED_CONFIG),
        model="turing_large",
        visible_ui=True,
    )

    def post(body):
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {"template_id": str(template.id), "use_working_copy": True, **body},
            format="json",
        )
        assert response.status_code == 200, response.data
        return response

    return post


@pytest.fixture
def composite_run(auth_client, monkeypatch, organization, workspace):
    """Post a composite run, saved or ad hoc, with ``body``, its one child
    run with ``child_config`` as its link config. ``kept`` holds the mapping,
    as written, of the composite's own usage row and, when saved, of its
    records."""
    kept = []

    def keep_mapping(*_args, mapping=None, **_kwargs):
        kept.append(json.dumps(mapping, default=str))

    monkeypatch.setattr(
        "model_hub.utils.composite_execution._log_composite_usage", keep_mapping
    )
    monkeypatch.setattr(playground, "_persist_composite_evaluation", keep_mapping)
    suffix = uuid.uuid4().hex[:8]
    child = EvalTemplate.no_workspace_objects.create(
        name=f"idless-context-judged-child-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(JUDGED_CONFIG),
        model="turing_large",
        visible_ui=True,
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"idless-context-judged-composite-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
        visible_ui=True,
        template_type="composite",
        aggregation_enabled=False,
        aggregation_function="weighted_avg",
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1.0)

    def post(route, body, child_config=None):
        body = {"model": "", **body}
        if route == "saved":
            url = f"/model-hub/eval-templates/{parent.id}/composite/execute/"
            if child_config is not None:
                parent.composite_children.update(config=child_config)
        else:
            url = "/model-hub/eval-templates/composite/execute-adhoc/"
            body["child_template_ids"] = [str(child.id)]
            body["aggregation_enabled"] = False
            if child_config is not None:
                body["child_configs"] = {str(child.id): child_config}
        response = auth_client.post(url, body, format="json")
        assert response.status_code == 200, response.data
        # A child that fails is reported with a 200 too.
        assert response.data["result"]["completed_children"] == 1, response.data
        return response

    post.kept = kept
    return post


def _sent_in(place, context):
    """A run's mapping and config, with ``context`` as the call context sent
    in ``place``: the mapping, the config with an empty mapping, or the
    config's own mapping."""
    return {
        "mapping": {"mapping": {"call_context": context}, "config": {}},
        "config": {"mapping": {}, "config": {"call_context": context}},
        "config-mapping": {
            "mapping": {},
            "config": {"mapping": {"call_context": context}},
        },
    }[place]


def _judge_kwargs_with_no_url(judge, call):
    """The keyword arguments of the one judge run, once checked to hold no URL
    and none of ``call``'s recordings, with no URL in its usage log either."""
    [run_kwargs] = judge.runs
    assert "://" not in json.dumps(run_kwargs, default=str)
    recordings = playground.call_recording_urls(call)
    assert recordings
    assert not playground.payload_holds_any(run_kwargs, recordings)
    [logged] = judge.logged
    assert "://" not in logged
    return run_kwargs


def _composite_mapping_kept_with_no_url(composite_run, route):
    """The mapping the composite's own usage row is written with, and a saved
    composite's records, hold no URL."""
    assert len(composite_run.kept) == (2 if route == "saved" else 1)
    for kept in composite_run.kept:
        assert "://" not in kept


@pytest.mark.parametrize("place", (*MAPPED_PLACES, "config-mapping"))
def test_a_single_run_hands_the_judge_a_mapped_call_context_with_no_url(
    judge, playground_run, call_execution, place
):
    playground_run(_sent_in(place, _id_less_context(call_execution, {})))

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    _assert_recording_fields_hold_no_recording(run_kwargs["call_context"])
    _assert_fields_without_a_url_are_kept(run_kwargs["call_context"])


@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
@pytest.mark.parametrize("place", MAPPED_PLACES)
def test_a_composite_run_hands_the_judge_a_mapped_call_context_with_no_url(
    judge, composite_run, call_execution, route, place
):
    composite_run(route, _sent_in(place, _id_less_context(call_execution, {})))

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    _assert_recording_fields_hold_no_recording(run_kwargs["call_context"])
    _assert_fields_without_a_url_are_kept(run_kwargs["call_context"])
    _composite_mapping_kept_with_no_url(composite_run, route)


@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
def test_a_composite_child_config_hands_the_judge_no_call_context_url(
    judge, composite_run, call_execution, route
):
    # A child's link config is laid over the run's config for that child.
    composite_run(
        route,
        {"mapping": {}, "config": {}},
        child_config={"call_context": _id_less_context(call_execution, {})},
    )

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    _assert_recording_fields_hold_no_recording(run_kwargs["call_context"])
    _assert_fields_without_a_url_are_kept(run_kwargs["call_context"])
    _composite_mapping_kept_with_no_url(composite_run, route)


@pytest.mark.parametrize("place", MAPPED_PLACES)
def test_a_single_run_hands_the_judge_a_mapped_call_context_without_its_url_key(
    judge, playground_run, call_execution, place
):
    # Sent at the top level too: the copy handed over from there does not
    # stand in for the one sent below it, which is served the same way.
    context = _url_key_context(call_execution, "top-level-key")

    playground_run({**_sent_in(place, context), "call_context": context})

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    assert run_kwargs["call_context"] == _url_key_served("top-level-key")


@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
@pytest.mark.parametrize("place", MAPPED_PLACES)
def test_a_composite_run_hands_the_judge_a_mapped_call_context_without_its_url_key(
    judge, composite_run, call_execution, route, place
):
    context = _url_key_context(call_execution, "top-level-key")

    composite_run(route, {**_sent_in(place, context), "call_context": context})

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    assert run_kwargs["call_context"] == _url_key_served("top-level-key")
    _composite_mapping_kept_with_no_url(composite_run, route)


# --- The eval template test route, run up to the judge -----------------------


@pytest.fixture
def template_test_run(auth_client):
    """Post an eval template test run with ``body`` as its mapping and config;
    the route never names a call."""

    def post(body):
        response = auth_client.post(
            "/model-hub/test-evaluation/",
            {
                "name": "idless-context-template-test",
                "template_type": "Llm",
                "output_type": "Pass/Fail",
                "criteria": "Grade the call",
                "model": "gpt-4o-mini",
                **body,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        return response

    return post


def _template_test_sent_in(place, context):
    """A template test run's mapping and config, with ``context`` as the call
    context sent in ``place``: the mapping it runs with (inside its config),
    its config with that mapping empty, or its top-level mapping."""
    return {
        "mapping": {"config": {"mapping": {"call_context": context}}},
        "config": {"config": {"mapping": {}, "call_context": context}},
        "top-level-mapping": {"mapping": {"call_context": context}, "config": {}},
    }[place]


def _template_test_context(place, run_kwargs, logged):
    """The call context sent in ``place`` as handed on: to the judge from the
    mapping the route runs with, otherwise as written to the usage log."""
    if place == "mapping":
        return run_kwargs["call_context"]
    key = "config" if place == "config" else "mapping"
    return json.loads(logged)[key]["call_context"]


@pytest.mark.parametrize("place", TEMPLATE_TEST_PLACES)
def test_a_template_test_run_hands_on_a_mapped_call_context_with_no_url(
    judge, template_test_run, call_execution, place
):
    template_test_run(
        _template_test_sent_in(place, _id_less_context(call_execution, {}))
    )

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    context = _template_test_context(place, run_kwargs, judge.logged[0])
    _assert_recording_fields_hold_no_recording(context)
    _assert_fields_without_a_url_are_kept(context)


@pytest.mark.parametrize("place", TEMPLATE_TEST_PLACES)
def test_a_template_test_run_hands_on_a_mapped_call_context_without_its_url_key(
    judge, template_test_run, call_execution, place
):
    context = _url_key_context(call_execution, "top-level-key")

    template_test_run(_template_test_sent_in(place, context))

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    served = _template_test_context(place, run_kwargs, judge.logged[0])
    assert served == _url_key_served("top-level-key")


@pytest.fixture
def function_template_test_run(auth_client, organization, workspace):
    """Post an eval template test run of a Function template, by its id, with
    ``func_config`` as the config it runs with and an empty mapping. The
    template has no params schema, so the route also keeps that config under
    ``configuration``, which an empty mapping hands to the judge."""
    template = EvalTemplate.no_workspace_objects.create(
        name=f"idless-context-function-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        # Contains has no params schema; no required keys, so the inputs reach
        # the judge as sent.
        config={"output": "Pass/Fail", "eval_type_id": "Contains"},
        eval_tags=["FUNCTION"],
        visible_ui=True,
    )

    def post(func_config):
        response = auth_client.post(
            "/model-hub/test-evaluation/",
            {
                "name": "idless-context-function-test",
                "template_type": "Function",
                "template_id": str(template.id),
                "eval_type_id": "Contains",
                "model": "",
                "output_type": "Pass/Fail",
                "config": {"mapping": {}, "config": func_config},
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        return response

    return post


def test_a_function_template_test_run_hands_on_its_call_context_with_no_url(
    judge, function_template_test_run, call_execution
):
    function_template_test_run({"call_context": _id_less_context(call_execution, {})})

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    logged = json.loads(judge.logged[0])
    for context in (
        run_kwargs["configuration"]["config"]["call_context"],
        logged["configuration"]["config"]["call_context"],
        logged["config"]["call_context"],
    ):
        _assert_recording_fields_hold_no_recording(context)
        _assert_fields_without_a_url_are_kept(context)


def test_a_function_template_test_run_hands_on_its_call_context_without_its_url_key(
    judge, function_template_test_run, call_execution
):
    context = _url_key_context(call_execution, "top-level-key")

    function_template_test_run({"call_context": context})

    run_kwargs = _judge_kwargs_with_no_url(judge, call_execution)
    logged = json.loads(judge.logged[0])
    for served in (
        run_kwargs["configuration"]["config"]["call_context"],
        logged["configuration"]["config"]["call_context"],
        logged["config"]["call_context"],
    ):
        assert served == _url_key_served("top-level-key")
