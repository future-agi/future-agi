"""Recording URLs on the call read paths, by the run's artifact level.

Where the environment that owns a run keeps no recordings, the call detail,
the call lists, rerun snapshots and the CSV export serve no recording URL of
its calls: ``audio_url`` and every recording field read empty, ``recordings``
reads empty, and the recording entries of the provider data and metadata are
left out (``CallExecutionSerializer`` leaves every URL in them out). Everything
else about the call is served as before. A run kept at a level that keeps
recordings, and a run no environment owns, are unchanged. A list page asks
for the level once, not once per row. A payload served without recordings
carries no attachment reference either, at any depth and in JSON held as
text, whichever way it is withheld.
"""

import json
import uuid
from urllib.parse import quote

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    ALL_RECORDING_URLS,
    KEPT_METADATA,
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
    _call_metadata,
    _provider_call_data,
)
from simulate.models import AgentDefinition, HostedHarnessJob, Scenarios
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.serializers.test_execution import (
    CallExecutionDetailSerializer,
    CallExecutionSerializer,
    CallExecutionSnapshotSerializer,
)
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_hosted_harness_channels import _payload
from simulate.utils.ended_reason import CALL_METADATA_SECRET_KEYS
from simulate.utils.recording_visibility import (
    ATTACHMENT_KEY_PREFIX,
    call_recordings_kept,
    is_attachment_reference,
    names_attachment,
    prime_recordings_kept,
    recording_url_key,
    recording_urls_in,
    resolve_provider_call_ids,
    text_without_recordings,
    withhold_every_url,
    withhold_span_payload,
    without_attachment_attributes,
    without_attachment_references,
    without_recordings,
    without_urls,
)

pytestmark = pytest.mark.django_db

KEPT_LEVELS = (None, *RECORDING_LEVELS)


def _voice_run(organization, workspace, calls=1):
    suffix = uuid.uuid4().hex[:8]
    agent = AgentDefinition.objects.create(
        agent_name=f"Recording Read Agent {suffix}",
        inbound=True,
        description="Agent for recording read path tests.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator = SimulatorAgent.objects.create(
        name=f"Recording Read Simulator {suffix}",
        prompt="Simulate a customer.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
    )
    scenario = Scenarios.objects.create(
        name=f"Recording Read Scenario {suffix}",
        description="Scenario for recording read path tests.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        simulator_agent=simulator,
    )
    run_test = RunTest.objects.create(
        name=f"Recording Read Run {suffix}",
        description="Run for recording read path tests.",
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
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            duration_seconds=42,
            recording_url=RECORDING_URL,
            stereo_recording_url=STEREO_URL,
            provider_call_data=_provider_call_data(),
            call_metadata=_call_metadata(),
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
        idempotency_key=f"recording-read-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    HostedHarnessJob._base_manager.filter(id=job.id).update(
        run_test_id=run_test.id, artifact_level=level
    )


def _snapshot(call):
    return CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        status=call.status,
        recording_url=RECORDING_URL,
        stereo_recording_url=STEREO_URL,
        provider_call_data=_provider_call_data(),
    )


def _assert_no_recording(payload):
    served = str(payload)
    for url in ALL_RECORDING_URLS:
        assert url not in served


def _harness_job_queries(captured):
    table = HostedHarnessJob._meta.db_table
    return [query for query in captured.captured_queries if table in query["sql"]]


# --- Serializers ----------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_call_detail_serves_no_recording_where_none_is_kept(
    organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    _snapshot(call)

    data = CallExecutionDetailSerializer(call, context={"detail_mode": True}).data

    assert data["audio_url"] is None
    assert data["recordings"] == {}
    assert len(data["rerun_snapshots"]) == 1
    assert data["rerun_snapshots"][0]["recording_url"] is None
    assert data["rerun_snapshots"][0]["stereo_recording_url"] is None
    _assert_no_recording(data)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_call_detail_keeps_the_recording_where_kept(organization, workspace, level):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    _snapshot(call)

    data = CallExecutionDetailSerializer(call, context={"detail_mode": True}).data

    assert data["audio_url"] == RECORDING_URL
    assert data["recordings"]["combined"] == RECORDING_URL
    assert data["recordings"]["stereo"] == STEREO_URL
    assert data["rerun_snapshots"][0]["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_call_serializer_serves_no_recording_where_none_is_kept(
    organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)

    data = CallExecutionSerializer(call).data

    assert data["recording_url"] is None
    assert data["stereo_recording_url"] is None
    _assert_no_recording(data)
    # Only the URLs are left out: the rest of the call is served.
    for key, value in KEPT_METADATA.items():
        assert data["call_metadata"][key] == value
    assert data["call_metadata"]["harness_outcome_status"] == "completed"
    assert data["provider_call_data"]["vapi"]["endedReason"] == "customer-ended-call"
    assert data["provider_call_data"]["vapi"]["webCallUrl"] == ""
    # The call itself is left as it is.
    call.refresh_from_db()
    assert call.recording_url == RECORDING_URL
    assert call.provider_call_data == _provider_call_data()
    assert call.call_metadata == _call_metadata()


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_call_serializer_keeps_the_recording_where_kept(organization, workspace, level):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)

    data = CallExecutionSerializer(call).data

    assert data["recording_url"] == RECORDING_URL
    assert data["stereo_recording_url"] == STEREO_URL
    assert data["provider_call_data"] == _provider_call_data()
    assert "user_api_key" not in data["call_metadata"]
    assert "customer_livekit_api_secret" not in data["call_metadata"]
    assert data["call_metadata"] == {
        k: v for k, v in _call_metadata().items() if k not in CALL_METADATA_SECRET_KEYS
    }


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_snapshot_on_its_own_serves_no_recording_where_none_is_kept(
    organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)

    data = CallExecutionSnapshotSerializer(_snapshot(call)).data

    assert data["recording_url"] is None
    assert data["stereo_recording_url"] is None
    _assert_no_recording(data)


def test_a_deleted_environment_still_withholds_its_runs_recordings(
    organization, workspace
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    HostedHarnessJob._base_manager.filter(run_test_id=run_test.id).update(deleted=True)

    data = CallExecutionDetailSerializer(call, context={"detail_mode": True}).data

    assert data["audio_url"] is None
    _assert_no_recording(data)


# --- Endpoints ------------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_call_detail_endpoint_serves_no_recording_where_none_is_kept(
    auth_client, organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)

    response = auth_client.get(f"/simulate/call-executions/{call.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["audio_url"] is None
    assert response.data["recordings"] == {}
    # The provider attributes the drawer reads hold no recording either.
    _assert_no_recording(response.data)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_call_detail_endpoint_drops_the_calls_recording_under_any_key(
    auth_client, organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    provider_call_data = _provider_call_data()
    # The call's own recording under provider keys that name none.
    provider_call_data["vapi"]["audioFileUrl"] = RECORDING_URL
    provider_call_data["vapi"]["files"] = [STEREO_URL, "transcript.txt"]
    CallExecution.objects.filter(id=call.id).update(
        provider_call_data=provider_call_data
    )

    response = auth_client.get(f"/simulate/call-executions/{call.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    _assert_no_recording(response.data)
    assert "customer-ended-call" in str(response.data)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_call_detail_endpoint_keeps_the_recording_where_kept(
    auth_client, organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)

    response = auth_client.get(f"/simulate/call-executions/{call.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["audio_url"] == RECORDING_URL
    assert response.data["recordings"]["combined"] == RECORDING_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_run_call_list_serves_no_recording_where_none_is_kept(
    auth_client, organization, workspace, level
):
    run_test, test_execution, calls = _voice_run(organization, workspace, calls=2)
    _own(run_test, level, organization, workspace)

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = [
        row
        for row in response.data["results"]
        if str(row["id"]) in {str(c.id) for c in calls}
    ]
    assert len(rows) == 2
    for row in rows:
        assert row["audio_url"] is None
    _assert_no_recording(response.data["results"])


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_run_call_list_keeps_the_recording_where_kept(
    auth_client, organization, workspace, level
):
    run_test, test_execution, calls = _voice_run(organization, workspace, calls=2)
    _own(run_test, level, organization, workspace)

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = [
        row
        for row in response.data["results"]
        if str(row["id"]) in {str(c.id) for c in calls}
    ]
    assert [row["audio_url"] for row in rows] == [RECORDING_URL, RECORDING_URL]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_run_test_call_list_with_snapshots_serves_no_recording(
    auth_client, organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    snapshot = _snapshot(call)

    response = auth_client.get(f"/simulate/run-tests/{run_test.id}/call-executions/")

    assert response.status_code == status.HTTP_200_OK, response.data
    ids = {str(row["id"]) for row in response.data["results"]}
    assert {str(call.id), str(snapshot.id)} <= ids
    _assert_no_recording(response.data["results"])


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_call_list_serves_no_recording_where_none_is_kept(
    auth_client, organization, workspace, level
):
    run_test, _, calls = _voice_run(organization, workspace, calls=2)
    _own(run_test, level, organization, workspace)

    response = auth_client.get("/simulate/api/call-executions/")

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = [
        row
        for row in response.data["results"]
        if str(row["id"]) in {str(c.id) for c in calls}
    ]
    assert len(rows) == 2
    for row in rows:
        assert row["recording_url"] is None
        assert row["stereo_recording_url"] is None
    _assert_no_recording(rows)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_csv_export_leaves_the_audio_url_empty_where_none_is_kept(
    auth_client, organization, workspace, level
):
    run_test, test_execution, _ = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)

    response = auth_client.get(
        f"/simulate/export/{test_execution.id}/?type=testexecution"
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.content.decode()
    assert "Audio URL" in body
    assert RECORDING_URL not in body


def _quote_recordings_in_tool_outputs(call):
    """Tool output columns that quote the call's recordings in free text,
    beside a URL that is no recording."""
    CallExecution.objects.filter(id=call.id).update(
        tool_outputs={
            "lookup": {
                "name": "Lookup",
                "value": f"Listen to {RECORDING_URL}.",
                "reason": (
                    f"{quote(STEREO_URL, safe='')} and "
                    "https://docs.example.test/booking-policy"
                ),
            },
            "replay": {"name": "Replay", "value": STEREO_URL, "reason": ""},
        }
    )


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_csv_export_leaves_a_recording_quoted_in_any_column_out_where_none_is_kept(
    auth_client, organization, workspace, level
):
    run_test, test_execution, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    _quote_recordings_in_tool_outputs(call)

    response = auth_client.get(
        f"/simulate/export/{test_execution.id}/?type=testexecution"
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.content.decode()
    assert RECORDING_URL not in body
    assert STEREO_URL not in body
    assert quote(STEREO_URL, safe="") not in body
    # The rest of each cell, and a URL that is no recording, are kept.
    assert "Listen to ." in body
    assert "https://docs.example.test/booking-policy" in body


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_csv_export_keeps_a_recording_quoted_in_any_column_where_kept(
    auth_client, organization, workspace, level
):
    run_test, test_execution, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    _quote_recordings_in_tool_outputs(call)

    response = auth_client.get(
        f"/simulate/export/{test_execution.id}/?type=testexecution"
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.content.decode()
    assert f"Listen to {RECORDING_URL}." in body
    assert quote(STEREO_URL, safe="") in body


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_csv_export_keeps_the_audio_url_where_kept(
    auth_client, organization, workspace, level
):
    run_test, test_execution, _ = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)

    response = auth_client.get(
        f"/simulate/export/{test_execution.id}/?type=testexecution"
    )

    assert response.status_code == status.HTTP_200_OK
    assert RECORDING_URL in response.content.decode()


# --- Query counts ---------------------------------------------------------------


def _level_queries_for_run_call_list(auth_client, organization, workspace, calls):
    run_test, test_execution, _ = _voice_run(organization, workspace, calls=calls)
    _own(run_test, "traces", organization, workspace)
    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")
    assert response.status_code == status.HTTP_200_OK, response.data
    return len(_harness_job_queries(captured))


def test_run_call_list_asks_the_level_once_however_many_rows(
    auth_client, organization, workspace
):
    few = _level_queries_for_run_call_list(auth_client, organization, workspace, 2)
    many = _level_queries_for_run_call_list(auth_client, organization, workspace, 4)

    assert few >= 1
    assert many == few


def _level_queries_for_voice_call_list(auth_client, organization, workspace, calls):
    # Two run tests on the page: one an environment owns, one it does not.
    for level in ("traces", None):
        run_test, _, _ = _voice_run(organization, workspace, calls=calls)
        _own(run_test, level, organization, workspace)
    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get("/simulate/api/call-executions/?limit=100")
    assert response.status_code == status.HTTP_200_OK, response.data
    return len(_harness_job_queries(captured))


def test_voice_call_list_asks_the_levels_once_however_many_rows(
    auth_client, organization, workspace
):
    few = _level_queries_for_voice_call_list(auth_client, organization, workspace, 1)
    many = _level_queries_for_voice_call_list(auth_client, organization, workspace, 3)

    assert few >= 1
    assert many == few


def _level_queries_for_test_execution_list(auth_client, organization, workspace, runs):
    # Each run on its own run test: one an environment owns, one it does not.
    for index in range(runs):
        run_test, _, _ = _voice_run(organization, workspace, calls=2)
        _own(run_test, "traces" if index % 2 == 0 else None, organization, workspace)
    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get("/simulate/api/test-executions/?limit=100")
    assert response.status_code == status.HTTP_200_OK, response.data
    return len(_harness_job_queries(captured))


def test_test_execution_list_asks_the_levels_once_however_many_runs(
    auth_client, organization, workspace
):
    few = _level_queries_for_test_execution_list(
        auth_client, organization, workspace, 2
    )
    many = _level_queries_for_test_execution_list(
        auth_client, organization, workspace, 4
    )

    # The list's own query joins the jobs too; the level lookups must not
    # grow with the number of runs, each on its own run test.
    assert few >= 1
    assert many == few


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_test_execution_list_serves_no_recording_where_none_is_kept(
    auth_client, organization, workspace, level
):
    run_test, test_execution, calls = _voice_run(organization, workspace, calls=2)
    _own(run_test, level, organization, workspace)
    _, kept_execution, _ = _voice_run(organization, workspace)

    response = auth_client.get("/simulate/api/test-executions/?limit=100")

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = {str(row["id"]): row for row in response.data["results"]}
    served = rows[str(test_execution.id)]
    assert {str(call["id"]) for call in served["calls"]} == {str(c.id) for c in calls}
    for call in served["calls"]:
        assert call["recording_url"] is None
    _assert_no_recording(served)
    # Another run on the same page keeps its recording.
    kept = rows[str(kept_execution.id)]
    assert [call["recording_url"] for call in kept["calls"]] == [RECORDING_URL]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_same_recording_under_any_key_is_withheld(organization, workspace, level):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    CallExecution.objects.filter(id=call.id).update(
        call_metadata={
            **_call_metadata(),
            # The call's own recordings under keys that name none.
            "input_audio": RECORDING_URL,
            "attachments": [STEREO_URL.upper(), "notes.txt"],
            "other_audio": "https://audio.example.test/not-this-call.wav",
        }
    )
    call.refresh_from_db()

    data = CallExecutionSerializer(call).data

    _assert_no_recording(data)
    assert "input_audio" not in data["call_metadata"]
    assert data["call_metadata"]["attachments"] == ["notes.txt"]
    # A URL that is no recording of the call is left out too.
    assert data["call_metadata"]["other_audio"] == ""


def test_a_primed_page_asks_nothing_more_per_row(
    organization, workspace, django_assert_num_queries
):
    expected = {}
    for level, kept in (("traces", False), ("full", True), (None, True)):
        run_test, _, created = _voice_run(organization, workspace, calls=2)
        _own(run_test, level, organization, workspace)
        expected.update({call.id: kept for call in created})
    # Rows as a list page fetches them: test executions not loaded.
    rows = list(CallExecution.objects.filter(id__in=list(expected)))

    # One query for the rows' run tests, one for every run test's level, each
    # in a savepoint of its own (SAVEPOINT and RELEASE SAVEPOINT): 2 x 3.
    with django_assert_num_queries(6):
        memo = prime_recordings_kept(rows)
    with django_assert_num_queries(0):
        answers = {row.id: call_recordings_kept(row, memo) for row in rows}

    assert answers == expected


def test_a_provider_call_id_that_names_no_call_asks_one_query(
    organization, workspace, django_assert_num_queries
):
    # A call of the organization with a provider id, so the lookup has rows
    # to pass over. The provider id columns carry no index (see the known
    # limits); the page asks once however many ids it holds.
    _, _, (call,) = _voice_run(organization, workspace)
    CallExecution._base_manager.filter(id=call.id).update(
        customer_call_id=f"provider-{uuid.uuid4().hex}"
    )
    unknown = [f"provider-{uuid.uuid4().hex}" for _ in range(3)]
    memo: dict = {}

    # The one query, in a savepoint of its own (SAVEPOINT and RELEASE).
    with django_assert_num_queries(3):
        found = resolve_provider_call_ids([*unknown, " ", None], organization, memo)

    assert found == {}
    # Only the provider ids are entered, each as naming no call, so a later
    # page sharing the memo asks nothing for them again.
    assert set(memo.values()) == {frozenset()}
    assert {key[2] for key in memo} == set(unknown)
    with django_assert_num_queries(0):
        assert resolve_provider_call_ids(unknown, organization, memo) == {}
    # No provider id at all asks nothing.
    with django_assert_num_queries(0):
        assert resolve_provider_call_ids([None, "", "  "], organization, {}) == {}


# --- Withholding ----------------------------------------------------------------


def test_without_recordings_reads_a_raw_payload_held_as_text():
    raw_log = (
        '{"recordingUrl": "https://recordings.example.test/raw.wav",'
        ' "endedReason": "customer-ended-call"}'
    )

    scrubbed = without_recordings(
        {
            "raw_log": raw_log,
            "recording_offset_ms": 120,
            "recording_enabled": True,
            "conversation.recording.stereo": "https://recordings.example.test/s.wav",
        }
    )

    assert "recordings.example.test" not in str(scrubbed)
    assert "customer-ended-call" in scrubbed["raw_log"]
    # An entry that names a recording but holds no URL is kept.
    assert scrubbed["recording_offset_ms"] == 120
    assert scrubbed["recording_enabled"] is True


# Deeper than Python's default recursion limit. The payloads below are built
# and checked with loops only: comparing, printing or encoding one whole would
# recurse as deep as it nests.
DEEP = 5_000
DEEP_URL = "https://recordings.example.test/deep.wav"


def _nested(leaf, depth=DEEP):
    value = leaf
    for _ in range(depth):
        value = {"nested": value}
    return value


def _leaf(value, depth=DEEP):
    for level in range(depth):
        if not isinstance(value, dict) or set(value) != {"nested"}:
            pytest.fail(f"the nesting is not kept at level {level}")
        value = value["nested"]
    return value


def test_without_recordings_reads_any_depth():
    payload = {
        # The same recording under a key that names none.
        "input_audio": DEEP_URL,
        "nested": _nested({"recording_url": DEEP_URL, "kept": "value"}, DEEP - 1),
    }

    urls = recording_urls_in(payload)
    scrubbed = without_recordings(payload, urls)

    assert urls == {recording_url_key(DEEP_URL)}
    assert set(scrubbed) == {"nested"}
    assert _leaf(scrubbed) == {"kept": "value"}


MOVED_KEY = "call-recordings/00000000-0000-4000-8000-000000000001/call.mp3"
ON_S3 = f"https://uploads.s3.us-east-2.amazonaws.com/{MOVED_KEY}"
ON_GCS = f"https://storage.googleapis.com/uploads/{MOVED_KEY}"


@pytest.mark.parametrize(("known", "held"), [(ON_S3, ON_GCS), (ON_GCS, ON_S3)])
def test_a_recording_is_withheld_under_its_url_on_either_store(known, held, settings):
    from model_hub.views.separate_evals import payload_holds_any

    settings.UPLOAD_BUCKET_NAME = "uploads"
    urls = recording_urls_in({"recording_url": known})
    signed = f"{held}?X-Amz-Signature=abc"
    encoded = quote(held, safe="")
    payload = {
        "input_audio": held,
        "signed": signed,
        "log": json.dumps({"audio": held, "kept": "value"}),
        "kept": "value",
    }

    scrubbed = without_recordings(payload, urls)

    assert scrubbed["kept"] == "value"
    assert "call.mp3" not in json.dumps(scrubbed)
    assert text_without_recordings(f"Played {held} back.", urls) == "Played  back."
    bare = held.partition("//")[2]
    # Text run into the link, as in a sentence with no space after its stop.
    glued = f"Listen.{bare}"
    for spelling in (held, signed, encoded, held.upper(), bare, glued):
        assert payload_holds_any({"any": f"see {spelling}"}, {known})


@pytest.mark.parametrize(
    "other",
    [
        f"https://other-uploads.s3.us-east-2.amazonaws.com/{MOVED_KEY}",
        f"https://storage.googleapis.com/other-uploads/{MOVED_KEY}",
        "https://uploads.s3.us-east-2.amazonaws.com/call-recordings/other.mp3",
        "https://uploads.s3.us-east-2.amazonaws.com",
    ],
)
def test_another_file_is_not_taken_for_a_moved_recording(other, settings):
    settings.UPLOAD_BUCKET_NAME = "uploads"
    urls = recording_urls_in({"recording_url": ON_GCS})

    assert without_recordings({"link": other}, urls) == {"link": other}


def test_a_withheld_span_keeps_the_shape_of_a_recording_of_any_depth():
    data = {
        "recording": _nested({"stereo_url": DEEP_URL, "format": "wav"}),
        "recording_available": True,
    }

    withhold_span_payload(data)

    assert data["recording_available"] is False
    assert _leaf(data["recording"]) == {"stereo_url": None, "format": "wav"}


def test_payload_text_too_deep_to_read_has_its_urls_blanked():
    depth = 100_000
    raw_log = '{"a": ' * depth + f'"{DEEP_URL}"' + "}" * depth

    scrubbed = without_recordings(
        {"raw_log": raw_log, "endedReason": "customer-ended-call"},
        recording_urls_in({"recordingUrl": DEEP_URL}),
    )

    assert "recordings.example.test" not in scrubbed["raw_log"]
    assert scrubbed["raw_log"].startswith('{"a": {"a": ')
    assert len(scrubbed["raw_log"]) == len(raw_log) - len(DEEP_URL)
    assert scrubbed["endedReason"] == "customer-ended-call"
    # Read for recordings without raising either.
    assert recording_urls_in({"recording": raw_log}) == {recording_url_key(DEEP_URL)}


def test_payload_text_that_cannot_be_read_has_its_urls_blanked():
    # A raw provider payload cut short, so it is not valid JSON.
    raw_log = '{"recordingUrl": "https://recordings.example.test/cut.wav", "ended'

    scrubbed = without_recordings({"raw_log": raw_log})

    assert scrubbed["raw_log"] == '{"recordingUrl": "", "ended'


# --- Escaped recording URLs -----------------------------------------------------

ESCAPED_URL = "https://recordings.example.test/escaped.wav"
# The same recording as an encoder may write it. Each is the text itself: a
# backslash below is one backslash in the value, as in JSON held as text.
ESCAPED_FORMS = {
    "slash-escaped": "https:\\/\\/recordings.example.test\\/escaped.wav",
    "unicode-escaped": "https:\\u002f\\u002frecordings.example.test\\u002fescaped.wav",
    "unicode-escaped-upper": (
        "https:\\u002F\\u002Frecordings.example.test\\u002Fescaped.wav"
    ),
    "percent-encoded": "https%3a%2f%2frecordings.example.test%2fescaped.wav",
    "percent-encoded-upper": "https%3A%2F%2Frecordings.example.test%2Fescaped.wav",
    "double-percent-encoded": (
        "https%253a%252f%252frecordings.example.test%252fescaped.wav"
    ),
    "double-percent-encoded-upper": (
        "https%253A%252F%252Frecordings.example.test%252Fescaped.wav"
    ),
    "upper-case": "HTTPS:\\/\\/RECORDINGS.EXAMPLE.TEST\\/ESCAPED.WAV",
}
# Another recording, slash-escaped, under a key that names none: kept.
OTHER_ESCAPED_URL = "https:\\/\\/audio.example.test\\/not-this-call.wav"


def _assert_no_escaped_recording(value):
    assert "recordings.example.test" not in str(value).lower()


@pytest.mark.parametrize("form", list(ESCAPED_FORMS))
def test_an_escaped_recording_url_is_withheld_under_any_key(form):
    url = ESCAPED_FORMS[form]
    payload = {
        "recording_url": url,
        "input_audio": url,
        "attachments": [url, "notes.txt"],
        "other_audio": OTHER_ESCAPED_URL,
        "endedReason": "customer-ended-call",
    }

    urls = recording_urls_in(payload)
    scrubbed = without_recordings(payload, urls)

    assert urls == {recording_url_key(ESCAPED_URL)}
    assert scrubbed == {
        "attachments": ["notes.txt"],
        "other_audio": OTHER_ESCAPED_URL,
        "endedReason": "customer-ended-call",
    }


@pytest.mark.parametrize("form", list(ESCAPED_FORMS))
def test_a_withheld_span_serves_no_escaped_recording_url(form):
    url = ESCAPED_FORMS[form]
    data = {
        "recording": {"stereo_url": url, "format": "wav"},
        "recording_available": True,
        "gen_ai.audio.url": url,
        "call.status": "ended",
    }

    withhold_span_payload(data)

    assert data["recording"] == {"stereo_url": None, "format": "wav"}
    assert data["gen_ai.audio.url"] is None
    assert data["call.status"] == "ended"
    _assert_no_escaped_recording(data)


WRAPPED_JSON_FORMS = {
    "quoted": lambda text: json.dumps(text),
    "quoted-twice": lambda text: json.dumps(json.dumps(text)),
    "percent-encoded": lambda text: quote(text, safe=""),
    "percent-encoded-twice": lambda text: quote(quote(text, safe=""), safe=""),
    "percent-encoded-then-quoted": lambda text: json.dumps(quote(text, safe="")),
}


@pytest.mark.parametrize("form", list(WRAPPED_JSON_FORMS))
def test_a_wrapped_raw_payload_serves_no_recording_url(form):
    # JSON held as text, itself quoted or percent-encoded, under a key that
    # names no recording: the recording inside is still read and left out.
    raw = json.dumps(
        {"recordingUrl": ESCAPED_URL, "endedReason": "customer-ended-call"}
    )
    payload = {"raw_log": WRAPPED_JSON_FORMS[form](raw), "call.status": "ended"}

    urls = recording_urls_in(payload)
    scrubbed = without_recordings(payload, urls)

    assert urls == {recording_url_key(ESCAPED_URL)}
    assert scrubbed["call.status"] == "ended"
    _assert_no_escaped_recording(scrubbed)


@pytest.mark.parametrize("form", list(ESCAPED_FORMS))
def test_a_raw_payload_with_an_escaped_recording_url_is_withheld(form):
    url = ESCAPED_FORMS[form]
    # JSON held as text, the URL written in the escaped form, under a key that
    # names a recording and under one that names none.
    raw_log = (
        f'{{"recordingUrl": "{url}", "artifact": "{url}",'
        ' "endedReason": "customer-ended-call"}'
    )
    data = {"raw_log": raw_log, "call.status": "ended"}

    assert recording_urls_in(data) == {recording_url_key(ESCAPED_URL)}
    withhold_span_payload(data)

    _assert_no_escaped_recording(data)
    assert json.loads(data["raw_log"]) == {"endedReason": "customer-ended-call"}
    assert data["call.status"] == "ended"


@pytest.mark.parametrize("form", list(ESCAPED_FORMS))
def test_payload_text_that_cannot_be_read_has_its_escaped_urls_blanked(form):
    url = ESCAPED_FORMS[form]
    # Cut short, so it is not valid JSON.
    raw_log = f'{{"recordingUrl": "{url}", "ended'

    scrubbed = without_recordings({"raw_log": raw_log})

    assert scrubbed["raw_log"] == '{"recordingUrl": "", "ended'
    assert recording_urls_in({"recording": raw_log}) == {recording_url_key(ESCAPED_URL)}


# --- Attachment references ------------------------------------------------------

ATTACHMENT_ID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OCCURRENCE_ID = "6f1d3c2a-8b4e-4f7a-9c0d-1e2f3a4b5c6d"
# The references attribute and a reference in message content, as ingestion
# keeps them on a span.
ATTACHMENT_REFS = json.dumps(
    [
        {
            "attachment_id": ATTACHMENT_ID,
            "direction": "output",
            "mime_type": "audio/wav",
            "modality": "audio",
            "occurrence_id": OCCURRENCE_ID,
        }
    ],
    separators=(",", ":"),
    sort_keys=True,
)
CONTENT_KEY = "llm.output_messages.0.message.contents.0.message_content.audio"
CONTENT_REF = f"fi-attachment:{OCCURRENCE_ID}"
# Each way message content may hold a reference, as ingestion reads one.
REFERENCE_FORMS = {
    "text": CONTENT_REF,
    "upper-case": CONTENT_REF.upper(),
    "padded": f"  {CONTENT_REF}",
    "object": {"uri": CONTENT_REF, "mime_type": "audio/wav"},
    "object-as-text": json.dumps({"uri": CONTENT_REF, "mime_type": "audio/wav"}),
}


def _attachment_attributes(reference=CONTENT_REF):
    """A span's attributes holding its attachment references."""
    return {
        "call.status": "ended",
        "fi.attachment.schema_version": 1,
        "fi.attachment.refs": ATTACHMENT_REFS,
        CONTENT_KEY: reference,
    }


def _assert_no_attachment_reference(value):
    served = json.dumps(value, default=str).lower()
    assert "fi.attachment." not in served
    assert "fi-attachment:" not in served
    assert ATTACHMENT_ID not in served
    assert OCCURRENCE_ID not in served


def test_the_attachment_namespace_is_the_one_ingestion_writes():
    from tracer.services.attachments import references

    assert ATTACHMENT_KEY_PREFIX == references.PREFIX
    namespace = (references.REFS, references.SCHEMA, references.SESSION)
    assert all(names_attachment(key) for key in namespace)
    assert not names_attachment("attachments")
    assert not names_attachment("fi.attachments.v1")
    for value in REFERENCE_FORMS.values():
        assert references.is_attachment_media(value)
        assert is_attachment_reference(value)
    assert not is_attachment_reference("notes.txt")
    assert not is_attachment_reference({"uri": "https://audio.example.test/a.wav"})


@pytest.mark.parametrize("form", list(REFERENCE_FORMS))
def test_a_withheld_span_serves_no_attachment_reference(form):
    reference = REFERENCE_FORMS[form]
    data = {
        "fi.attachment.refs": ATTACHMENT_REFS,
        CONTENT_KEY: reference,
        "span_attributes": _attachment_attributes(reference),
        "attributes_extra": json.dumps(
            {"fi.attachment.refs": ATTACHMENT_REFS, "gen_ai.system": "openai"}
        ),
        "input": json.dumps(
            [{"role": "user", "content": [reference, {"type": "text", "text": "hi"}]}]
        ),
        "output": f"Played {CONTENT_REF.upper()} back.",
        # Cut short, so it is not valid JSON.
        "raw_log": f'{{"uri": "{CONTENT_REF}", "ended',
        "call.status": "ended",
    }

    withhold_span_payload(data)

    _assert_no_attachment_reference(data)
    assert "fi.attachment.refs" not in data
    assert data[CONTENT_KEY] is None
    assert data["span_attributes"] == {"call.status": "ended"}
    assert json.loads(data["attributes_extra"]) == {"gen_ai.system": "openai"}
    assert json.loads(data["input"]) == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    ]
    assert data["output"] == "Played  back."
    assert data["raw_log"] == '{"uri": "", "ended'
    assert data["call.status"] == "ended"
    # The span list serves a withheld row's attributes so too.
    assert without_recordings(_attachment_attributes(reference)) == {
        "call.status": "ended"
    }


@pytest.mark.parametrize("form", list(REFERENCE_FORMS))
def test_a_payload_served_with_no_url_serves_no_attachment_reference(form):
    reference = REFERENCE_FORMS[form]
    data = {
        "fi.attachment.refs": ATTACHMENT_REFS,
        "observation_span": [{"span_attributes": _attachment_attributes(reference)}],
        "metadata": json.dumps({"fi.attachment.refs": ATTACHMENT_REFS, "turn": 1}),
        "note": f"Played {CONTENT_REF} from https://audio.example.test/a.wav",
    }

    withhold_every_url(data)

    _assert_no_attachment_reference(data)
    assert "fi.attachment.refs" not in data
    (span,) = data["observation_span"]
    assert span["span_attributes"]["call.status"] == "ended"
    assert json.loads(data["metadata"]) == {"turn": 1}
    assert "audio.example.test" not in data["note"]
    assert data["note"].startswith("Played ")


# A truncated references attribute held as text: it cannot be read as JSON.
UNREADABLE_REFS = '{"fi.attachment.refs": "[{\\"attachment_id\\": \\"' + ATTACHMENT_ID


def test_unreadable_text_that_holds_an_attachment_key_is_served_empty():
    data = {"raw_log": UNREADABLE_REFS, "call.status": "ended"}

    withhold_span_payload(data)

    assert data == {"raw_log": "", "call.status": "ended"}
    for walk in (without_recordings, without_urls, without_attachment_references):
        assert walk({"raw_log": UNREADABLE_REFS}) == {"raw_log": ""}
    # Text that is not JSON and only names the namespace is kept as it is.
    prose = "The fi.attachment.refs attribute lists the references."
    assert without_urls(prose) == prose
    assert without_attachment_references(prose) == prose


def test_unreadable_text_with_no_escape_serves_no_attachment_reference():
    # Truncated JSON with no backslash: each reference is cut out of it, and
    # text that still holds a key of the attachment namespace is served empty.
    truncated = '{"uri": "' + CONTENT_REF + '", "ended'
    keyed = '{"fi.attachment.refs": 1, "ended'

    assert without_urls(truncated) == '{"uri": "", "ended'
    assert without_urls(keyed) == ""


def test_a_duplicate_key_that_drops_an_attachment_reference_is_written_back():
    # Reading keeps the last "note", so nothing is left out of the parsed
    # object; the text itself still holds the reference.
    text = '{"note": "' + CONTENT_REF + '", "note": "ok"}'

    assert without_urls(text) == '{"note": "ok"}'


def test_cutting_a_reference_does_not_join_a_url():
    # The cut stops at the backslash, so "https:" and the escaped slashes
    # either side of the reference would read as a URL once it is gone.
    text = "Open https:" + CONTENT_REF + "\\/\\/files.example.test/a.wav"

    assert without_urls(text) == ""
    assert text_without_recordings(text, None) == ""


@pytest.mark.parametrize("urls", [None, frozenset()])
def test_an_export_cell_serves_no_attachment_reference_with_no_recording_url(urls):
    cell = f"Played {CONTENT_REF} back."
    as_json = json.dumps({"uri": CONTENT_REF, "note": "hi"})

    assert text_without_recordings(cell, urls) == "Played  back."
    assert json.loads(text_without_recordings(as_json, urls)) == {"note": "hi"}
    # As it is served where the call has a recording URL.
    with_url = {recording_url_key(RECORDING_URL)}
    assert text_without_recordings(cell, with_url) == "Played  back."
    assert json.loads(text_without_recordings(as_json, with_url)) == {"note": "hi"}
    # Text with no reference is served as it is, URLs included.
    plain = f"See {RECORDING_URL} now"
    assert text_without_recordings(plain, urls) == plain


@pytest.mark.parametrize("form", list(REFERENCE_FORMS))
def test_a_withheld_recording_entry_serves_no_attachment_reference(form):
    data = {
        "recording": {
            "mono": {
                "combined_url": RECORDING_URL,
                "attachment": REFERENCE_FORMS[form],
                "fi.attachment.refs": ATTACHMENT_REFS,
                "duration": 3,
            }
        }
    }

    withhold_span_payload(data)

    _assert_no_attachment_reference(data)
    assert data["recording"] == {"mono": {"combined_url": None, "duration": 3}}


# --- Lists, exports and raw reads, on every trace -------------------------------


@pytest.mark.parametrize("form", list(REFERENCE_FORMS))
def test_a_list_row_serves_no_attachment_reference_and_keeps_its_recordings(form):
    reference = REFERENCE_FORMS[form]
    row = {
        **_attachment_attributes(reference),
        "recording_url": RECORDING_URL,
        "input": json.dumps(
            [{"role": "user", "content": [reference, {"type": "text", "text": "hi"}]}]
        ),
        "output": f"Played {CONTENT_REF} back.",
        "metadata": {"fi.attachment.schema_version": 1, "audio": RECORDING_URL},
        "note": f"See {RECORDING_URL} now",
    }

    served = without_attachment_attributes(row)

    _assert_no_attachment_reference(served)
    assert CONTENT_KEY not in served
    assert served["call.status"] == "ended"
    assert served["recording_url"] == RECORDING_URL
    assert json.loads(served["input"]) == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    ]
    assert served["output"] == "Played  back."
    assert served["metadata"] == {"audio": RECORDING_URL}
    assert served["note"] == f"See {RECORDING_URL} now"


@pytest.mark.parametrize("form", list(REFERENCE_FORMS))
def test_content_that_is_a_reference_is_served_as_none(form):
    assert without_attachment_references(REFERENCE_FORMS[form]) is None


def test_content_with_no_attachment_reference_is_served_as_it_is():
    spaced = '{ "b" : 1 , "a" : "' + RECORDING_URL + '" }'
    value = {"a": [1, {"b": RECORDING_URL}], "c": spaced}

    assert without_attachment_references(spaced) is spaced
    assert without_attachment_references(value) is value
    assert without_attachment_attributes({"a": spaced}) == {"a": spaced}


@pytest.mark.parametrize("form", list(REFERENCE_FORMS))
def test_references_are_left_out_as_a_withheld_payload_leaves_them_out(form):
    # With no recording in it, the content a list serves is the content a
    # withheld payload serves.
    reference = REFERENCE_FORMS[form]
    value = {
        "input": json.dumps([{"content": [reference, "hi"]}]),
        "meta": {"fi.attachment.refs": ATTACHMENT_REFS, "turn": 1},
        "parts": [reference, "x"],
        "text": f"Played {CONTENT_REF} back.",
    }

    assert without_attachment_references(value) == without_recordings(value)
