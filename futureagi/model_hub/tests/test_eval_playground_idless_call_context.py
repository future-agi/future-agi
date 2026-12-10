"""A call context sent to the eval playground with no call id.

Such a context names no call, so no environment can be read for it. On the
single playground and on both composite routes it reaches the judge with
every URL left out, the recordings of the call it was copied from included,
where that call's environment keeps no recordings and, with no environment
to read, where it keeps them too. Fields that hold no URL are kept. A context
still holding a URL in a key once its URLs are left out is not handed over.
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

pytestmark = pytest.mark.django_db

COMPOSITE_ROUTES = ("saved", "adhoc")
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
def test_a_single_run_hands_over_no_id_less_call_context_with_a_url_key(
    playground_post, call_execution, artifact_level, shape
):
    artifact_level("traces")

    call_args = playground_post(_url_key_context(call_execution, shape))

    assert _judge_context_with_no_url(call_args, call_execution) is None


@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
@pytest.mark.parametrize("shape", URL_KEY_SHAPES)
def test_a_composite_run_hands_on_no_id_less_call_context_with_a_url_key(
    composite_post, call_execution, artifact_level, route, shape
):
    artifact_level("traces")

    call_args = composite_post(route, _url_key_context(call_execution, shape))

    assert _judge_context_with_no_url(call_args, call_execution) is None
