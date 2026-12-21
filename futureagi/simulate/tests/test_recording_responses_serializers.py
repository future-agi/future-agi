"""The call serializers' responses for a run that keeps no recordings.

Where the environment that owns a run keeps no recordings, a served call has
its recording fields read empty and every URL of its provider data and
metadata left out; its error-localizer tasks, and the task state its eval
metrics merge, serve empty inputs, analyses without the audio each finding
was found in, and text with every URL cut out, and an analysis of a shape
not known is not served at all. A rerun snapshot serves no URL in any field
and no recording as available, and the call detail leaves its own recordings
out of every other field. A test execution's nested calls are served as each
call is.

A lookup of whether a run keeps recordings that fails, runs out of time or
answers neither yes nor no is served as a run that keeps none. A run that
keeps its recordings, and a run no environment owns, are served byte for
byte as the serializers' own fields build them.
"""

import json
import uuid
from types import SimpleNamespace

import pytest
import structlog
from django.db import OperationalError
from rest_framework import serializers
from rest_framework.renderers import JSONRenderer
from structlog.testing import capture_logs

from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from model_hub.selectors.error_localizer import serialize_error_localizer_task
from model_hub.tests.test_eval_playground_call_recording_gate import (
    ALL_RECORDING_URLS,
    KEPT_METADATA,
    NO_RECORDING_LEVELS,
    PROVIDER_RECORDING_URLS,
    RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
    _call_metadata,
    _provider_call_data,
)
from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
from simulate.serializers.test_execution import (
    CallExecutionDetailSerializer,
    CallExecutionSerializer,
    CallExecutionSnapshotSerializer,
)
from simulate.serializers.test_execution import (
    TestExecutionSerializer as ExecutionSerializer,
)
from simulate.services import harness_evals
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from simulate.utils.ended_reason import CALL_METADATA_SECRET_KEYS

pytestmark = pytest.mark.django_db

KEPT_LEVELS = (None, *RECORDING_LEVELS)

OTHER_URL = "https://docs.example.test/booking-policy"
TEXT_WITH_URL = f"Read {OTHER_URL} before the call"
TEXT_WITHOUT_URL = "Read  before the call"

# How asking whether a run keeps recordings can fail: the level lookup raises
# or runs out of time, or the answer is neither yes nor no.
FAILURE_ERRORS = {
    "error": RuntimeError("level lookup failed"),
    "timeout": OperationalError("canceling statement due to statement timeout"),
}
UNCLEAR_ANSWERS = {"no answer": None, "not a yes or no": "kept"}
FAILURES = (*FAILURE_ERRORS, *UNCLEAR_ANSWERS)

# The keys an eval metric merges from its error-localizer task.
LOCALIZER_STATE_KEYS = (
    "error_analysis",
    "error_localizer_status",
    "error_localizer_message",
    "selected_input_key",
    "input_data",
    "input_types",
)

PLANTED_ERROR_TEXT = "planted snapshot read text"


def _run(organization, workspace, level, calls=1):
    """A voice run that an environment at ``level`` owns (none for ``None``)."""
    run_test, test_execution, created = _voice_run(organization, workspace, calls=calls)
    _own(run_test, level, organization, workspace)
    return test_execution, created


def _kept_calls(organization, workspace):
    """One call of a run at each level that keeps recordings."""
    return [_run(organization, workspace, level)[1][0] for level in KEPT_LEVELS]


def _fields_payload(serializer):
    """The payload as the serializer's fields alone build it, with no step of
    its own after them: what a run that keeps its recordings is served."""
    payload = serializers.Serializer.to_representation(serializer, serializer.instance)
    meta = payload.get("call_metadata")
    if isinstance(meta, dict):
        # Credentials stored in the metadata are never served.
        payload["call_metadata"] = {
            k: v for k, v in meta.items() if k not in CALL_METADATA_SECRET_KEYS
        }
    return payload


def _rendered(payload):
    return JSONRenderer().render(payload)


def _assert_no_url(value):
    assert "://" not in json.dumps(value, default=str)


def _break_the_lookup(monkeypatch, failure):
    """Have asking whether a run keeps recordings fail as ``failure`` names.

    Returns the list each failing ask is added to.
    """
    asked = []

    def unclear(level):
        asked.append(level)
        return UNCLEAR_ANSWERS[failure]

    def fail(*args, **kwargs):
        asked.append(args)
        raise FAILURE_ERRORS[failure]

    if failure in UNCLEAR_ANSWERS:
        monkeypatch.setattr(harness_evals, "recordings_kept", unclear)
    else:
        monkeypatch.setattr(harness_evals, "harness_artifact_level", fail)
        monkeypatch.setattr(harness_evals, "harness_artifact_levels", fail)
    return asked


# --- Error-localizer tasks ------------------------------------------------------


def _analysis():
    """An error analysis of the known shape: one finding on a segment of the
    call's recording, its reason quoting another URL."""
    return {
        "input_1": [
            {
                "rank": "1",
                "unit_key": "segment_2",
                "reason": TEXT_WITH_URL,
                "improvement": "Confirm the booking time.",
                "rank_reason": "The booking time was misheard.",
                "weight": 1.0,
                "orgSegment": {
                    "url": RECORDING_URL,
                    "duration": 4.0,
                    "start_time": 2.0,
                    "end_time": 6.0,
                    "speaker_role": "assistant",
                    "content": "Your table is booked for nine.",
                },
            }
        ]
    }


def _withheld_analysis():
    """``_analysis`` as a call without recordings serves it."""
    (finding,) = _analysis()["input_1"]
    finding.pop("orgSegment")
    return {"input_1": [{**finding, "reason": TEXT_WITHOUT_URL}]}


def _localizer_task(call, organization, workspace, eval_config_id=None, analysis=None):
    """An error-localizer task on ``call`` whose inputs, explanation, result
    and message quote its recording or another URL."""
    return ErrorLocalizerTask.objects.create(
        source=ErrorLocalizerSource.SIMULATE,
        status=ErrorLocalizerStatus.COMPLETED,
        organization=organization,
        workspace=workspace,
        metadata={
            "call_execution_id": str(call.id),
            "eval_config_id": eval_config_id or str(uuid.uuid4()),
        },
        input_data={"voice_recording": RECORDING_URL, "transcript": TEXT_WITH_URL},
        input_keys=["voice_recording", "transcript"],
        input_types={"voice_recording": "audio", "transcript": "text"},
        eval_result={"output": "Failed", "reason": TEXT_WITH_URL},
        eval_explanation=TEXT_WITH_URL,
        rule_prompt="Did the agent confirm the booking time?",
        error_analysis=_analysis() if analysis is None else analysis,
        selected_input_key="voice_recording",
        error_message=TEXT_WITH_URL,
    )


def _withheld_task(task):
    """``task`` as a call without recordings serves it."""
    return {
        **serialize_error_localizer_task(task),
        "input_data": {},
        "eval_result": {"output": "Failed", "reason": TEXT_WITHOUT_URL},
        "eval_explanation": TEXT_WITHOUT_URL,
        "error_analysis": _withheld_analysis(),
        "error_message": TEXT_WITHOUT_URL,
    }


def _localized_call(organization, workspace, level, analysis=None):
    """A call of a run at ``level`` with one eval the error localizer ran on:
    the call, its task and the eval's config id."""
    _, (call,) = _run(organization, workspace, level)
    eval_config_id = str(uuid.uuid4())
    CallExecution.objects.filter(id=call.id).update(
        eval_outputs={
            eval_config_id: {
                "name": "Booking policy",
                "output": "Failed",
                "output_type": "Pass/Fail",
                "reason": "The booking time was not confirmed",
                "status": "completed",
            }
        }
    )
    call.refresh_from_db()
    task = _localizer_task(call, organization, workspace, eval_config_id, analysis)
    task.refresh_from_db()
    return call, task, eval_config_id


def _eval_context(eval_config_id):
    """Serializer context naming the eval as one the error localizer runs on."""
    config = SimpleNamespace(
        name="Booking policy", eval_template=None, error_localizer=True, deleted=False
    )
    return {"eval_configs": {eval_config_id: config}, "detail_mode": True}


def _localizer_state(metric):
    return {key: metric[key] for key in LOCALIZER_STATE_KEYS}


# --- Snapshots ------------------------------------------------------------------


def _quoting_snapshot(call):
    """A rerun snapshot of ``call`` that has its recordings available and
    whose fields quote them and another URL, read back as a page reads it."""
    snapshot = CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        status=call.status,
        recording_url=RECORDING_URL,
        stereo_recording_url=STEREO_URL,
        recording_available=True,
        provider_call_data=_provider_call_data(),
        call_summary=TEXT_WITH_URL,
        ended_reason="customer-ended-call",
        analysis_data={"summary": TEXT_WITH_URL, "source": OTHER_URL},
        evaluation_data={"notes": TEXT_WITH_URL},
        eval_outputs={"policy": {"output": "Failed", "reason": TEXT_WITH_URL}},
        transcripts=[{"speaker_role": "assistant", "content": TEXT_WITH_URL}],
        conversation_metrics_data={"source": OTHER_URL, "turn_count": 4},
    )
    return CallExecutionSnapshot.objects.get(id=snapshot.id)


def _read_snapshot(call, snapshot, read):
    """``snapshot`` as ``read`` serves it: on its own, or among the call
    detail's rerun snapshots, with the call's own answer."""
    if read == "on its own":
        return CallExecutionSnapshotSerializer(snapshot).data
    data = CallExecutionDetailSerializer(call, context={"detail_mode": True}).data
    (served,) = data["rerun_snapshots"]
    assert str(served["id"]) == str(snapshot.id)
    return served


class _UnreadableSnapshots:
    """A page's batch-loaded rerun snapshots that cannot be read."""

    def get(self, *args, **kwargs):
        raise RuntimeError(PLANTED_ERROR_TEXT)


# --- Calls ----------------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_call_serves_no_url_of_its_provider_data_or_metadata_where_none_is_kept(
    organization, workspace, level
):
    _, (call,) = _run(organization, workspace, level)

    data = CallExecutionSerializer(call).data

    assert data["recording_url"] is None
    assert data["stereo_recording_url"] is None
    _assert_no_url(data["provider_call_data"])
    _assert_no_url(data["call_metadata"])
    # Only the URLs are left out: the rest of the provider data and metadata
    # is served.
    assert data["provider_call_data"]["vapi"]["endedReason"] == "customer-ended-call"
    assert data["provider_call_data"]["vapi"]["webCallUrl"] == ""
    for key, value in KEPT_METADATA.items():
        assert data["call_metadata"][key] == value
    # A run that keeps its recordings is served as before.
    for kept in _kept_calls(organization, workspace):
        serializer = CallExecutionSerializer(kept)
        assert _rendered(serializer.data) == _rendered(_fields_payload(serializer))
        assert serializer.data["recording_url"] == RECORDING_URL
        assert serializer.data["provider_call_data"] == _provider_call_data()
        assert "user_api_key" not in serializer.data["call_metadata"]
        assert "customer_livekit_api_secret" not in serializer.data["call_metadata"]
        assert serializer.data["call_metadata"] == {
            k: v
            for k, v in _call_metadata().items()
            if k not in CALL_METADATA_SECRET_KEYS
        }


@pytest.mark.parametrize("failure", FAILURES)
def test_a_call_serves_no_recording_where_the_lookup_fails(
    organization, workspace, monkeypatch, failure
):
    call, _, _ = _localized_call(organization, workspace, "full")
    _break_the_lookup(monkeypatch, failure)

    data = CallExecutionSerializer(call).data

    assert data["recording_url"] is None
    assert data["stereo_recording_url"] is None
    _assert_no_url(data["provider_call_data"])
    _assert_no_url(data["call_metadata"])
    (task,) = data["error_localizer_tasks"]
    assert task["input_data"] == {}
    _assert_no_url(task)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_call_serves_its_localizer_tasks_without_their_sources_where_none_is_kept(
    organization, workspace, level
):
    call, task, _ = _localized_call(organization, workspace, level)

    (served,) = CallExecutionSerializer(call).data["error_localizer_tasks"]

    assert served == _withheld_task(task)
    assert "orgSegment" not in served["error_analysis"]["input_1"][0]
    _assert_no_url(served)
    # A run that keeps its recordings serves its tasks as before.
    for kept_level in KEPT_LEVELS:
        kept, kept_task, _ = _localized_call(organization, workspace, kept_level)
        tasks = CallExecutionSerializer(kept).data["error_localizer_tasks"]
        assert tasks == [serialize_error_localizer_task(kept_task)]


UNKNOWN_ANALYSES = {
    "summary": {"summary": TEXT_WITH_URL},
    "list": [{"rank": "1", "reason": TEXT_WITH_URL}],
    "text": TEXT_WITH_URL,
    "unknown member": {"input_1": [{"rank": "1", "clip": {"href": OTHER_URL}}]},
    "finding not an object": {"input_1": [TEXT_WITH_URL]},
}


@pytest.mark.parametrize("shape", list(UNKNOWN_ANALYSES))
def test_an_error_analysis_of_unknown_shape_is_not_served_where_none_is_kept(
    organization, workspace, shape
):
    analysis = UNKNOWN_ANALYSES[shape]
    withheld, _, withheld_config_id = _localized_call(
        organization, workspace, "traces", analysis
    )
    kept, _, kept_config_id = _localized_call(organization, workspace, "full", analysis)

    (withheld_task,) = CallExecutionSerializer(withheld).data["error_localizer_tasks"]
    withheld_metric = CallExecutionDetailSerializer(
        withheld, context=_eval_context(withheld_config_id)
    ).data["eval_metrics"][withheld_config_id]
    (kept_task,) = CallExecutionSerializer(kept).data["error_localizer_tasks"]
    kept_metric = CallExecutionDetailSerializer(
        kept, context=_eval_context(kept_config_id)
    ).data["eval_metrics"][kept_config_id]

    assert withheld_task["error_analysis"] is None
    assert withheld_metric["error_analysis"] is None
    assert kept_task["error_analysis"] == analysis
    assert kept_metric["error_analysis"] == analysis


# --- Snapshots ------------------------------------------------------------------


@pytest.mark.parametrize("read", ["on its own", "in the call detail"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_snapshot_serves_no_url_in_any_field_where_none_is_kept(
    organization, workspace, level, read
):
    _, (call,) = _run(organization, workspace, level)
    snapshot = _quoting_snapshot(call)

    served = _read_snapshot(call, snapshot, read)

    assert served["recording_url"] is None
    assert served["stereo_recording_url"] is None
    assert served["recording_available"] is False
    _assert_no_url(served)
    # Only the URLs are cut out of the snapshot's text.
    assert served["call_summary"] == TEXT_WITHOUT_URL
    assert served["transcripts"][0]["content"] == TEXT_WITHOUT_URL
    assert served["eval_outputs"]["policy"]["reason"] == TEXT_WITHOUT_URL
    assert served["ended_reason"] == "customer-ended-call"
    assert served["provider_call_data"]["vapi"]["endedReason"] == "customer-ended-call"
    assert served["conversation_metrics_data"]["turn_count"] == 4
    # A run that keeps its recordings is served as before.
    for kept in _kept_calls(organization, workspace):
        kept_snapshot = _quoting_snapshot(kept)
        kept_served = _read_snapshot(kept, kept_snapshot, read)
        assert kept_served["recording_url"] == RECORDING_URL
        assert kept_served["recording_available"] is True
        assert kept_served["call_summary"] == TEXT_WITH_URL
        assert _rendered(kept_served) == _rendered(
            _fields_payload(CallExecutionSnapshotSerializer(kept_snapshot))
        )


@pytest.mark.parametrize("failure", FAILURES)
def test_a_snapshot_on_its_own_serves_no_url_where_the_lookup_fails(
    organization, workspace, monkeypatch, failure
):
    _, (call,) = _run(organization, workspace, "full")
    snapshot = _quoting_snapshot(call)
    _break_the_lookup(monkeypatch, failure)

    data = CallExecutionSnapshotSerializer(snapshot).data

    assert data["recording_url"] is None
    assert data["stereo_recording_url"] is None
    assert data["recording_available"] is False
    _assert_no_url(data)


def _fresh_serializer_logger(monkeypatch):
    """A logger of the serializers' module not yet bound, so ``capture_logs``
    sees its events whatever an earlier test of the session bound it to."""
    name = "simulate.serializers.test_execution"
    monkeypatch.setattr(f"{name}.logger", structlog.get_logger(name))


def test_rerun_snapshots_that_cannot_be_read_are_logged_by_type_only(
    organization, workspace, caplog, monkeypatch
):
    _, (call,) = _run(organization, workspace, None)
    _quoting_snapshot(call)
    _fresh_serializer_logger(monkeypatch)

    with capture_logs() as logs:
        data = CallExecutionDetailSerializer(
            call, context={"snapshots_by_call": _UnreadableSnapshots()}
        ).data

    assert data["rerun_snapshots"] == []
    events = [
        entry for entry in logs if entry["event"] == "rerun_snapshots_unavailable"
    ]
    assert len(events) == 1
    assert events[0]["error_type"] == "RuntimeError"
    assert events[0]["call_execution_id"] == str(call.id)
    assert PLANTED_ERROR_TEXT not in str(logs)
    assert PLANTED_ERROR_TEXT not in caplog.text


def test_error_localizer_tasks_that_cannot_be_read_are_logged_by_type_only(
    monkeypatch, caplog
):
    from model_hub.selectors import error_localizer

    def unreadable(*_args, **_kwargs):
        raise RuntimeError(PLANTED_ERROR_TEXT)

    monkeypatch.setattr(
        error_localizer, "list_error_localizer_tasks_for_call_execution", unreadable
    )
    _fresh_serializer_logger(monkeypatch)
    call_id = str(uuid.uuid4())

    with capture_logs() as logs:
        # A grouped row is served as a dict.
        tasks = CallExecutionSerializer().get_error_localizer_tasks({"id": call_id})

    assert tasks == []
    events = [
        entry for entry in logs if entry["event"] == "error_localizer_tasks_unavailable"
    ]
    assert len(events) == 1
    assert events[0]["error_type"] == "RuntimeError"
    assert events[0]["call_execution_id"] == call_id
    assert PLANTED_ERROR_TEXT not in str(logs)
    assert PLANTED_ERROR_TEXT not in caplog.text


# --- Call detail ----------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_call_cuts_its_recording_out_of_a_sentence_where_none_is_kept(
    organization, workspace, level
):
    # A summary that quotes the call's own recording inside a sentence: the
    # recording is cut out and the rest of the sentence is served, as the
    # calls export serves the same text.
    summary = f"Listen at {RECORDING_URL}. The caller asked to rebook."
    _, (call,) = _run(organization, workspace, level)
    CallExecution.objects.filter(id=call.id).update(call_summary=summary)
    call.refresh_from_db()

    data = CallExecutionSerializer(call).data

    assert RECORDING_URL not in data["call_summary"]
    assert "The caller asked to rebook." in data["call_summary"]
    # A run that keeps its recordings is served as before.
    for kept in _kept_calls(organization, workspace):
        CallExecution.objects.filter(id=kept.id).update(call_summary=summary)
        kept.refresh_from_db()
        serializer = CallExecutionSerializer(kept)
        assert _rendered(serializer.data) == _rendered(_fields_payload(serializer))
        assert serializer.data["call_summary"] == summary


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_call_detail_leaves_its_recordings_out_of_every_field_where_none_is_kept(
    organization, workspace, level
):
    # The call's own recording, held in its provider data, quoted by a tool
    # output under a key that names no recording.
    replay = {"replay": {"name": "Replay", "value": PROVIDER_RECORDING_URLS[0]}}
    _, (call,) = _run(organization, workspace, level)
    CallExecution.objects.filter(id=call.id).update(tool_outputs=replay)
    call.refresh_from_db()

    data = CallExecutionDetailSerializer(call, context={"detail_mode": True}).data

    assert data["audio_url"] is None
    assert data["recordings"] == {}
    assert data["tool_outputs"] == {"replay": {"name": "Replay"}}
    for url in ALL_RECORDING_URLS:
        assert url not in str(data)
    # A run that keeps its recordings is served as before.
    for kept in _kept_calls(organization, workspace):
        CallExecution.objects.filter(id=kept.id).update(tool_outputs=replay)
        kept.refresh_from_db()
        serializer = CallExecutionDetailSerializer(kept, context={"detail_mode": True})
        assert _rendered(serializer.data) == _rendered(_fields_payload(serializer))
        assert serializer.data["audio_url"] == RECORDING_URL
        assert serializer.data["tool_outputs"] == replay


@pytest.mark.parametrize("failure", FAILURES)
def test_the_call_detail_serves_no_recording_where_the_lookup_fails(
    organization, workspace, monkeypatch, failure
):
    call, _, eval_config_id = _localized_call(organization, workspace, "full")
    _quoting_snapshot(call)
    _break_the_lookup(monkeypatch, failure)

    data = CallExecutionDetailSerializer(
        call, context=_eval_context(eval_config_id)
    ).data

    assert data["audio_url"] is None
    assert data["recordings"] == {}
    (snapshot,) = data["rerun_snapshots"]
    assert snapshot["recording_url"] is None
    assert snapshot["recording_available"] is False
    _assert_no_url(snapshot)
    metric = data["eval_metrics"][eval_config_id]
    assert metric["input_data"] == {}
    _assert_no_url(metric)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_eval_metrics_merge_the_localizer_state_without_sources_where_none_is_kept(
    organization, workspace, level
):
    call, _, eval_config_id = _localized_call(organization, workspace, level)

    data = CallExecutionDetailSerializer(
        call, context=_eval_context(eval_config_id)
    ).data

    metric = data["eval_metrics"][eval_config_id]
    assert _localizer_state(metric) == {
        "error_analysis": _withheld_analysis(),
        "error_localizer_status": ErrorLocalizerStatus.COMPLETED,
        "error_localizer_message": TEXT_WITHOUT_URL,
        "selected_input_key": "voice_recording",
        "input_data": {},
        "input_types": {"voice_recording": "audio", "transcript": "text"},
    }
    _assert_no_url(metric)
    # A run that keeps its recordings merges the task state as before.
    for kept_level in KEPT_LEVELS:
        kept, _, kept_config_id = _localized_call(organization, workspace, kept_level)
        serializer = CallExecutionDetailSerializer(
            kept, context=_eval_context(kept_config_id)
        )
        kept_metric = serializer.data["eval_metrics"][kept_config_id]
        assert _localizer_state(kept_metric) == {
            "error_analysis": _analysis(),
            "error_localizer_status": ErrorLocalizerStatus.COMPLETED,
            "error_localizer_message": TEXT_WITH_URL,
            "selected_input_key": "voice_recording",
            "input_data": {
                "voice_recording": RECORDING_URL,
                "transcript": TEXT_WITH_URL,
            },
            "input_types": {"voice_recording": "audio", "transcript": "text"},
        }
        assert _rendered(serializer.data) == _rendered(_fields_payload(serializer))


# --- Test executions ------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_test_execution_serves_its_calls_without_urls_where_none_is_kept(
    organization, workspace, level
):
    test_execution, calls = _run(organization, workspace, level, calls=2)
    for call in calls:
        _localizer_task(call, organization, workspace)

    data = ExecutionSerializer(test_execution).data

    assert {str(served["id"]) for served in data["calls"]} == {
        str(call.id) for call in calls
    }
    for served in data["calls"]:
        assert served["recording_url"] is None
        assert served["stereo_recording_url"] is None
        _assert_no_url(served["provider_call_data"])
        _assert_no_url(served["call_metadata"])
        (task,) = served["error_localizer_tasks"]
        assert task["input_data"] == {}
        _assert_no_url(task)
    # A run that keeps its recordings serves its calls as before.
    for kept in _kept_calls(organization, workspace):
        _localizer_task(kept, organization, workspace)
        (served,) = ExecutionSerializer(kept.test_execution).data["calls"]
        fresh = CallExecution.objects.get(id=kept.id)
        assert _rendered(served) == _rendered(
            _fields_payload(CallExecutionSerializer(fresh))
        )
        assert served["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("failure", FAILURES)
def test_a_test_execution_serves_no_recording_of_its_calls_where_the_lookup_fails(
    organization, workspace, monkeypatch, failure
):
    test_execution, _ = _run(organization, workspace, "full", calls=3)
    _break_the_lookup(monkeypatch, failure)

    data = ExecutionSerializer(test_execution).data

    assert len(data["calls"]) == 3
    for served in data["calls"]:
        assert served["recording_url"] is None
        _assert_no_url(served["provider_call_data"])
        _assert_no_url(served["call_metadata"])


@pytest.mark.parametrize("failure", list(FAILURE_ERRORS))
def test_a_failed_lookup_is_asked_once_for_the_whole_response(
    organization, workspace, monkeypatch, failure
):
    test_execution, _ = _run(organization, workspace, "full", calls=3)
    asked = _break_the_lookup(monkeypatch, failure)

    data = ExecutionSerializer(test_execution).data

    assert [served["recording_url"] for served in data["calls"]] == [None] * 3
    assert len(asked) == 1
