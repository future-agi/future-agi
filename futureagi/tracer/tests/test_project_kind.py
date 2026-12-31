"""A project's kind as the Insights hub tags it: Chat, Agent or Voice.

A simulator project is a voice one; any other takes its kind from the unit
Topics reads for it (sessions: chat, traces: agent), from its saved Topics
settings or else from the default unit already cached. The project list
carries the kind on every row and pays one settings read for it, never a
ClickHouse count.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import TopicConfig
from tracer.serializers.project import ProjectListItemSerializer
from tracer.services.project_kind import project_kinds
from tracer.services.topics.setup_preview import default_unit_cache_key

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

LIST = "/tracer/project/list_projects/"


def _project(organization, workspace, name: str, *, source: str = "prototype"):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        source=source,
    )


def _row(project: Project) -> dict:
    return {"id": project.id, "source": project.source}


@pytest.fixture
def cached_units():
    """Sets cached default units, and clears them after the test."""
    keys: list[str] = []

    def put(project: Project, unit: str) -> None:
        key = default_unit_cache_key(project.id)
        keys.append(key)
        cache.set(key, unit, 60)

    yield put
    cache.delete_many(keys)


def _no_clickhouse():
    """Fails the test if anything counts a population or opens ClickHouse."""
    refused = AssertionError("project kinds must not read ClickHouse")
    return (
        patch(
            "tracer.services.instant_eval_rows.count_population",
            side_effect=refused,
        ),
        patch(
            "tracer.services.trajectdb.query_service.TrajectDbQueryService",
            side_effect=refused,
        ),
    )


def test_a_simulator_project_is_voice_even_when_its_topics_count_sessions(
    organization, workspace
):
    voice = _project(organization, workspace, "Concierge", source="simulator")
    TopicConfig.objects.create(project=voice, unit="sessions")

    assert project_kinds([_row(voice)], using="default") == {str(voice.id): "voice"}


@pytest.mark.parametrize(("unit", "kind"), [("sessions", "chat"), ("traces", "agent")])
def test_the_saved_topics_unit_names_the_kind(organization, workspace, unit, kind):
    project = _project(organization, workspace, f"Saved {unit}")
    TopicConfig.objects.create(project=project, unit=unit)

    assert project_kinds([_row(project)], using="default") == {str(project.id): kind}


def test_the_saved_unit_wins_over_a_cached_default(
    organization, workspace, cached_units
):
    project = _project(organization, workspace, "Saved over cached")
    TopicConfig.objects.create(project=project, unit="traces")
    cached_units(project, "sessions")

    assert project_kinds([_row(project)], using="default") == {str(project.id): "agent"}


def test_with_no_settings_the_cached_default_unit_names_the_kind(
    organization, workspace, cached_units
):
    support = _project(organization, workspace, "Support")
    coding = _project(organization, workspace, "Coding")
    cached_units(support, "sessions")
    cached_units(coding, "traces")

    assert project_kinds([_row(support), _row(coding)], using="default") == {
        str(support.id): "chat",
        str(coding.id): "agent",
    }


def test_with_no_settings_and_nothing_cached_there_is_no_kind(
    organization, workspace, cached_units
):
    unknown = _project(organization, workspace, "Unknown")
    odd = _project(organization, workspace, "Odd cache")
    cached_units(odd, "spans")

    assert project_kinds([_row(unknown), _row(odd)], using="default") == {
        str(unknown.id): None,
        str(odd.id): None,
    }


def test_a_deleted_topics_config_names_no_kind(organization, workspace):
    project = _project(organization, workspace, "Deleted settings")
    TopicConfig.objects.create(project=project, unit="traces", deleted=True)

    assert project_kinds([_row(project)], using="default") == {str(project.id): None}


def test_one_settings_query_for_any_number_of_projects(
    organization, workspace, cached_units
):
    projects = [_project(organization, workspace, f"Batch {i}") for i in range(4)]
    TopicConfig.objects.create(project=projects[0], unit="sessions")
    TopicConfig.objects.create(project=projects[1], unit="traces")
    cached_units(projects[2], "sessions")
    voice = _project(organization, workspace, "Batch voice", source="simulator")

    with CaptureQueriesContext(connection) as queries:
        kinds = project_kinds(
            [_row(project) for project in [*projects, voice]], using="default"
        )

    assert kinds == {
        str(projects[0].id): "chat",
        str(projects[1].id): "agent",
        str(projects[2].id): "chat",
        str(projects[3].id): None,
        str(voice.id): "voice",
    }
    assert len(queries) == 1
    assert "tracer_topic_config" in queries[0]["sql"]


def test_voice_projects_alone_need_no_query(organization, workspace):
    voice = _project(organization, workspace, "Only voice", source="simulator")

    with CaptureQueriesContext(connection) as queries:
        kinds = project_kinds([_row(voice)], using="default")

    assert kinds == {str(voice.id): "voice"}
    assert len(queries) == 0


def test_never_counts_a_population_or_reads_the_trace_store(organization, workspace):
    project = _project(organization, workspace, "No trace store")
    count_population, analytics = _no_clickhouse()

    with count_population as counted, analytics as opened:
        kinds = project_kinds([_row(project)], using="default")

    assert kinds == {str(project.id): None}
    counted.assert_not_called()
    opened.assert_not_called()


def test_the_list_row_contract_declares_source_and_kind():
    row = {
        "id": "00000000-0000-0000-0000-000000000001",
        "name": "Concierge",
        "last_30_days_vol": None,
        "daily_volume": None,
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "last_active": None,
        "activity_query_complete": False,
        "activity_error_code": None,
        "activity_query_exact": False,
        "activity_query_provenance": "trace_count_rollup",
        "run_count": 0,
        "issues": 0,
        "tags": [],
        "source": "simulator",
        "kind": "voice",
    }
    assert ProjectListItemSerializer(data=row).is_valid()
    assert ProjectListItemSerializer(data={**row, "kind": None}).is_valid()

    wrong = ProjectListItemSerializer(data={**row, "kind": "robot"})
    assert not wrong.is_valid()
    assert "kind" in wrong.errors


def _list(auth_client):
    with patch(
        "tracer.views.project.TrajectDbQueryService",
        side_effect=RuntimeError("skip TrajectDB"),
    ):
        response = auth_client.get(
            LIST, {"project_type": "observe", "page_number": 0, "page_size": 20}
        )
    assert response.status_code == status.HTTP_200_OK
    return {row["id"]: row for row in response.json()["result"]["table"]}


def test_the_project_list_carries_source_and_kind_on_every_row(
    auth_client, organization, workspace, cached_units
):
    chat = _project(organization, workspace, "support-agent")
    TopicConfig.objects.create(project=chat, unit="sessions")
    agent = _project(organization, workspace, "coding-agent")
    cached_units(agent, "traces")
    voice = _project(organization, workspace, "voice-concierge", source="simulator")
    plain = _project(organization, workspace, "plain")

    rows = _list(auth_client)

    for row in rows.values():
        assert "kind" in row
        assert "source" in row
    assert rows[str(chat.id)]["kind"] == "chat"
    assert rows[str(agent.id)]["kind"] == "agent"
    assert rows[str(voice.id)]["kind"] == "voice"
    assert rows[str(voice.id)]["source"] == "simulator"
    assert rows[str(plain.id)]["kind"] is None
    assert rows[str(plain.id)]["source"] == "prototype"


def test_the_project_list_leaves_kind_empty_when_it_cannot_be_read(
    auth_client, organization, workspace
):
    chat = _project(organization, workspace, "support-agent")
    TopicConfig.objects.create(project=chat, unit="sessions")
    voice = _project(organization, workspace, "voice-concierge", source="simulator")

    with patch(
        "tracer.views.project.project_kinds",
        side_effect=RuntimeError("settings unreadable"),
    ):
        rows = _list(auth_client)

    assert rows[str(chat.id)]["kind"] is None
    assert rows[str(voice.id)]["kind"] is None
    # The source still marks the voice project.
    assert rows[str(voice.id)]["source"] == "simulator"
