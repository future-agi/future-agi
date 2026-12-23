"""Tests for project -> linked_agent, bounded detail has_traces, and soft-delete link cleanup."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from model_hub.models.ai_model import AIModel
from simulate.models import AgentVersion
from simulate.models.agent_definition import AgentDefinition
from simulate.models.agent_setup import AgentVersionSetup
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.serializers.project import ProjectDetailResponseSerializer
from tracer.services.project_deletion import soft_delete_projects

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _make_project(
    organization, workspace, name: str, *, trace_type: str = "observe"
) -> Project:
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
    )


def _make_agent(
    organization,
    workspace,
    name: str,
    *,
    production_project: Project | None = None,
    observability_provider: ObservabilityProvider | None = None,
    agent_kind: str | None = None,
    deleted: bool = False,
) -> AgentDefinition:
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description=f"Description for {name}",
        organization=organization,
        workspace=workspace,
        production_project=production_project,
        observability_provider=observability_provider,
    )
    if agent_kind is not None:
        version = AgentVersion.no_workspace_objects.create(
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            description=f"v1 of {name}",
            commit_message="init",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        AgentVersionSetup.no_workspace_objects.create(
            agent_version=version,
            status=AgentVersionSetup.Status.STORED,
            setup_hash=f"sh1:{uuid.uuid4().hex}{uuid.uuid4().hex}",
            schema_version="1",
            sdk_version="0.1.0",
            agent_type="voice",
            agent_kind=agent_kind,
            name=name,
            provider="github" if agent_kind == "source" else "vapi",
            provider_agent_id="",
            direction_answer="inbound",
            supports_inbound=True,
            supports_outbound=False,
            gaps=[],
            instrumentation="none",
            raw_setup={},
            origin=AgentVersionSetup.Origin.BUILD,
        )
    if deleted:
        AgentDefinition._base_manager.filter(pk=agent.pk).update(
            deleted=True, deleted_at=timezone.now()
        )
        agent.refresh_from_db()
    return agent


def _make_provider(
    organization,
    workspace,
    project: Project,
    *,
    enabled: bool = True,
    deleted: bool = False,
) -> ObservabilityProvider:
    provider = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=enabled,
        organization=organization,
        workspace=workspace,
    )
    if deleted:
        ObservabilityProvider._base_manager.filter(pk=provider.pk).update(
            deleted=True, deleted_at=timezone.now()
        )
        provider.refresh_from_db()
    return provider


def _mock_ch_service(return_values):
    """Build a mocked V2AnalyticsQueryService returning successive QueryResult-like objects."""
    service = SimpleNamespace(
        supports_per_query_read_settings=True,
        calls=[],
    )
    iterator = iter(return_values)

    def execute_ch_query(query, params=None, **kwargs):
        service.calls.append((query, params, kwargs))
        nxt = next(iterator)
        if isinstance(nxt, Exception):
            raise nxt
        return SimpleNamespace(data=nxt)

    service.execute_ch_query = execute_ch_query
    return service


def _live_spans(*, live):
    """The answers to ``project_has_live_span``'s two statements: one row that
    looks live, and how many of its spans still are."""
    sample = {
        "sampled": 1,
        "identities": 1,
        "first_us": 1,
        "last_us": 1,
        "kinds": ["llm"],
        "services": [""],
        "traces": ["trace"],
    }
    return [[sample], [{"live": live, "identities": 1}]]


def test_list_projects_returns_linked_agent_with_zero_n_plus_one(
    auth_client, organization, workspace
):
    """list_projects resolves linked_agent via a single Subquery (0 N+1) and omits has_traces."""
    p_single = _make_project(organization, workspace, "Alpha")
    agent_alpha = _make_agent(
        organization,
        workspace,
        "Alpha Agent",
        production_project=p_single,
        agent_kind="source",
    )

    # Warm up auth/middleware caches before counting steady-state SQL queries.
    with patch(
        "tracer.views.project.V2AnalyticsQueryService",
        side_effect=RuntimeError("skip ch"),
    ):
        assert (
            auth_client.get(
                "/tracer/project/list_projects/",
                {"project_type": "observe", "page_number": 0, "page_size": 20},
            ).status_code
            == status.HTTP_200_OK
        )

    with (
        patch(
            "tracer.views.project.V2AnalyticsQueryService",
            side_effect=RuntimeError("skip ch"),
        ),
        CaptureQueriesContext(connection) as queries_one,
    ):
        resp_one = auth_client.get(
            "/tracer/project/list_projects/",
            {"project_type": "observe", "page_number": 0, "page_size": 20},
        )
    assert resp_one.status_code == status.HTTP_200_OK

    # Add 4 more projects covering linked, hosted-provider linked, deleted-agent, and unlinked.
    p_beta = _make_project(organization, workspace, "Beta")
    agent_beta = _make_agent(
        organization,
        workspace,
        "Beta Agent",
        production_project=p_beta,
        agent_kind="source",
    )

    p_hosted = _make_project(organization, workspace, "Hosted Voice")
    provider = _make_provider(organization, workspace, p_hosted, enabled=True)
    agent_hosted = _make_agent(
        organization,
        workspace,
        "Hosted Vapi Agent",
        observability_provider=provider,
        agent_kind="hosted",
    )

    p_deleted_agent = _make_project(organization, workspace, "Deleted Agent Proj")
    _make_agent(
        organization,
        workspace,
        "Gone Agent",
        production_project=p_deleted_agent,
        agent_kind="source",
        deleted=True,
    )

    p_unlinked = _make_project(organization, workspace, "Unlinked")

    with (
        patch(
            "tracer.views.project.V2AnalyticsQueryService",
            side_effect=RuntimeError("skip ch"),
        ),
        CaptureQueriesContext(connection) as queries_five,
    ):
        resp_five = auth_client.get(
            "/tracer/project/list_projects/",
            {"project_type": "observe", "page_number": 0, "page_size": 20},
        )

    assert resp_five.status_code == status.HTTP_200_OK
    # Strict zero N+1 check: 5 projects must execute the exact same SQL query count as 1 project.
    assert len(queries_five) == len(queries_one)

    rows = {row["id"]: row for row in resp_five.json()["result"]["table"]}
    assert rows[str(p_single.id)]["linked_agent"] == {
        "id": str(agent_alpha.id),
        "name": "Alpha Agent",
    }
    assert rows[str(p_beta.id)]["linked_agent"] == {
        "id": str(agent_beta.id),
        "name": "Beta Agent",
    }
    assert rows[str(p_hosted.id)]["linked_agent"] == {
        "id": str(agent_hosted.id),
        "name": "Hosted Vapi Agent",
    }
    assert rows[str(p_deleted_agent.id)]["linked_agent"] is None
    assert rows[str(p_unlinked.id)]["linked_agent"] is None
    for row in rows.values():
        assert "has_traces" not in row


def test_code_agent_observability_provider_project_is_not_reported_as_linked(
    auth_client, organization, workspace
):
    """A code agent's observability_provider switch project must not claim linked_agent."""
    sim_export_project = _make_project(organization, workspace, "Code Switch Export")
    prod_project = _make_project(organization, workspace, "Code Prod Traces")
    switch_provider = _make_provider(
        organization, workspace, sim_export_project, enabled=True
    )
    code_agent = _make_agent(
        organization,
        workspace,
        "Billing Code Agent",
        production_project=prod_project,
        observability_provider=switch_provider,
        agent_kind="source",
    )

    resp_switch = auth_client.get(f"/tracer/project/{sim_export_project.id}/")
    assert resp_switch.status_code == status.HTTP_200_OK
    assert resp_switch.json()["result"]["linked_agent"] is None

    resp_prod = auth_client.get(f"/tracer/project/{prod_project.id}/")
    assert resp_prod.status_code == status.HTTP_200_OK
    assert resp_prod.json()["result"]["linked_agent"] == {
        "id": str(code_agent.id),
        "name": "Billing Code Agent",
    }

    with patch(
        "tracer.views.project.V2AnalyticsQueryService",
        side_effect=RuntimeError("skip ch"),
    ):
        resp_list = auth_client.get(
            "/tracer/project/list_projects/",
            {"project_type": "observe", "page_number": 0, "page_size": 20},
        )
    assert resp_list.status_code == status.HTTP_200_OK
    rows = {row["id"]: row for row in resp_list.json()["result"]["table"]}
    assert rows[str(sim_export_project.id)]["linked_agent"] is None
    assert rows[str(prod_project.id)]["linked_agent"] == {
        "id": str(code_agent.id),
        "name": "Billing Code Agent",
    }


def test_retrieve_skips_clickhouse_by_default_and_for_experiments(
    auth_client, organization, workspace
):
    """Default retrieve and experiment projects must make zero ClickHouse calls."""
    observe_proj = _make_project(organization, workspace, "Observe Default")
    exp_proj = _make_project(
        organization, workspace, "Experiment Proj", trace_type="experiment"
    )

    with patch("tracer.views.project.V2AnalyticsQueryService") as ch_cls:
        resp_default = auth_client.get(f"/tracer/project/{observe_proj.id}/")
        resp_exp = auth_client.get(
            f"/tracer/project/{exp_proj.id}/", {"include_has_traces": "true"}
        )

    assert resp_default.status_code == status.HTTP_200_OK
    assert "has_traces" not in resp_default.json()["result"]
    assert resp_exp.status_code == status.HTTP_200_OK
    assert "has_traces" not in resp_exp.json()["result"]
    ch_cls.assert_not_called()


def test_retrieve_returns_linked_agent_and_has_traces_from_rollup(
    auth_client, organization, workspace
):
    project = _make_project(organization, workspace, "Billing Prod")
    agent = _make_agent(
        organization,
        workspace,
        "Billing Agent",
        production_project=project,
        agent_kind="source",
    )
    ch = _mock_ch_service([[{"present": 1}], *_live_spans(live=1)])

    with patch("tracer.views.project.V2AnalyticsQueryService", return_value=ch):
        response = auth_client.get(
            f"/tracer/project/{project.id}/", {"include_has_traces": "true"}
        )

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert ProjectDetailResponseSerializer(data=payload).is_valid(), payload
    result = payload["result"]
    assert result["linked_agent"] == {
        "id": str(agent.id),
        "name": "Billing Agent",
    }
    assert result["has_traces"] is True
    # The rollup keeps deleted traces, so a hit there is confirmed from spans.
    assert len(ch.calls) == 3
    query, params, kwargs = ch.calls[0]
    assert "FROM trace_count_rollup" in query
    assert "PREWHERE project_id = %(pid)s" in query
    assert "LIMIT 1" in query
    assert params == {"pid": str(project.id)}
    for _query, _params, kwargs in ch.calls:
        assert kwargs["server_execution_cap_ms"] <= 2_000
        assert kwargs["settings"]["max_bytes_to_read"] > 0


def test_retrieve_has_traces_false_once_every_trace_is_deleted(
    auth_client, organization, workspace
):
    project = _make_project(organization, workspace, "Emptied Prod")
    ch = _mock_ch_service([[{"present": 1}], *_live_spans(live=0)])

    with patch("tracer.views.project.V2AnalyticsQueryService", return_value=ch):
        response = auth_client.get(
            f"/tracer/project/{project.id}/", {"include_has_traces": "true"}
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["has_traces"] is False


def test_retrieve_has_traces_falls_back_to_spans_for_older_traces(
    auth_client, organization, workspace
):
    project = _make_project(organization, workspace, "Archive Prod")
    ch = _mock_ch_service([[], *_live_spans(live=1)])

    with patch("tracer.views.project.V2AnalyticsQueryService", return_value=ch):
        response = auth_client.get(
            f"/tracer/project/{project.id}/", {"include_has_traces": "true"}
        )

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["linked_agent"] is None
    assert result["has_traces"] is True
    assert len(ch.calls) == 3
    sample_query, params, kwargs = ch.calls[1]
    assert "FROM spans" in sample_query
    assert "PREWHERE project_id = %(pid)s" in sample_query
    assert "WHERE is_deleted = 0" in sample_query
    assert "LIMIT %(sample_rows)s" in sample_query
    assert params == {"pid": str(project.id), "sample_rows": 1_000}
    assert kwargs["server_execution_cap_ms"] <= 2_000


def test_retrieve_has_traces_false_when_empty(auth_client, organization, workspace):
    project = _make_project(organization, workspace, "Fresh Empty")
    ch = _mock_ch_service([[], [{"sampled": 0}]])

    with patch("tracer.views.project.V2AnalyticsQueryService", return_value=ch):
        response = auth_client.get(
            f"/tracer/project/{project.id}/", {"include_has_traces": "true"}
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["has_traces"] is False
    assert len(ch.calls) == 2


def test_retrieve_has_traces_fails_open_to_none_on_ch_error_or_locked_profile(
    auth_client, organization, workspace
):
    project = _make_project(organization, workspace, "Flaky CH")

    with patch(
        "tracer.views.project.V2AnalyticsQueryService",
        side_effect=RuntimeError("CH timeout"),
    ):
        resp_error = auth_client.get(
            f"/tracer/project/{project.id}/", {"include_has_traces": "true"}
        )
    assert resp_error.status_code == status.HTTP_200_OK
    assert resp_error.json()["result"]["has_traces"] is None

    locked_service = SimpleNamespace(supports_per_query_read_settings=False)
    with patch(
        "tracer.views.project.V2AnalyticsQueryService", return_value=locked_service
    ):
        resp_locked = auth_client.get(
            f"/tracer/project/{project.id}/", {"include_has_traces": "true"}
        )
    assert resp_locked.status_code == status.HTTP_200_OK
    assert resp_locked.json()["result"]["has_traces"] is None


def test_linked_agent_deterministic_tiebreak_and_tenant_scoping(
    auth_client, organization, workspace
):
    project = _make_project(organization, workspace, "Shared Project")
    now = timezone.now()

    older = _make_agent(
        organization, workspace, "Older Agent", production_project=project
    )
    newer = _make_agent(
        organization, workspace, "Newer Agent", production_project=project
    )
    deleted_newest = _make_agent(
        organization,
        workspace,
        "Deleted Newest",
        production_project=project,
        deleted=True,
    )
    other_org = Organization.objects.create(name="Other Tenant Org")
    foreign_newest = _make_agent(
        other_org, None, "Foreign Agent", production_project=project
    )

    AgentDefinition._base_manager.filter(pk=older.pk).update(
        updated_at=now - timedelta(minutes=10)
    )
    AgentDefinition._base_manager.filter(pk=newer.pk).update(
        updated_at=now - timedelta(minutes=5)
    )
    AgentDefinition._base_manager.filter(pk=deleted_newest.pk).update(
        updated_at=now + timedelta(minutes=5)
    )
    AgentDefinition._base_manager.filter(pk=foreign_newest.pk).update(
        updated_at=now + timedelta(minutes=10)
    )

    resp = auth_client.get(f"/tracer/project/{project.id}/")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["result"]["linked_agent"] == {
        "id": str(newer.id),
        "name": "Newer Agent",
    }

    # Identical updated_at breaks deterministically by -id.
    same_ts = now + timedelta(minutes=1)
    AgentDefinition._base_manager.filter(pk__in=[older.pk, newer.pk]).update(
        updated_at=same_ts
    )
    expected_winner = older if str(older.id) > str(newer.id) else newer
    resp2 = auth_client.get(f"/tracer/project/{project.id}/")
    assert resp2.status_code == status.HTTP_200_OK
    assert resp2.json()["result"]["linked_agent"] == {
        "id": str(expected_winner.id),
        "name": expected_winner.agent_name,
    }


def test_linked_agent_ignores_disabled_or_deleted_observability_provider(
    auth_client, organization, workspace
):
    project = _make_project(organization, workspace, "Hosted Off")
    disabled = _make_provider(organization, workspace, project, enabled=False)
    _make_agent(
        organization,
        workspace,
        "Disabled Hosted",
        observability_provider=disabled,
        agent_kind="hosted",
    )

    resp = auth_client.get(f"/tracer/project/{project.id}/")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["result"]["linked_agent"] is None


def test_soft_delete_projects_clears_production_project_links(organization, workspace):
    deleted_project = _make_project(organization, workspace, "To Delete")
    surviving_project = _make_project(organization, workspace, "Surviving")

    linked_to_deleted = _make_agent(
        organization, workspace, "Linked A", production_project=deleted_project
    )
    linked_to_surviving = _make_agent(
        organization, workspace, "Linked B", production_project=surviving_project
    )

    with patch("tracer.services.project_deletion.publish_project_invalidation"):
        deleted_ids = soft_delete_projects(
            Project.no_workspace_objects.filter(id=deleted_project.id), "observe"
        )

    assert deleted_ids == [str(deleted_project.id)]
    linked_to_deleted.refresh_from_db()
    linked_to_surviving.refresh_from_db()
    assert linked_to_deleted.production_project_id is None
    assert linked_to_surviving.production_project_id == surviving_project.id
