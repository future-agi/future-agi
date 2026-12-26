"""
Tests for the TraceToGraphView API endpoint.

POST /agent-playground/graphs/from-trace/

Collector traces live only in ClickHouse: there is no Postgres Trace row. The
view resolves the trace's project as trace detail does (the projects of the
caller's current workspace, read with the caller's current access to it,
optionally pinned by ``project_id``; the newest live copy wins) and builds the
graph from that project's spans. The ClickHouse reader is faked with
per-project copies; Postgres scope, the view and the converter run for real.
"""

import inspect
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agent_playground.models.graph import Graph
from agent_playground.models.node import Node
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace

NO_LLM_SPANS = "This trace contains no LLM spans to iterate on."


@pytest.fixture(autouse=True)
def workspace_member(db, user, organization, workspace):
    """The caller is a member of the workspace it imports from and into."""
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=organization
    )
    member, _ = WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return member


def _project(organization, workspace, name):
    from model_hub.models.ai_model import AIModel

    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _ch_span(name, observation_type="llm"):
    """A CHSpan-shaped row as ``_chspan_to_legacy_dict`` reads it."""
    return SimpleNamespace(
        id=uuid.uuid4().hex[:16],
        name=name,
        observation_type=observation_type,
        parent_span_id="",
        model="gpt-4",
        input=json.dumps({"messages": [{"role": "user", "content": "Hello"}]}),
        output=json.dumps(
            {"choices": [{"message": {"content": "Hi!", "role": "assistant"}}]}
        ),
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        attributes_extra=json.dumps({"model_parameters": {"temperature": 0.7}}),
    )


class _Copies:
    """``get_reader()`` stand-in over per-project ClickHouse copies of traces.

    Honours the real reader's scope: ``newest_trace_project`` picks the newest
    copy among ``project_ids`` (ties broken by project id), ``get_trace_row``
    and ``list_by_trace`` read only the pinned project, and an unpinned span
    read fails as the real one does. A copy added with ``fail_span_read``
    raises on its span read, as a ClickHouse error would.
    """

    def __init__(self):
        self.copies = []
        self.span_reads = []

    def add(self, project, trace_id, *, name, version, spans, fail_span_read=False):
        self.copies.append(
            SimpleNamespace(
                project_id=str(project.id),
                trace_id=str(trace_id),
                name=name,
                version=version,
                spans=spans,
                fail_span_read=fail_span_read,
            )
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _copy(self, trace_id, project_id):
        for copy in self.copies:
            if copy.trace_id == str(trace_id) and copy.project_id == str(project_id):
                return copy
        return None

    def newest_trace_project(self, trace_id, project_ids):
        pids = {str(pid) for pid in project_ids}
        rows = sorted(
            (
                copy
                for copy in self.copies
                if copy.trace_id == str(trace_id) and copy.project_id in pids
            ),
            key=lambda copy: (copy.version, copy.project_id),
            reverse=True,
        )
        return rows[0].project_id if rows else None

    def get_trace_row(self, trace_id, *, project_id=None):
        assert project_id, "unpinned trace row read"
        copy = self._copy(trace_id, project_id)
        if copy is None:
            return None
        return {"id": copy.trace_id, "project_id": copy.project_id, "name": copy.name}

    def list_by_trace(self, trace_id, *, project_id=None, **_):
        assert project_id, "unpinned span read"
        self.span_reads.append((str(trace_id), str(project_id)))
        copy = self._copy(trace_id, project_id)
        if copy and copy.fail_span_read:
            raise RuntimeError("clickhouse span read failed")
        return list(copy.spans) if copy else []


@pytest.fixture
def clickhouse(monkeypatch):
    """Every test reads this fake; empty unless a test adds copies."""
    reader = _Copies()
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    return reader


@pytest.fixture
def project(db, organization, workspace):
    return _project(organization, workspace, "Test Project")


@pytest.fixture
def trace_with_llm_spans(clickhouse, project):
    """A collector trace with one LLM span, held only in ClickHouse."""
    trace_id = uuid.uuid4()
    clickhouse.add(
        project,
        trace_id,
        name="Agent Trace",
        version=1,
        spans=[_ch_span("First Call")],
    )
    return trace_id


@pytest.fixture
def trace_no_llm(clickhouse, project):
    """A collector trace with only non-LLM spans."""
    trace_id = uuid.uuid4()
    clickhouse.add(
        project,
        trace_id,
        name="Chain-only Trace",
        version=1,
        spans=[_ch_span("Agent", observation_type="chain")],
    )
    return trace_id


@pytest.fixture
def other_organization(db):
    return Organization.objects.create(name="Other Org")


@pytest.fixture
def replayed_trace(clickhouse, organization, workspace, other_organization, user):
    """One trace id written into two of the caller's projects and into another
    organization's project; the foreign copy is the newest write overall."""
    older = _project(organization, workspace, "older")
    newer = _project(organization, workspace, "newer")
    foreign_workspace = Workspace.no_workspace_objects.create(
        name="Foreign Workspace",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    foreign = _project(other_organization, foreign_workspace, "foreign")
    trace_id = uuid.uuid4()
    for project, version in ((older, 10), (newer, 20), (foreign, 30)):
        clickhouse.add(
            project,
            trace_id,
            name=f"{project.name} trace",
            version=version,
            spans=[_ch_span(f"{project.name} call")],
        )
    return SimpleNamespace(older=older, newer=newer, foreign=foreign, trace_id=trace_id)


def _node_names(response):
    version_id = response.data["result"]["version_id"]
    nodes = Node.no_workspace_objects.filter(graph_version_id=version_id)
    return sorted(nodes.values_list("name", flat=True))


def _graphs_from(trace_id):
    return Graph.no_workspace_objects.filter(
        description=f"Created from trace {trace_id}"
    )


@pytest.mark.django_db
class TestTraceToGraphAPI:
    URL = reverse("graph-from-trace")

    def test_create_graph_from_trace(
        self, authenticated_client, trace_with_llm_spans, llm_node_template
    ):
        # A collector trace: nothing in Postgres.
        assert not Trace.no_workspace_objects.filter(id=trace_with_llm_spans).exists()

        response = authenticated_client.post(
            self.URL,
            data={"trace_id": str(trace_with_llm_spans)},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        result = response.data["result"]
        graph = Graph.no_workspace_objects.get(id=result["graph_id"])
        # The name comes from the ClickHouse trace row.
        assert graph.name == "Iterate: Agent Trace"
        assert _node_names(response) == ["First Call"]

    def test_project_id_pins_the_copy(
        self, authenticated_client, replayed_trace, llm_node_template
    ):
        response = authenticated_client.post(
            self.URL,
            data={
                "trace_id": str(replayed_trace.trace_id),
                "project_id": str(replayed_trace.older.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        graph = Graph.no_workspace_objects.get(id=response.data["result"]["graph_id"])
        assert graph.name == "Iterate: older trace"
        assert _node_names(response) == ["older call"]

    def test_without_project_id_the_newest_copy_in_scope_wins(
        self, authenticated_client, replayed_trace, llm_node_template
    ):
        response = authenticated_client.post(
            self.URL,
            data={"trace_id": str(replayed_trace.trace_id)},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        # The foreign organization's copy is newer, but never a candidate.
        assert _node_names(response) == ["newer call"]

    @pytest.mark.parametrize("pin", ["foreign", "unknown"])
    def test_pin_outside_scope_returns_404(
        self, authenticated_client, replayed_trace, llm_node_template, pin
    ):
        project_id = {
            "foreign": str(replayed_trace.foreign.id),
            "unknown": str(uuid.uuid4()),
        }[pin]

        response = authenticated_client.post(
            self.URL,
            data={"trace_id": str(replayed_trace.trace_id), "project_id": project_id},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.data["detail"] == "Trace not found"
        assert not _graphs_from(replayed_trace.trace_id).exists()

    def test_pin_to_a_project_without_the_trace_returns_404(
        self, authenticated_client, project, replayed_trace, llm_node_template
    ):
        response = authenticated_client.post(
            self.URL,
            data={
                "trace_id": str(replayed_trace.trace_id),
                "project_id": str(project.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_missing_trace_id(self, authenticated_client):
        response = authenticated_client.post(self.URL, data={}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_nonexistent_trace(self, authenticated_client, clickhouse):
        response = authenticated_client.post(
            self.URL,
            data={"trace_id": str(uuid.uuid4())},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_trace_wrong_organization(
        self, authenticated_client, clickhouse, other_organization, user
    ):
        """Should return 404 for traces held only by a different org."""
        foreign_workspace = Workspace.no_workspace_objects.create(
            name="Other Org Workspace",
            organization=other_organization,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_project = _project(other_organization, foreign_workspace, "Other")
        trace_id = uuid.uuid4()
        clickhouse.add(
            other_project,
            trace_id,
            name="Other Trace",
            version=1,
            spans=[_ch_span("Other LLM")],
        )

        response = authenticated_client.post(
            self.URL,
            data={"trace_id": str(trace_id)},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not _graphs_from(trace_id).exists()

    def test_trace_same_org_other_workspace_returns_404(
        self, authenticated_client, clickhouse, organization, user, llm_node_template
    ):
        """Should return 404 for same-org traces outside the active workspace,
        pinned or not."""
        other_workspace = Workspace.no_workspace_objects.create(
            name="Trace Import Hidden Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_project = _project(
            organization, other_workspace, "Hidden Trace Import Project"
        )
        trace_id = uuid.uuid4()
        clickhouse.add(
            hidden_project,
            trace_id,
            name="Hidden Agent Trace",
            version=1,
            spans=[_ch_span("Hidden LLM")],
        )

        for data in (
            {"trace_id": str(trace_id)},
            {"trace_id": str(trace_id), "project_id": str(hidden_project.id)},
        ):
            response = authenticated_client.post(self.URL, data=data, format="json")
            assert response.status_code == status.HTTP_404_NOT_FOUND

        assert not _graphs_from(trace_id).exists()

    def test_a_new_default_workspace_stays_outside_an_import_from_the_old_default(
        self,
        authenticated_client,
        clickhouse,
        organization,
        workspace,
        user,
        llm_node_template,
        monkeypatch,
    ):
        """An in-flight request still carries the old default workspace while
        another workspace of the organization becomes the default. The caller
        is a member of the old default only: its traces import, and the new
        default's trace is neither read nor imported, pinned or not."""
        client_module = inspect.getmodule(type(authenticated_client))
        Workspace.no_workspace_objects.filter(id=workspace.id).update(is_default=False)
        new_default = Workspace.no_workspace_objects.create(
            name="Trace Import New Default Workspace",
            organization=organization,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        original_initial = client_module._initial_with_context

        def initial_with_earlier_default(view, request, *args, **kwargs):
            result = original_initial(view, request, *args, **kwargs)
            request.workspace.is_default = True
            return result

        monkeypatch.setattr(
            client_module, "_initial_with_context", initial_with_earlier_default
        )
        own_project = _project(organization, workspace, "Old default project")
        new_project = _project(organization, new_default, "New default project")
        own_trace, new_trace = uuid.uuid4(), uuid.uuid4()
        clickhouse.add(
            own_project,
            own_trace,
            name="Old default trace",
            version=1,
            spans=[_ch_span("Old default LLM")],
        )
        clickhouse.add(
            new_project,
            new_trace,
            name="New default trace",
            version=1,
            spans=[_ch_span("New default LLM")],
        )

        own = authenticated_client.post(
            self.URL, data={"trace_id": str(own_trace)}, format="json"
        )
        assert own.status_code == status.HTTP_201_CREATED, own.data
        assert _node_names(own) == ["Old default LLM"]

        for data in (
            {"trace_id": str(new_trace)},
            {"trace_id": str(new_trace), "project_id": str(new_project.id)},
        ):
            response = authenticated_client.post(self.URL, data=data, format="json")
            assert response.status_code == status.HTTP_404_NOT_FOUND

        assert (str(new_trace), str(new_project.id)) not in clickhouse.span_reads
        assert not _graphs_from(new_trace).exists()

    def test_trace_no_llm_spans(
        self, authenticated_client, trace_no_llm, llm_node_template
    ):
        response = authenticated_client.post(
            self.URL,
            data={"trace_id": str(trace_no_llm)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["detail"] == NO_LLM_SPANS
        assert not _graphs_from(trace_no_llm).exists()

    def test_postgres_fallback_reads_only_the_resolved_project(
        self,
        authenticated_client,
        clickhouse,
        project,
        other_organization,
        user,
        llm_node_template,
    ):
        """A ClickHouse span-read failure falls back to Postgres spans of the
        resolved project only, never another organization's legacy rows for the
        same trace id."""
        foreign_secret = "org-b-secret-llm-call"
        foreign_workspace = Workspace.no_workspace_objects.create(
            name="Legacy Org Workspace",
            organization=other_organization,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        foreign_project = _project(other_organization, foreign_workspace, "Legacy")
        trace_id = uuid.uuid4()
        # Org B: a legacy Postgres trace with this id and an LLM span.
        foreign_trace = Trace.no_workspace_objects.create(
            id=trace_id, project=foreign_project, name="Legacy", input={}, output={}
        )
        now = timezone.now()
        ObservationSpan.no_workspace_objects.create(
            id=f"span_{uuid.uuid4().hex[:16]}",
            project=foreign_project,
            trace=foreign_trace,
            name=foreign_secret,
            observation_type="llm",
            start_time=now,
            end_time=now + timedelta(seconds=1),
            input={"messages": [{"role": "user", "content": foreign_secret}]},
            output={"choices": [{"message": {"content": foreign_secret}}]},
            model="gpt-4",
            model_parameters={},
            status="OK",
            span_attributes={},
        )
        # Org A (the caller): a ClickHouse copy whose span read fails.
        clickhouse.add(
            project,
            trace_id,
            name="Own Trace",
            version=1,
            spans=[_ch_span("Own LLM")],
            fail_span_read=True,
        )

        response = authenticated_client.post(
            self.URL,
            data={"trace_id": str(trace_id)},
            format="json",
        )

        # The fallback ran, for the caller's project only.
        assert clickhouse.span_reads == [(str(trace_id), str(project.id))]
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert response.data["detail"] == NO_LLM_SPANS
        assert foreign_secret not in response.content.decode()
        assert not _graphs_from(trace_id).exists()
        assert not Node.no_workspace_objects.filter(name=foreign_secret).exists()

    def test_project_scope_over_the_trace_detail_cap_is_refused(
        self, authenticated_client, replayed_trace, llm_node_template, monkeypatch
    ):
        # Trace detail's cap, lowered: the caller has two projects in scope.
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.trace_detail_reads._MAX_ACCESSIBLE_PROJECTS",
            1,
        )

        unpinned = authenticated_client.post(
            self.URL,
            data={"trace_id": str(replayed_trace.trace_id)},
            format="json",
        )

        # The cap is fixed: the answer names the way out, not a retry.
        assert unpinned.status_code == status.HTTP_400_BAD_REQUEST
        assert unpinned.data["code"] == "project_scope_too_large"
        assert "Pass project_id" in unpinned.data["detail"]
        assert "retry" not in str(unpinned.data).lower()
        assert not _graphs_from(replayed_trace.trace_id).exists()

        # A pinned call is one project, under the cap.
        pinned = authenticated_client.post(
            self.URL,
            data={
                "trace_id": str(replayed_trace.trace_id),
                "project_id": str(replayed_trace.older.id),
            },
            format="json",
        )

        assert pinned.status_code == status.HTTP_201_CREATED, pinned.data
        assert _node_names(pinned) == ["older call"]

    def test_unauthenticated(self, api_client, trace_with_llm_spans):
        response = api_client.post(
            self.URL,
            data={"trace_id": str(trace_with_llm_spans)},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
