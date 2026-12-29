"""Call responses of a run test's read paths, by whether the run keeps recordings.

Where the harness environment that owns a run keeps no recordings, the voice
call list, the status update's response, the run test's call list with its
rerun snapshots, a run's call rows, the call detail with its provider
attributes, the calls CSV and the optimiser analysis serve no recording of
the run's calls. A row is served without the call's own recordings under any
key; the call detail's provider attributes and the optimiser analysis are
served with no URL at all, whichever provider payload or result shape they
hold. A run that keeps recordings, and a run no environment owns, are served
as they always were.

Where whether a run keeps recordings cannot be answered (an error, or a
statement timeout), none of its recordings is served: a page of calls, and a
page of runs with their calls, is answered with a fixed error that names no
detail of it, and the CSV and the analysis are served as for a run that keeps
none.
"""

import json
import uuid
from datetime import timedelta
from urllib.parse import quote, unquote

import pytest
from django.db import OperationalError
from django.utils import timezone
from rest_framework import status

from simulate.models import (
    AgentDefinition,
    AgentOptimiser,
    AgentOptimiserRun,
    HostedHarnessJob,
    Scenarios,
)
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.services import harness_evals
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_hosted_harness_channels import _payload
from simulate.utils.agent_optimiser import _OPTIMISER_RUN_GIVE_UP
from tracer.utils.observability_provider import flatten_provider_call_attributes
from tracer.utils.vapi import _extract_eval_attributes

pytestmark = pytest.mark.django_db

NO_RECORDING_LEVELS = ("metadata-only", "traces")

RECORDING_URL = "https://recordings.example.test/call-combined.wav"
STEREO_URL = "https://recordings.example.test/call-stereo.wav"
# Recording URLs held in the call's provider data.
PROVIDER_RECORDING_URLS = (
    "https://recordings.example.test/provider-combined.wav",
    "https://recordings.example.test/provider-artifact-mono.wav",
)
# Recording URLs held in the call's metadata, under recording-source keys.
METADATA_RECORDING_URLS = (
    "https://recordings.example.test/hosted-assistant.wav",
    "https://recordings.example.test/alk-combined.wav",
    "https://recordings.example.test/provider-stereo.wav",
    "https://recordings.example.test/metadata-stereo.wav",
)
ALL_RECORDING_URLS = (
    RECORDING_URL,
    STEREO_URL,
    *PROVIDER_RECORDING_URLS,
    *METADATA_RECORDING_URLS,
)
# The call's recording with its slashes escaped, as a JSON encoder writes it.
ESCAPED_RECORDING_URL = RECORDING_URL.replace("/", "\\/")
# URLs that are none of the call's recordings.
MIRROR_URL = "https://mirror.example.test/copy-of-the-call.wav"
OTHER_URL = "https://docs.example.test/booking-policy"

# Ways the artifact level lookup can fail, and the text each one carries.
FAILURES = {
    "statement-timeout": OperationalError(
        "canceling statement due to statement timeout"
    ),
    "error": RuntimeError("artifact level lookup failed"),
}
FAILURE_TEXTS = ("statement timeout", "lookup failed")
UNAVAILABLE = "temporarily unavailable"


def _call_metadata():
    hosted, alk, provider, stereo = METADATA_RECORDING_URLS
    return {
        "agent_description": "Books tables for a restaurant",
        "language": "en",
        "hosted_harness_artifacts": {"recording_assistant": {"url": hosted}},
        "alk_recording_artifacts": {"recording_combined": {"url": alk}},
        "vapi": {"recording": {"stereo": provider}},
        "stereo_recording_url": stereo,
        "harness_outcome_status": "completed",
    }


def _provider_call_data():
    combined, mono = PROVIDER_RECORDING_URLS
    return {
        "vapi": {
            "recording": {"combined": combined},
            "artifact": {"recording": {"mono": {"combinedUrl": mono}}},
            "endedReason": "customer-ended-call",
            # A URL that is not a recording.
            "webCallUrl": "https://provider.example.test/web-call",
        }
    }


def _tool_outputs():
    """A tool output that quotes one of the call's provider recordings."""
    return {
        "lookup": {
            "name": "Lookup",
            "value": PROVIDER_RECORDING_URLS[0],
            "reason": "Found",
        }
    }


def _assert_tool_output_withheld(tool_outputs):
    """The quoted recording is not served; the rest of the output is."""
    lookup = tool_outputs["lookup"]
    assert not lookup.get("value")
    assert lookup["name"] == "Lookup"
    assert lookup["reason"] == "Found"


def _voice_run(
    organization,
    workspace,
    calls=1,
    provider_call_data=None,
    tool_outputs=None,
    call_status=CallExecution.CallStatus.COMPLETED,
):
    if provider_call_data is None:
        provider_call_data = _provider_call_data()
    suffix = uuid.uuid4().hex[:8]
    agent = AgentDefinition.objects.create(
        agent_name=f"Recording Response Agent {suffix}",
        inbound=True,
        description="Agent for recording response tests.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator = SimulatorAgent.objects.create(
        name=f"Recording Response Simulator {suffix}",
        prompt="Simulate a customer.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
    )
    scenario = Scenarios.objects.create(
        name=f"Recording Response Scenario {suffix}",
        description="Scenario for recording response tests.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        simulator_agent=simulator,
    )
    run_test = RunTest.objects.create(
        name=f"Recording Response Run {suffix}",
        description="Run for recording response tests.",
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = SimTestExecution.objects.create(
        run_test=run_test,
        status=SimTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=calls,
        completed_calls=calls,
        agent_definition=agent,
        simulator_agent=simulator,
    )
    created = [
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+15551234567",
            status=call_status,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            duration_seconds=42,
            recording_url=RECORDING_URL,
            stereo_recording_url=STEREO_URL,
            provider_call_data=provider_call_data,
            call_metadata=_call_metadata(),
            tool_outputs=tool_outputs,
        )
        for _ in range(calls)
    ]
    return run_test, test_execution, created


def _own(run_test, level, organization, workspace):
    """Have a harness environment own ``run_test`` at ``level``; None owns it not."""
    if level is None:
        return
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"recording-response-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    HostedHarnessJob._base_manager.filter(id=job.id).update(
        run_test_id=run_test.id, artifact_level=level
    )


def _snapshot(call):
    """A rerun snapshot whose eval evidence quotes the call's own metadata
    recording."""
    return CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        status=call.status,
        recording_url=RECORDING_URL,
        stereo_recording_url=STEREO_URL,
        provider_call_data=_provider_call_data(),
        eval_outputs=_snapshot_eval_outputs(),
    )


def _snapshot_eval_outputs():
    return {
        "quality": {
            "name": "Quality",
            "output": "Pass",
            "reason": "Clear",
            "evidence": METADATA_RECORDING_URLS[0],
        }
    }


def _level_lookups_fail(monkeypatch, failure):
    """Every artifact level lookup raises ``FAILURES[failure]``."""
    error = FAILURES[failure]

    def fail(*args, **kwargs):
        raise error

    for name in ("harness_artifact_level", "harness_artifact_levels"):
        monkeypatch.setattr(harness_evals, name, fail, raising=False)


def _assert_no_recording(payload):
    served = str(payload)
    for url in ALL_RECORDING_URLS:
        assert url not in served


def _strings(value):
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


def _reads_as_url(text):
    """Whether ``text`` holds a URL, its slashes escaped or percent-encoded."""
    for _ in range(3):
        for escaped in ("\\/", "\\u002f", "\\u002F"):
            text = text.replace(escaped, "/")
        text = unquote(text)
    return "://" in text


def _assert_no_url(value):
    assert [text for text in _strings(value) if _reads_as_url(text)] == []


def _assert_withheld_answer(response):
    """A page of calls not served: a fixed error naming no detail of it."""
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    body = response.content.decode()
    assert UNAVAILABLE in body
    for text in FAILURE_TEXTS:
        assert text not in body
    _assert_no_recording(body)


def _rows_of(response, calls):
    ids = {str(call.id) for call in calls}
    return [row for row in response.data["results"] if str(row["id"]) in ids]


# --- Voice call list ------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_call_list_withholds_one_run_and_serves_others_as_stored(
    auth_client, organization, workspace, level
):
    withheld_run, _, withheld = _voice_run(organization, workspace, calls=2)
    _own(withheld_run, level, organization, workspace)
    kept = []
    for kept_level in (None, "full"):
        kept_run, _, calls = _voice_run(organization, workspace)
        _own(kept_run, kept_level, organization, workspace)
        kept.extend(calls)

    response = auth_client.get("/simulate/api/call-executions/?limit=100")

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = _rows_of(response, withheld)
    assert len(rows) == 2
    for row in rows:
        assert row["recording_url"] is None
        assert row["stereo_recording_url"] is None
        vapi = row["provider_call_data"]["vapi"]
        assert vapi["endedReason"] == "customer-ended-call"
    _assert_no_recording(rows)
    kept_rows = _rows_of(response, kept)
    assert len(kept_rows) == 2
    for row in kept_rows:
        assert row["recording_url"] == RECORDING_URL
        assert row["stereo_recording_url"] == STEREO_URL
        assert row["provider_call_data"] == _provider_call_data()
        assert row["call_metadata"] == _call_metadata()


@pytest.mark.parametrize("failure", list(FAILURES))
def test_voice_call_list_is_not_served_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    _voice_run(organization, workspace, calls=2)
    _level_lookups_fail(monkeypatch, failure)

    response = auth_client.get("/simulate/api/call-executions/?limit=100")

    _assert_withheld_answer(response)


# --- Status update response -----------------------------------------------------


def _mark_failed(auth_client, call):
    return auth_client.patch(
        f"/simulate/call-executions/{call.id}/",
        {"status": CallExecution.CallStatus.FAILED.value},
        format="json",
    )


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_status_update_response_withholds_recordings_and_leaves_the_call_stored(
    auth_client, organization, workspace, level
):
    withheld_run, _, (withheld,) = _voice_run(
        organization, workspace, call_status=CallExecution.CallStatus.ONGOING
    )
    _own(withheld_run, level, organization, workspace)
    _, _, (kept,) = _voice_run(
        organization, workspace, call_status=CallExecution.CallStatus.ONGOING
    )

    response = _mark_failed(auth_client, withheld)
    kept_response = _mark_failed(auth_client, kept)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["status"] == CallExecution.CallStatus.FAILED
    assert response.data["recording_url"] is None
    assert response.data["stereo_recording_url"] is None
    _assert_no_recording(response.data)
    # Only the response is shaped: the update and the stored call are as
    # they always were.
    withheld.refresh_from_db()
    assert withheld.status == CallExecution.CallStatus.FAILED
    assert withheld.recording_url == RECORDING_URL
    assert withheld.provider_call_data == _provider_call_data()
    assert withheld.call_metadata == _call_metadata()
    assert kept_response.status_code == status.HTTP_200_OK, kept_response.data
    assert kept_response.data["recording_url"] == RECORDING_URL
    assert kept_response.data["provider_call_data"] == _provider_call_data()
    assert kept_response.data["call_metadata"] == _call_metadata()


@pytest.mark.parametrize("failure", list(FAILURES))
def test_status_update_applies_but_is_not_served_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    _, _, (call,) = _voice_run(
        organization, workspace, call_status=CallExecution.CallStatus.ONGOING
    )
    _level_lookups_fail(monkeypatch, failure)

    response = _mark_failed(auth_client, call)

    _assert_withheld_answer(response)
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.FAILED


# --- Run test call list and its rerun snapshots ---------------------------------


def _run_test_rows(auth_client, run_test, call, snapshot):
    response = auth_client.get(f"/simulate/run-tests/{run_test.id}/call-executions/")
    assert response.status_code == status.HTTP_200_OK, response.data
    rows = {str(row["id"]): row for row in response.data["results"]}
    return rows[str(call.id)], rows[str(snapshot.id)]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_run_test_call_list_withholds_the_calls_recordings_under_any_key(
    auth_client, organization, workspace, level
):
    withheld_run, _, (withheld,) = _voice_run(
        organization, workspace, tool_outputs=_tool_outputs()
    )
    _own(withheld_run, level, organization, workspace)
    withheld_snapshot = _snapshot(withheld)
    kept_run, _, (kept,) = _voice_run(
        organization, workspace, tool_outputs=_tool_outputs()
    )
    kept_snapshot = _snapshot(kept)

    call_row, snapshot_row = _run_test_rows(
        auth_client, withheld_run, withheld, withheld_snapshot
    )
    kept_call_row, kept_snapshot_row = _run_test_rows(
        auth_client, kept_run, kept, kept_snapshot
    )

    # The call row leaves out a provider recording a tool output quotes.
    assert call_row["audio_url"] is None
    _assert_tool_output_withheld(call_row["tool_outputs"])
    _assert_no_recording(call_row)
    # The snapshot row leaves out the call's metadata recording its eval
    # evidence quotes, and keeps the shape of its recordings.
    assert snapshot_row["is_snapshot"] is True
    assert snapshot_row["audio_url"] is None
    assert snapshot_row["recordings"] == {
        "mono": {"combined_url": None, "customer_url": None, "assistant_url": None},
        "stereo_url": None,
    }
    quality = snapshot_row["eval_outputs"]["quality"]
    assert not quality.get("evidence")
    assert quality["name"] == "Quality"
    assert quality["output"] == "Pass"
    assert quality["reason"] == "Clear"
    _assert_no_recording(snapshot_row)
    # A run that keeps recordings is served as stored.
    assert kept_call_row["audio_url"] == RECORDING_URL
    assert kept_call_row["tool_outputs"] == _tool_outputs()
    assert kept_snapshot_row["audio_url"] == RECORDING_URL
    assert kept_snapshot_row["recordings"] == {
        "mono": {
            "combined_url": RECORDING_URL,
            "customer_url": None,
            "assistant_url": None,
        },
        "stereo_url": STEREO_URL,
    }
    assert kept_snapshot_row["eval_outputs"] == _snapshot_eval_outputs()


@pytest.mark.parametrize("failure", list(FAILURES))
def test_run_test_call_list_is_not_served_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _snapshot(call)
    _level_lookups_fail(monkeypatch, failure)

    response = auth_client.get(f"/simulate/run-tests/{run_test.id}/call-executions/")

    _assert_withheld_answer(response)


# --- A run's call rows ----------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_run_call_rows_withhold_the_calls_recordings_under_any_key(
    auth_client, organization, workspace, level
):
    withheld_run, withheld_execution, withheld = _voice_run(
        organization, workspace, calls=2, tool_outputs=_tool_outputs()
    )
    _own(withheld_run, level, organization, workspace)
    _, kept_execution, kept = _voice_run(
        organization, workspace, tool_outputs=_tool_outputs()
    )

    response = auth_client.get(f"/simulate/test-executions/{withheld_execution.id}/")
    kept_response = auth_client.get(f"/simulate/test-executions/{kept_execution.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = _rows_of(response, withheld)
    assert len(rows) == 2
    for row in rows:
        assert row["audio_url"] is None
        _assert_tool_output_withheld(row["tool_outputs"])
    _assert_no_recording(rows)
    assert kept_response.status_code == status.HTTP_200_OK, kept_response.data
    (kept_row,) = _rows_of(kept_response, kept)
    assert kept_row["audio_url"] == RECORDING_URL
    assert kept_row["tool_outputs"] == _tool_outputs()


@pytest.mark.parametrize("failure", list(FAILURES))
def test_run_call_rows_are_not_served_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    _, test_execution, _ = _voice_run(organization, workspace, calls=2)
    _level_lookups_fail(monkeypatch, failure)

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    _assert_withheld_answer(response)


# --- Run list with its nested calls ---------------------------------------------


@pytest.mark.parametrize("failure", list(FAILURES))
def test_run_list_is_not_served_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    # A run no environment owns, which would keep its recordings.
    _voice_run(organization, workspace, calls=2)
    _level_lookups_fail(monkeypatch, failure)

    response = auth_client.get("/simulate/api/test-executions/?limit=100")

    _assert_withheld_answer(response)


# --- Call detail and its provider attributes ------------------------------------

# A marker every provider payload carries: a value that is no URL, kept on a
# withheld call.
MARKER = "kept-value"


def _provider_payloads():
    """A raw call payload of each provider the call detail reads.

    Each holds the call's recording, the same recording spelt with escaped
    slashes under a key that names none, and a URL that is no recording of
    the call. ``livekit`` has no normalizer: the raw payload is served.
    """
    return {
        "vapi": {
            **_provider_call_data()["vapi"],
            "artifactLink": ESCAPED_RECORDING_URL,
            "mirror": MIRROR_URL,
            "marker": MARKER,
        },
        "retell": {
            "call_id": "retell-call",
            "call_status": "ended",
            "recording_url": RECORDING_URL,
            "recording_multi_channel_url": STEREO_URL,
            "disconnection_reason": "user_hangup",
            "metadata": {"artifact_link": ESCAPED_RECORDING_URL, "mirror": MIRROR_URL},
            "marker": MARKER,
        },
        "eleven_labs": {
            "conversation_id": "eleven-labs-call",
            "status": "done",
            "transcript": [{"role": "user", "message": "Hello"}],
            "metadata": {
                "call_duration_secs": 12,
                "audio": ESCAPED_RECORDING_URL,
                "mirror": MIRROR_URL,
            },
            "marker": MARKER,
        },
        "bland": {
            "call_id": "bland-call",
            "status": "completed",
            "recording_url": RECORDING_URL,
            "transcripts": [{"user": "user", "text": "Hello"}],
            "artifact_link": ESCAPED_RECORDING_URL,
            "mirror": MIRROR_URL,
            "marker": MARKER,
        },
        "twilio": {
            "sid": "twilio-call",
            "status": "completed",
            "to": "+15551234567",
            "duration": "30",
            "media": ESCAPED_RECORDING_URL,
            "uri": MIRROR_URL,
            "marker": MARKER,
        },
        "livekit": {
            "room": "livekit-room",
            "egress": {"file": ESCAPED_RECORDING_URL},
            "mirror": MIRROR_URL,
            "marker": MARKER,
        },
    }


PROVIDERS = list(_provider_payloads())


def _expected_attributes(call):
    """The provider attributes the call detail has always served for ``call``."""
    provider, payload = next(iter(call.provider_call_data.items()))
    if provider == "vapi":
        return _extract_eval_attributes(payload, include_call_logs=False)
    return flatten_provider_call_attributes(provider, payload) or {"raw_log": payload}


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_call_detail_attributes_serve_no_url_where_none_is_kept(
    auth_client, organization, workspace, provider, level
):
    provider_call_data = {provider: _provider_payloads()[provider]}
    withheld_run, _, (withheld,) = _voice_run(
        organization, workspace, provider_call_data=provider_call_data
    )
    _own(withheld_run, level, organization, workspace)
    kept = []
    for kept_level in (None, "full"):
        kept_run, _, (call,) = _voice_run(
            organization, workspace, provider_call_data=provider_call_data
        )
        _own(kept_run, kept_level, organization, workspace)
        kept.append(call)

    response = auth_client.get(f"/simulate/call-executions/{withheld.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["audio_url"] is None
    attributes = response.data["attributes"]
    # No URL at all, the call's recording in any spelling and a URL that is
    # none of its recordings alike; every other value is kept.
    _assert_no_url(attributes)
    _assert_no_recording(response.data)
    assert attributes["raw_log"]["marker"] == MARKER
    withheld.refresh_from_db()
    assert set(attributes) <= set(_expected_attributes(withheld))
    # A run that keeps recordings serves the attributes it always has.
    for call in kept:
        kept_response = auth_client.get(f"/simulate/call-executions/{call.id}/")
        assert kept_response.status_code == status.HTTP_200_OK, kept_response.data
        assert kept_response.data["audio_url"] == RECORDING_URL
        call.refresh_from_db()
        assert kept_response.data["attributes"] == _expected_attributes(call)


@pytest.mark.parametrize("failure", list(FAILURES))
def test_call_detail_is_not_served_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    _, _, (call,) = _voice_run(organization, workspace)
    _level_lookups_fail(monkeypatch, failure)

    response = auth_client.get(f"/simulate/call-executions/{call.id}/")

    _assert_withheld_answer(response)


# --- Calls CSV ------------------------------------------------------------------


def _export(auth_client, test_execution):
    response = auth_client.get(
        f"/simulate/export/{test_execution.id}/?type=testexecution"
    )
    assert response.status_code == status.HTTP_200_OK
    return response.content.decode()


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_csv_export_withholds_one_run_and_exports_another_as_stored(
    auth_client, organization, workspace, level
):
    withheld_run, withheld_execution, _ = _voice_run(
        organization, workspace, tool_outputs=_tool_outputs()
    )
    _own(withheld_run, level, organization, workspace)
    _, kept_execution, _ = _voice_run(
        organization, workspace, tool_outputs=_tool_outputs()
    )

    body = _export(auth_client, withheld_execution)
    kept_body = _export(auth_client, kept_execution)

    assert "Audio URL" in body
    assert "Found" in body
    _assert_no_recording(body)
    assert RECORDING_URL in kept_body
    assert PROVIDER_RECORDING_URLS[0] in kept_body


@pytest.mark.parametrize("failure", list(FAILURES))
def test_csv_export_is_withheld_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    # A run no environment owns, which would keep its recordings.
    _, test_execution, (call,) = _voice_run(
        organization, workspace, tool_outputs=_tool_outputs()
    )
    _level_lookups_fail(monkeypatch, failure)

    body = _export(auth_client, test_execution)

    assert "Audio URL" in body
    assert str(call.id) in body
    assert call.scenario.name in body
    _assert_no_recording(body)


# --- Optimiser analysis ---------------------------------------------------------

OPTIMISER_URL = "/simulate/test-executions/{}/optimiser-analysis/"
# How the latest analysis run is read: finished, or told failed because its
# job is gone.
ANALYSIS_READS = ("finished", "told-failed")


def _analysis_result():
    """An analysis that quotes the run's recordings in several shapes."""
    return {
        "agent_level": {
            "summary": f"The agent stalls; listen to {RECORDING_URL}",
            "recording_url": STEREO_URL,
            "evidence": [OTHER_URL, "Turn 3 interrupts the caller."],
        },
        "calls": [
            {
                "call": "first",
                "notes": json.dumps({"audio": quote(RECORDING_URL, safe="")}),
            }
        ],
    }


def _analysed(test_execution, read):
    optimiser = AgentOptimiser.objects.create(
        name="Optimiser", configuration={"type": "simulation_analysis"}
    )
    SimTestExecution.objects.filter(id=test_execution.id).update(
        agent_optimiser=optimiser
    )
    lost = read == "told-failed"
    statuses = AgentOptimiserRun.OptimiserStatus
    run = AgentOptimiserRun.objects.create(
        agent_optimiser=optimiser,
        input_data={},
        status=statuses.RUNNING if lost else statuses.COMPLETED,
        result=_analysis_result(),
    )
    if lost:
        AgentOptimiserRun.objects.filter(id=run.id).update(
            created_at=timezone.now() - _OPTIMISER_RUN_GIVE_UP - timedelta(minutes=1)
        )


def _analysis(auth_client, test_execution):
    response = auth_client.get(OPTIMISER_URL.format(test_execution.id))
    assert response.status_code == status.HTTP_200_OK, response.json()
    return response.json()["result"]


def _assert_analysis_withheld(result):
    analysis = result["response"]
    _assert_no_url(analysis)
    # Only the URLs are left out of the analysis.
    assert analysis["agent_level"]["summary"].startswith("The agent stalls")
    # The recording is served under no value, whether its key is left out or
    # served empty.
    assert not analysis["agent_level"].get("recording_url")
    assert analysis["agent_level"]["evidence"][1] == "Turn 3 interrupts the caller."
    assert analysis["calls"][0]["call"] == "first"


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("read", ANALYSIS_READS)
def test_optimiser_analysis_serves_no_url_where_none_is_kept(
    auth_client, organization, workspace, read, level
):
    withheld_run, withheld_execution, _ = _voice_run(organization, workspace)
    _own(withheld_run, level, organization, workspace)
    _analysed(withheld_execution, read)
    kept_results = []
    for kept_level in (None, "full"):
        kept_run, kept_execution, _ = _voice_run(organization, workspace)
        _own(kept_run, kept_level, organization, workspace)
        _analysed(kept_execution, read)
        kept_results.append(_analysis(auth_client, kept_execution))

    result = _analysis(auth_client, withheld_execution)

    _assert_analysis_withheld(result)
    expected_status = "failed" if read == "told-failed" else "completed"
    assert result["status"] == expected_status
    # A run that keeps recordings is served the analysis as stored.
    for kept_result in kept_results:
        assert kept_result["response"] == _analysis_result()
        assert kept_result["status"] == expected_status
        assert kept_result.get("message") == result.get("message")


@pytest.mark.parametrize("failure", list(FAILURES))
def test_optimiser_analysis_is_withheld_where_the_level_cannot_be_read(
    auth_client, organization, workspace, monkeypatch, failure
):
    # A run no environment owns, which would keep its recordings.
    _, test_execution, _ = _voice_run(organization, workspace)
    _analysed(test_execution, "finished")
    _level_lookups_fail(monkeypatch, failure)

    result = _analysis(auth_client, test_execution)

    _assert_analysis_withheld(result)
