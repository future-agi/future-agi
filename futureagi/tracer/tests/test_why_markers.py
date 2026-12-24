"""Release markers for change explanations: the model's live-row uniqueness
and checks, the markers API (who may record, list and remove a marker, the
project scope, the licence, the hourly limit and repeats), the switch that
keeps every Why write off until the explainer is on for the organization, and
the Agent lane that reads the markers.

Signed-in callers sign in for real, so the authentication class's workspace
write check and the session check run as they do in the app (the forced-auth
fixture is not a session). Key callers send an API key pair.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from analytics.posthog_util import posthog_tracker
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.temporal.why import client as why_client
from tracer.models.project import Project
from tracer.models.why import (
    RELEASE,
    SOURCE_API,
    SOURCE_UI,
    ChangeMarker,
    WhyExplanation,
    validate_marker_at,
)
from tracer.services.why import events, gate, lanes
from tracer.services.why.collectors import agent
from tracer.views import why as why_views

pytestmark = pytest.mark.django_db

MARKERS = "/tracer/why/markers/"
EXPLANATIONS = "/tracer/why/explanations/"
EVENTS = "/tracer/why/events/"
CHANGE_POINTS = "/tracer/why/change-points/"
PASSWORD = "testpassword123"
WRITE_REFUSED = "Write access denied to this workspace"
WORKSPACE_REFUSED = "Access denied to this workspace"
# The code of the refusal a member below Admin with no workspace seat gets.
NO_SEAT_REFUSED = NO_WORKSPACE_ACCESS_CODE
EDITOR = {
    "org_role": OrganizationRoles.MEMBER,
    "org_level": Level.MEMBER,
    "ws_role": OrganizationRoles.WORKSPACE_MEMBER,
    "ws_level": Level.WORKSPACE_MEMBER,
}
VIEWER = {
    "org_role": OrganizationRoles.MEMBER_VIEW_ONLY,
    "org_level": Level.VIEWER,
    "ws_role": OrganizationRoles.WORKSPACE_VIEWER,
    "ws_level": Level.WORKSPACE_VIEWER,
}


# ─── Fixtures and helpers ────────────────────────────────────────────────────
@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


@pytest.fixture
def explainer_on(settings):
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture
def started(monkeypatch):
    """Explanation workflow starts, without Temporal."""
    calls: list[str] = []

    def start(explanation_id):
        calls.append(explanation_id)
        return why_client.workflow_id_for(explanation_id)

    monkeypatch.setattr(why_client, "start_why_explanation", start)
    return calls


def _recent(hours=1):
    """A whole second ``hours`` ago, inside the accepted range."""
    return (timezone.now() - timedelta(hours=hours)).replace(microsecond=0)


def _release(project, at, name="v1.2.0", **extra):
    return {"project_id": str(project.id), "name": name, "at": at.isoformat(), **extra}


def _marker(project, name="v1.2.0", at=None, **fields):
    return ChangeMarker.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        name=name,
        at=at or _recent(),
        source=fields.pop("source", SOURCE_UI),
        **fields,
    )


def _member(organization, workspace, *, org_role, org_level, ws_role, ws_level):
    """A person in the organization, a member of ``workspace`` when given."""
    person = User.objects.create_user(
        email=f"marker-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Marker tester",
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=person,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return person


class _Client(APIClient):
    """Starts each request from an empty workspace scope, as the app's
    workspace context middleware does (the test settings leave it out), so an
    API key of another organization is looked up as it is in the app."""

    def request(self, **kwargs):
        clear_workspace_context()
        try:
            return super().request(**kwargs)
        finally:
            clear_workspace_context()


def _session(person, organization, workspace):
    """A client signed in as ``person``, as the app signs in."""
    client = _Client()
    login = client.post(
        "/accounts/token/",
        {"email": person.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _key(organization, key_type="system", user=None, workspace=None):
    key = OrgApiKey.no_workspace_objects.create(
        name="Release markers key",
        organization=organization,
        type=key_type,
        user=user,
        enabled=True,
        api_key=uuid.uuid4().hex,
        secret_key=uuid.uuid4().hex,
    )
    # Set exactly, whatever workspace context the test runs in.
    OrgApiKey.no_workspace_objects.filter(id=key.id).update(workspace=workspace)
    key.refresh_from_db()
    return key


def _key_client(key, workspace=None):
    client = _Client()
    headers = {"HTTP_X_API_KEY": key.api_key, "HTTP_X_SECRET_KEY": key.secret_key}
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _other_workspace(organization, user, name="Other"):
    return Workspace.objects.create(
        name=name, organization=organization, created_by=user
    )


def _project_in(organization, workspace, name="Elsewhere"):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _other_organization(name="Other org"):
    """An organization with an owner its system key acts as, and a project."""
    org = Organization.objects.create(name=name)
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Other owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=owner,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name=name, organization=org, is_default=True, is_active=True, created_by=owner
    )
    return org, _project_in(org, workspace, name)


def _rows(project):
    return ChangeMarker.no_workspace_objects.filter(project=project)


# ─── The model ───────────────────────────────────────────────────────────────
def test_a_live_marker_is_unique_and_can_be_recorded_again_once_deleted(
    observe_project,
):
    at = _recent()
    first = _marker(observe_project, at=at)
    with pytest.raises(IntegrityError), transaction.atomic():
        _marker(observe_project, at=at)
    # Another time is another marker.
    _marker(observe_project, at=at + timedelta(seconds=1))

    first.delete()
    assert not _rows(observe_project).filter(id=first.id).exists()
    again = _marker(observe_project, at=at)
    assert again.id != first.id
    same = ChangeMarker.all_objects.filter(project=observe_project, at=at)
    assert sorted(row.deleted for row in same) == [False, True]


def test_a_marker_needs_a_printable_trimmed_name_and_small_text_metadata(
    observe_project,
):
    def check(**fields):
        values = {
            "project": observe_project,
            "organization_id": observe_project.organization_id,
            "workspace_id": observe_project.workspace_id,
            "kind": RELEASE,
            "name": "v1.2.0",
            "at": _recent(),
            "source": SOURCE_API,
            "metadata": {"commit": "abc123", "environment": "production"},
            **fields,
        }
        ChangeMarker(**values).full_clean()

    check()
    check(name="Release 2026.12 · candidate", metadata={})
    for name in ("", "  ", " v1", "v1 ", "v1\nv2", "tab\there", "x" * 129):
        with pytest.raises(ValidationError) as refused:
            check(name=name)
        assert "name" in refused.value.message_dict, repr(name)
    for metadata in (
        ["commit"],
        {"commit": 123},
        {"commit": None},
        {f"key{n}": "v" for n in range(11)},
        {"notes": "x" * 2100},
        {"commit": "a\u0000b"},
        {"com\u0000mit": "abc"},
        {"commit": "a\ud800b"},
        {"com\ud800mit": "abc"},
    ):
        with pytest.raises(ValidationError) as refused:
            check(metadata=metadata)
        assert "metadata" in refused.value.message_dict, metadata


def test_a_marker_time_is_at_most_five_minutes_ahead_and_thirty_days_back():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    for fine in (
        now,
        now + timedelta(minutes=5),
        now - timedelta(days=30),
        now - timedelta(days=29),
    ):
        validate_marker_at(fine, now=now)
    for refused in (
        now + timedelta(minutes=5, seconds=1),
        now - timedelta(days=30, seconds=1),
    ):
        with pytest.raises(ValidationError):
            validate_marker_at(refused, now=now)


# ─── The API ─────────────────────────────────────────────────────────────────
def test_a_signed_in_editor_records_lists_and_removes_markers(
    organization, workspace, observe_project, licensed, explainer_on
):
    editor = _member(organization, workspace, **EDITOR)
    client = _session(editor, organization, workspace)
    at = _recent()
    body = _release(observe_project, at, metadata={"commit": "abc123"})

    created = client.post(MARKERS, body, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    marker_id = created.json()["result"]["id"]
    row = ChangeMarker.no_workspace_objects.get(id=marker_id)
    assert (row.kind, row.name, row.at, row.source) == (RELEASE, "v1.2.0", at, "ui")
    assert row.created_by_id == editor.id and row.api_key_id is None
    assert row.organization_id == observe_project.organization_id
    assert row.workspace_id == observe_project.workspace_id
    assert row.metadata == {"commit": "abc123"}

    # A retry, its name padded, is the same marker.
    retry = client.post(MARKERS, {**body, "name": "  v1.2.0 "}, format="json")
    assert retry.status_code == status.HTTP_200_OK, retry.content
    assert retry.json()["result"]["id"] == marker_id
    assert _rows(observe_project).count() == 1

    listed = client.get(MARKERS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    shown = listed.json()["result"]["markers"]
    assert [m["id"] for m in shown] == [marker_id]
    assert (shown[0]["name"], shown[0]["source"]) == ("v1.2.0", "ui")

    removed = client.delete(f"{MARKERS}{marker_id}/")
    assert removed.status_code == status.HTTP_200_OK, removed.content
    assert ChangeMarker.all_objects.get(id=marker_id).deleted
    listed = client.get(MARKERS, {"project_id": str(observe_project.id)})
    assert listed.json()["result"]["markers"] == []
    gone = client.delete(f"{MARKERS}{marker_id}/")
    assert gone.status_code == status.HTTP_404_NOT_FOUND

    # Recorded again after removal, as a new marker.
    again = client.post(MARKERS, body, format="json")
    assert again.status_code == status.HTTP_201_CREATED, again.content
    assert again.json()["result"]["id"] != marker_id


def test_a_viewer_reads_markers_but_cannot_record_or_remove_one(
    organization, workspace, observe_project, licensed, explainer_on
):
    person = _member(organization, workspace, **VIEWER)
    viewer = _session(person, organization, workspace)
    kept = _marker(observe_project)

    refused = viewer.post(MARKERS, _release(observe_project, _recent()), format="json")
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert WRITE_REFUSED in str(refused.data)
    refused = viewer.delete(f"{MARKERS}{kept.id}/")
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert WRITE_REFUSED in str(refused.data)
    assert [row.id for row in _rows(observe_project)] == [kept.id]

    listed = viewer.get(MARKERS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert [m["id"] for m in listed.json()["result"]["markers"]] == [str(kept.id)]


def test_a_system_key_records_a_release_with_no_person_on_it(
    organization, observe_project, licensed, explainer_on
):
    key = _key(organization)
    client = _key_client(key)
    body = _release(observe_project, _recent())

    created = client.post(MARKERS, body, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    row = ChangeMarker.no_workspace_objects.get(id=created.json()["result"]["id"])
    assert row.created_by_id is None
    assert row.api_key_id == key.id
    assert row.source == SOURCE_API
    assert created.json()["result"]["source"] == SOURCE_API

    retry = client.post(MARKERS, body, format="json")
    assert retry.status_code == status.HTTP_200_OK, retry.content
    assert retry.json()["result"]["id"] == str(row.id)


def test_a_system_key_reaches_a_workspace_its_user_can_access(
    organization, user, licensed, explainer_on
):
    other = _other_workspace(organization, user)
    project = _project_in(organization, other)
    key = _key(organization)
    body = _release(project, _recent())

    created = _key_client(key, other).post(MARKERS, body, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    assert _rows(project).count() == 1


def test_a_key_naming_a_workspace_its_user_cannot_access_is_refused(
    organization, workspace, user, licensed, explainer_on
):
    other = _other_workspace(organization, user)
    project = _project_in(organization, other)
    member = _member(organization, workspace, **EDITOR)
    client = _key_client(_key(organization, "user", user=member), other)

    refused = client.post(MARKERS, _release(project, _recent()), format="json")
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert WORKSPACE_REFUSED in str(refused.data)
    assert not _rows(project).exists()


def test_a_key_whose_user_has_no_workspace_seat_is_refused(
    organization, user, licensed, explainer_on
):
    """A key whose user, a Member, has no workspace seat gets no workspace to
    fall back to: naming a workspace the user cannot access is refused, and
    naming none is refused as a member with no seat. Neither reaches the
    project."""
    other = _other_workspace(organization, user)
    project = _project_in(organization, other)
    member = _member(organization, None, **EDITOR)
    key = _key(organization, "user", user=member)

    named = _key_client(key, other).post(
        MARKERS, _release(project, _recent()), format="json"
    )
    assert named.status_code == status.HTTP_403_FORBIDDEN, named.content
    assert WORKSPACE_REFUSED in str(named.data)
    unnamed = _key_client(key).post(
        MARKERS, _release(project, _recent()), format="json"
    )
    assert unnamed.status_code == status.HTTP_403_FORBIDDEN, unnamed.content
    assert unnamed.json()["code"] == NO_SEAT_REFUSED, unnamed.content
    assert not _rows(project).exists()


def test_a_workspace_bound_key_does_not_reach_another_workspaces_project(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    """The key's workspace wins over the workspace header: naming the other
    workspace, which the key's user can reach, does not reach its project."""
    other = _other_workspace(organization, user)
    project = _project_in(organization, other)
    key = _key(organization, "user", user=user, workspace=workspace)
    client = _key_client(key, other)

    response = client.post(MARKERS, _release(project, _recent()), format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert not _rows(project).exists()
    mine = client.post(MARKERS, _release(observe_project, _recent()), format="json")
    assert mine.status_code == status.HTTP_201_CREATED, mine.content
    row = ChangeMarker.no_workspace_objects.get(id=mine.json()["result"]["id"])
    assert row.created_by_id is None
    assert row.api_key_id == key.id
    assert row.source == SOURCE_API


def test_only_system_and_user_keys_record(
    organization, user, observe_project, licensed, explainer_on
):
    client = _key_client(_key(organization, "mcp", user=user))

    refused = client.post(MARKERS, _release(observe_project, _recent()), format="json")
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert not _rows(observe_project).exists()


def test_a_viewers_user_key_cannot_record(
    organization, workspace, observe_project, licensed, explainer_on
):
    viewer = _member(organization, workspace, **VIEWER)
    client = _key_client(_key(organization, "user", user=viewer))

    refused = client.post(MARKERS, _release(observe_project, _recent()), format="json")
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert WRITE_REFUSED in str(refused.data)
    assert not _rows(observe_project).exists()


def test_another_organizations_key_and_an_unknown_project_get_404(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    other_org, theirs = _other_organization()
    their_key = _key_client(_key(other_org))
    body = _release(observe_project, _recent())
    response = their_key.post(MARKERS, body, format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    # Their own project is theirs to record on.
    own = their_key.post(MARKERS, _release(theirs, _recent()), format="json")
    assert own.status_code == status.HTTP_201_CREATED, own.content

    client = _session(user, organization, workspace)
    unknown = {**_release(observe_project, _recent()), "project_id": str(uuid.uuid4())}
    assert client.post(MARKERS, unknown, format="json").status_code == 404
    elsewhere = client.post(MARKERS, _release(theirs, _recent()), format="json")
    assert elsewhere.status_code == status.HTTP_404_NOT_FOUND
    assert not _rows(observe_project).exists()


def test_keys_can_record_but_not_list_or_remove_markers(
    organization, observe_project, licensed, explainer_on
):
    kept = _marker(observe_project)
    client = _key_client(_key(organization))

    listed = client.get(MARKERS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_403_FORBIDDEN
    removed = client.delete(f"{MARKERS}{kept.id}/")
    assert removed.status_code == status.HTTP_403_FORBIDDEN
    assert _rows(observe_project).filter(id=kept.id).exists()


def test_markers_are_refused_without_insights(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    kept = _marker(observe_project)
    licensed.clear()
    for response in (
        client.post(MARKERS, _release(observe_project, _recent()), format="json"),
        client.get(MARKERS, {"project_id": str(observe_project.id)}),
        client.delete(f"{MARKERS}{kept.id}/"),
    ):
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error"]["detail"]["feature"] == "insights"
    assert [row.id for row in _rows(observe_project)] == [kept.id]


def test_a_project_records_at_most_sixty_markers_an_hour(
    organization, workspace, user, observe_project, licensed, explainer_on, monkeypatch
):
    """The limit is per project; a repeat of a recorded marker is not a new
    one, so it is still answered once the limit is reached."""
    assert why_views.MARKERS_PER_HOUR == 60
    monkeypatch.setattr(why_views, "MARKERS_PER_HOUR", 2)
    client = _session(user, organization, workspace)
    at = _recent()
    for name in ("v1", "v2"):
        response = client.post(
            MARKERS, _release(observe_project, at, name=name), format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content

    refused = client.post(
        MARKERS, _release(observe_project, at, name="v3"), format="json"
    )
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    repeat = client.post(
        MARKERS, _release(observe_project, at, name="v1"), format="json"
    )
    assert repeat.status_code == status.HTTP_200_OK, repeat.content
    assert _rows(observe_project).count() == 2

    other = _project_in(organization, workspace, "Another project")
    response = client.post(MARKERS, _release(other, at, name="v3"), format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.content


def test_a_marker_needs_a_time_in_range_a_name_and_text_metadata(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    now = timezone.now()
    body = _release(observe_project, _recent())
    for bad in (
        {**body, "at": (now + timedelta(minutes=10)).isoformat()},
        {**body, "at": (now - timedelta(days=31)).isoformat()},
        {**body, "at": "yesterday"},
        {key: value for key, value in body.items() if key != "at"},
        {**body, "name": "   "},
        {**body, "name": "v1\nv2"},
        {**body, "name": "x" * 129},
        {**body, "metadata": {"build": 42}},
        {**body, "metadata": {f"key{n}": "v" for n in range(11)}},
        {**body, "metadata": {"notes": "x" * 2100}},
        {**body, "metadata": {"commit": "a\u0000b"}},
        {**body, "metadata": {"com\u0000mit": "abc"}},
        {**body, "metadata": {"commit": "a\ud800b"}},
        {**body, "metadata": {"com\ud800mit": "abc"}},
        {**body, "project_id": "not-a-uuid"},
    ):
        # json.dumps escapes lone surrogates (\ud800) as ASCII, as a real client
        # would send them; the test client's own encoder cannot encode them.
        response = client.post(
            MARKERS, json.dumps(bad), content_type="application/json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, bad
    assert not _rows(observe_project).exists()
    # A name too long says its limit once.
    response = client.post(MARKERS, {**body, "name": "x" * 129}, format="json")
    message = response.json()["message"]
    assert message.count("128") == 1, message
    assert "Must be at most 128 characters." in message


def test_the_list_shows_a_projects_hundred_newest_live_markers(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    now = timezone.now()
    ChangeMarker.no_workspace_objects.bulk_create(
        ChangeMarker(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            name=f"v{n}",
            at=now - timedelta(minutes=n + 1),
            source=SOURCE_API,
        )
        for n in range(101)
    )
    _marker(observe_project, name="removed", at=now).delete()
    _marker(_project_in(organization, workspace, "Another project"), at=now)

    client = _session(user, organization, workspace)
    listed = client.get(MARKERS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    names = [m["name"] for m in listed.json()["result"]["markers"]]
    assert names == [f"v{n}" for n in range(100)]


def test_a_window_is_applied_before_the_hundred_newest(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    now = timezone.now().replace(microsecond=0)
    ChangeMarker.no_workspace_objects.bulk_create(
        ChangeMarker(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            name=f"v{n}",
            at=now - timedelta(minutes=n + 1),
            source=SOURCE_API,
        )
        for n in range(100)
    )
    old = now - timedelta(days=20)
    _marker(observe_project, name="old", at=old)
    _marker(observe_project, name="older", at=old - timedelta(days=1))

    client = _session(user, organization, workspace)

    def names(query):
        listed = client.get(MARKERS, query)
        assert listed.status_code == status.HTTP_200_OK, listed.content
        return [m["name"] for m in listed.json()["result"]["markers"]]

    project_id = str(observe_project.id)
    # The 100 newest crowd it out of the list with no window.
    assert "old" not in names({"project_id": project_id})
    window = {
        "project_id": project_id,
        "start": (old - timedelta(hours=1)).isoformat(),
        "end": (old + timedelta(hours=1)).isoformat(),
    }
    assert names(window) == ["old"]
    # The start is kept, the end left out.
    assert names({**window, "start": old.isoformat()}) == ["old"]
    assert names({**window, "end": old.isoformat()}) == []


def test_a_window_that_ends_before_it_starts_is_refused(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    at = timezone.now().isoformat()
    for end in (at, (timezone.now() - timedelta(hours=1)).isoformat()):
        listed = client.get(
            MARKERS,
            {"project_id": str(observe_project.id), "start": at, "end": end},
        )
        assert listed.status_code == status.HTTP_400_BAD_REQUEST, end


def test_without_recent_the_list_keeps_markers_of_any_age_and_time(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    now = timezone.now()
    _marker(observe_project, name="next", at=now + timedelta(minutes=4))
    _marker(observe_project, name="old", at=now - timedelta(days=31))

    client = _session(user, organization, workspace)
    for query in ({}, {"recent": "false"}):
        listed = client.get(MARKERS, {"project_id": str(observe_project.id), **query})
        assert listed.status_code == status.HTTP_200_OK, listed.content
        names = [m["name"] for m in listed.json()["result"]["markers"]]
        assert names == ["next", "old"]


def test_a_bad_recent_value_is_refused(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    _marker(observe_project)
    client = _session(user, organization, workspace)
    for bad in ("maybe", "2"):
        listed = client.get(
            MARKERS, {"project_id": str(observe_project.id), "recent": bad}
        )
        assert listed.status_code == status.HTTP_400_BAD_REQUEST, bad


def test_recent_lists_a_projects_ten_newest_live_markers_of_the_last_30_days(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    assert why_views.MAX_RECENT_MARKERS == 10
    now = timezone.now()
    ChangeMarker.no_workspace_objects.bulk_create(
        ChangeMarker(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            name=f"v{n}",
            at=now - timedelta(days=n + 1),
            source=SOURCE_API,
        )
        for n in range(12)
    )
    _marker(observe_project, name="removed", at=now - timedelta(minutes=1)).delete()
    # Timed after now, and older than 30 days: neither is listed.
    _marker(observe_project, name="next", at=now + timedelta(minutes=4))
    _marker(observe_project, name="old", at=now - timedelta(days=31))
    _marker(_project_in(organization, workspace, "Another project"), at=now)

    client = _session(user, organization, workspace)
    recent = {"project_id": str(observe_project.id), "recent": "1"}
    listed = client.get(MARKERS, recent)
    assert listed.status_code == status.HTTP_200_OK, listed.content
    names = [m["name"] for m in listed.json()["result"]["markers"]]
    assert names == [f"v{n}" for n in range(10)]

    # Older releases fill the list once there are fewer than 10 newer ones.
    for row in _rows(observe_project).filter(name__in=[f"v{n}" for n in range(5)]):
        row.delete()
    listed = client.get(MARKERS, recent)
    names = [m["name"] for m in listed.json()["result"]["markers"]]
    assert names == [f"v{n}" for n in range(5, 12)]


def test_a_marker_outside_the_callers_scope_is_not_removed(
    organization, workspace, user, licensed, explainer_on
):
    _, theirs = _other_organization()
    hidden = _project_in(organization, _other_workspace(organization, user))
    member = _member(organization, workspace, **EDITOR)
    client = _session(member, organization, workspace)
    for project in (theirs, hidden):
        kept = _marker(project)
        response = client.delete(f"{MARKERS}{kept.id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND, project.name
        assert _rows(project).filter(id=kept.id).exists()
        listed = client.get(MARKERS, {"project_id": str(project.id)})
        assert listed.status_code == status.HTTP_404_NOT_FOUND, project.name
    assert client.delete(f"{MARKERS}{uuid.uuid4()}/").status_code == 404


# ─── The explainer switch ────────────────────────────────────────────────────
OFF = ("self_hosted_off", "hosted_not_in_group", "hosted_posthog_off", "hosted_raises")
ON = ("self_hosted_on", "hosted_in_group")


def _switch(mode, settings, monkeypatch, organization):
    """Sets the deployment up for ``mode``; returns the flags asked of PostHog."""
    asked: list = []
    hosted = mode.startswith("hosted")
    settings.CLOUD_DEPLOYMENT = "DEV" if hosted else ""
    # A hosted deployment ignores the setting, so it is on where it must not
    # matter.
    settings.WHY_EXPLAINER = mode in (
        "self_hosted_on",
        "hosted_not_in_group",
        "hosted_posthog_off",
        "hosted_raises",
    )
    if mode in ("hosted_in_group", "hosted_not_in_group"):

        def flag(name, distinct_id, groups=None):
            asked.append((name, groups))
            wanted = {"organization": str(organization.id)}
            return mode == "hosted_in_group" and groups == wanted

        monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    elif mode == "self_hosted_off":
        # The flag is on, so the 404 shows a self-hosted install never asks.
        monkeypatch.setattr(
            posthog_tracker, "is_feature_enabled", lambda *_, **__: True
        )
    elif mode == "hosted_posthog_off":
        monkeypatch.setattr(posthog_tracker, "client", None)
    elif mode == "hosted_raises":
        # The test process can be self-hosted with analytics disabled.
        # Exercise the hosted tracker branch against the fake client below.
        monkeypatch.setattr(
            "tfc.deployment_telemetry.config.is_self_hosted_deployment", lambda: False
        )

        def unreachable(*args, **kwargs):
            asked.append(("raised", None))
            raise RuntimeError("flag service unreachable")

        monkeypatch.setattr(
            posthog_tracker, "client", SimpleNamespace(feature_enabled=unreachable)
        )
    return asked


def _question(project):
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    return {
        "project_id": str(project.id),
        "metric": {"type": "system_metric", "id": "error_rate"},
        "start": (end - timedelta(days=7)).isoformat(),
        "end": end.isoformat(),
    }


@pytest.mark.parametrize("mode", OFF)
def test_every_why_write_answers_404_while_the_explainer_is_off(
    mode,
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    started,
    settings,
    monkeypatch,
):
    client = _session(user, organization, workspace)
    kept = _marker(observe_project)
    asked = _switch(mode, settings, monkeypatch, organization)

    for response in (
        client.post(MARKERS, _release(observe_project, _recent()), format="json"),
        client.get(MARKERS, {"project_id": str(observe_project.id)}),
        client.delete(f"{MARKERS}{kept.id}/"),
        client.post(EXPLANATIONS, _question(observe_project), format="json"),
        # Refused before the body is read.
        client.post(MARKERS, {"name": ""}, format="json"),
    ):
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert [row.id for row in _rows(observe_project)] == [kept.id]
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []
    if mode == "hosted_not_in_group":
        group = {"organization": str(organization.id)}
        assert asked and all(entry == ("whyExplainer", group) for entry in asked)
    if mode == "hosted_raises":
        # The setting is on, so only a failed flag check can explain the 404.
        assert asked and all(entry == ("raised", None) for entry in asked)

    # The reads that write nothing stay open.
    monkeypatch.setattr(events, "clickhouse_rows", lambda *_: [])
    start = (timezone.now() - timedelta(days=1)).replace(microsecond=0)
    window = {
        "project_id": str(observe_project.id),
        "start": start.isoformat(),
        "end": (start + timedelta(days=1)).isoformat(),
    }
    read = client.get(EVENTS, window)
    assert read.status_code == status.HTTP_200_OK, read.content
    points = client.post(CHANGE_POINTS, {"points": []}, format="json")
    assert points.status_code != status.HTTP_404_NOT_FOUND, points.content


@pytest.mark.parametrize("mode", ON)
def test_why_writes_go_through_once_the_explainer_is_on(
    mode,
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    started,
    settings,
    monkeypatch,
):
    client = _session(user, organization, workspace)
    _switch(mode, settings, monkeypatch, organization)

    created = client.post(MARKERS, _release(observe_project, _recent()), format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    marker_id = created.json()["result"]["id"]
    listed = client.get(MARKERS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    removed = client.delete(f"{MARKERS}{marker_id}/")
    assert removed.status_code == status.HTTP_200_OK, removed.content
    asked = client.post(EXPLANATIONS, _question(observe_project), format="json")
    assert asked.status_code == status.HTTP_200_OK, asked.content
    assert len(started) == 1


def test_the_switch_is_off_without_an_organization(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True
    assert not gate.enabled_for(None)


def test_a_failing_flag_lookup_reads_as_off_and_logs_its_traceback(
    settings, monkeypatch, organization
):
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.WHY_EXPLAINER = True

    def broken(*args, **kwargs):
        raise RuntimeError("flag service unreachable")

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", broken)
    with capture_logs() as logged:
        assert not gate.enabled_for(organization)
    [failed] = [row for row in logged if row["event"] == "why_flag_unavailable"]
    assert failed["log_level"] == "error"
    assert failed["exc_info"]
    assert failed["organization_id"] == str(organization.pk)


# ─── The Agent lane ──────────────────────────────────────────────────────────
def _window():
    """A day of whole hours ending after now, as events.collect reads."""
    end = timezone.now().replace(minute=0, second=0, microsecond=0)
    end += timedelta(hours=1)
    return end - timedelta(days=1), end


def test_the_agent_lane_is_not_connected_without_markers(observe_project):
    start, end = _window()
    assert agent.collect(observe_project, start, end, None) == ("", [])
    # A removed marker does not connect it either.
    _marker(observe_project, at=start + timedelta(hours=1)).delete()
    assert agent.collect(observe_project, start, end, None) == ("", [])


def test_an_old_marker_connects_the_lane_with_no_event(observe_project):
    start, end = _window()
    _marker(observe_project, at=start - timedelta(days=40))
    assert agent.collect(observe_project, start, end, None) == (agent.FROM_MARKERS, [])


def test_only_markers_inside_the_window_are_events(
    organization, workspace, observe_project
):
    start, end = _window()
    _marker(observe_project, name="before", at=start - timedelta(seconds=1))
    later = _marker(observe_project, name="v2", at=start + timedelta(hours=5))
    first = _marker(
        observe_project,
        name="v1",
        at=start,
        metadata={"url": "https://ci.example.com/v1", "commit": "abc123"},
    )
    _marker(observe_project, name="at-end", at=end)
    _marker(observe_project, name="removed", at=start + timedelta(hours=2)).delete()
    other = _project_in(organization, workspace, "Another project")
    _marker(other, name="theirs", at=start + timedelta(hours=1))

    origin, found = agent.collect(observe_project, start, end, None)
    assert origin == agent.FROM_MARKERS
    assert [event["ref"] for event in found] == [str(first.id), str(later.id)]
    event = found[0]
    assert event == {
        "id": f"agent:v1:{str(first.id)[:8]}:{start:%Y%m%dT%H%M}",
        "kind": "agent",
        "at": start,
        "label": "v1",
        "ramp": None,
        "origin": agent.FROM_MARKERS,
        "ref": str(first.id),
        "diff": None,
        # What CI sent with the marker, for the release's notes and link.
        "metadata": {"url": "https://ci.example.com/v1", "commit": "abc123"},
        # Marked by hand ("ui"); one CI sent reads "api", the page's "sent
        # from CI".
        "sent": SOURCE_UI,
    }
    # A marker sent with nothing more carries no notes.
    assert found[1]["metadata"] == {}
    sent = _marker(
        observe_project, name="v3", at=start + timedelta(hours=6), source=SOURCE_API
    )
    found = agent.collect(observe_project, start, end, None)[1]
    assert next(e for e in found if e["ref"] == str(sent.id))["sent"] == SOURCE_API

    result = events.collect(observe_project, start, end, run=lambda *_: [])
    states = {row["source"]: row for row in result["sources"]}
    assert states["agent"]["state"] == lanes.CONNECTED
    assert states["agent"]["origin"] == agent.FROM_MARKERS
    assert [event["label"] for event in result["events"]] == ["v1", "v2", "v3"]


def test_too_many_markers_in_the_window_make_the_lane_unavailable(
    observe_project, monkeypatch
):
    monkeypatch.setattr(lanes, "MAX_NEW_KEYS", 2)
    start, end = _window()
    for hour in range(2):
        _marker(observe_project, name=f"v{hour}", at=start + timedelta(hours=hour))
    assert len(agent.collect(observe_project, start, end, None)[1]) == 2

    _marker(observe_project, name="v2", at=start + timedelta(hours=2))
    with pytest.raises(lanes.TooManyKeys):
        agent.collect(observe_project, start, end, None)
    result = events.collect(observe_project, start, end, run=lambda *_: [])
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["agent"] == lanes.UNAVAILABLE
    assert result["events"] == []


def test_an_agent_only_read_over_the_limit_answers_with_the_lane_unavailable(
    organization, workspace, user, observe_project, licensed, monkeypatch
):
    """No ClickHouse lane ran, so the agent lane's limit is not a 503."""
    monkeypatch.setattr(lanes, "MAX_NEW_KEYS", 1)
    start, end = _window()
    for hour in range(2):
        _marker(observe_project, name=f"v{hour}", at=start + timedelta(hours=hour))
    client = _session(user, organization, workspace)

    read = client.get(
        EVENTS,
        {
            "project_id": str(observe_project.id),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "kinds": "agent",
        },
    )
    assert read.status_code == status.HTTP_200_OK, read.content
    result = read.json()["result"]
    assert result["sources"] == [
        {"source": "agent", "state": lanes.UNAVAILABLE, "origin": ""}
    ]
    assert result["events"] == []


def test_same_name_markers_in_one_minute_are_separate_events(observe_project):
    start, end = _window()
    at = start + timedelta(hours=3)
    one = _marker(observe_project, name="v3", at=at)
    two = _marker(observe_project, name="v3", at=at + timedelta(seconds=10))
    found = agent.collect(observe_project, start, end, None)[1]
    assert [event["ref"] for event in found] == [str(one.id), str(two.id)]
    assert len({event["id"] for event in found}) == 2
