"""Recording URLs on the shared and derived call read paths, by the run's level.

Where the environment that owns a run keeps no recordings, the v3 call detail
and the shared call link that serves it, the agent version's call list and
the run's optimiser analysis serve no recording URL of its calls. The fields
the v3 detail builds from the call's own data, its merged eval metrics and
the optimiser analysis are served with no URL at all. A shared link decides
in its own organization: where that is unknown, the shared call, trace and
issue trace are served with no URL at all. A run kept at a level that keeps
recordings, and a run no environment owns, are served as before. Where the
answer cannot be read, nothing it would withhold is served.
"""

import json
import uuid
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    ALL_RECORDING_URLS,
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
    _provider_call_data,
)
from simulate.models import AgentOptimiser, AgentOptimiserRun, AgentVersion
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.services import harness_evals
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from simulate.utils import agent_optimiser
from simulate.utils.agent_optimiser import (
    _OPTIMISER_RUN_GIVE_UP,
    get_latest_optimiser_result,
)
from simulate.views import run_results_v3
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.views import shared_link

pytestmark = pytest.mark.django_db

KEPT_LEVELS = (None, *RECORDING_LEVELS)
# A URL that names no recording: kept where recordings are kept, and left out
# of the fields served with no URL at all.
LOOKUP_URL = "https://tools.example.test/orders/AB-1"
DOCS_URL = "https://docs.example.test/greeting"


def _assert_no_recording(payload):
    served = json.dumps(payload, default=str)
    for url in ALL_RECORDING_URLS:
        assert url not in served


def _assert_no_url(payload):
    assert "://" not in json.dumps(payload, default=str)


def _tool_calls():
    """The agent's recorded tool calls: one quotes the call's own recording
    under a key that names none, one a URL that names no recording."""
    return [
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


def _call_with_tools(organization, workspace, level):
    """A voice call with recordings and recorded tool calls, its run owned at
    ``level``."""
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    provider_call_data = _provider_call_data()
    provider_call_data["livekit"] = {"tool_calls": _tool_calls()}
    CallExecution.objects.filter(id=call.id).update(
        provider_call_data=provider_call_data
    )
    return call


def _v3_detail_url(call):
    return f"/simulate/v3/call-executions/{call.id}/"


def _shared_call(api_client, auth_client, call):
    """The call's detail as a signed-out visitor reads it through a public
    link a signed-in member made."""
    created = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "call_execution",
            "resource_id": str(call.id),
            "access_type": "public",
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    token = created.json()["result"]["token"]
    return api_client.get(f"/tracer/shared/{token}/")


# --- v3 call detail -------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_v3_call_detail_serves_no_url_in_the_fields_it_builds_where_none_is_kept(
    auth_client, organization, workspace, level
):
    call = _call_with_tools(organization, workspace, level)

    response = auth_client.get(_v3_detail_url(call))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["audio_url"] is None
    assert body["recordings"] == {}
    _assert_no_recording(body)
    _assert_no_url(body["function_calls"])
    # Only the URLs are left out: the rest of each tool call is served.
    assert [one["name"] for one in body["function_calls"]] == [
        "play_back",
        "lookup_order",
    ]
    assert body["function_calls"][1]["arguments"]["order_id"] == "AB-1"
    assert body["function_calls"][1]["result"] == {"status": "shipped"}


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_the_v3_call_detail_keeps_every_field_where_kept(
    auth_client, organization, workspace, level
):
    call = _call_with_tools(organization, workspace, level)

    response = auth_client.get(_v3_detail_url(call))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["audio_url"] == RECORDING_URL
    assert body["recordings"]["combined"] == RECORDING_URL
    assert body["recordings"]["stereo"] == STEREO_URL
    assert [
        {key: one[key] for key in ("name", "arguments", "result")}
        for one in body["function_calls"]
    ] == _tool_calls()


def test_the_v3_call_detail_is_served_without_recordings_where_its_answer_fails(
    auth_client, organization, workspace, monkeypatch
):
    # A run no environment owns keeps its recordings, but the detail cannot
    # tell: it serves none.
    call = _call_with_tools(organization, workspace, None)

    def unavailable(*args, **kwargs):
        raise RuntimeError("level lookup unavailable")

    monkeypatch.setattr(run_results_v3, "call_recordings_kept", unavailable)

    response = auth_client.get(_v3_detail_url(call))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["audio_url"] is None
    assert body["recordings"] == {}
    _assert_no_recording(body)
    _assert_no_url(body["function_calls"])


# --- Shared call link -----------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_shared_call_link_serves_no_recording_where_none_is_kept(
    api_client, auth_client, organization, workspace, level
):
    call = _call_with_tools(organization, workspace, level)

    resolved = _shared_call(api_client, auth_client, call)

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    _assert_no_recording(data)
    _assert_no_url(data["function_calls"])
    # The visitor reads what a member reads in the app.
    assert data == auth_client.get(_v3_detail_url(call)).json()


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_a_shared_call_link_keeps_the_recording_where_kept(
    api_client, auth_client, organization, workspace, level
):
    call = _call_with_tools(organization, workspace, level)

    resolved = _shared_call(api_client, auth_client, call)

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    assert data["recordings"]["combined"] == RECORDING_URL
    assert data["function_calls"][0]["arguments"] == {"clip": RECORDING_URL}
    assert data["function_calls"][1]["arguments"]["page"] == LOOKUP_URL
    assert data == auth_client.get(_v3_detail_url(call)).json()


def test_a_shared_call_link_serves_no_recording_where_the_level_cannot_be_read(
    api_client, auth_client, organization, workspace, monkeypatch
):
    # A run no environment owns keeps its recordings, but the link cannot
    # tell: it serves the call without them.
    call = _call_with_tools(organization, workspace, None)

    def unavailable(run_test_id):
        raise RuntimeError("level lookup unavailable")

    monkeypatch.setattr(harness_evals, "harness_artifact_level", unavailable)

    resolved = _shared_call(api_client, auth_client, call)

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    assert data["audio_url"] is None
    assert data["recordings"] == {}
    _assert_no_recording(data)
    _assert_no_url(data["function_calls"])


def test_a_shared_call_whose_link_organization_is_unknown_serves_no_url(
    organization, workspace, monkeypatch
):
    # A run no environment owns keeps its recordings, but the call cannot be
    # checked in an organization that is unknown.
    call = _call_with_tools(organization, workspace, None)
    loaded = (
        CallExecution.no_workspace_objects.select_related(
            "scenario",
            "test_execution__run_test",
            "test_execution__agent_definition",
            "test_execution__simulator_agent",
        )
        .prefetch_related("transcripts", "chat_messages", "snapshots")
        .get(id=call.id)
    )
    monkeypatch.setattr(shared_link, "_get_shared_call_execution", lambda *_: loaded)
    link = SimpleNamespace(
        resource_id=str(call.id), organization=None, workspace=workspace
    )

    data = shared_link._in_link_workspace(
        link, shared_link._resolve_shared_call_execution, link
    )

    assert data["id"] == str(call.id)
    assert data["recordings"] == {}
    _assert_no_url(data)
    assert [one["name"] for one in data["function_calls"]] == [
        "play_back",
        "lookup_order",
    ]


# --- Shared trace and issue trace -----------------------------------------------


def _trace_spans():
    """A trace's spans as the reader shapes them: a root naming no simulation
    call and a child, both holding URLs."""
    root_id, child_id = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    return [
        {
            "id": root_id,
            "parent_span_id": None,
            "name": "vapi Call Log",
            "input": f"Caller audio at {RECORDING_URL}",
            "output": "customer-ended-call",
            "metadata": {"page": "https://provider.example.test/web-call"},
            "span_attributes": {
                "conversation.recording.stereo": STEREO_URL,
                "raw_log": {"id": "provider-call-1", "endedReason": "hangup"},
            },
        },
        {
            "id": child_id,
            "parent_span_id": root_id,
            "name": "tts",
            "input": "Hello",
            "output": {"audio": RECORDING_URL, "voice": "alloy"},
            "metadata": {},
            "span_attributes": {"tts.audio": RECORDING_URL, "tts.voice": "alloy"},
        },
    ]


def test_a_shared_trace_whose_link_organization_is_unknown_serves_no_url(
    monkeypatch,
):
    spans = _trace_spans()
    reader = SimpleNamespace(
        list_by_trace=lambda trace_id, project_id=None, limit=None: spans
    )
    monkeypatch.setattr(
        shared_link, "_get_shared_trace_project_id", lambda *_: str(uuid.uuid4())
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)
    )
    monkeypatch.setattr(CHSpanReader, "to_django_dict", staticmethod(lambda s: s))
    monkeypatch.setattr(
        "tracer.utils.shared_trace_projection._policy_mode", lambda _pid: None
    )
    link = SimpleNamespace(
        id=uuid.uuid4(),
        resource_type="trace",
        resource_id=str(uuid.uuid4()),
        organization=None,
        workspace=None,
    )

    data = shared_link._resolve_resource(link)

    assert data is not None
    assert data["summary"]["total_spans"] == 2
    _assert_no_url(data)
    served = json.dumps(data, default=str)
    assert "customer-ended-call" in served
    assert "alloy" in served


def test_a_shared_issue_trace_whose_link_organization_is_unknown_serves_no_url(
    monkeypatch,
):
    project_id = str(uuid.uuid4())
    detail = {
        "trace": {"id": "t-1", "metadata": {"recording_url": RECORDING_URL}},
        "observation_spans": [
            {
                "observation_span": {
                    "input": f"Caller audio at {STEREO_URL}",
                    "output": "customer-ended-call",
                },
                "children": [],
            }
        ],
        "summary": {"total_spans": 1},
    }
    monkeypatch.setattr(
        shared_link,
        "_shared_issue_scope",
        lambda link, trace_id=None: (
            "E-1",
            [project_id],
            SimpleNamespace(project_id=project_id),
        ),
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_builders.trace_detail."
        "retrieve_trace_detail_ch",
        lambda *args, **kwargs: detail,
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: None,
    )
    monkeypatch.setattr(
        "tracer.utils.shared_trace_projection._policy_mode", lambda _pid: None
    )
    link = SimpleNamespace(organization=None, workspace=None, created_by=None)

    served = shared_link._resolve_shared_issue_trace(None, link, "t-1")

    _assert_no_url(served)
    assert "customer-ended-call" in json.dumps(served, default=str)


# --- Agent version call list ----------------------------------------------------


def _version_calls(organization, workspace, level):
    """Two calls made by one agent version, their run owned at ``level``."""
    run_test, _, calls = _voice_run(organization, workspace, calls=2)
    _own(run_test, level, organization, workspace)
    agent = run_test.agent_definition
    version = agent.create_version(
        description="Recording read version",
        commit_message="Recording read version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    CallExecution.objects.filter(id__in=[call.id for call in calls]).update(
        agent_version=version,
        eval_outputs={"quality": {"name": "Quality", "output": "Passed"}},
    )
    url = (
        f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/call-executions/"
    )
    return url, calls


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_agent_version_call_list_serves_no_recording_where_none_is_kept(
    auth_client, organization, workspace, level
):
    url, calls = _version_calls(organization, workspace, level)

    response = auth_client.get(url)

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = response.json()["results"]
    assert {row["id"] for row in rows} == {str(call.id) for call in calls}
    for row in rows:
        assert row["recording_url"] is None
        assert row["stereo_recording_url"] is None
        assert row["provider_call_data"]["vapi"]["endedReason"] == "customer-ended-call"
    _assert_no_recording(rows)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_the_agent_version_call_list_keeps_the_recording_where_kept(
    auth_client, organization, workspace, level
):
    url, _ = _version_calls(organization, workspace, level)

    response = auth_client.get(url)

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = response.json()["results"]
    assert [row["recording_url"] for row in rows] == [RECORDING_URL] * 2
    for row in rows:
        assert row["provider_call_data"] == _provider_call_data()


def test_the_agent_version_call_list_serves_nothing_where_the_levels_cannot_be_read(
    auth_client, organization, workspace, monkeypatch
):
    url, _ = _version_calls(organization, workspace, None)

    def unavailable(run_test_ids):
        raise RuntimeError("level lookup unavailable")

    monkeypatch.setattr(harness_evals, "harness_artifact_levels", unavailable)

    response = auth_client.get(url)

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    _assert_no_recording(response.json())


# --- Optimiser analysis ---------------------------------------------------------

# What an analysis may say of the calls it read: a recording quoted in its
# evidence and a link of its own.
ANALYSIS = {
    "agent_level": {
        "issues": [
            {
                "title": "Slow greeting",
                "evidence": f"Heard at 0:31 of {RECORDING_URL}",
            }
        ]
    },
    "system_level": {"notes": f"See {DOCS_URL} for the greeting."},
}


def _analysed_run(organization, workspace, level, run_status=None):
    """A run owned at ``level`` with an optimiser analysis of it."""
    run_test, test_execution, _ = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    optimiser = AgentOptimiser.objects.create(name="Recording read optimiser")
    SimTestExecution.objects.filter(id=test_execution.id).update(
        agent_optimiser=optimiser
    )
    AgentOptimiserRun.objects.create(
        agent_optimiser=optimiser,
        status=run_status or AgentOptimiserRun.OptimiserStatus.COMPLETED,
        result=ANALYSIS,
    )
    return test_execution, optimiser


def _analysis(client, test_execution):
    response = client.get(
        f"/simulate/test-executions/{test_execution.id}/optimiser-analysis/"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _assert_served_without_urls(response):
    _assert_no_url(response)
    # Only the URLs are left out: the rest of the analysis is served.
    assert response["agent_level"]["issues"][0]["title"] == "Slow greeting"
    assert response["agent_level"]["issues"][0]["evidence"].startswith(
        "Heard at 0:31 of"
    )


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_optimiser_analysis_serves_no_url_where_none_is_kept(
    auth_client, organization, workspace, level
):
    test_execution, _ = _analysed_run(organization, workspace, level)

    result = _analysis(auth_client, test_execution)

    assert result["status"] == AgentOptimiserRun.OptimiserStatus.COMPLETED
    _assert_served_without_urls(result["response"])


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_an_optimiser_analysis_told_failed_serves_no_url_where_none_is_kept(
    auth_client, organization, workspace, level
):
    # A run left running by a job that is gone is told failed, its result
    # served as a finished one is.
    test_execution, optimiser = _analysed_run(
        organization,
        workspace,
        level,
        run_status=AgentOptimiserRun.OptimiserStatus.RUNNING,
    )
    AgentOptimiserRun.objects.filter(agent_optimiser=optimiser).update(
        created_at=timezone.now() - _OPTIMISER_RUN_GIVE_UP - timedelta(minutes=1)
    )

    result = _analysis(auth_client, test_execution)

    assert result["status"] == AgentOptimiserRun.OptimiserStatus.FAILED
    _assert_served_without_urls(result["response"])


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_the_optimiser_analysis_is_served_as_it_is_where_kept(
    auth_client, organization, workspace, level
):
    test_execution, _ = _analysed_run(organization, workspace, level)

    result = _analysis(auth_client, test_execution)

    assert result["response"] == ANALYSIS


def test_the_optimiser_analysis_serves_no_url_where_the_levels_cannot_be_read(
    auth_client, organization, workspace, monkeypatch
):
    test_execution, _ = _analysed_run(organization, workspace, None)

    def unavailable(run_test_ids):
        raise RuntimeError("level lookup unavailable")

    monkeypatch.setattr(harness_evals, "harness_artifact_levels", unavailable)

    result = _analysis(auth_client, test_execution)

    _assert_served_without_urls(result["response"])


def test_the_optimiser_analysis_reads_its_runs_under_the_lookup_timeout(
    organization, workspace, monkeypatch
):
    # The runs the optimiser analysed are read as every recording lookup is:
    # under its own statement timeout.
    _, optimiser = _analysed_run(organization, workspace, NO_RECORDING_LEVELS[0])
    bounded = agent_optimiser._bounded_lookup
    asked_in_bound = []

    @contextmanager
    def watched():
        with bounded(), CaptureQueriesContext(connection) as captured:
            yield
        asked_in_bound.extend(query["sql"] for query in captured.captured_queries)

    monkeypatch.setattr(agent_optimiser, "_bounded_lookup", watched)

    result = get_latest_optimiser_result(optimiser)

    _assert_served_without_urls(result["response"])
    assert any(
        "run_test_id" in sql and "agent_optimiser_id" in sql for sql in asked_in_bound
    )


def test_an_optimiser_analysis_no_run_uses_serves_no_url():
    # No run says which calls it read, so none can be checked.
    optimiser = AgentOptimiser.objects.create(name="Unused optimiser")
    AgentOptimiserRun.objects.create(
        agent_optimiser=optimiser,
        status=AgentOptimiserRun.OptimiserStatus.COMPLETED,
        result=ANALYSIS,
    )

    result = get_latest_optimiser_result(optimiser)

    _assert_served_without_urls(result["response"])


def test_an_optimiser_analysis_with_no_url_is_served_as_it_is_without_a_lookup(
    organization, workspace, django_assert_num_queries
):
    _, optimiser = _analysed_run(organization, workspace, NO_RECORDING_LEVELS[0])
    plain = {"agent_level": {"issues": [{"title": "Slow greeting"}]}}
    AgentOptimiserRun.objects.filter(agent_optimiser=optimiser).update(result=plain)
    optimiser = AgentOptimiser.objects.get(id=optimiser.id)

    # The latest run is read, and nothing more.
    with django_assert_num_queries(1):
        result = get_latest_optimiser_result(optimiser)

    assert result["response"] == plain
