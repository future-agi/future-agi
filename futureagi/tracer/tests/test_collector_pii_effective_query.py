"""The collector's effective PII redaction query against the migrated schema.

The statement is read from the collector's source and run on the Django test
database, so every table and column it names must exist in the real schema
and its result must match the projects built here with the ORM.
"""

import re
import uuid
from pathlib import Path

import pytest
from django.db import connection

from model_hub.models.ai_model import AIModel
from simulate.models.agent_definition import AgentDefinition
from tracer.models.observability_provider import ObservabilityProvider
from tracer.models.project import Project
from tracer.services.simulation_project import ensure_simulation_project

pytestmark = pytest.mark.django_db

PII_ON = {"pii_redaction_enabled": True}


def effective_query():
    """Return the collector's statement in psycopg style and its $1 count."""
    source = (
        Path(__file__).resolve().parents[3] / "fi-collector/pkg/auth/pgresolver.go"
    ).read_text()
    match = re.search(r"const piiEffectiveQuery = `(.*?)`", source, re.DOTALL)
    assert match is not None
    # One literal: a constant built with + would be cut at its first part.
    assert not source[match.end() :].lstrip().startswith("+")
    sql = match.group(1).replace("%", "%%")
    sql, count = re.subn(r"\$1\b", "%s", sql)
    assert count >= 1
    assert re.search(r"\$\d", sql) is None
    return sql, count


def read_effective(*projects):
    """Run the statement for the projects; map each returned id to its setting.

    The id is the first column and the effective setting the last.
    """
    sql, count = effective_query()
    ids = [project.id for project in projects]
    with connection.cursor() as cursor:
        cursor.execute(sql, [ids] * count)
        rows = cursor.fetchall()
    # Every id passed is live: exactly one row each.
    assert len(rows) == len(projects)
    result = {}
    for row in rows:
        assert isinstance(row[-1], bool)
        result[str(row[0])] = row[-1]
    return result


def execute_one(sql, params):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        assert cursor.rowcount == 1


def make_project(
    organization, workspace, metadata=None, name=None, trace_type="observe"
):
    return Project.objects.create(
        name=name or f"pii-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        metadata=metadata or {},
    )


def make_hidden_project(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name=f"pii-{uuid.uuid4().hex}",
        description="Agent with a hidden simulation project",
        agent_type="text",
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    hidden = ensure_simulation_project(agent)
    assert hidden.simulation_agent_id == agent.id
    return agent, hidden


def link_production_project(agent, project):
    execute_one(
        "UPDATE simulate_agent_definition SET production_project_id = %s WHERE id = %s",
        [project.id, agent.id],
    )


def link_provider(agent, project):
    """Link the agent to a new observability provider of the project."""
    provider = ObservabilityProvider.objects.create(
        project=project,
        provider="others",
        enabled=True,
        organization=project.organization,
        workspace=project.workspace,
    )
    execute_one(
        "UPDATE simulate_agent_definition SET observability_provider_id = %s"
        " WHERE id = %s",
        [provider.id, agent.id],
    )


def test_collector_pii_query_reads_visible_projects(organization, workspace):
    flag_on = make_project(organization, workspace, PII_ON)
    flag_off = make_project(organization, workspace)
    # Off on its own row, on for an experiment project of the same name.
    name_wide = make_project(organization, workspace)
    make_project(
        organization, workspace, PII_ON, name=name_wide.name, trace_type="experiment"
    )

    result = read_effective(flag_on, flag_off, name_wide)

    assert result[str(flag_on.id)] is True
    assert result[str(flag_off.id)] is False
    assert result[str(name_wide.id)] is True


def test_collector_pii_query_reads_a_null_workspace_project(organization, workspace):
    null_on = make_project(organization, workspace, PII_ON)
    null_off = make_project(organization, workspace)
    for project in (null_on, null_off):
        execute_one(
            "UPDATE tracer_project SET workspace_id = NULL WHERE id = %s",
            [project.id],
        )

    result = read_effective(null_on, null_off)

    assert result[str(null_on.id)] is True
    assert result[str(null_off.id)] is False


def test_collector_pii_query_reads_a_hidden_project_from_its_production_source(
    organization, workspace
):
    source_on = make_project(organization, workspace, PII_ON)
    source_off = make_project(organization, workspace)
    agent_on, hidden_on = make_hidden_project(organization, workspace)
    agent_off, hidden_off = make_hidden_project(organization, workspace)
    _, hidden_unlinked = make_hidden_project(organization, workspace)
    link_production_project(agent_on, source_on)
    link_production_project(agent_off, source_off)

    result = read_effective(hidden_on, hidden_off, hidden_unlinked)

    assert result[str(hidden_on.id)] is True
    assert result[str(hidden_off.id)] is False
    assert result[str(hidden_unlinked.id)] is False


def test_collector_pii_query_reads_a_hidden_project_from_its_provider_source(
    organization, workspace
):
    source = make_project(organization, workspace, PII_ON)
    agent, hidden = make_hidden_project(organization, workspace)
    _, hidden_unlinked = make_hidden_project(organization, workspace)
    link_provider(agent, source)

    result = read_effective(hidden, hidden_unlinked)

    assert result[str(hidden.id)] is True
    assert result[str(hidden_unlinked.id)] is False


def test_collector_pii_query_reads_a_hidden_project_on_when_either_source_is_on(
    organization, workspace
):
    production_off = make_project(organization, workspace)
    provider_on = make_project(organization, workspace, PII_ON)
    agent, hidden = make_hidden_project(organization, workspace)
    link_production_project(agent, production_off)
    link_provider(agent, provider_on)

    result = read_effective(hidden)

    assert result[str(hidden.id)] is True


def test_collector_pii_query_null_workspace_inherits_default_workspace_redaction(
    organization, workspace
):
    from accounts.models.workspace import Workspace
    from tracer.utils.create_otel_span import project_pii_redaction_enabled

    Workspace.all_objects.filter(pk=workspace.pk).update(
        is_default=True, is_active=True
    )
    other_workspace = Workspace.objects.create(
        name=f"non-default-{uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
    )

    shared_name = f"pii-default-inherit-{uuid.uuid4().hex[:8]}"
    null_proj = make_project(organization, workspace, name=shared_name)
    execute_one(
        "UPDATE tracer_project SET workspace_id = NULL WHERE id = %s",
        [null_proj.id],
    )
    null_proj.refresh_from_db()
    make_project(
        organization, workspace, PII_ON, name=shared_name, trace_type="experiment"
    )

    non_default_name = f"pii-non-default-{uuid.uuid4().hex[:8]}"
    null_non_default = make_project(organization, workspace, name=non_default_name)
    execute_one(
        "UPDATE tracer_project SET workspace_id = NULL WHERE id = %s",
        [null_non_default.id],
    )
    null_non_default.refresh_from_db()
    make_project(
        organization,
        other_workspace,
        PII_ON,
        name=non_default_name,
        trace_type="experiment",
    )

    result = read_effective(null_proj, null_non_default)

    assert result[str(null_proj.id)] is True
    assert project_pii_redaction_enabled(null_proj) is True
    assert result[str(null_non_default.id)] is False
    assert project_pii_redaction_enabled(null_non_default) is False
