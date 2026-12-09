"""Legacy trace share links keep working after tracer.0145.

tracer.0145 binds a trace link to its project only where Postgres
establishes it. A link to a collector trace (spans only in ClickHouse) is
left with ``trace_project_id`` NULL. Its first resolve looks the trace up in
ClickHouse under the link's organization and workspace scope, the same lookup
a new link is issued with; one live project binds the link (only while it is
still unbound) and serves it. Every other outcome fails closed with the
response an unbound link gets today, and nothing is stored.

Real Django + Postgres fixtures and real ClickHouse span rows (test sidecar).
Bearers are synthetic and never stored; only their digests are.
"""

import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.shared_link import SharedLink
from tracer.tests.test_trace_share_binding import (
    GONE_DETAIL,
    _seed_root,
    _share,
    _sibling_project,
)
from tracer.views import shared_link as shared_link_views

pytestmark = pytest.mark.django_db


def _legacy_link(organization, workspace, user, trace_id, access_type="public"):
    """A trace link as tracer.0145 leaves it when Postgres has no trace row."""
    link = SharedLink.no_workspace_objects.create(
        resource_type="trace",
        resource_id=str(trace_id),
        trace_project_id=None,
        access_type=access_type,
        created_by=user,
        organization=organization,
        workspace=workspace,
    )
    return {"id": str(link.id), "token": link.token}


def _collector_trace(project):
    """A trace whose spans only ClickHouse holds (sent through the collector)."""
    trace_id = str(uuid.uuid4())
    _seed_root(project, trace_id, f"span_{uuid.uuid4().hex[:16]}")
    return trace_id


def _stored_project(link):
    return SharedLink._base_manager.get(pk=link["id"]).trace_project_id


def _assert_refused_like_today(response):
    assert response.status_code == 404, response.content
    body = response.json()
    assert body["detail"] == GONE_DETAIL
    assert "data" not in body


def _record_project_lookups(monkeypatch):
    """Record every trace project lookup the resolver makes.

    ``"by trace id"`` is the unbound legacy lookup; a project id is a read
    of that bound project only.
    """
    real_bound = shared_link_views._get_shared_trace_project_id
    real_sole = shared_link_views._sole_legacy_trace_project_id
    calls = []

    def bound(resource_id, organization, workspace, bound_project_id=None):
        calls.append(bound_project_id or "by trace id")
        return real_bound(
            resource_id, organization, workspace, bound_project_id=bound_project_id
        )

    def sole(link, trace_id):
        calls.append("by trace id")
        return real_sole(link, trace_id)

    monkeypatch.setattr(shared_link_views, "_get_shared_trace_project_id", bound)
    monkeypatch.setattr(shared_link_views, "_sole_legacy_trace_project_id", sole)
    return calls


def _other_organization_project():
    organization = Organization.objects.create(name="Other Organization")
    owner = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Owner",
        organization=organization,
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    return Project.no_workspace_objects.create(
        name="Other Org Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


# --------------------------------------------------------------------------
# A collector trace's legacy link resolves for its bearer and is bound
# --------------------------------------------------------------------------


def test_legacy_collector_trace_link_resolves_for_its_bearer(
    api_client, organization, workspace, user, project
):
    trace_id = _collector_trace(project)
    link = _legacy_link(organization, workspace, user, trace_id)

    resolved = api_client.get(f"/tracer/shared/{link['token']}/")

    assert resolved.status_code == 200, resolved.content
    body = resolved.json()
    assert body["resource_type"] == "trace"
    assert body["resource_id"] == trace_id
    assert body["data"]["trace"]["project_id"] == str(project.id)
    assert body["data"]["trace"]["name"] == f"root in {project.name}"


def test_restricted_legacy_link_still_requires_its_access_rules(
    api_client, auth_client, organization, workspace, user, project
):
    trace_id = _collector_trace(project)
    link = _legacy_link(
        organization, workspace, user, trace_id, access_type="restricted"
    )

    # The access check runs before any lookup: an anonymous bearer is refused
    # as today and the link stays unbound.
    anonymous = api_client.get(f"/tracer/shared/{link['token']}/")
    assert anonymous.status_code == 401
    assert _stored_project(link) is None

    # Its creator, acting in the organization, is served and binds it.
    resolved = auth_client.get(f"/tracer/shared/{link['token']}/")
    assert resolved.status_code == 200, resolved.content
    assert _stored_project(link) == project.id


def test_first_resolve_persists_project_and_second_needs_no_lookup(
    api_client, organization, workspace, user, project, monkeypatch
):
    trace_id = _collector_trace(project)
    link = _legacy_link(organization, workspace, user, trace_id)
    lookups = _record_project_lookups(monkeypatch)

    first = api_client.get(f"/tracer/shared/{link['token']}/")
    assert first.status_code == 200, first.content
    assert _stored_project(link) == project.id
    # The first resolve looked the project up once, by trace id.
    assert lookups == ["by trace id"]

    # From now on the link reads only its stored project, exactly like a link
    # issued after the upgrade: no project lookup by trace id.
    lookups.clear()
    second = api_client.get(f"/tracer/shared/{link['token']}/")
    assert second.status_code == 200, second.content
    assert second.json()["data"]["trace"]["project_id"] == str(project.id)
    assert lookups == [project.id]


def test_bound_legacy_link_never_reselects_a_project(
    api_client, organization, workspace, user, project
):
    trace_id = str(uuid.uuid4())
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    _seed_root(project, trace_id, span_id)
    link = _legacy_link(organization, workspace, user, trace_id)
    assert api_client.get(f"/tracer/shared/{link['token']}/").status_code == 200

    # Once bound, a replay of the same id elsewhere plus the removal of the
    # original copy must not move the link: it fails closed like any link.
    replay = _sibling_project(project, "Replay Project")
    _seed_root(replay, trace_id, f"span_{uuid.uuid4().hex[:16]}")
    _seed_root(project, trace_id, span_id, deleted=True)

    gone = api_client.get(f"/tracer/shared/{link['token']}/")
    _assert_refused_like_today(gone)
    assert "Replay Project" not in gone.content.decode()
    assert _stored_project(link) == project.id


def test_binding_never_overwrites_a_project_already_stored(
    api_client, organization, workspace, user, project, monkeypatch
):
    """The update is conditional: a link bound meanwhile keeps its project."""
    trace_id = _collector_trace(project)
    link = _legacy_link(organization, workspace, user, trace_id)
    other = _sibling_project(project, "Bound Meanwhile")

    real_lock = shared_link_views._lock_accessible_trace_links

    def bound_by_someone_else(*args, **kwargs):
        # Another writer binds the link between the lookup and the update.
        SharedLink._base_manager.filter(pk=link["id"]).update(trace_project_id=other.id)
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(
        shared_link_views, "_lock_accessible_trace_links", bound_by_someone_else
    )
    response = api_client.get(f"/tracer/shared/{link['token']}/")

    _assert_refused_like_today(response)
    assert _stored_project(link) == other.id


# --------------------------------------------------------------------------
# Another organization or project: refused as today, nothing persisted
# --------------------------------------------------------------------------


def test_trace_in_another_organization_is_refused_and_not_bound(
    api_client, organization, workspace, user
):
    foreign = _other_organization_project()
    trace_id = _collector_trace(foreign)
    link = _legacy_link(organization, workspace, user, trace_id)

    response = api_client.get(f"/tracer/shared/{link['token']}/")

    _assert_refused_like_today(response)
    assert "Other Org Project" not in response.content.decode()
    assert _stored_project(link) is None


def test_trace_in_a_project_outside_the_link_workspace_is_refused(
    api_client, organization, workspace, user
):
    elsewhere = Workspace.objects.create(
        name="Elsewhere",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    outside = Project.no_workspace_objects.create(
        name="Outside Project",
        organization=organization,
        workspace=elsewhere,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace_id = _collector_trace(outside)
    link = _legacy_link(organization, workspace, user, trace_id)

    response = api_client.get(f"/tracer/shared/{link['token']}/")

    _assert_refused_like_today(response)
    assert "Outside Project" not in response.content.decode()
    assert _stored_project(link) is None


def test_postgres_trace_in_another_project_than_clickhouse_is_refused(
    api_client, organization, workspace, user, trace, project
):
    """Postgres and ClickHouse must name the same project to bind."""
    # The Postgres trace row lives in ``project``; ClickHouse holds the id's
    # only live spans in a sibling project.
    sibling = _sibling_project(project, "Sibling Project")
    _seed_root(sibling, str(trace.id), f"span_{uuid.uuid4().hex[:16]}")
    link = _legacy_link(organization, workspace, user, trace.id)

    response = api_client.get(f"/tracer/shared/{link['token']}/")

    _assert_refused_like_today(response)
    assert _stored_project(link) is None


# --------------------------------------------------------------------------
# Missing trace, ClickHouse error, ambiguous match: fail closed as today
# --------------------------------------------------------------------------


def test_missing_trace_fails_closed_and_is_not_bound(
    api_client, organization, workspace, user, project
):
    link = _legacy_link(organization, workspace, user, uuid.uuid4())

    _assert_refused_like_today(api_client.get(f"/tracer/shared/{link['token']}/"))
    assert _stored_project(link) is None


def test_deleted_collector_trace_fails_closed_and_is_not_bound(
    api_client, organization, workspace, user, project
):
    trace_id = str(uuid.uuid4())
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    _seed_root(project, trace_id, span_id)
    _seed_root(project, trace_id, span_id, deleted=True)
    link = _legacy_link(organization, workspace, user, trace_id)

    _assert_refused_like_today(api_client.get(f"/tracer/shared/{link['token']}/"))
    assert _stored_project(link) is None


def test_clickhouse_error_fails_closed_and_is_not_bound(
    api_client, organization, workspace, user, project, monkeypatch
):
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    trace_id = _collector_trace(project)
    link = _legacy_link(organization, workspace, user, trace_id)

    def unavailable(self, *args, **kwargs):
        raise ConnectionError("synthetic ClickHouse outage")

    monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", unavailable)
    _assert_refused_like_today(api_client.get(f"/tracer/shared/{link['token']}/"))
    assert _stored_project(link) is None

    # Once ClickHouse is back the same link resolves and binds.
    monkeypatch.undo()
    resolved = api_client.get(f"/tracer/shared/{link['token']}/")
    assert resolved.status_code == 200, resolved.content
    assert _stored_project(link) == project.id


def test_trace_live_in_two_projects_fails_closed_and_is_not_bound(
    api_client, organization, workspace, user, project
):
    trace_id = _collector_trace(project)
    replay = _sibling_project(project, "Replay Project")
    _seed_root(replay, trace_id, f"span_{uuid.uuid4().hex[:16]}")
    link = _legacy_link(organization, workspace, user, trace_id)

    response = api_client.get(f"/tracer/shared/{link['token']}/")

    _assert_refused_like_today(response)
    assert "Replay Project" not in response.content.decode()
    assert _stored_project(link) is None


def test_original_copy_deleted_and_replay_live_elsewhere_is_refused(
    api_client, organization, workspace, user, project
):
    """Nothing records where a legacy link was shared from: any other copy blocks."""
    trace_id = str(uuid.uuid4())
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    _seed_root(project, trace_id, span_id)
    _seed_root(project, trace_id, span_id, deleted=True)
    replay = _sibling_project(project, "Replay Project")
    _seed_root(replay, trace_id, f"span_{uuid.uuid4().hex[:16]}")
    link = _legacy_link(organization, workspace, user, trace_id)

    response = api_client.get(f"/tracer/shared/{link['token']}/")

    _assert_refused_like_today(response)
    assert "Replay Project" not in response.content.decode()
    assert _stored_project(link) is None


def test_copy_beyond_the_capped_identity_read_still_blocks_binding(
    api_client, organization, workspace, user, project, monkeypatch
):
    from tracer.services.clickhouse.v2 import trace_detail_reads

    # The identity read returns at most _MAX_PHYSICAL_SPANS + 1 rows; with a
    # cap of 2 the two earlier spans of ``project`` fill it.
    monkeypatch.setattr(trace_detail_reads, "_MAX_PHYSICAL_SPANS", 1)
    trace_id = str(uuid.uuid4())
    _seed_root(project, trace_id, "span_a0000000000000001")
    _seed_root(project, trace_id, "span_a0000000000000002")
    replay = _sibling_project(project, "Replay Project")
    _seed_root(replay, trace_id, "span_z0000000000000003")
    link = _legacy_link(organization, workspace, user, trace_id)

    _assert_refused_like_today(api_client.get(f"/tracer/shared/{link['token']}/"))
    assert _stored_project(link) is None


def test_failed_trace_read_on_first_resolve_stores_nothing(
    api_client, organization, workspace, user, project, monkeypatch
):
    trace_id = _collector_trace(project)
    link = _legacy_link(organization, workspace, user, trace_id)

    def read_fails(*args, **kwargs):
        raise TimeoutError("synthetic trace detail deadline")

    monkeypatch.setattr(shared_link_views, "_resolve_shared_trace", read_fails)
    _assert_refused_like_today(api_client.get(f"/tracer/shared/{link['token']}/"))
    assert _stored_project(link) is None

    monkeypatch.undo()
    assert api_client.get(f"/tracer/shared/{link['token']}/").status_code == 200
    assert _stored_project(link) == project.id


def test_noncanonical_legacy_trace_id_is_stored_canonical_when_bound(
    api_client, auth_client, organization, workspace, user, project
):
    trace_id = _collector_trace(project)
    link = _legacy_link(organization, workspace, user, trace_id.upper())

    resolved = api_client.get(f"/tracer/shared/{link['token']}/")
    assert resolved.status_code == 200, resolved.content
    stored = SharedLink._base_manager.get(pk=link["id"])
    assert (stored.resource_id, stored.trace_project_id) == (trace_id, project.id)

    # Now the trace's live link: a second share of the same trace is refused.
    second = auth_client.post(
        "/tracer/shared-links/",
        {"resource_type": "trace", "resource_id": trace_id, "access_type": "public"},
        format="json",
    )
    assert second.status_code == 409, second.content


def test_legacy_link_stays_unbound_while_another_link_is_live(
    api_client, auth_client, organization, workspace, user, project
):
    """One accessible link per (organization, project, trace), as on create.

    A link shared after the upgrade is the trace's current link; the hidden
    legacy one must not come back beside it.
    """
    trace_id = _collector_trace(project)
    legacy = _legacy_link(organization, workspace, user, trace_id)
    current = _share(auth_client, trace_id)

    _assert_refused_like_today(api_client.get(f"/tracer/shared/{legacy['token']}/"))
    assert _stored_project(legacy) is None
    assert api_client.get(f"/tracer/shared/{current['token']}/").status_code == 200


def test_inactive_legacy_links_are_refused_and_not_bound(
    api_client, organization, workspace, user, project
):
    trace_id = _collector_trace(project)
    revoked = _legacy_link(organization, workspace, user, trace_id)
    SharedLink._base_manager.filter(pk=revoked["id"]).update(is_active=False)

    assert api_client.get(f"/tracer/shared/{revoked['token']}/").status_code == 410
    assert _stored_project(revoked) is None


# --------------------------------------------------------------------------
# PostgreSQL-backed (bound) links behave exactly as before
# --------------------------------------------------------------------------


def test_bound_postgres_trace_link_reads_only_its_project(
    auth_client, api_client, trace, observation_span, monkeypatch
):
    issued = _share(auth_client, str(trace.id))
    lookups = _record_project_lookups(monkeypatch)

    resolved = api_client.get(f"/tracer/shared/{issued['token']}/")

    assert resolved.status_code == 200, resolved.content
    assert resolved.json()["data"]["trace"]["project_id"] == str(trace.project_id)
    assert lookups == [trace.project_id]
    assert _stored_project(issued) == trace.project_id


def test_bound_link_whose_trace_is_gone_is_not_rebound(
    auth_client, api_client, project, monkeypatch
):
    trace_id = str(uuid.uuid4())
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    _seed_root(project, trace_id, span_id)
    issued = _share(auth_client, trace_id)
    _seed_root(project, trace_id, span_id, deleted=True)
    lookups = _record_project_lookups(monkeypatch)

    _assert_refused_like_today(api_client.get(f"/tracer/shared/{issued['token']}/"))
    assert lookups == [project.id]
    assert _stored_project(issued) == project.id


# --------------------------------------------------------------------------
# Through the upgrade: 0145 leaves the collector link unbound, its original
# bearer keeps working (qualification 2, test_q2_m0144 collector case)
# --------------------------------------------------------------------------


def test_original_collector_bearers_keep_working_through_0145(
    api_client,
    auth_client,
    organization,
    workspace,
    user,
    project,
    trace,
    observation_span,
):
    import importlib
    from types import SimpleNamespace

    from django.apps import apps as global_apps
    from django.db import connection

    migration = importlib.import_module(
        "tracer.migrations.0145_shared_link_trace_project_revision"
    )
    collector = [
        _legacy_link(organization, workspace, user, _collector_trace(project))
        for _ in range(2)
    ]
    postgres_backed = _legacy_link(organization, workspace, user, trace.id)

    migration.backfill_trace_project(
        global_apps, SimpleNamespace(connection=connection)
    )

    # 0145 itself is unchanged: only the Postgres-backed link is bound.
    assert _stored_project(postgres_backed) == trace.project_id
    assert [_stored_project(link) for link in collector] == [None, None]

    for link in [*collector, postgres_backed]:
        resolved = api_client.get(f"/tracer/shared/{link['token']}/")
        assert resolved.status_code == 200, resolved.content
        assert resolved.json()["data"]["trace"]["project_id"] == str(project.id)
    assert [_stored_project(link) for link in collector] == [project.id, project.id]
