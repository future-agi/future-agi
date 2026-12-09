"""Public, API-key trace tagging.

``POST /tracer/public/v1/projects/<project_id>/traces/tags/`` adds and removes
tags on up to 1,000 traces of one project, through the same tag code the
Observe UI's ``PATCH /tracer/trace/<id>/tags/`` uses: the Postgres row when the
trace has one, the ClickHouse ``traces`` row for a collector-only trace. Per
trace the new list is ``(old + add) - remove``, deduplicated by name with old
tags first, so a repeated call changes nothing and reports ``unchanged``.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import structlog
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services import trace_tags
from tracer.services.clickhouse.v2 import collector_tombstones, trace_writer

BASE = "/tracer/public/v1/projects"
AUDIT_ACTION = "tracer.traces_tagged"
SECRET_TEXT = "very private customer prompt"
AUDIT_KEYS = {
    "source",
    "project_id",
    "workspace_id",
    "api_key_id",
    "trace_ids",
    "count",
    "add",
    "remove",
}

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# keys, people and traces
# ---------------------------------------------------------------------------


def _key(organization, user, **fields):
    secret = f"secret_{uuid.uuid4().hex}"
    row = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"tt_{uuid.uuid4().hex}",
        secret_key=secret,
        name="Trace Tags Key",
        enabled=True,
        type="user",
        **fields,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=row.api_key, HTTP_X_SECRET_KEY=secret)
    return SimpleNamespace(client=client, row=row)


def _person(organization, workspace, org_level, ws_level):
    """A fresh person with one organization row and one workspace row."""
    person = User.objects.create_user(
        email=f"tt-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Trace Tags Person",
        organization=organization,
        organization_role=Level.to_org_string(org_level),
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=Level.to_org_string(org_level),
        level=org_level,
        is_active=True,
    )
    create_workspace_membership(
        workspace=workspace,
        user=person,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
        organization_membership=membership,
        is_active=True,
    )
    return person


def _project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _trace(project, name="trace", tags=None):
    trace = Trace.no_workspace_objects.create(
        project=project,
        name=name,
        tags=list(tags or []),
        input={"prompt": SECRET_TEXT},
        output={"text": SECRET_TEXT},
    )
    ObservationSpan.no_workspace_objects.create(
        id=uuid.uuid4().hex,
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timezone.now() - timedelta(minutes=10),
        input={"prompt": SECRET_TEXT},
    )
    return trace


def _tags_of(trace):
    return Trace.all_objects.get(pk=trace.pk).tags


@pytest.fixture
def key(organization, user):
    return _key(organization, user)


@pytest.fixture
def world(organization, user, workspace):
    project = _project(organization, workspace, "Tags")
    sibling = _project(organization, workspace, "Tags Sibling")
    other_org = Organization.objects.create(name="Other Tags Org")
    other_user = User.objects.create_user(
        email=f"tt-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    foreign = _project(other_org, other_workspace, "Foreign")
    return SimpleNamespace(
        project=project,
        sibling=sibling,
        foreign=foreign,
        traces=[_trace(project, f"t{i}", tags=["existing"]) for i in range(3)],
        sibling_trace=_trace(sibling, "sibling", tags=["existing"]),
        foreign_trace=_trace(foreign, "foreign", tags=["existing"]),
    )


def _url(project, slash=True):
    return f"{BASE}/{project.id}/traces/tags" + ("/" if slash else "")


def _post(client, project, body, slash=True):
    return client.post(_url(project, slash), body, format="json")


# ---------------------------------------------------------------------------
# ClickHouse: the traces table of collector-only traces, faked at transport
# (the same fake as test_trace_tags_collector_only_j25.py)
# ---------------------------------------------------------------------------


def _ch_row(project_id, trace_id=None, **overrides):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = {
        "id": uuid.UUID(str(trace_id)) if trace_id else uuid.uuid4(),
        "project_id": uuid.UUID(str(project_id)),
        "project_version_id": None,
        "name": "collector trace",
        "session_id": uuid.uuid4(),
        "external_id": None,
        "tags": '["ingested"]',
        "metadata": '{"source":"collector"}',
        "input": json.dumps({"question": SECRET_TEXT}),
        "output": '{"answer":"world"}',
        "error": "false",
        "error_analysis_status": "PENDING",
        "created_at": now,
        "updated_at": now,
        "is_deleted": 0,
        "_version": 1,
    }
    row.update(overrides)
    return row


@pytest.fixture(autouse=True)
def tag_store(monkeypatch):
    """Mock only CH transport; the real view, authorization, ORM and tag code run.

    ``rows`` are rows of the ``traces`` table. A trace has live spans when it
    has a row and its id is not in ``dead`` (its spans were tombstoned).
    ``fail_read`` refuses every read, ``fail_write`` every insert. ``options``
    holds each read's query with its keyword options (timeouts, caps).
    """
    store = SimpleNamespace(
        rows=[],
        dead=set(),
        reads=[],
        options=[],
        writes=[],
        fail_read=False,
        fail_write=False,
    )

    def latest(project_ids, trace_ids):
        newest = {}
        for row in store.rows:
            row_key = (str(row["project_id"]), str(row["id"]))
            if row_key[0] not in project_ids or row_key[1] not in trace_ids:
                continue
            if row_key not in newest or row["_version"] > newest[row_key]["_version"]:
                newest[row_key] = row
        return [row for row in newest.values() if not row["is_deleted"]]

    def execute(_self, query, params, **kwargs):
        store.reads.append((query, params))
        store.options.append((query, kwargs))
        if store.fail_read:
            raise RuntimeError("synthetic read unavailable")
        if "FROM spans" in query:
            assert "PREWHERE project_id = %(project_id)s" in query
            assert "HAVING argMax(is_deleted, _version) = 0" in query
            live = latest({params["project_id"]}, {str(t) for t in params["trace_ids"]})
            return SimpleNamespace(
                data=[
                    {"trace_id": str(row["id"]), "n_spans": 1}
                    for row in live
                    if str(row["id"]) not in store.dead
                ]
            )
        assert "FROM traces" in query
        assert "HAVING argMax(is_deleted, _version) = 0" in query
        if "id IN %(tag_trace_ids)s" in query:
            assert "PREWHERE project_id = %(tag_project_id)s" in query
            live = latest(
                {params["tag_project_id"]}, {str(t) for t in params["tag_trace_ids"]}
            )
        else:
            assert "PREWHERE project_id IN %(tag_project_ids)s" in query
            assert "id = %(tag_trace_id)s" in query
            live = latest(set(params["tag_project_ids"]), {str(params["tag_trace_id"])})
            live = live[:2]
        if "AS trace_row" in query:
            return SimpleNamespace(
                data=[
                    {"trace_row": tuple(row[c] for c in trace_writer._TRACE_COLUMNS)}
                    for row in live
                ]
            )
        assert "argMax(tags, _version) AS tags" in query
        return SimpleNamespace(data=[{"tags": row["tags"]} for row in live])

    def insert(table, rows, column_names):
        assert table == "traces"
        assert tuple(column_names) == trace_writer._TRACE_COLUMNS
        if store.fail_write:
            raise RuntimeError("synthetic write unavailable")
        for values in rows:
            row = dict(zip(column_names, values, strict=True))
            store.writes.append(row)
            store.rows.append(row)

    writer = Mock()
    writer.insert.side_effect = insert
    monkeypatch.setattr(trace_writer, "_get_client", lambda: writer)
    monkeypatch.setattr(trace_writer, "_reset_client", lambda: None)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client", Mock()
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService.execute_ch_query",
        execute,
    )
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    return store


def _read_projects(params):
    """The project scope of one fake ClickHouse read."""
    if "project_id" in params:
        return {params["project_id"]}
    if "tag_project_id" in params:
        return {params["tag_project_id"]}
    return set(params["tag_project_ids"])


# ---------------------------------------------------------------------------
# who may tag
# ---------------------------------------------------------------------------


class TestAccess:
    def test_write_key_adds_tags_to_a_postgres_trace(self, key, world, tag_store):
        target, keep = world.traces[0], world.traces[1]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["reviewed", "regression"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "updated": [str(target.id)],
            "unchanged": [],
            "not_found": [],
        }
        assert _tags_of(target) == ["existing", "reviewed", "regression"]
        assert _tags_of(keep) == ["existing"]
        # A Postgres-backed trace never reads or writes ClickHouse here.
        assert tag_store.reads == []
        assert tag_store.writes == []

    def test_route_without_trailing_slash_is_the_same_route(self, key, world):
        target = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["reviewed"]},
            slash=False,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["updated"] == [str(target.id)]
        assert _tags_of(target) == ["existing", "reviewed"]

    def test_read_only_key_is_refused(self, organization, user, world):
        read_only = _key(organization, user, scope="observe:read")
        target = world.traces[0]

        response = _post(
            read_only.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _tags_of(target) == ["existing"]

    def test_viewer_key_is_refused(self, organization, workspace, user, world):
        # An organization Viewer with no write grant in the workspace.
        viewer = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)
        viewer_key = _key(organization, viewer)
        target = world.traces[0]

        response = _post(
            viewer_key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _tags_of(target) == ["existing"]

    def test_organization_viewer_with_workspace_member_grant_may_tag(
        self, organization, workspace, user, world
    ):
        # The same rule as the public trace delete routes
        # (test_public_api_viewer_write.py): an explicit Workspace Member grant
        # lets an organization Viewer write through public/v1.
        viewer = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_MEMBER)
        viewer_key = _key(organization, viewer)
        target = world.traces[0]

        response = _post(
            viewer_key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["updated"] == [str(target.id)]
        assert _tags_of(target) == ["existing", "reviewed"]

    def test_member_key_may_tag(self, organization, workspace, user, world):
        member = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)
        member_key = _key(organization, member)
        target = world.traces[0]

        response = _post(
            member_key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _tags_of(target) == ["existing", "reviewed"]

    def test_project_of_another_organization_is_a_404_before_the_body(self, key, world):
        # An invalid body still answers 404: the project is checked first.
        response = _post(key.client, world.foreign, {"unknown": 1})
        valid = _post(
            key.client,
            world.foreign,
            {"trace_ids": [str(world.foreign_trace.id)], "add": ["reviewed"]},
        )

        for answer in (response, valid):
            assert answer.status_code == status.HTTP_404_NOT_FOUND, answer.content
            assert answer.json()["code"] == "not_found"
        assert _tags_of(world.foreign_trace) == ["existing"]

    def test_spends_the_public_write_budget(self, key, world, settings):
        settings.TRACER_PUBLIC_TRACE_DELETE_KEY_THROTTLE_RATE = "1/min"
        body = {"trace_ids": [str(world.traces[0].id)], "add": ["reviewed"]}

        first = _post(key.client, world.project, body)
        second = _post(key.client, world.project, body)

        assert first.status_code == status.HTTP_200_OK, first.content
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS


# ---------------------------------------------------------------------------
# what a call does
# ---------------------------------------------------------------------------


class TestSemantics:
    def test_trace_of_another_project_is_not_found_and_untouched(
        self, key, world, tag_store
    ):
        missing = str(uuid.uuid4())
        target = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {
                "trace_ids": [
                    str(target.id),
                    str(world.sibling_trace.id),
                    str(world.foreign_trace.id),
                    missing,
                    "not-a-uuid",
                ],
                "add": ["reviewed"],
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["updated"] == [str(target.id)]
        assert body["unchanged"] == []
        assert sorted(body["not_found"]) == sorted(
            [
                str(world.sibling_trace.id),
                str(world.foreign_trace.id),
                missing,
                "not-a-uuid",
            ]
        )
        assert _tags_of(world.sibling_trace) == ["existing"]
        assert _tags_of(world.foreign_trace) == ["existing"]
        assert tag_store.writes == []
        # The ClickHouse fallback is scoped to this one project only.
        assert all(
            _read_projects(params) == {str(world.project.id)}
            for _, params in tag_store.reads
        )

    def test_repeating_an_add_reports_unchanged(self, key, world):
        target = world.traces[0]
        body = {"trace_ids": [str(target.id)], "add": ["reviewed"]}

        first = _post(key.client, world.project, body)
        before = Trace.all_objects.get(pk=target.pk).updated_at
        again = _post(key.client, world.project, body)

        assert first.status_code == status.HTTP_200_OK
        assert again.status_code == status.HTTP_200_OK
        assert again.json() == {
            "updated": [],
            "unchanged": [str(target.id)],
            "not_found": [],
        }
        assert _tags_of(target) == ["existing", "reviewed"]
        assert Trace.all_objects.get(pk=target.pk).updated_at == before

    def test_adding_a_tag_already_there_is_unchanged(self, key, world):
        target = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["existing"]},
        )

        assert response.json()["unchanged"] == [str(target.id)]
        assert _tags_of(target) == ["existing"]

    def test_remove_drops_only_the_named_tags(self, key, world):
        target = _trace(world.project, "remove", tags=["a", "b", "c"])

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id)], "remove": ["b", "absent"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["updated"] == [str(target.id)]
        assert _tags_of(target) == ["a", "c"]

    def test_add_and_remove_in_one_call(self, key, world):
        target = _trace(
            world.project,
            "both",
            tags=[
                "a",
                {"name": "b", "color": "#3B82F6"},
                {"name": "keep", "color": "#7857FC"},
            ],
        )

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["c", "a", "c"], "remove": ["b"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        # Old tags first (rich tags kept as they were), then new ones in order.
        assert _tags_of(target) == ["a", {"name": "keep", "color": "#7857FC"}, "c"]

    def test_duplicate_ids_count_once(self, key, world):
        target = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id), str(target.id)], "add": ["reviewed"]},
        )

        assert response.json()["updated"] == [str(target.id)]
        assert _tags_of(target) == ["existing", "reviewed"]


# ---------------------------------------------------------------------------
# request shape and size
# ---------------------------------------------------------------------------


class TestRequestShape:
    def test_more_than_one_thousand_distinct_ids_is_a_413(self, key, world, tag_store):
        ids = [str(t.id) for t in world.traces] + [
            str(uuid.uuid4()) for _ in range(998)
        ]
        assert len(set(ids)) == 1001

        response = _post(key.client, world.project, {"trace_ids": ids, "add": ["x"]})

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        assert response.json()["code"] == "payload_too_large"
        assert all(_tags_of(t) == ["existing"] for t in world.traces)
        assert tag_store.reads == []
        assert tag_store.writes == []

    def test_one_thousand_distinct_ids_with_repeats_are_accepted(self, key, world):
        target = world.traces[0]
        ids = [str(target.id)] + [str(uuid.uuid4()) for _ in range(999)]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": ids + ids[:5], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["updated"] == [str(target.id)]
        assert len(response.json()["not_found"]) == 999

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(
                {"trace_ids": ["{id}"], "add": ["x"], "extra": 1}, id="unknown-field"
            ),
            pytest.param({"trace_ids": ["{id}"]}, id="no-add-or-remove"),
            pytest.param(
                {"trace_ids": ["{id}"], "add": [], "remove": []}, id="both-empty"
            ),
            pytest.param({"trace_ids": [], "add": ["x"]}, id="no-ids"),
            pytest.param({"add": ["x"]}, id="missing-ids"),
            pytest.param({"trace_ids": "{id}", "add": ["x"]}, id="ids-not-a-list"),
            pytest.param({"trace_ids": ["{id}"], "add": [23]}, id="number-tag"),
            pytest.param({"trace_ids": ["{id}"], "add": [True]}, id="boolean-tag"),
            pytest.param({"trace_ids": ["{id}"], "add": [None]}, id="null-tag"),
            pytest.param(
                {"trace_ids": ["{id}"], "add": [{"name": "x"}]}, id="object-tag"
            ),
            pytest.param({"trace_ids": ["{id}"], "add": [""]}, id="empty-tag"),
            pytest.param({"trace_ids": ["{id}"], "remove": ["  "]}, id="blank-tag"),
            pytest.param({"trace_ids": ["{id}"], "add": ["x" * 201]}, id="long-tag"),
            pytest.param(
                {
                    "trace_ids": ["{id}"],
                    "add": [f"t{i}" for i in range(40)],
                    "remove": [f"r{i}" for i in range(25)],
                },
                id="65-tags",
            ),
            pytest.param({"trace_ids": ["{id}"], "add": "x"}, id="add-not-a-list"),
        ],
    )
    def test_invalid_bodies_are_a_400_and_change_nothing(
        self, key, world, tag_store, body
    ):
        target = str(world.traces[0].id)
        body = json.loads(json.dumps(body).replace("{id}", target))

        response = _post(key.client, world.project, body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _tags_of(world.traces[0]) == ["existing"]
        assert tag_store.reads == []
        assert tag_store.writes == []

    def test_sixty_four_tags_of_two_hundred_chars_are_accepted(self, key, world):
        target = world.traces[0]
        add = [f"{i:02d}" + "x" * 198 for i in range(64)]

        response = _post(
            key.client, world.project, {"trace_ids": [str(target.id)], "add": add}
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _tags_of(target) == ["existing", *add]


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


class TestAudit:
    def test_one_audit_row_with_ids_counts_and_tags_but_no_content(
        self, key, user, world
    ):
        ids = sorted(str(t.id) for t in world.traces[:2])
        missing = str(uuid.uuid4())

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [*ids, missing], "add": ["reviewed"], "remove": ["gone"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        entries = list(
            AuditLog.objects.filter(
                organization=world.project.organization, action=AUDIT_ACTION
            )
        )
        assert len(entries) == 1
        entry = entries[0]
        assert entry.target_id == world.project.id
        assert entry.actor_id == user.id
        assert set(entry.metadata) == AUDIT_KEYS
        assert entry.metadata["source"] == "public_api"
        assert entry.metadata["project_id"] == str(world.project.id)
        assert entry.metadata["workspace_id"] == str(world.project.workspace_id)
        assert entry.metadata["api_key_id"] == str(key.row.pk)
        assert sorted(entry.metadata["trace_ids"]) == ids
        assert entry.metadata["count"] == 2
        assert entry.metadata["add"] == ["reviewed"]
        assert entry.metadata["remove"] == ["gone"]
        dumped = json.dumps(entry.metadata) + json.dumps(entry.changes)
        assert SECRET_TEXT not in dumped
        assert missing not in dumped

    def test_a_call_that_changes_nothing_writes_no_audit_row(self, key, world):
        target = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id), str(uuid.uuid4())], "add": ["existing"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not AuditLog.objects.filter(action=AUDIT_ACTION).exists()


# ---------------------------------------------------------------------------
# collector-only traces (no Postgres row; the ClickHouse traces row is the tags)
# ---------------------------------------------------------------------------


class TestCollectorOnly:
    def test_collector_only_trace_is_tagged_and_a_repeat_is_unchanged(
        self, key, world, tag_store
    ):
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)
        trace_id = str(row["id"])
        assert not Trace.all_objects.filter(id=row["id"]).exists()
        body = {"trace_ids": [trace_id], "add": ["reviewed"], "remove": ["absent"]}

        response = _post(key.client, world.project, body)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "updated": [trace_id],
            "unchanged": [],
            "not_found": [],
        }
        assert len(tag_store.writes) == 1
        saved = tag_store.writes[0]
        assert json.loads(saved["tags"]) == ["ingested", "reviewed"]
        assert saved["_version"] > row["_version"]
        for column in trace_writer._TRACE_COLUMNS:
            if column not in {"tags", "updated_at", "_version"}:
                assert saved[column] == row[column], column
        assert not Trace.all_objects.filter(id=row["id"]).exists()

        again = _post(key.client, world.project, body)

        assert again.json() == {
            "updated": [],
            "unchanged": [trace_id],
            "not_found": [],
        }
        assert len(tag_store.writes) == 1

    def test_collector_trace_of_another_project_is_not_found(
        self, key, world, tag_store
    ):
        row = _ch_row(world.sibling.id)
        tag_store.rows.append(row)

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(row["id"])], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["not_found"] == [str(row["id"])]
        assert tag_store.writes == []

    def test_postgres_and_collector_traces_in_one_call(self, key, world, tag_store):
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)
        pg = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(pg.id), str(row["id"])], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert sorted(response.json()["updated"]) == sorted(
            [str(pg.id), str(row["id"])]
        )
        assert _tags_of(pg) == ["existing", "reviewed"]
        assert json.loads(tag_store.writes[0]["tags"]) == ["ingested", "reviewed"]

    @pytest.mark.parametrize(
        "pg_tag", ["reviewed", "existing"], ids=["updated", "unchanged"]
    )
    def test_failed_collector_write_beside_a_done_trace_is_a_207_with_failed(
        self, key, world, tag_store, pg_tag
    ):
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)
        tag_store.fail_write = True
        pg = world.traces[0]
        missing = str(uuid.uuid4())

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(pg.id), str(row["id"]), missing], "add": [pg_tag]},
        )

        assert response.status_code == status.HTTP_207_MULTI_STATUS, response.content
        body = response.json()
        done = "updated" if pg_tag == "reviewed" else "unchanged"
        assert body[done] == [str(pg.id)]
        assert body["failed"] == [str(row["id"])]
        assert body["not_found"] == [missing]
        assert "synthetic write unavailable" not in json.dumps(body)
        assert _tags_of(pg) == ["existing", *([pg_tag] if done == "updated" else [])]
        assert tag_store.writes == []

    def test_every_write_failed_is_a_503(self, key, world, tag_store):
        rows = [_ch_row(world.project.id) for _ in range(2)]
        tag_store.rows.extend(rows)
        tag_store.fail_write = True

        response = _post(
            key.client,
            world.project,
            {
                "trace_ids": [str(row["id"]) for row in rows] + [str(uuid.uuid4())],
                "add": ["reviewed"],
            },
        )

        # As the bulk delete: nothing was done, so the whole call is a retry.
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "service_unavailable"
        assert "synthetic write unavailable" not in json.dumps(response.json())
        assert tag_store.writes == []
        assert not AuditLog.objects.filter(action=AUDIT_ACTION).exists()


# ---------------------------------------------------------------------------
# deleted traces, ClickHouse availability, locking and one-query reads
# ---------------------------------------------------------------------------


def _soft_delete(trace):
    Trace._base_manager.filter(pk=trace.pk).update(deleted=True)


class TestDeletedTraces:
    def test_deleted_postgres_trace_is_not_found_untouched_and_not_audited(
        self, key, world, tag_store
    ):
        target = world.traces[0]
        _soft_delete(target)
        # Its ClickHouse copy is still live (a lagging mirror): it is never asked.
        tag_store.rows.append(_ch_row(world.project.id, target.id))

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(target.id)], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "updated": [],
            "unchanged": [],
            "not_found": [str(target.id)],
        }
        assert _tags_of(target) == ["existing"]
        assert tag_store.reads == []
        assert tag_store.writes == []
        assert not AuditLog.objects.filter(action=AUDIT_ACTION).exists()

    def test_collector_trace_with_tombstoned_spans_is_not_found(
        self, key, world, tag_store
    ):
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)
        tag_store.dead.add(str(row["id"]))

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(row["id"])], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["not_found"] == [str(row["id"])]
        assert tag_store.writes == []
        assert not AuditLog.objects.filter(action=AUDIT_ACTION).exists()


class TestClickHouseAvailability:
    def test_clickhouse_disabled_collector_id_is_not_found(
        self, key, world, tag_store, monkeypatch
    ):
        monkeypatch.setattr(
            collector_tombstones, "clickhouse_reads_enabled", lambda: False
        )
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(row["id"])], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "updated": [],
            "unchanged": [],
            "not_found": [str(row["id"])],
        }
        assert tag_store.reads == []
        assert tag_store.writes == []

    def test_read_failure_marks_every_collector_id_failed_after_one_read(
        self, key, world, tag_store
    ):
        rows = [_ch_row(world.project.id) for _ in range(3)]
        tag_store.rows.extend(rows)
        tag_store.fail_read = True

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(row["id"]) for row in rows], "add": ["reviewed"]},
        )

        # Nothing was done: the whole call is a retry, as the bulk delete.
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "service_unavailable"
        assert "synthetic read unavailable" not in json.dumps(response.json())
        # The first transport error ends ClickHouse work for this call.
        assert len(tag_store.reads) == 1
        assert tag_store.writes == []

    def test_read_failure_beside_a_postgres_trace_is_a_207(self, key, world, tag_store):
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)
        tag_store.fail_read = True
        pg = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(pg.id), str(row["id"])], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_207_MULTI_STATUS, response.content
        body = response.json()
        assert body["updated"] == [str(pg.id)]
        assert body["failed"] == [str(row["id"])]
        assert _tags_of(pg) == ["existing", "reviewed"]

    def test_collector_ids_are_read_in_one_query(self, key, world, tag_store):
        rows = [_ch_row(world.project.id) for _ in range(3)]
        tag_store.rows.extend(rows)

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(row["id"]) for row in rows], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["updated"] == [str(row["id"]) for row in rows]
        trace_reads = [q for q, _ in tag_store.reads if "FROM traces" in q]
        span_reads = [q for q, _ in tag_store.reads if "FROM spans" in q]
        assert len(trace_reads) == 1
        assert len(span_reads) == 1
        assert len(tag_store.writes) == 3

    def test_the_live_span_read_has_the_same_server_cap_as_the_rows_read(
        self, key, world, tag_store
    ):
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(row["id"])], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        caps = {
            table: [
                options.get("server_execution_cap_ms")
                for query, options in tag_store.options
                if f"FROM {table}" in query
            ]
            for table in ("spans", "traces")
        }
        assert caps == {
            "spans": [trace_tags._TAG_READ_TIMEOUT_MS],
            "traces": [trace_tags._TAG_READ_TIMEOUT_MS],
        }

    def test_live_span_counts_sends_no_server_cap_unless_asked(self, world, tag_store):
        # The trace delete calls it without a cap; that read stays as it was.
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)
        trace_id = str(row["id"])

        plain = collector_tombstones.live_span_counts(world.project.id, [trace_id])
        capped = collector_tombstones.live_span_counts(
            world.project.id, [trace_id], server_execution_cap_ms=1234
        )

        assert plain == capped == {trace_id: 1}
        assert [
            options.get("server_execution_cap_ms", "not sent")
            for _, options in tag_store.options
        ] == ["not sent", 1234]

    def test_malformed_clickhouse_tags_read_as_empty(self, key, world, tag_store):
        row = _ch_row(world.project.id, tags="not json")
        tag_store.rows.append(row)

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(row["id"])], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["updated"] == [str(row["id"])]
        assert json.loads(tag_store.writes[0]["tags"]) == ["reviewed"]

    def test_postgres_changes_are_audited_when_a_later_step_errors(
        self, key, world, monkeypatch
    ):
        def unavailable():
            raise RuntimeError("synthetic step failure")

        monkeypatch.setattr(
            collector_tombstones, "clickhouse_reads_enabled", unavailable
        )
        pg = world.traces[0]
        key.client.raise_request_exception = False

        response = _post(
            key.client,
            world.project,
            {"trace_ids": [str(pg.id), str(uuid.uuid4())], "add": ["reviewed"]},
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert _tags_of(pg) == ["existing", "reviewed"]
        entry = AuditLog.objects.get(action=AUDIT_ACTION)
        assert entry.metadata["trace_ids"] == [str(pg.id)]


class TestLocking:
    def test_postgres_rows_are_read_for_update(self, key, world):
        target = world.traces[0]

        with CaptureQueriesContext(connection) as queries:
            response = _post(
                key.client,
                world.project,
                {"trace_ids": [str(target.id)], "add": ["reviewed"]},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert any(
            "FOR UPDATE" in query["sql"] and "tracer_trace" in query["sql"]
            for query in queries.captured_queries
        )

    def test_collector_edit_takes_one_project_advisory_lock(
        self, key, world, tag_store
    ):
        rows = [_ch_row(world.project.id) for _ in range(3)]
        tag_store.rows.extend(rows)

        with CaptureQueriesContext(connection) as queries:
            response = _post(
                key.client,
                world.project,
                {"trace_ids": [str(row["id"]) for row in rows], "add": ["reviewed"]},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert len(tag_store.writes) == 3
        locks = [
            query["sql"]
            for query in queries.captured_queries
            if "pg_advisory_xact_lock" in query["sql"] and "trace_tags:" in query["sql"]
        ]
        # One lock for the whole call, keyed on the project alone: a call never
        # takes one lock-table slot per trace.
        assert len(locks) == 1
        assert f"'trace_tags:{world.project.id}'" in locks[0]

    def test_the_advisory_lock_wait_is_bounded_by_a_lock_timeout(
        self, key, world, tag_store
    ):
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)

        with CaptureQueriesContext(connection) as queries:
            response = _post(
                key.client,
                world.project,
                {"trace_ids": [str(row["id"])], "add": ["reviewed"]},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        statements = [query["sql"] for query in queries.captured_queries]
        lock = next(
            index
            for index, sql in enumerate(statements)
            if "pg_advisory_xact_lock" in sql and "trace_tags:" in sql
        )
        assert any(
            "SET LOCAL" in sql.upper() and "lock_timeout" in sql and "5s" in sql
            for sql in statements[:lock]
        ), statements

    @pytest.mark.parametrize(
        "beside_postgres", [False, True], ids=["collector_only", "beside_postgres"]
    )
    def test_a_lock_timeout_fails_the_collector_ids_before_any_rows_read(
        self, key, world, tag_store, monkeypatch, beside_postgres
    ):
        def timed_out(project_id):
            raise OperationalError("canceling statement due to lock timeout")

        monkeypatch.setattr(trace_tags, "_lock_project_collector_tags", timed_out)
        row = _ch_row(world.project.id)
        tag_store.rows.append(row)
        pg = world.traces[0]
        trace_ids = [str(row["id"])] + ([str(pg.id)] if beside_postgres else [])

        with structlog.testing.capture_logs() as logs:
            response = _post(
                key.client,
                world.project,
                {"trace_ids": trace_ids, "add": ["reviewed"]},
            )

        if beside_postgres:
            assert response.status_code == status.HTTP_207_MULTI_STATUS, (
                response.content
            )
            assert response.json()["updated"] == [str(pg.id)]
            assert response.json()["failed"] == [str(row["id"])]
        else:
            # Nothing was done: the whole call is a retry, as the bulk delete.
            assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert response.json()["code"] == "service_unavailable"
        assert "lock timeout" not in json.dumps(response.json())
        assert [q for q, _ in tag_store.reads if "FROM traces" in q] == []
        assert tag_store.writes == []
        failures = [e for e in logs if e["event"] == "collector_trace_tags_failed"]
        assert [e["stage"] for e in failures] == ["lock"]

    @pytest.mark.parametrize("slash", [True, False], ids=["slash", "no_slash"])
    def test_route_owns_its_transactions_even_with_atomic_requests(self, world, slash):
        match = resolve(_url(world.project, slash))

        assert "default" in getattr(match.func, "_non_atomic_requests", set())


class TestAddAndRemoveTheSameTag:
    def test_remove_wins_over_add(self, key, world):
        target = world.traces[0]

        response = _post(
            key.client,
            world.project,
            {
                "trace_ids": [str(target.id)],
                "add": ["fresh", "existing"],
                "remove": ["fresh", "existing"],
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["updated"] == [str(target.id)]
        assert _tags_of(target) == []
