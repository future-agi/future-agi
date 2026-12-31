"""The voice session comparison reads its baseline call in the caller's scope.

The baseline trace id comes from row metadata or from the run's replay session,
and either can name a call of another workspace. The comparison answers 404 for
such a call and serves none of its transcript, metrics or recordings.

The span store is a stand-in that, like the real reader, returns a trace only to
a read that names its project.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models import Organization, OrgApiKey
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset, Row
from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.views.session_comparison_chat_sim import SessionComparisonChatSimView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project
from tracer.models.replay_session import ReplaySession, ReplayType

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

VIEW = "simulate.views.session_comparison_chat_sim"
GET_READER = "tracer.services.clickhouse.v2.get_reader"
BASELINE_LINE = "My booking reference is QX-7731"
BASELINE_RECORDING = "https://baseline.example.test/call-stereo.wav"
SIMULATED_RECORDING = "https://simulated.example.test/call-stereo.wav"
MEMBER = (OrganizationRoles.MEMBER, Level.MEMBER)
ADMIN = (OrganizationRoles.ADMIN, Level.ADMIN)
OWNER = (OrganizationRoles.OWNER, Level.OWNER)


class _SpanStore:
    """Holds one voice trace of ``project`` and records the scope of each read."""

    def __init__(self, project):
        self.trace_id = str(uuid.uuid4())
        self.project_id = str(project.pk)
        self.reads = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def list_by_trace(self, trace_id, *, project_ids):
        self.reads.append(set(project_ids))
        if trace_id != self.trace_id or self.project_id not in project_ids:
            return []
        return [
            SimpleNamespace(
                observation_type="conversation",
                attrs_string={
                    "conversation.transcript.0.message.role": "assistant",
                    "conversation.transcript.0.message.content": BASELINE_LINE,
                    "conversation.recording.stereo": BASELINE_RECORDING,
                },
                attrs_number={"call.duration": 120},
                attrs_bool={},
            )
        ]

    @staticmethod
    def attributes_extra_as_dict(span):
        return {}


def _project(organization, workspace):
    return Project.objects.create(
        name=f"Voice project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _set_role(user, organization, role):
    membership = user.get_membership(organization)
    membership.role, membership.level = role
    membership.save(update_fields=["role", "level"])


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Second workspace",
        organization=organization,
        created_by=user,
    )


@pytest.fixture
def own_project(organization, workspace):
    return _project(organization, workspace)


@pytest.fixture
def other_project(organization, other_workspace):
    return _project(organization, other_workspace)


@pytest.fixture
def legacy_project(organization, workspace):
    """A project with no workspace, as rows older than workspaces are."""
    project = _project(organization, None)
    # The post_save receiver in tfc.utils.signals gives a new row the workspace
    # the user fixture bound; an update sends no signal.
    Project.no_workspace_objects.filter(pk=project.pk).update(workspace=None)
    project.refresh_from_db()
    assert project.workspace_id is None
    return project


@pytest.fixture
def foreign_project(db):
    return _project(Organization.objects.create(name="Second organization"), None)


@pytest.fixture
def voice_call(organization, workspace, user):
    """A completed voice call of ``workspace`` whose row names no baseline yet."""
    agent = AgentDefinition.objects.create(
        agent_name="Voice comparison agent",
        inbound=True,
        description="Agent for voice comparison tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name="Voice comparison scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    run_test = RunTest.objects.create(
        name="Voice comparison run",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        agent_definition=agent,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Voice comparison dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    row = Row.objects.create(dataset=dataset, order=0, metadata={})
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        duration_seconds=42,
        stereo_recording_url=SIMULATED_RECORDING,
        row_id=row.id,
    )


def _set_baseline(call, project, trace_id, source="row_metadata"):
    """Name ``trace_id`` as the baseline of ``call``, as a replay does."""
    if source == "row_metadata":
        row = Row.objects.get(pk=call.row_id)
        row.metadata = {"trace_id": trace_id}
        row.save(update_fields=["metadata"])
    else:
        ReplaySession.objects.create(
            project=project,
            run_test=call.test_execution.run_test,
            replay_type=ReplayType.TRACE,
            ids=[trace_id],
        )


def _compare(client, call, store):
    with patch(GET_READER, return_value=store):
        return client.get(f"/simulate/call-executions/{call.pk}/session-comparison/")


def _bound_key_client(user, organization, workspace):
    """A client that signs in with ``user``'s API key bound to ``workspace``."""
    key = OrgApiKey.no_workspace_objects.create(
        name="Voice comparison key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _compare_without_workspace(user, organization, call, store):
    """The comparison for a request that selects no workspace."""
    request = APIRequestFactory().get(
        f"/simulate/call-executions/{call.pk}/session-comparison/"
    )
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    with patch(GET_READER, return_value=store):
        response = SessionComparisonChatSimView.as_view()(
            request, call_execution_id=call.pk
        )
        return response.render()


def _assert_refused(response, store):
    """The chat comparison's 404, after one read that left the project out."""
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    not_found = GeneralMethods().not_found("Session not found")
    assert response.data == not_found.data
    assert len(store.reads) == 1
    assert store.project_id not in store.reads[0]
    served = response.content.decode()
    for hidden in (BASELINE_LINE, BASELINE_RECORDING, "comparison_"):
        assert hidden not in served


def _assert_compared(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.data["result"]
    duration = next(
        m for m in result["comparison_metrics"] if m["metric"] == "duration"
    )
    assert (duration["value"], duration["change"]) == (42, -78)
    transcripts = result["comparison_transcripts"]
    assert transcripts["base_session_transcripts"] == [
        {"role": "assistant", "messages": [BASELINE_LINE]}
    ]
    assert result["comparison_recordings"] == {
        "baseline": {"stereo": BASELINE_RECORDING},
        "simulated": {"stereo": SIMULATED_RECORDING},
    }


@pytest.mark.parametrize("source", ["row_metadata", "replay_session"])
@pytest.mark.parametrize(
    "role", [MEMBER, ADMIN, OWNER], ids=["member", "admin", "owner"]
)
def test_baseline_of_another_workspace_is_not_found(
    auth_client,
    voice_call,
    own_project,
    other_project,
    other_workspace,
    organization,
    user,
    role,
    source,
):
    _set_role(user, organization, role)
    # An Admin or Owner may open the other workspace, but this request selected
    # its own.
    assert user.can_access_workspace(other_workspace) is (role != MEMBER)
    store = _SpanStore(other_project)
    _set_baseline(voice_call, other_project, store.trace_id, source)

    response = _compare(auth_client, voice_call, store)

    _assert_refused(response, store)
    assert store.reads == [{str(own_project.pk)}]


@pytest.mark.parametrize("source", ["row_metadata", "replay_session"])
def test_baseline_of_the_same_workspace_is_compared(
    auth_client, voice_call, own_project, other_project, organization, user, source
):
    _set_role(user, organization, MEMBER)
    store = _SpanStore(own_project)
    _set_baseline(voice_call, own_project, store.trace_id, source)

    _assert_compared(_compare(auth_client, voice_call, store))
    assert store.reads == [{str(own_project.pk)}]


@pytest.mark.parametrize("role", [ADMIN, OWNER], ids=["admin", "owner"])
def test_workspace_bound_key_does_not_reach_a_baseline_of_another_workspace(
    voice_call,
    workspace,
    own_project,
    other_project,
    other_workspace,
    organization,
    user,
    role,
):
    """The key stays in its workspace, though its user may open the other one."""
    _set_role(user, organization, role)
    assert user.can_access_workspace(other_workspace)
    client = _bound_key_client(user, organization, workspace)
    store = _SpanStore(other_project)
    _set_baseline(voice_call, other_project, store.trace_id)

    _assert_refused(_compare(client, voice_call, store), store)
    assert store.reads == [{str(own_project.pk)}]


@pytest.mark.parametrize("role", [ADMIN, OWNER], ids=["admin", "owner"])
def test_workspace_bound_key_compares_a_baseline_of_its_workspace(
    voice_call, workspace, own_project, other_project, organization, user, role
):
    _set_role(user, organization, role)
    client = _bound_key_client(user, organization, workspace)
    store = _SpanStore(own_project)
    _set_baseline(voice_call, own_project, store.trace_id)

    _assert_compared(_compare(client, voice_call, store))
    assert store.reads == [{str(own_project.pk)}]


def test_default_workspace_compares_a_baseline_of_a_project_without_workspace(
    auth_client,
    voice_call,
    workspace,
    own_project,
    other_project,
    legacy_project,
    organization,
    user,
):
    _set_role(user, organization, MEMBER)
    assert workspace.is_default
    store = _SpanStore(legacy_project)
    _set_baseline(voice_call, legacy_project, store.trace_id)

    _assert_compared(_compare(auth_client, voice_call, store))
    assert store.reads == [{str(own_project.pk), str(legacy_project.pk)}]


def test_admin_without_a_workspace_compares_across_the_organization(
    voice_call, own_project, other_project, foreign_project, organization, user
):
    _set_role(user, organization, ADMIN)
    store = _SpanStore(other_project)
    _set_baseline(voice_call, other_project, store.trace_id)

    _assert_compared(_compare_without_workspace(user, organization, voice_call, store))
    assert store.reads == [{str(own_project.pk), str(other_project.pk)}]


def test_baseline_of_another_organization_is_not_found(
    auth_client, voice_call, own_project, foreign_project, organization, user
):
    store = _SpanStore(foreign_project)
    _set_baseline(voice_call, foreign_project, store.trace_id)

    _assert_refused(_compare(auth_client, voice_call, store), store)

    store.reads.clear()
    _set_role(user, organization, ADMIN)
    response = _compare_without_workspace(user, organization, voice_call, store)
    _assert_refused(response, store)


def test_unknown_baseline_answers_as_one_out_of_scope(
    auth_client, voice_call, own_project, other_project
):
    store = _SpanStore(other_project)
    _set_baseline(voice_call, own_project, str(uuid.uuid4()))

    _assert_refused(_compare(auth_client, voice_call, store), store)


@pytest.mark.parametrize(
    "message",
    [
        "bad reader port",
        "No conversation span found for trace other-id",
        "No conversation span found: ClickHouse syntax error",
        "No conversation span found for trace {trace_id}: ClickHouse syntax error",
    ],
    ids=["unrelated", "other-trace", "same-prefix", "longer-message"],
)
def test_other_value_errors_stay_server_errors(
    auth_client, voice_call, own_project, message
):
    """Only the exact error for this trace is a 404, not one that resembles it."""
    trace_id = str(uuid.uuid4())
    _set_baseline(voice_call, own_project, trace_id)
    message = message.format(trace_id=trace_id)

    with patch(GET_READER, side_effect=ValueError(message)):
        response = auth_client.get(
            f"/simulate/call-executions/{voice_call.pk}/session-comparison/"
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert message not in response.content.decode()


@pytest.mark.parametrize("role", [MEMBER, OWNER], ids=["member", "owner"])
def test_request_without_scope_attributes_never_reads_beyond_the_role(
    own_project, other_project, foreign_project, organization, user, role
):
    """A request built with no organization or workspace falls back to the
    account's organization: every project of it for an Owner, none for a Member."""
    _set_role(user, organization, role)
    request = APIRequestFactory().get("/simulate/call-executions/x/session-comparison/")
    force_authenticate(request, user=user)
    call = SimpleNamespace(
        id=uuid.uuid4(),
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.COMPLETED,
        row_id=uuid.uuid4(),
    )
    row = SimpleNamespace(metadata={"trace_id": "trace-456"})

    with (
        patch(f"{VIEW}.get_object_or_404", side_effect=[call, row]),
        patch(f"{VIEW}.fetch_voice_conversation_span") as fetch_span,
        patch(f"{VIEW}.fetch_voice_trace_comparison_metrics", return_value=[]),
        patch(f"{VIEW}.fetch_voice_trace_comparison_transcripts", return_value={}),
        patch(f"{VIEW}.fetch_comparison_recordings", return_value={}),
    ):
        response = SessionComparisonChatSimView.as_view()(
            request, call_execution_id=call.id
        )

    assert response.status_code == status.HTTP_200_OK
    fetch_span.assert_called_once()
    assert fetch_span.call_args.args == ("trace-456",)
    readable = {own_project.pk, other_project.pk} if role == OWNER else set()
    assert set(fetch_span.call_args.kwargs["project_ids"]) == readable
