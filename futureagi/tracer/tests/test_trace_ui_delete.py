"""Deleting traces from the Observe UI (signed-in session).

``POST /tracer/project/<project_id>/traces/delete/`` with
``{"trace_ids": [...], "confirm_count": N}`` soft-deletes the project's traces
through the same core as the public API delete: Postgres-backed traces get the
trace-tree soft delete, ClickHouse-only (collector) traces get ``is_deleted``
tombstones. The caller must be allowed to write in the project's workspace (an
organization or workspace Viewer is refused), ``confirm_count`` must equal the
number of distinct ids, at most 1,000 ids go in one request, and a project
outside the caller's scope is not found before the body is read. The audit
entry is the API delete's ``traces_deleted`` action with the signed-in person
as actor.

The ClickHouse-only case runs against the test ClickHouse sidecar in an owned
database (conftest helpers); the production reader and writer are pointed at
that database, nothing else is stubbed. No real data is touched.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models import OrgApiKey, User
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import (
    WorkspaceAwareAPIClient,
    _ch_test_apply_v2_schema,
    _ch_test_native_port,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.tests.test_public_trace_delete_r2 import (  # noqa: F401
    BASE as PUBLIC_BASE,
)
from tracer.tests.test_public_trace_delete_r2 import (  # noqa: F401
    _pg_trace,
    _project,
    key_client,
    world,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def postgres_only(settings):
    """Only the ClickHouse-only test reads ClickHouse (``live_ch`` turns it
    back on); every other test stays on Postgres."""
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": False}


ORG_ROLES = {
    Level.OWNER: OrganizationRoles.OWNER,
    Level.ADMIN: OrganizationRoles.ADMIN,
    Level.MEMBER: OrganizationRoles.MEMBER,
    Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
}
WORKSPACE_ROLES = {
    Level.WORKSPACE_ADMIN: OrganizationRoles.WORKSPACE_ADMIN,
    Level.WORKSPACE_MEMBER: OrganizationRoles.WORKSPACE_MEMBER,
    Level.WORKSPACE_VIEWER: OrganizationRoles.WORKSPACE_VIEWER,
}


def _url(project_id) -> str:
    return f"/tracer/project/{project_id}/traces/delete/"


def _post(client, project_id, trace_ids, confirm_count=None, **extra):
    body = {
        "trace_ids": [str(t) for t in trace_ids],
        "confirm_count": (
            len({str(t) for t in trace_ids}) if confirm_count is None else confirm_count
        ),
        **extra,
    }
    return client.post(_url(project_id), body, format="json")


def _is_deleted(trace) -> bool:
    return Trace._base_manager.get(pk=trace.pk).deleted


def _live_spans(trace) -> int:
    return ObservationSpan._base_manager.filter(trace=trace, deleted=False).count()


def _deletion_audits(project):
    return list(
        AuditLog.objects.filter(
            action=AuditAction.TRACES_DELETED, target_id=project.id
        ).order_by("created_at")
    )


# ---------------------------------------------------------------------------
# clients for each role
# ---------------------------------------------------------------------------


def _user_in(organization, workspace, org_level, workspace_level):
    user = User.objects.create_user(
        email=f"trace-delete-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Trace Delete Role User",
        organization=organization,
        organization_role=ORG_ROLES[org_level],
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=ORG_ROLES[org_level],
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=WORKSPACE_ROLES[workspace_level],
        level=workspace_level,
        organization_membership=membership,
        is_active=True,
    )
    return user


@pytest.fixture
def client_for(organization, workspace):
    clients = []

    def build(org_level, workspace_level):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(
            user=_user_in(organization, workspace, org_level, workspace_level)
        )
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.stop_workspace_injection()


@pytest.fixture
def foreign(user):
    """A project of another organization, with one Postgres-backed trace."""
    organization = Organization.objects.create(name="Other Organization")
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    project = _project(organization, workspace, "Foreign")
    return SimpleNamespace(project=project, trace=_pg_trace(project, spans=1))


# ---------------------------------------------------------------------------
# the test ClickHouse, in an owned database
# ---------------------------------------------------------------------------


def _owned_native_client(database):
    """The production native query client, bound to the owned test database.

    The port comes from the conftest resolver, and ``_ch_test_owned_database``
    has already proved that port is the test sidecar before the database it
    names exists, so no statement can reach another server."""
    from tracer.services.clickhouse.client import ClickHouseClient

    return ClickHouseClient(
        host=os.environ.get("CH25_HOST", "127.0.0.1"),
        port=_ch_test_native_port(os.environ).port,
        user=os.environ.get("CH25_USER") or os.environ.get("CH_USERNAME") or "default",
        password=os.environ.get("CH25_PASSWORD") or os.environ.get("CH_PASSWORD") or "",
        database=database,
        pool_size=1,
    )


class LiveClickHouse:
    def __init__(self, http):
        self.http = http

    def seed(self, project, n_spans=2) -> str:
        """Collector-style spans (no Postgres row) of one new trace."""
        from tracer.tests._ch_seed import seed_ch_spans

        trace_id = str(uuid.uuid4())
        start = datetime.now(UTC) - timedelta(minutes=10)
        root = uuid.uuid4().hex[:16]
        session_id, end_user_id = str(uuid.uuid4()), str(uuid.uuid4())
        spans = []
        for index in range(n_spans):
            spans.append(
                {
                    "id": root if index == 0 else uuid.uuid4().hex[:16],
                    "project_id": str(project.id),
                    "org_id": str(project.organization_id),
                    "trace_id": trace_id,
                    "trace_session_id": session_id,
                    "end_user_id": end_user_id,
                    "parent_span_id": None if index == 0 else root,
                    "name": f"collector-span-{index}",
                    "observation_type": "llm",
                    "status": "OK",
                    "start_time": start + timedelta(seconds=index),
                    "end_time": start + timedelta(seconds=index + 1),
                    "created_at": start,
                    "updated_at": start,
                    "span_attributes": {},
                    "eval_attributes": {},
                    "resource_attributes": {},
                    "metadata": {},
                    "input": "",
                    "output": "",
                    "span_events": [],
                }
            )
        seed_ch_spans(spans, client=self.http)
        return trace_id


@pytest.fixture
def live_ch(settings, monkeypatch):
    from tracer.services.clickhouse.v2 import query_service, trace_writer
    from tracer.views import trace as trace_views

    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": True}
    # A failed tombstone write answers at once instead of after the backoff.
    monkeypatch.setattr(trace_views.time, "sleep", lambda _seconds: None)
    with _ch_test_owned_database("test_trace_ui_delete_") as database:
        _ch_test_apply_v2_schema(database)
        native = _owned_native_client(database)
        http = _open_ch_test_http_client(database=database)
        writers = []

        def build_writer(**_timeouts):
            client = _open_ch_test_http_client(database=database)
            writers.append(client)
            return client

        monkeypatch.setattr(query_service, "get_v2_query_client", lambda: native)
        monkeypatch.setattr(trace_writer, "_build_client", build_writer)
        monkeypatch.setattr(trace_writer, "_client", None)
        monkeypatch.setattr(trace_writer, "_short_client", None, raising=False)
        try:
            yield LiveClickHouse(http)
        finally:
            for client in writers:
                client.close()
            http.close()
            native.close()


# ---------------------------------------------------------------------------
# deletes
# ---------------------------------------------------------------------------


def test_session_user_deletes_ch_only_trace(
    auth_client,
    key_client,  # noqa: F811
    world,  # noqa: F811
    live_ch,
    django_capture_on_commit_callbacks,
):
    from tracer.services.clickhouse.v2 import collector_tombstones

    trace_id = live_ch.seed(world.project, n_spans=2)
    detail = f"{PUBLIC_BASE}/{world.project.id}/traces/{trace_id}/"
    listing = f"{PUBLIC_BASE}/{world.project.id}/traces/"
    # Positive controls: the reads see the collector trace before the delete.
    assert key_client.get(detail).status_code == status.HTTP_200_OK
    assert trace_id in str(key_client.get(listing).json())
    assert not Trace._base_manager.filter(pk=trace_id).exists()

    with django_capture_on_commit_callbacks(execute=True):
        response = _post(auth_client, world.project.id, [trace_id])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["deleted_count"] == 1
    assert response.json()["deleted"] == [trace_id]
    assert collector_tombstones.live_span_counts(world.project.id, [trace_id]) == {}
    assert key_client.get(detail).status_code == status.HTTP_404_NOT_FOUND
    after = key_client.get(listing)
    assert after.status_code == status.HTTP_200_OK
    assert trace_id not in str(after.json())


def test_session_user_deletes_pg_backed_trace(auth_client, world):  # noqa: F811
    trace = _pg_trace(world.project, spans=2)
    kept = _pg_trace(world.project, spans=1)

    response = _post(auth_client, world.project.id, [trace.id])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["deleted_count"] == 1
    assert response.json()["deleted"] == [str(trace.id)]
    assert response.json()["not_found"] == []
    assert _is_deleted(trace)
    assert _live_spans(trace) == 0
    assert not _is_deleted(kept)
    assert _live_spans(kept) == 1


def test_audit_records_session_user_as_actor(auth_client, user, world):  # noqa: F811
    trace = _pg_trace(world.project, spans=1)

    response = _post(auth_client, world.project.id, [trace.id])

    assert response.status_code == status.HTTP_200_OK, response.content
    entries = _deletion_audits(world.project)
    assert len(entries) == 1
    entry = entries[0]
    assert entry.actor_id == user.id
    assert entry.organization_id == world.project.organization_id
    assert entry.metadata["source"] == "observe_ui"
    assert entry.metadata["api_key_id"] is None
    assert entry.metadata["trace_ids"] == [str(trace.id)]
    assert entry.metadata["count"] == 1
    assert entry.metadata["project_id"] == str(world.project.id)


@pytest.mark.parametrize(
    "org_level,workspace_level",
    [
        pytest.param(Level.VIEWER, Level.WORKSPACE_VIEWER, id="viewer"),
        pytest.param(Level.VIEWER, Level.WORKSPACE_MEMBER, id="org-viewer"),
        pytest.param(
            Level.MEMBER, Level.WORKSPACE_VIEWER, id="member-workspace-viewer"
        ),
    ],
)
def test_viewer_forbidden_403(client_for, world, org_level, workspace_level):  # noqa: F811
    trace = _pg_trace(world.project, spans=1)
    client = client_for(org_level, workspace_level)

    response = _post(client, world.project.id, [trace.id])

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert not _is_deleted(trace)
    assert _live_spans(trace) == 1
    assert _deletion_audits(world.project) == []


@pytest.mark.parametrize(
    "org_level,workspace_level",
    [
        pytest.param(Level.MEMBER, Level.WORKSPACE_MEMBER, id="member"),
        pytest.param(Level.MEMBER, Level.WORKSPACE_ADMIN, id="workspace-admin"),
        pytest.param(Level.ADMIN, Level.WORKSPACE_ADMIN, id="admin"),
        pytest.param(Level.OWNER, Level.WORKSPACE_ADMIN, id="owner"),
    ],
)
def test_member_allowed(client_for, world, org_level, workspace_level):  # noqa: F811
    trace = _pg_trace(world.project, spans=1)
    client = client_for(org_level, workspace_level)

    response = _post(client, world.project.id, [trace.id])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _is_deleted(trace)


def test_read_scope_key_403(organization, user, world):  # noqa: F811
    from rest_framework.test import APIClient

    trace = _pg_trace(world.project, spans=1)
    secret = f"secret_{uuid.uuid4().hex}"
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"tdui_{uuid.uuid4().hex}",
        secret_key=secret,
        name="Trace Delete UI Read Key",
        enabled=True,
        type="user",
        scope="observe:read",
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)

    response = _post(client, world.project.id, [trace.id])

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert not _is_deleted(trace)
    assert _deletion_audits(world.project) == []


def test_other_org_or_project_trace_ids_not_deleted(auth_client, world, foreign):  # noqa: F811
    sibling = _pg_trace(world.other, spans=1)
    mine = _pg_trace(world.project, spans=1)

    response = _post(
        auth_client, world.project.id, [sibling.id, foreign.trace.id, mine.id]
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["deleted_count"] == 1
    assert body["deleted"] == [str(mine.id)]
    assert sorted(body["not_found"]) == sorted([str(sibling.id), str(foreign.trace.id)])
    assert not _is_deleted(sibling)
    assert not _is_deleted(foreign.trace)
    assert _live_spans(sibling) == 1
    assert _live_spans(foreign.trace) == 1
    entries = _deletion_audits(world.project)
    assert [e.metadata["trace_ids"] for e in entries] == [[str(mine.id)]]


def test_out_of_scope_project_404_before_body(auth_client, client_for, world, foreign):  # noqa: F811
    bad_body = {"unknown_field": True}

    # Contrast: in scope, the same body is read and refused as invalid.
    in_scope = auth_client.post(_url(world.project.id), bad_body, format="json")
    assert in_scope.status_code == status.HTTP_400_BAD_REQUEST, in_scope.content

    # Another organization's project and a project that does not exist both
    # answer 404 before the body is validated.
    for project_id in (foreign.project.id, uuid.uuid4()):
        response = auth_client.post(_url(project_id), bad_body, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content

    # A Viewer gets 404 too, not 403, for a project outside its scope.
    viewer = client_for(Level.VIEWER, Level.WORKSPACE_VIEWER)
    response = viewer.post(_url(foreign.project.id), bad_body, format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content

    # A well-formed body naming the foreign trace changes nothing either.
    response = _post(auth_client, foreign.project.id, [foreign.trace.id])
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not _is_deleted(foreign.trace)


def test_confirm_count_mismatch_refused_nothing_deleted(auth_client, world):  # noqa: F811
    first = _pg_trace(world.project, spans=1)
    second = _pg_trace(world.project, spans=1)

    too_few = _post(auth_client, world.project.id, [first.id, second.id], 1)
    # Duplicates count once: two distinct ids are not three.
    duplicated = _post(
        auth_client, world.project.id, [first.id, first.id, second.id], 3
    )
    missing = auth_client.post(
        _url(world.project.id),
        {"trace_ids": [str(first.id)]},
        format="json",
    )

    for response in (too_few, duplicated, missing):
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert not _is_deleted(first)
    assert not _is_deleted(second)
    assert _deletion_audits(world.project) == []

    # The duplicate list with the distinct count goes through.
    ok = _post(auth_client, world.project.id, [first.id, first.id, second.id], 2)
    assert ok.status_code == status.HTTP_200_OK, ok.content
    assert ok.json()["deleted_count"] == 2


def test_over_cap_413_nothing_deleted(auth_client, world):  # noqa: F811
    trace = _pg_trace(world.project, spans=1)
    ids = [str(trace.id)] + [str(uuid.uuid4()) for _ in range(1000)]

    response = _post(auth_client, world.project.id, ids, confirm_count=len(ids))

    assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert not _is_deleted(trace)
    assert _live_spans(trace) == 1
    assert _deletion_audits(world.project) == []


def test_public_api_delete_unchanged(key_client, user, world):  # noqa: F811
    bulk = _pg_trace(world.project, spans=1)
    single = _pg_trace(world.project, spans=1)
    absent = str(uuid.uuid4())

    response = key_client.post(
        f"{PUBLIC_BASE}/{world.project.id}/traces/delete",
        {"trace_ids": [str(bulk.id), absent]},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json() == {"deleted": [str(bulk.id)], "not_found": [absent]}

    response = key_client.delete(f"{PUBLIC_BASE}/{world.project.id}/traces/{single.id}")
    assert response.status_code == status.HTTP_204_NO_CONTENT
    repeat = key_client.delete(f"{PUBLIC_BASE}/{world.project.id}/traces/{single.id}")
    assert repeat.status_code == status.HTTP_404_NOT_FOUND

    assert _is_deleted(bulk)
    assert _is_deleted(single)
    key = OrgApiKey.objects.filter(user=user, name="Trace Delete R2 Key").get()
    entries = _deletion_audits(world.project)
    assert len(entries) == 2
    for entry, trace in zip(entries, (bulk, single), strict=True):
        assert entry.actor_id == user.id
        assert entry.metadata == {
            "source": "public_api",
            "project_id": str(world.project.id),
            "workspace_id": str(world.project.workspace_id),
            "api_key_id": str(key.pk),
            "trace_ids": [str(trace.id)],
            "count": 1,
        }


# ---------------------------------------------------------------------------
# a delete refused because ClickHouse could not be read still leaves a trail
# ---------------------------------------------------------------------------

FAILED_ACTION = "tracer.traces_delete_failed"


@pytest.fixture
def ch_lookup_down(monkeypatch):
    """ClickHouse reads are on, but the live-span lookup of ClickHouse-only
    traces fails, so the delete answers 503 before anything is attempted."""
    from tracer.services.clickhouse.v2 import collector_tombstones

    def refuse(*_args, **_kwargs):
        raise RuntimeError("clickhouse is not reachable")

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(collector_tombstones, "live_span_counts", refuse)


def _failed_audits(project):
    return list(
        AuditLog.objects.filter(action=FAILED_ACTION, target_id=project.id).order_by(
            "created_at"
        )
    )


def test_ui_delete_refused_by_a_clickhouse_lookup_failure_is_audited(
    auth_client,
    user,
    world,  # noqa: F811
    ch_lookup_down,
):
    trace = _pg_trace(world.project, spans=1)
    absent = str(uuid.uuid4())

    response = _post(auth_client, world.project.id, [trace.id, absent])

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert not _is_deleted(trace)
    assert _deletion_audits(world.project) == []
    [entry] = _failed_audits(world.project)
    assert entry.actor_id == user.id
    assert entry.metadata == {
        "source": "observe_ui",
        "project_id": str(world.project.id),
        "workspace_id": str(world.project.workspace_id),
        "api_key_id": None,
        "trace_ids": [str(trace.id), absent],
        "count": 2,
    }


def test_public_delete_refused_by_a_clickhouse_lookup_failure_is_audited(
    key_client,  # noqa: F811
    user,
    world,  # noqa: F811
    ch_lookup_down,
):
    absent = str(uuid.uuid4())

    response = key_client.delete(f"{PUBLIC_BASE}/{world.project.id}/traces/{absent}")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    key = OrgApiKey.objects.filter(user=user, name="Trace Delete R2 Key").get()
    [entry] = _failed_audits(world.project)
    assert entry.actor_id == user.id
    assert entry.metadata == {
        "source": "public_api",
        "project_id": str(world.project.id),
        "workspace_id": str(world.project.workspace_id),
        "api_key_id": str(key.pk),
        "trace_ids": [absent],
        "count": 1,
    }


def test_a_refused_delete_whose_audit_write_fails_still_answers_503(
    auth_client,
    world,  # noqa: F811
    ch_lookup_down,
    monkeypatch,
):
    from tracer.services import trace_delete

    def broken_audit(*_args, **_kwargs):
        raise RuntimeError("the audit table is not writable")

    monkeypatch.setattr(trace_delete, "audit_deletion", broken_audit)
    trace = _pg_trace(world.project, spans=1)

    response = _post(auth_client, world.project.id, [trace.id, str(uuid.uuid4())])

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert not _is_deleted(trace)
