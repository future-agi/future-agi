# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Endpoint tests for the public projects list.

``GET /tracer/public/v1/projects/`` lists the projects an API key can read: the
same set the per-project routes accept, built from the same query helper, so
the list and ``.../projects/<id>/traces/`` always agree.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tracer.models.project import Project
from tracer.tests._simulation_world import _agent
from tracer.tests.test_public_api_viewer_write import _mint, _person

# Fixtures and helpers shared with the rest of the public query API tests.
from tracer.tests.test_public_query_api import (  # noqa: F401
    _client_for,
    _new_key,
    _project,
    api_key,
    key_client,
)

BASE = "/tracer/public/v1/projects"
URL = f"{BASE}/"
FIELDS = {"id", "name", "trace_type", "created_at"}

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def stub_query(monkeypatch):
    """Per-project reads are checked for access, not ClickHouse."""
    import tracer.views.public_query as public_query

    monkeypatch.setattr(
        public_query,
        "list_resource",
        lambda *a, **k: SimpleNamespace(data=[], next_cursor=None, has_more=False),
    )


def _ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _ids(body):
    return [row["id"] for row in body["data"]]


def _traces(client, project):
    return client.get(f"{BASE}/{project.id}/traces/")


def _join(person, organization, workspace):
    """A second workspace row for ``person``: a Workspace Member there too."""
    create_workspace_membership(
        workspace=workspace,
        user=person,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=person, organization=organization
        ),
        is_active=True,
    )


def _pinned_world(organization, workspace, user, name):
    """A person in both the default workspace and a second one, with a key
    pinned to the second. An unpinned key of the same person lands on the
    default workspace, so ignoring the pin changes what the key reads."""
    pinned_ws = Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    person = _person(organization, pinned_ws, Level.MEMBER, Level.WORKSPACE_MEMBER)
    _join(person, organization, workspace)
    inside = _project(organization, pinned_ws, "Inside")
    outside = _project(organization, workspace, "Default Side")
    key = _mint(person, organization, pinned_ws, workspace_id=str(pinned_ws.id))
    assert key.row.workspace_id == pinned_ws.id
    unpinned = _mint(person, organization, workspace)
    assert unpinned.row.workspace_id is None
    unpinned_listed = set(_ids(_ok(unpinned.client.get(URL))))
    assert str(outside.id) in unpinned_listed
    assert str(inside.id) not in unpinned_listed
    return SimpleNamespace(key=key, inside=inside, outside=outside)


def _simulation_project(organization, workspace):
    return Project.with_simulation.create(
        name=f"Simulated {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        simulation_agent=_agent(organization, workspace, "Simulated agent"),
    )


@pytest.fixture
def other_org(db):
    org = Organization.objects.create(name="Other Projects Org")
    owner = User.objects.create_user(
        email=f"pj-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Owner",
        organization=org,
    )
    ws = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    return org, ws


class TestList:
    def test_lists_org_projects_with_exact_fields(
        self, key_client, organization, workspace
    ):
        first = _project(organization, workspace, "Alpha")
        second = _project(organization, workspace, "Beta")
        body = _ok(key_client.get(URL))
        assert set(_ids(body)) == {str(first.id), str(second.id)}
        assert body["has_more"] is False
        assert body["next_cursor"] is None
        for row in body["data"]:
            assert set(row) == FIELDS
        row = next(r for r in body["data"] if r["id"] == str(first.id))
        assert row["name"] == first.name
        assert row["trace_type"] == "observe"
        assert row["created_at"]

    def test_deleted_project_absent(self, key_client, organization, workspace):
        live = _project(organization, workspace, "Live")
        gone = _project(organization, workspace, "Gone")
        gone.deleted = True
        gone.save()
        assert _ids(_ok(key_client.get(URL))) == [str(live.id)]

    def test_other_org_absent(self, key_client, organization, workspace, other_org):
        mine = _project(organization, workspace, "Mine")
        _project(*other_org, "Foreign")
        assert _ids(_ok(key_client.get(URL))) == [str(mine.id)]

    def test_simulation_project_absent(self, key_client, organization, workspace):
        live = _project(organization, workspace, "Live")
        simulated = _simulation_project(organization, workspace)
        assert _ids(_ok(key_client.get(URL))) == [str(live.id)]
        assert _traces(key_client, simulated).status_code == 404

    def test_pinned_workspace_key_lists_only_its_workspace(
        self, organization, workspace, user
    ):
        world = _pinned_world(organization, workspace, user, "Pinned Workspace")
        assert _ids(_ok(world.key.client.get(URL))) == [str(world.inside.id)]

    def test_list_agrees_with_per_project_route(
        self, key_client, organization, workspace, other_org, user
    ):
        side_ws = Workspace.no_workspace_objects.create(
            name="Side Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        default = _project(organization, workspace, "Default")
        side = _project(organization, side_ws, "Side")
        foreign = _project(*other_org, "Foreign")
        gone = _project(organization, workspace, "Gone")
        gone.deleted = True
        gone.save()
        simulated = _simulation_project(organization, workspace)
        # The key lands on the default workspace: only its project is listed.
        listed = set(_ids(_ok(key_client.get(URL))))
        assert listed == {str(default.id)}
        # Every listed project answers on the per-project route...
        assert _traces(key_client, default).status_code == status.HTTP_200_OK
        # ...and every unlisted one (other workspace, other org, deleted,
        # simulation) answers 404 there.
        for project in (side, foreign, gone, simulated):
            assert str(project.id) not in listed
            response = _traces(key_client, project)
            assert response.status_code == status.HTTP_404_NOT_FOUND, project.name

    def test_pinned_key_list_agrees_with_per_project_route(
        self, organization, workspace, user
    ):
        world = _pinned_world(organization, workspace, user, "Pinned Two")
        client = world.key.client
        listed = set(_ids(_ok(client.get(URL))))
        assert listed == {str(world.inside.id)}
        assert _traces(client, world.inside).status_code == status.HTTP_200_OK
        assert _traces(client, world.outside).status_code == 404


class TestPagination:
    def _seed(self, organization, workspace, count=5):
        return [_project(organization, workspace, f"P{i}") for i in range(count)]

    def test_pages_in_created_order_with_cursor(
        self, key_client, organization, workspace
    ):
        made = self._seed(organization, workspace)
        expected = [str(p.id) for p in sorted(made, key=lambda p: (p.created_at, p.id))]
        seen, cursor = [], None
        for _ in range(3):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            body = _ok(key_client.get(URL, params))
            assert len(body["data"]) <= 2
            seen += _ids(body)
            cursor = body["next_cursor"]
            assert body["has_more"] is (cursor is not None)
            if cursor is None:
                break
        assert seen == expected
        assert cursor is None

    def test_equal_created_at_orders_by_id_across_pages(
        self, key_client, organization, workspace
    ):
        made = self._seed(organization, workspace, count=4)
        stamp = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
        Project.no_workspace_objects.filter(id__in=[p.id for p in made]).update(
            created_at=stamp
        )
        expected = [str(p.id) for p in sorted(made, key=lambda p: p.id)]
        seen, cursor = [], None
        for _ in range(len(made) + 1):
            params = {"limit": 1, **({"cursor": cursor} if cursor else {})}
            body = _ok(key_client.get(URL, params))
            seen += _ids(body)
            cursor = body["next_cursor"]
            if cursor is None:
                break
        assert cursor is None
        assert len(seen) == len(set(seen))
        assert seen == expected

    def test_cursor_from_another_key_refused(
        self, key_client, organization, workspace, user
    ):
        self._seed(organization, workspace)
        cursor = _ok(key_client.get(URL, {"limit": 2}))["next_cursor"]
        assert cursor
        other = _client_for(APIClient, *_new_key(organization, user, "Key B"))
        response = other.get(URL, {"limit": 2, "cursor": cursor})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_order_is_stable_across_calls(self, key_client, organization, workspace):
        self._seed(organization, workspace)
        assert _ids(_ok(key_client.get(URL))) == _ids(_ok(key_client.get(URL)))

    def test_cursor_bound_to_page_size(self, key_client, organization, workspace):
        self._seed(organization, workspace)
        cursor = _ok(key_client.get(URL, {"limit": 2}))["next_cursor"]
        response = key_client.get(URL, {"limit": 3, "cursor": cursor})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_garbage_cursor_refused(self, key_client):
        response = key_client.get(URL, {"cursor": "nope"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_limit_out_of_range_refused(self, key_client):
        assert key_client.get(URL, {"limit": 0}).status_code == 400
        assert key_client.get(URL, {"limit": 101}).status_code == 400


class TestAuth:
    def test_no_key_refused(self, organization, workspace):
        _project(organization, workspace, "Hidden")
        response = APIClient().get(URL)
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
