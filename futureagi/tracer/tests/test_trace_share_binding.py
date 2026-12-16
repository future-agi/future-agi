"""Trace share links stay bound to what was issued and read fresh authorization.

Real Django + Postgres fixtures and real ClickHouse span rows (test sidecar).
Bearers are synthetic and never stored; only their digests are.
"""

import importlib
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.apps import apps as global_apps
from django.db import connection, connections, router
from django.db.models.sql.compiler import SQLCompiler
from django.db.models.sql.constants import MULTI
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc import routers
from tracer.models.project import Project
from tracer.models.shared_link import SharedLink, SharedLinkAccess
from tracer.tests._ch_seed import seed_ch_spans
from tracer.views.shared_link import _get_shared_link_by_token

pytestmark = pytest.mark.django_db

GONE_DETAIL = "The shared resource no longer exists"
# One start time for every seeded copy: a span identity includes it, so a
# tombstone must carry exactly the live row's start time.
STARTED = timezone.now().replace(microsecond=0) - timedelta(minutes=5)


def _share(client, resource_id, access_type="public", emails=None):
    response = client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "trace",
            "resource_id": resource_id,
            "access_type": access_type,
            "emails": emails or [],
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    return response.json()["result"]


def _seed_second_link(trace, user, access_type, emails=()):
    """Another active link for an already shared trace (e.g. a legacy row).

    The create API refuses a second active trace link, so it is seeded
    directly; the model still stores only the bearer's digest.
    """
    link = SharedLink.no_workspace_objects.create(
        resource_type="trace",
        resource_id=str(trace.id),
        trace_project_id=trace.project_id,
        access_type=access_type,
        created_by=user,
        organization=trace.project.organization,
        workspace=trace.project.workspace,
    )
    for email in emails:
        SharedLinkAccess.no_workspace_objects.create(
            shared_link=link, email=email, granted_by=user
        )
    return {"id": str(link.id), "token": link.token}


def _seed_root(project, trace_id, span_id, *, deleted=False, written_at=None):
    """One collector root span written straight to ClickHouse.

    ``written_at`` orders physical versions: a later tombstone of the same span
    identity (same id and start time) supersedes the live row.
    """
    started = STARTED
    written_at = written_at or timezone.now()
    seed_ch_spans(
        [
            SimpleNamespace(
                id=span_id,
                trace_id=trace_id,
                project_id=project.id,
                project=project,
                parent_span_id=None,
                name=f"root in {project.name}",
                observation_type="agent",
                status="OK",
                start_time=started,
                end_time=started + timedelta(seconds=1),
                latency_ms=1000,
                input={"prompt": f"synthetic input of {project.name}"},
                output={"response": f"synthetic output of {project.name}"},
                metadata={"copy": project.name},
                tags=[],
                created_at=written_at,
                updated_at=written_at,
                deleted=deleted,
            )
        ],
        version_from_created_at=True,
    )


def _sibling_project(project, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=project.organization,
        workspace=project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


# --------------------------------------------------------------------------
# F3: a trace link is bound to the project it was issued in
# --------------------------------------------------------------------------


def test_create_binds_issuing_project_and_normalized_trace_id(
    auth_client, trace, observation_span
):
    issued = _share(auth_client, str(trace.id).upper())

    stored = SharedLink._base_manager.get(pk=issued["id"])
    assert stored.resource_id == str(trace.id)
    assert stored.trace_project_id == trace.project_id
    assert issued["resource_id"] == str(trace.id)
    assert "trace_project_id" not in issued


def test_old_link_never_serves_a_same_id_replay_in_another_project(
    auth_client, api_client, project
):
    trace_id = str(uuid.uuid4())
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    issued_at = timezone.now() - timedelta(minutes=2)
    _seed_root(project, trace_id, span_id, written_at=issued_at)
    issued = _share(auth_client, trace_id)
    token = issued["token"]

    # A replay/import of the same trace id lands in another project of the
    # same workspace. The link still serves only its own copy.
    replay = _sibling_project(project, "Replay Project")
    _seed_root(replay, trace_id, f"span_{uuid.uuid4().hex[:16]}")
    both_live = api_client.get(f"/tracer/shared/{token}/")
    assert both_live.status_code == 200, both_live.content
    data = both_live.json()["data"]
    assert data["trace"]["project_id"] == str(project.id)
    assert data["trace"]["name"] == f"root in {project.name}"

    # The original copy is removed: the replay is now the only live copy, and
    # the old link must not reselect it.
    _seed_root(
        project,
        trace_id,
        span_id,
        deleted=True,
        written_at=issued_at + timedelta(seconds=30),
    )
    gone = api_client.get(f"/tracer/shared/{token}/")
    assert gone.status_code == 404
    assert gone.json()["detail"] == GONE_DETAIL
    assert "Replay Project" not in gone.content.decode()


def test_link_stops_resolving_when_bound_project_leaves_link_scope(
    auth_client, api_client, user, organization, trace, observation_span
):
    issued = _share(auth_client, str(trace.id))
    assert api_client.get(f"/tracer/shared/{issued['token']}/").status_code == 200

    other = Workspace.objects.create(
        name="Elsewhere",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    Project.no_workspace_objects.filter(pk=trace.project_id).update(workspace=other)
    gone = api_client.get(f"/tracer/shared/{issued['token']}/")
    assert gone.status_code == 404
    assert gone.json()["detail"] == GONE_DETAIL


def test_legacy_trace_link_without_bound_project_binds_on_first_resolve(
    auth_client, api_client, trace, observation_span
):
    issued = _share(auth_client, str(trace.id))
    SharedLink._base_manager.filter(pk=issued["id"]).update(trace_project_id=None)

    # The one live project in the link's scope, which Postgres agrees with,
    # binds the link; the full cases are in test_trace_share_legacy_lazy_bind.
    resolved = api_client.get(f"/tracer/shared/{issued['token']}/")
    assert resolved.status_code == 200, resolved.content
    assert resolved.json()["data"]["trace"]["project_id"] == str(trace.project_id)
    stored = SharedLink._base_manager.get(pk=issued["id"])
    assert stored.trace_project_id == trace.project_id


def test_migration_backfills_project_only_when_postgres_establishes_it(
    auth_client, trace, observation_span, project
):
    migration = importlib.import_module(
        "tracer.migrations.0145_shared_link_trace_project_revision"
    )
    known = _share(auth_client, str(trace.id))
    collector_trace = str(uuid.uuid4())
    _seed_root(project, collector_trace, f"span_{uuid.uuid4().hex[:16]}")
    unknown = _share(auth_client, collector_trace)
    SharedLink._base_manager.filter(pk__in=[known["id"], unknown["id"]]).update(
        trace_project_id=None
    )

    migration.backfill_trace_project(
        global_apps, SimpleNamespace(connection=connection)
    )

    rows = dict(
        SharedLink._base_manager.filter(
            pk__in=[known["id"], unknown["id"]]
        ).values_list("id", "trace_project_id")
    )
    assert rows[uuid.UUID(known["id"])] == trace.project_id
    # Collector-only traces have no Postgres row: the intended project cannot
    # be established, so the legacy link stays unbound and fails closed.
    assert rows[uuid.UUID(unknown["id"])] is None


# --------------------------------------------------------------------------
# F5: bearer/access reads use the primary; responses are never cached
# --------------------------------------------------------------------------


@pytest.fixture
def lagging_replica(monkeypatch):
    """SharedLink reads opted into the production router; the replica is empty.

    Primary SQL still runs on the test database. Only the replica SQL boundary
    is replaced with a pre-commit (empty) snapshot.
    """
    monkeypatch.setattr(routers, "_replica_configured", lambda: True)
    monkeypatch.setattr(
        router,
        "routers",
        [routers.ReadReplicaRouter(opt_in=["SharedLink", "SharedLinkAccess"])],
    )
    monkeypatch.setattr(
        connections._connections, "replica", connections["default"], raising=False
    )
    execute = SQLCompiler.execute_sql
    reads = []

    def replica_snapshot(compiler, result_type=MULTI, **kwargs):
        if compiler.using == "replica":
            reads.append(compiler.query.model.__name__)
            compiler.setup_query()
            return [] if result_type == MULTI else None
        return execute(compiler, result_type=result_type, **kwargs)

    monkeypatch.setattr(SQLCompiler, "execute_sql", replica_snapshot)
    return reads


def test_bearer_and_access_reads_skip_a_lagging_replica(
    auth_client, api_client, organization, user, trace, observation_span, request
):
    public = _share(auth_client, str(trace.id))
    restricted = _seed_second_link(
        trace, user, "restricted", emails=["viewer@example.com"]
    )
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    viewer = User.objects.create_user(
        email="viewer@example.com",
        password="synthetic-password-123",
        name="Shared Link Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    reads = request.getfixturevalue("lagging_replica")
    assert router.db_for_read(SharedLink) == "replica"

    assert _get_shared_link_by_token(public["token"]).pk == uuid.UUID(public["id"])
    assert api_client.get(f"/tracer/shared/{public['token']}/").status_code == 200

    api_client.force_authenticate(user=viewer)
    viewer_read = api_client.get(f"/tracer/shared/{restricted['token']}/")
    assert viewer_read.status_code == 200, viewer_read.content
    creator_read = auth_client.get(f"/tracer/shared/{restricted['token']}/")
    assert creator_read.status_code == 200, creator_read.content

    assert "SharedLink" not in reads
    assert "SharedLinkAccess" not in reads


def _assert_no_store(response):
    assert "no-store" in response.get("Cache-Control", ""), dict(response.headers)


def test_public_resolver_responses_are_never_cacheable(
    auth_client, api_client, user, trace, observation_span
):
    revoked = _share(auth_client, str(trace.id))
    auth_client.delete(f"/tracer/shared-links/{revoked['id']}/")
    public = _share(auth_client, str(trace.id))
    restricted = _seed_second_link(trace, user, "restricted")
    unknown = "synthetic-share-bearer-unknown"

    cases = [
        (f"/tracer/shared/{public['token']}/", 200),
        (f"/tracer/shared/{unknown}/", 404),
        (f"/tracer/shared/{revoked['token']}/", 410),
        (f"/tracer/shared/{restricted['token']}/", 401),
        (f"/tracer/shared/{unknown}/sidebar/", 404),
        (f"/tracer/shared/{revoked['token']}/sidebar/", 410),
        (f"/tracer/shared/{restricted['token']}/sidebar/", 401),
        (f"/tracer/shared/{public['token']}/sidebar/", 404),
        (f"/tracer/shared/{unknown}/traces/{trace.id}/", 404),
        (f"/tracer/shared/{revoked['token']}/traces/{trace.id}/", 410),
        (f"/tracer/shared/{restricted['token']}/traces/{trace.id}/", 401),
        (f"/tracer/shared/{public['token']}/traces/{trace.id}/", 404),
    ]
    for path, expected in cases:
        response = api_client.get(path)
        assert response.status_code == expected, (path, response.content)
        _assert_no_store(response)


# --------------------------------------------------------------------------
# F6: a nonsecret rotation revision
# --------------------------------------------------------------------------


def test_token_revision_increments_on_rotate_and_is_listed(
    auth_client, api_client, trace, observation_span
):
    issued = _share(auth_client, str(trace.id))
    assert issued["token_revision"] == 1
    url = f"/tracer/shared-links/{issued['id']}/"

    def listed():
        rows = auth_client.get(
            "/tracer/shared-links/",
            {"resource_type": "trace", "resource_id": str(trace.id)},
        ).json()["result"]
        (row,) = [row for row in rows if row["id"] == issued["id"]]
        return row

    def detail():
        return auth_client.get(url).json()["result"]

    for row in (listed(), detail()):
        assert row["token_revision"] == 1
        assert row["token"] is None
        assert row["share_url"] is None
        assert "token_hash" not in row
        assert "trace_project_id" not in row

    first = auth_client.post(f"{url}rotate/", {}, format="json").json()["result"]
    assert first["token_revision"] == 2
    second = auth_client.post(f"{url}rotate/", {}, format="json").json()["result"]
    assert second["token_revision"] == 3
    assert second["token"] not in (issued["token"], first["token"])
    assert SharedLink._base_manager.get(pk=issued["id"]).token_revision == 3

    for row in (listed(), detail()):
        assert row["token_revision"] == 3
        assert row["token"] is None
        assert row["share_url"] is None
        assert "token_hash" not in row
    assert api_client.get(f"/tracer/shared/{issued['token']}/").status_code == 404
    assert api_client.get(f"/tracer/shared/{first['token']}/").status_code == 404
    assert api_client.get(f"/tracer/shared/{second['token']}/").status_code == 200
