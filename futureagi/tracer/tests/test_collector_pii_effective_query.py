"""The collector's effective PII redaction query against the migrated schema.

The statement is read from the collector's source and run on the Django test
database, so every table and column it names must exist in the real schema
and its result must match the projects built here with the ORM. Its name-wide
rule is also compared with the Python resolver the batch ingest path uses, and
with the one the per-project paths use for a project without a workspace.
"""

import re
import uuid
from pathlib import Path

import pytest
from django.core.cache import cache
from django.db import connection

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from simulate.models.agent_definition import AgentDefinition
from tracer.models.observability_provider import ObservabilityProvider
from tracer.models.project import Project
from tracer.services.simulation_project import ensure_simulation_project
from tracer.utils.pii_settings import get_pii_settings_for_projects, project_workspace

pytestmark = pytest.mark.django_db

PII_ON = {"pii_redaction_enabled": True}
PII_OFF = {"pii_redaction_enabled": False}
HIDE_IO = {"pii_redaction_enabled": True, "pii_redaction_mode": "hide_io"}
MASK_PII = {"pii_redaction_enabled": True, "pii_redaction_mode": "mask_pii"}
HIDE_IO_OFF = {"pii_redaction_enabled": False, "pii_redaction_mode": "hide_io"}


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


def read_columns(*projects):
    """Run the statement for the projects; map each id to (hide_io, setting).

    The id is the first column, the effective setting the last, and whether the
    redaction mode is hide_io the one before it.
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
        assert isinstance(row[-2], bool)
        result[str(row[0])] = (row[-2], row[-1])
    return result


def read_effective(*projects):
    """Map each project's id to its effective setting."""
    return {key: setting for key, (_, setting) in read_columns(*projects).items()}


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


def test_collector_pii_query_reads_the_redaction_mode(organization, workspace):
    hide = make_project(organization, workspace, HIDE_IO)
    mask = make_project(organization, workspace, MASK_PII)
    no_mode = make_project(organization, workspace, PII_ON)
    off = make_project(organization, workspace, HIDE_IO_OFF)
    # The stricter mode of the projects that share a name wins; that of a project
    # with redaction off does not count.
    twin = make_project(organization, workspace, MASK_PII)
    make_project(
        organization, workspace, HIDE_IO, name=twin.name, trace_type="experiment"
    )
    off_twin = make_project(organization, workspace, MASK_PII)
    make_project(
        organization,
        workspace,
        HIDE_IO_OFF,
        name=off_twin.name,
        trace_type="experiment",
    )
    agent, hidden = make_hidden_project(organization, workspace)
    link_production_project(agent, hide)

    result = read_columns(hide, mask, no_mode, off, twin, off_twin, hidden)

    assert result == {
        str(hide.id): (True, True),
        str(mask.id): (False, True),
        str(no_mode.id): (False, True),
        str(off.id): (False, False),
        str(twin.id): (True, True),
        str(off_twin.id): (False, True),
        str(hidden.id): (True, True),
    }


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


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Other Workspace", organization=organization, created_by=user
    )


def add_same_named_project(kind, subject, away):
    """Add a project named like *subject*, placed and set as *kind* says."""
    if kind == "other_workspace":
        make_project(subject.organization, away, PII_ON, name=subject.name)
        return
    other = make_project(
        subject.organization,
        subject.workspace,
        PII_OFF if kind == "other_type_off" else PII_ON,
        name=subject.name,
        trace_type="experiment",
    )
    if kind == "null_workspace":
        execute_one(
            "UPDATE tracer_project SET workspace_id = NULL WHERE id = %s",
            [other.id],
        )
    elif kind == "deleted":
        execute_one(
            "UPDATE tracer_project SET deleted = true WHERE id = %s", [other.id]
        )
    elif kind == "other_organization":
        # Same workspace id, so only the organization tells the two apart.
        organization = Organization.objects.create(name="Other Organization")
        execute_one(
            "UPDATE tracer_project SET organization_id = %s WHERE id = %s",
            [organization.id, other.id],
        )


def python_decisions(name, organization, workspace):
    """The Python resolver's answers for *name* in *workspace*.

    A batch of either project type names the workspace by its id; a batch for
    the default workspace may also send none. Each answer is read from the
    database, not the cache.
    """
    workspace_ids = [str(workspace.id)]
    if workspace.is_default:
        workspace_ids.append(None)
    decisions = set()
    for project_type in ("observe", "experiment"):
        for workspace_id in workspace_ids:
            cache.clear()
            settings = get_pii_settings_for_projects(
                {(name, project_type)}, str(organization.id), workspace_id
            )
            decisions.add(settings[name])
    cache.clear()
    return decisions


@pytest.mark.parametrize("subject_in_default", [True, False])
@pytest.mark.parametrize(
    ("same_named", "expected"),
    [
        (None, False),
        ("own_flag", True),
        ("other_type", True),
        ("other_type_off", False),
        ("other_workspace", False),
        ("null_workspace", False),
        ("deleted", False),
        ("other_organization", False),
    ],
)
def test_the_python_resolver_matches_the_collector_name_wide_rule(
    organization, workspace, other_workspace, subject_in_default, same_named, expected
):
    home, away = workspace, other_workspace
    if not subject_in_default:
        home, away = away, home
    subject = make_project(
        organization, home, PII_ON if same_named == "own_flag" else PII_OFF
    )
    if same_named not in (None, "own_flag"):
        add_same_named_project(same_named, subject, away)

    collector = read_effective(subject)[str(subject.id)]

    assert collector is expected
    assert python_decisions(subject.name, organization, home) == {collector}


@pytest.mark.parametrize("other_type", ["observe", "experiment"])
@pytest.mark.parametrize(
    ("other_has_no_workspace", "collector_redacts"), [(True, True), (False, True)]
)
def test_a_project_without_a_workspace_redacts_at_least_as_the_collector(
    organization, workspace, other_has_no_workspace, collector_redacts, other_type
):
    # ``workspace`` is the organization's default workspace. The subject is off
    # on its own row; a project with the name is on, either without a workspace
    # too or in the default workspace.
    assert workspace.is_default

    def clear_workspace(project):
        execute_one(
            "UPDATE tracer_project SET workspace_id = NULL WHERE id = %s",
            [project.id],
        )

    subject = make_project(organization, workspace, PII_OFF)
    # Move the subject out of the default workspace before a project of the same
    # name and type is created there: two live rows with the same name, type and
    # workspace would break the unique constraint. Rows without a workspace never
    # collide in it.
    clear_workspace(subject)
    other = make_project(
        organization, workspace, PII_ON, name=subject.name, trace_type=other_type
    )
    if other_has_no_workspace:
        clear_workspace(other)
    subject = Project.no_workspace_objects.get(pk=subject.pk)
    assert subject.workspace_id is None

    collector = read_effective(subject)[str(subject.id)]

    assert collector is collector_redacts
    # As the per-project paths ask: the stored project's own workspace.
    cache.clear()
    settings = get_pii_settings_for_projects(
        {(subject.name, subject.trace_type)},
        str(organization.id),
        project_workspace(subject),
    )
    cache.clear()
    # The backend never redacts less than the collector. It also reads the
    # default workspace for a project without one, as it did before, so it
    # redacts in both cases.
    assert settings[subject.name] or not collector
    assert settings[subject.name] is True


def test_a_hidden_project_with_the_name_counts_as_the_collector_counts_it(
    organization, workspace
):
    _, hidden = make_hidden_project(organization, workspace)
    Project.with_simulation.filter(pk=hidden.pk).update(metadata=PII_ON)
    # A legacy visible project that shares the hidden project's name.
    subject = make_project(
        organization, workspace, PII_OFF, name=hidden.name, trace_type="experiment"
    )

    collector = read_effective(subject)[str(subject.id)]

    assert collector is True
    assert python_decisions(subject.name, organization, workspace) == {collector}
