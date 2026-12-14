"""Recording gates fail closed when an environment's artifact level is unknown.

Every recording gate reads ``simulate.services.harness_evals.recordings_kept``.
An unrecognised non-empty artifact level counts as keeping no recordings across
every gate, while ``None`` (no owning harness environment) and ``""`` (legacy
jobs from before artifact levels existed) remain kept.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.tests.test_eval_playground_call_recording_gate import (
    ALL_RECORDING_URLS,
    RECORDING_URL,
    STEREO_URL,
    _provider_call_data,
)
from model_hub.views import separate_evals as playground
from simulate.models.test_execution import CallExecution
from simulate.serializers.test_execution import (
    CallExecutionDetailSerializer,
    CallExecutionSerializer,
    CallExecutionSnapshotSerializer,
)
from simulate.services.harness_evals import (
    EvalSelectionRefused,
    harness_artifact_level,
    recordings_kept,
    require_recording_if_mapped,
)
from simulate.tests.test_call_recording_read_paths import _own, _snapshot, _voice_run
from simulate.utils import recording_visibility
from simulate.utils.session_comparison import RECORDING_ATTR_KEYS
from tracer.services.simulation_recordings import PageRecordingGate
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

pytestmark = pytest.mark.django_db

UNKNOWN_LEVEL = "no-such-level"
BASELINE_URL = "https://baseline.example.test/replay-stereo.wav"
COMPARISON_VIEW = "simulate.views.session_comparison_chat_sim"
BASELINE_SPAN = {"span_attributes": {RECORDING_ATTR_KEYS["stereo"]: BASELINE_URL}}
LOOKUP_URL = "https://tools.example.test/orders/AB-1"


def _assert_no_recording(payload):
    served = json.dumps(payload, default=str)
    for url in ALL_RECORDING_URLS:
        assert url not in served


def _call_with_tools(organization, workspace, level):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    provider_call_data = _provider_call_data()
    provider_call_data["livekit"] = {
        "tool_calls": [
            {
                "name": "play_back",
                "arguments": {"clip": RECORDING_URL},
                "result": {"status": "played"},
            },
            {
                "name": "lookup_order",
                "arguments": {"order_id": "AB-1", "page": LOOKUP_URL},
                "result": {"status": "shipped"},
            },
        ]
    }
    CallExecution.objects.filter(id=call.id).update(
        provider_call_data=provider_call_data
    )
    return call


def _replayed_call(organization, workspace, user, level):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    dataset = Dataset.no_workspace_objects.create(
        name=f"Unknown Level Replay {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    row = Row.objects.create(
        dataset=dataset, order=0, metadata={"trace_id": "baseline-trace"}
    )
    CallExecution.objects.filter(id=call.id).update(row_id=row.id)
    call.refresh_from_db()
    return call


# --- Shared helper and legacy None/"" decision ---------------------------------


@pytest.mark.parametrize(
    "level",
    ["no-such-level", "standard", "summary", "none", "minimal", "FULL", "   "],
)
def test_recordings_kept_fails_closed_for_unknown_levels(level):
    assert recordings_kept(level) is False


@pytest.mark.parametrize("level", ["full", "traces-and-recordings", "", None])
def test_recordings_kept_allows_recording_levels_and_legacy_none_or_empty(level):
    assert recordings_kept(level) is True


def test_strictest_level_and_visibility_helpers_fail_closed_for_unknown_level(
    organization, workspace
):
    unknown_run, unknown_exec, (unknown_call,) = _voice_run(organization, workspace)
    _own(unknown_run, "full", organization, workspace)
    _own(unknown_run, UNKNOWN_LEVEL, organization, workspace)

    legacy_run, legacy_exec, (legacy_call,) = _voice_run(organization, workspace)
    _own(legacy_run, "", organization, workspace)

    unowned_run, unowned_exec, (unowned_call,) = _voice_run(organization, workspace)

    exec_kept = recording_visibility.execution_recordings_kept
    linked_kept = recording_visibility.linked_call_recordings_kept

    assert harness_artifact_level(unknown_run.id) == UNKNOWN_LEVEL
    assert recording_visibility.run_test_recordings_kept(unknown_run.id) is False
    assert recording_visibility.call_recordings_kept(unknown_call) is False
    memo = recording_visibility.prime_recordings_kept(
        [unknown_call, legacy_call, unowned_call]
    )
    assert recording_visibility.call_recordings_kept(unknown_call, memo) is False
    assert exec_kept(unknown_exec.id, organization) is False
    assert linked_kept(unknown_call.id, organization) is False

    # Legacy empty level and unowned runs (None) remain kept.
    assert harness_artifact_level(legacy_run.id) == ""
    assert harness_artifact_level(unowned_run.id) is None
    for run, execution, call in (
        (legacy_run, legacy_exec, legacy_call),
        (unowned_run, unowned_exec, unowned_call),
    ):
        assert recording_visibility.run_test_recordings_kept(run.id) is True
        assert recording_visibility.call_recordings_kept(call, memo) is True
        assert exec_kept(execution.id, organization) is True
        assert linked_kept(call.id, organization) is True


# --- Serializers gate (simulate/serializers/test_execution.py) -----------------


def test_serializers_serve_no_recording_for_unknown_level(organization, workspace):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, UNKNOWN_LEVEL, organization, workspace)
    snapshot = _snapshot(call)

    row_data = CallExecutionSerializer(call).data
    assert row_data["recording_url"] is None
    assert row_data["stereo_recording_url"] is None
    _assert_no_recording(row_data)

    serializer = CallExecutionDetailSerializer(call, context={"detail_mode": True})
    detail_data = serializer.data
    assert detail_data["audio_url"] is None
    assert detail_data["recordings"] == {}
    assert detail_data["rerun_snapshots"][0]["recording_url"] is None
    assert detail_data["rerun_snapshots"][0]["stereo_recording_url"] is None
    _assert_no_recording(detail_data)

    snapshot_data = CallExecutionSnapshotSerializer(snapshot).data
    assert snapshot_data["recording_url"] is None
    assert snapshot_data["stereo_recording_url"] is None
    _assert_no_recording(snapshot_data)

    # Legacy empty level still serves recordings.
    legacy_run, _, (legacy_call,) = _voice_run(organization, workspace)
    _own(legacy_run, "", organization, workspace)
    legacy_data = CallExecutionSerializer(legacy_call).data
    assert legacy_data["recording_url"] == RECORDING_URL


# --- v3 call detail gate (simulate/views/run_results_v3.py) --------------------


def test_v3_call_detail_serves_no_recording_for_unknown_level(
    auth_client, organization, workspace
):
    call = _call_with_tools(organization, workspace, UNKNOWN_LEVEL)

    response = auth_client.get(f"/simulate/v3/call-executions/{call.id}/")

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["audio_url"] is None
    assert body["recordings"] == {}
    _assert_no_recording(body)
    assert "://" not in json.dumps(body["function_calls"], default=str)

    # Legacy empty level still serves the recording.
    legacy_call = _call_with_tools(organization, workspace, "")
    legacy_url = f"/simulate/v3/call-executions/{legacy_call.id}/"
    legacy_response = auth_client.get(legacy_url)
    assert legacy_response.status_code == status.HTTP_200_OK, legacy_response.content
    assert legacy_response.json()["audio_url"] == RECORDING_URL


# --- Run test views gate (simulate/views/run_test.py) --------------------------


def test_run_test_views_serve_no_recording_for_unknown_level(
    auth_client, organization, workspace
):
    run_test, test_execution, (call,) = _voice_run(organization, workspace)
    _own(run_test, UNKNOWN_LEVEL, organization, workspace)
    snapshot = _snapshot(call)

    detail = auth_client.get(f"/simulate/call-executions/{call.id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.data
    assert detail.data["audio_url"] is None
    assert detail.data["recordings"] == {}
    _assert_no_recording(detail.data)

    run_calls = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")
    assert run_calls.status_code == status.HTTP_200_OK, run_calls.data
    _assert_no_recording(run_calls.data["results"])

    run_test_url = f"/simulate/run-tests/{run_test.id}/call-executions/"
    run_test_calls = auth_client.get(run_test_url)
    assert run_test_calls.status_code == status.HTTP_200_OK, run_test_calls.data
    ids = {str(row["id"]) for row in run_test_calls.data["results"]}
    assert {str(call.id), str(snapshot.id)} <= ids
    _assert_no_recording(run_test_calls.data["results"])

    voice_list = auth_client.get("/simulate/api/call-executions/")
    assert voice_list.status_code == status.HTTP_200_OK, voice_list.data
    matched = [
        row for row in voice_list.data["results"] if str(row["id"]) == str(call.id)
    ]
    assert len(matched) == 1
    assert matched[0]["recording_url"] is None
    assert matched[0]["stereo_recording_url"] is None
    _assert_no_recording(matched)


# --- Session comparison gate (simulate/views/session_comparison_chat_sim.py) ---


def test_session_comparison_serves_no_simulated_recording_for_unknown_level(
    auth_client, organization, workspace, user
):
    call = _replayed_call(organization, workspace, user, UNKNOWN_LEVEL)
    legacy_call = _replayed_call(organization, workspace, user, "")

    with (
        patch(
            f"{COMPARISON_VIEW}.fetch_voice_conversation_span",
            return_value=BASELINE_SPAN,
        ),
        patch(
            f"{COMPARISON_VIEW}.fetch_voice_trace_comparison_metrics",
            return_value=[],
        ),
        patch(
            f"{COMPARISON_VIEW}.fetch_voice_trace_comparison_transcripts",
            return_value={
                "base_session_transcripts": [],
                "comparison_call_transcripts": [],
            },
        ),
    ):
        response = auth_client.get(
            f"/simulate/call-executions/{call.id}/session-comparison/"
        )
        legacy_response = auth_client.get(
            f"/simulate/call-executions/{legacy_call.id}/session-comparison/"
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["comparison_recordings"] == {
        "baseline": {"stereo": BASELINE_URL},
        "simulated": {},
    }
    served = response.content.decode()
    assert RECORDING_URL not in served
    assert STEREO_URL not in served

    assert legacy_response.status_code == status.HTTP_200_OK, legacy_response.content
    legacy_recordings = legacy_response.json()["result"]["comparison_recordings"]
    assert legacy_recordings["simulated"]["stereo"] == STEREO_URL


# --- Tracer, eval playground, and eval selection gates -------------------------


def test_tracer_gate_withholds_unknown_level_call(organization, workspace):
    unknown_run, _, (unknown_call,) = _voice_run(organization, workspace)
    _own(unknown_run, UNKNOWN_LEVEL, organization, workspace)
    legacy_run, _, (legacy_call,) = _voice_run(organization, workspace)
    _own(legacy_run, "", organization, workspace)

    unknown_span = {
        "recording_url": RECORDING_URL,
        "call.status": "ended",
        SIMULATION_MARK_KEY: str(unknown_call.id),
    }
    legacy_span = {
        "recording_url": RECORDING_URL,
        "call.status": "ended",
        SIMULATION_MARK_KEY: str(legacy_call.id),
    }

    gate = PageRecordingGate(organization, [unknown_span, legacy_span])

    assert gate.withholds(unknown_span)
    assert RECORDING_URL not in json.dumps(gate.attributes(unknown_span))
    assert not gate.withholds(legacy_span)


def test_playground_and_eval_selection_gates_fail_closed_for_unknown_level(
    organization, workspace, user
):
    unknown_run, _, (unknown_call,) = _voice_run(organization, workspace)
    _own(unknown_run, UNKNOWN_LEVEL, organization, workspace)
    legacy_run, _, (legacy_call,) = _voice_run(organization, workspace)
    _own(legacy_run, "", organization, workspace)

    request = SimpleNamespace(
        workspace=workspace,
        organization=organization,
        user=user,
    )
    loaded_unknown = playground.load_playground_call(
        request, organization, str(unknown_call.id)
    )
    assert loaded_unknown is not None
    assert loaded_unknown.keeps_recordings is False
    assert "recording_url" not in loaded_unknown.context
    refusal = playground.playground_recording_refusal(
        loaded_unknown, {"audio": RECORDING_URL}
    )
    assert refusal is not None

    loaded_legacy = playground.load_playground_call(
        request, organization, str(legacy_call.id)
    )
    assert loaded_legacy is not None
    assert loaded_legacy.keeps_recordings is True
    assert loaded_legacy.context["recording_url"] == RECORDING_URL
    legacy_refusal = playground.playground_recording_refusal(
        loaded_legacy, {"audio": RECORDING_URL}
    )
    assert legacy_refusal is None

    mapping = {"input_audio": "voice_recording"}
    with pytest.raises(EvalSelectionRefused):
        require_recording_if_mapped("audio_eval", mapping, UNKNOWN_LEVEL)
    require_recording_if_mapped("audio_eval", mapping, "")
    require_recording_if_mapped("audio_eval", mapping, None)
