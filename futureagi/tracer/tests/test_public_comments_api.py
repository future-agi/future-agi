"""Endpoint tests for the public comments API.

``GET /tracer/public/v1/projects/<project_id>/comments/`` lists the comments
left in one project over a required half-open ``[from, to)`` window on their
creation time, oldest first and then by id, with a signed cursor; deleted
comments are left out. ``POST`` on the same route adds a comment to one trace,
span or session of the project through the same create path as the Observe UI
(mention checks and mention mail included) and writes one audit entry.

Comments live in Postgres. Whether a target is live in a project is read from
ClickHouse; these tests stand that check in with a set of live
``(project, target_type, target_id)`` triples, so an id that is live only in
another project is not live here.
"""

import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core.cache.backends.locmem import LocMemCache
from django.db import DatabaseError
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tracer.models.observation_span import ObservationSpan
from tracer.models.observe_comment import ObserveComment
from tracer.models.trace import Trace
from tracer.services import trace_delete
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.tests.test_public_api_viewer_write import _mint, _person
from tracer.tests.test_public_query_api import _client_for, _new_key, _project
from tracer.views.observe_comment import ObserveCommentCreateThrottle

BASE = "/tracer/public/v1/projects"
NOW = datetime.now(UTC).replace(microsecond=0)
FROM = NOW - timedelta(hours=3)
TO = NOW
INSIDE = NOW - timedelta(hours=2)
AUDIT_ACTION = "observe.comment_created"
TARGET_FIELDS = {"trace": "trace_id", "span": "span_id", "session": "session_id"}

pytestmark = pytest.mark.django_db


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _url(project):
    return f"{BASE}/{project.id}/comments/"


def _window(**params):
    return {"from": _iso(FROM), "to": _iso(TO), **params}


def _get(client, project, **params):
    return client.get(_url(project), params)


def _post(client, project, body):
    return client.post(_url(project), body, format="json")


def _ok(response, code=status.HTTP_200_OK):
    assert response.status_code == code, response.content
    return response.json()


def _ids(body):
    return [row["id"] for row in body["data"]]


def _target_id(target_type):
    """A made-up id of the given kind: spans carry hex ids, the rest UUIDs."""
    if target_type == "span":
        return uuid.uuid4().hex[:16]
    return str(uuid.uuid4())


def _comment(
    project,
    author,
    target_type="trace",
    target_id=None,
    *,
    at=INSIDE,
    body="Looks off",
    deleted=False,
):
    """One comment row as the Observe UI leaves it, placed at ``at``."""
    comment = ObserveComment.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        target_type=target_type,
        target_id=target_id or _target_id(target_type),
        author=author,
        body=body,
        deleted=deleted,
    )
    # created_at is set on insert: place the comment in time afterwards.
    ObserveComment._base_manager.filter(pk=comment.pk).update(created_at=at)
    return str(comment.id)


def _other_org_project(name):
    """A project in a second organization, with its owner."""
    other_org = Organization.objects.create(name=f"{name} Org")
    other_user = User.objects.create_user(
        email=f"pc-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"{name} Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    return _project(other_org, other_workspace, name), other_user


@contextmanager
def capture_mention_email():
    """Run after-commit callbacks inline and capture the mention email."""
    with (
        patch("model_hub.views.annotation_queues.transaction.on_commit") as on_commit,
        patch("model_hub.views.annotation_queues.email_helper") as email_helper,
    ):
        on_commit.side_effect = lambda callback: callback()
        yield email_helper


def _audits():
    return AuditLog.objects.filter(action=AUDIT_ACTION)


@pytest.fixture
def key_client(organization, user):
    key, secret = _new_key(organization, user, name="Public Comments Key")
    client = _client_for(APIClient, key, secret)
    client.key_row = key
    return client


@pytest.fixture
def project(organization, workspace):
    return _project(organization, workspace, "Public Comments")


@pytest.fixture(autouse=True)
def live_targets(monkeypatch):
    """Targets live in ClickHouse, as ``(project_id, target_type, target_id)``."""
    live = set()

    def exists(project, target_type, target_id):
        return (str(project.id), target_type, str(target_id)) in live

    monkeypatch.setattr("tracer.views.observe_comment._target_exists", exists)
    return live


def _live(live_targets, project, target_type, target_id=None):
    target_id = target_id or _target_id(target_type)
    live_targets.add((str(project.id), target_type, target_id))
    return target_id


# ---------------------------------------------------------------------------
# what is listed
# ---------------------------------------------------------------------------


def test_lists_only_this_projects_live_comments_in_window(
    key_client, organization, workspace, user, project
):
    trace_id, span_id, session_id = (
        _target_id("trace"),
        _target_id("span"),
        _target_id("session"),
    )
    on_trace = _comment(project, user, "trace", trace_id, body="trace note")
    on_span = _comment(project, user, "span", span_id, at=INSIDE + timedelta(minutes=1))
    on_session = _comment(
        project, user, "session", session_id, at=INSIDE + timedelta(minutes=2)
    )
    # Another project of the same organization, and one of another organization.
    sibling = _project(organization, workspace, "Public Comments Sibling")
    _comment(sibling, user)
    foreign, foreign_owner = _other_org_project("Foreign Comments")
    _comment(foreign, foreign_owner)
    # Deleted, before `from`, and exactly at `to`.
    _comment(project, user, deleted=True)
    _comment(project, user, at=FROM - timedelta(seconds=1))
    _comment(project, user, at=TO)

    body = _ok(_get(key_client, project, **_window()))

    assert _ids(body) == [on_trace, on_span, on_session]
    assert body["has_more"] is False
    assert body["next_cursor"] is None
    first = body["data"][0]
    assert first["target_type"] == "trace"
    assert first["trace_id"] == trace_id
    assert first["span_id"] is None
    assert first["session_id"] is None
    assert first["body"] == "trace note"
    assert first["author"]["id"] == str(user.id)
    assert first["mentioned_users"] == []
    created = datetime.fromisoformat(first["created_at"].replace("Z", "+00:00"))
    assert created == INSIDE
    assert body["data"][1]["span_id"] == span_id
    assert body["data"][2]["session_id"] == session_id


@pytest.mark.parametrize("target_type", sorted(TARGET_FIELDS))
def test_filter_by_one_target(key_client, user, project, target_type):
    target_id = _target_id(target_type)
    later = INSIDE + timedelta(minutes=3)
    wanted = [
        _comment(project, user, target_type, target_id),
        _comment(project, user, target_type, target_id, at=later),
    ]
    _comment(project, user, target_type, at=INSIDE + timedelta(minutes=1))
    other_type = next(kind for kind in TARGET_FIELDS if kind != target_type)
    _comment(project, user, other_type, target_id, at=INSIDE + timedelta(minutes=2))
    field = TARGET_FIELDS[target_type]
    window = _window()

    body = _ok(_get(key_client, project, **window, **{field: target_id}))

    assert _ids(body) == wanted
    assert {row[field] for row in body["data"]} == {target_id}
    # The target filter is part of the query a cursor is bound to.
    first = _ok(_get(key_client, project, **window, limit=1, **{field: target_id}))
    assert first["next_cursor"]
    other = _get(
        key_client,
        project,
        **window,
        limit=1,
        cursor=first["next_cursor"],
        **{field: _target_id(target_type)},
    )
    assert other.status_code == status.HTTP_400_BAD_REQUEST, other.content
    assert other.json()["code"] == "cursor_mismatch"


def test_more_than_one_target_filter_400(key_client, project):
    response = _get(
        key_client,
        project,
        **_window(trace_id=_target_id("trace"), span_id=_target_id("span")),
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["status"] is False


# ---------------------------------------------------------------------------
# paging
# ---------------------------------------------------------------------------


def test_limit_bounds_and_cursor_pages_without_overlap(key_client, user, project):
    created = [
        _comment(project, user, at=INSIDE + timedelta(seconds=n)) for n in range(5)
    ]
    # Two comments at the same instant are still ordered, by id.
    tie = INSIDE + timedelta(seconds=10)
    created += sorted(_comment(project, user, at=tie) for _ in range(2))

    ids, cursor, pages = [], None, 0
    while True:
        params = _window(limit=2, **({"cursor": cursor} if cursor else {}))
        body = _ok(_get(key_client, project, **params))
        assert len(body["data"]) <= 2
        assert body["has_more"] == (body["next_cursor"] is not None)
        ids += _ids(body)
        pages += 1
        cursor = body["next_cursor"]
        if not cursor:
            break
        assert pages < 10, "pagination did not terminate"

    assert ids == created
    assert len(set(ids)) == len(ids)
    assert pages == 4
    for limit in (0, 101):
        response = _get(key_client, project, **_window(limit=limit))
        assert response.status_code == status.HTTP_400_BAD_REQUEST, limit
    assert _ids(_ok(_get(key_client, project, **_window(limit=100)))) == created


def test_garbage_cursor_400_invalid_cursor(key_client, user, project):
    _comment(project, user)

    response = _get(key_client, project, **_window(cursor="not-a-cursor"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "invalid_cursor"


def test_cursor_from_another_project_refused(
    key_client, organization, workspace, user, project
):
    sibling = _project(organization, workspace, "Public Comments Cursor Sibling")
    for n in range(3):
        _comment(sibling, user, at=INSIDE + timedelta(seconds=n))
    _comment(project, user)
    page = _ok(_get(key_client, sibling, **_window(limit=2)))
    assert page["next_cursor"]

    # Same window, filters and page size: only the project differs.
    response = _get(key_client, project, **_window(limit=2, cursor=page["next_cursor"]))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "cursor_mismatch"


# ---------------------------------------------------------------------------
# query validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"from": _iso(FROM)},
        {"to": _iso(TO)},
        {"from": _iso(TO), "to": _iso(FROM)},
        {"from": _iso(TO), "to": _iso(TO)},
        {"from": _iso(TO - timedelta(days=91)), "to": _iso(TO)},
        {"from": "yesterday", "to": _iso(TO)},
    ],
    ids=["none", "no-to", "no-from", "reversed", "empty", "over-90-days", "bad-date"],
)
def test_missing_or_oversized_window_400(key_client, project, params):
    response = _get(key_client, project, **params)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["status"] is False


def test_ninety_day_window_allowed(key_client, user, project):
    comment_id = _comment(project, user)
    params = {"from": _iso(TO - timedelta(days=90)), "to": _iso(TO)}

    assert _ids(_ok(_get(key_client, project, **params))) == [comment_id]


def test_unknown_query_field_400(key_client, project):
    response = _get(key_client, project, **_window(target_id="x"))
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["status"] is False


# ---------------------------------------------------------------------------
# creating a comment
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target_type", sorted(TARGET_FIELDS))
def test_post_adds_comment_to_a_live_target(
    key_client, live_targets, user, project, target_type
):
    target_id = _live(live_targets, project, target_type)
    field = TARGET_FIELDS[target_type]

    body = _ok(
        _post(key_client, project, {field: target_id, "body": "  Why so slow?"}),
        status.HTTP_201_CREATED,
    )

    row = body["data"]
    stored = ObserveComment.no_workspace_objects.get(pk=row["id"])
    assert stored.project_id == project.id
    assert stored.organization_id == project.organization_id
    assert stored.workspace_id == project.workspace_id
    assert stored.author_id == user.id
    assert (stored.target_type, stored.target_id) == (target_type, target_id)
    # Markdown bodies keep their leading indentation.
    assert stored.body == "  Why so slow?"
    assert row["target_type"] == target_type
    assert row[field] == target_id
    assert row["author"]["id"] == str(user.id)
    # The new comment is listed by the read; it was made just now.
    now = datetime.now(UTC)
    window = {"from": _iso(now - timedelta(hours=1)), "to": _iso(now + timedelta(1))}
    listed = _ok(_get(key_client, project, **window))
    assert _ids(listed) == [row["id"]]


def test_post_mentions_mail_and_audit(
    key_client, live_targets, organization, workspace, user, project
):
    teammate = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)
    trace_id = _live(live_targets, project, "trace")
    text = "Can you look at this? secret-body-text"

    with capture_mention_email() as email_helper:
        response = _post(
            key_client,
            project,
            {
                "trace_id": trace_id,
                "body": text,
                "mentioned_user_ids": [str(teammate.id)],
            },
        )

    row = _ok(response, status.HTTP_201_CREATED)["data"]
    assert [u["id"] for u in row["mentioned_users"]] == [str(teammate.id)]
    email_helper.assert_called_once()
    *_, recipients = email_helper.call_args.args
    assert recipients == [teammate.email]

    audits = list(_audits())
    assert len(audits) == 1
    audit = audits[0]
    assert audit.organization_id == organization.id
    assert audit.actor_id == user.id
    assert str(audit.target_id) == row["id"]
    assert audit.metadata == {
        "source": "public_api",
        "project_id": str(project.id),
        "workspace_id": str(workspace.id),
        "api_key_id": str(key_client.key_row.pk),
        "comment_id": row["id"],
        "target_type": "trace",
        "target_id": trace_id,
        "mentioned_user_ids": [str(teammate.id)],
    }
    # Ids only: the comment text never reaches the audit entry.
    assert "secret-body-text" not in json.dumps(audit.metadata)
    assert "secret-body-text" not in json.dumps(audit.changes)


def test_post_mention_outside_the_workspace_400(
    key_client, live_targets, organization, user, project
):
    _, outsider = _other_org_project("Mention Outsider")
    trace_id = _live(live_targets, project, "trace")

    with capture_mention_email() as email_helper:
        response = _post(
            key_client,
            project,
            {
                "trace_id": trace_id,
                "body": "hello",
                "mentioned_user_ids": [str(outsider.id)],
            },
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=project).exists()
    assert not _audits().exists()


@pytest.mark.parametrize("target_type", sorted(TARGET_FIELDS))
def test_post_target_live_only_in_another_project_404(
    key_client, live_targets, organization, workspace, user, project, target_type
):
    sibling = _project(organization, workspace, "Public Comments Target Sibling")
    target_id = _live(live_targets, sibling, target_type)
    teammate = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)
    field = TARGET_FIELDS[target_type]

    with capture_mention_email() as email_helper:
        response = _post(
            key_client,
            project,
            {
                field: target_id,
                "body": "hello",
                "mentioned_user_ids": [str(teammate.id)],
            },
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert response.json()["code"] == "not_found"
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.exists()
    assert not _audits().exists()
    # The same target in its own project is accepted.
    accepted = _post(key_client, sibling, {field: target_id, "body": "hello"})
    assert accepted.status_code == status.HTTP_201_CREATED, accepted.content


@pytest.mark.parametrize(
    "body",
    [
        {"body": "no target"},
        {"trace_id": "T", "span_id": "S", "body": "two targets"},
        {"trace_id": "T"},
        {"trace_id": "T", "body": "   "},
        {"trace_id": "T", "body": "x" * 10001},
        {"trace_id": "not-a-uuid", "body": "bad trace id"},
        {"session_id": "not-a-uuid", "body": "bad session id"},
        {"trace_id": "T", "body": "hi", "mentioned_user_ids": ["nope"]},
        {"trace_id": "T", "body": "hi", "target_type": "trace"},
        {"trace_id": "T", "body": "hi", "project_id": "P"},
    ],
    ids=[
        "no-target",
        "two-targets",
        "no-body",
        "blank-body",
        "body-too-long",
        "bad-trace-id",
        "bad-session-id",
        "bad-mention-id",
        "unknown-field",
        "unknown-project-field",
    ],
)
def test_post_invalid_body_400(key_client, live_targets, project, body):
    trace_id = _live(live_targets, project, "trace")
    swap = {"T": trace_id, "S": _target_id("span"), "P": str(project.id)}
    body = {
        name: swap.get(value, value) if isinstance(value, str) else value
        for name, value in body.items()
    }

    response = _post(key_client, project, body)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["status"] is False
    assert not ObserveComment._base_manager.exists()
    assert not _audits().exists()


def test_post_too_many_mentions_400(key_client, live_targets, project):
    trace_id = _live(live_targets, project, "trace")
    mentions = [str(uuid.uuid4()) for _ in range(51)]

    response = _post(
        key_client,
        project,
        {"trace_id": trace_id, "body": "hi", "mentioned_user_ids": mentions},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert not ObserveComment._base_manager.exists()


# ---------------------------------------------------------------------------
# access
# ---------------------------------------------------------------------------


def test_cross_org_and_hidden_project_404_before_validation(
    key_client, live_targets, organization, user, project
):
    # The caller's own project answers, so the 404s below are about scope.
    trace_id = _live(live_targets, project, "trace")
    assert _get(key_client, project, **_window()).status_code == status.HTTP_200_OK
    created = _post(key_client, project, {"trace_id": trace_id, "body": "mine"})
    assert created.status_code == status.HTTP_201_CREATED, created.content

    foreign, foreign_owner = _other_org_project("Foreign Comments Scope")
    _comment(foreign, foreign_owner)
    _live(live_targets, foreign, "trace", trace_id)
    hidden_workspace = Workspace.no_workspace_objects.create(
        name="Hidden Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden = _project(organization, hidden_workspace, "Hidden Comments")
    _live(live_targets, hidden, "trace", trace_id)
    missing = type("Missing", (), {"id": uuid.uuid4()})

    for target in (foreign, hidden, missing):
        # Not found comes first: a valid query, no window at all, or an
        # unknown field all answer 404, so the query never reveals the project.
        for params in (_window(), {}, _window(target_id="x")):
            response = _get(key_client, target, **params)
            assert response.status_code == status.HTTP_404_NOT_FOUND, (
                target,
                params,
                response.content,
            )
            assert response.json()["code"] == "not_found"
        for body in (
            {"trace_id": trace_id, "body": "theirs"},
            {},
            {"trace_id": trace_id, "body": "theirs", "nope": 1},
        ):
            response = _post(key_client, target, body)
            assert response.status_code == status.HTTP_404_NOT_FOUND, (
                target,
                body,
                response.content,
            )
            assert response.json()["code"] == "not_found"

    assert ObserveComment._base_manager.filter(project=foreign).count() == 1
    assert not ObserveComment._base_manager.filter(project=hidden).exists()
    assert _audits().count() == 1


def test_read_scoped_key_reads_and_cannot_post(
    api_client, live_targets, organization, user, project
):
    key, secret = _new_key(organization, user, name="Read-only comments key")
    OrgApiKey._base_manager.filter(pk=key.pk).update(scope="observe:read")
    client = _client_for(type(api_client), key, secret)
    comment_id = _comment(project, user)
    trace_id = _live(live_targets, project, "trace")

    assert _ids(_ok(_get(client, project, **_window()))) == [comment_id]

    response = _post(client, project, {"trace_id": trace_id, "body": "nope"})
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert ObserveComment._base_manager.filter(project=project).count() == 1
    assert not _audits().exists()


def test_viewer_key_reads_and_cannot_post(
    live_targets, organization, workspace, user, project
):
    viewer = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)
    key = _mint(viewer, organization, workspace)
    comment_id = _comment(project, user)
    trace_id = _live(live_targets, project, "trace")

    assert _ids(_ok(_get(key.client, project, **_window()))) == [comment_id]

    response = _post(key.client, project, {"trace_id": trace_id, "body": "nope"})
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert ObserveComment._base_manager.filter(project=project).count() == 1
    assert not _audits().exists()


def test_member_key_posts(live_targets, organization, workspace, project):
    member = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)
    key = _mint(member, organization, workspace)
    trace_id = _live(live_targets, project, "trace")

    response = _post(key.client, project, {"trace_id": trace_id, "body": "ok"})

    row = _ok(response, status.HTTP_201_CREATED)["data"]
    assert row["author"]["id"] == str(member.id)


# ---------------------------------------------------------------------------
# what an item never carries
# ---------------------------------------------------------------------------


def _keys(value):
    """Every dict key anywhere inside ``value``."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def test_items_carry_no_email_addresses(
    key_client, live_targets, organization, workspace, user, project
):
    teammate = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)
    trace_id = _live(live_targets, project, "trace")

    with capture_mention_email():
        response = _post(
            key_client,
            project,
            {
                "trace_id": trace_id,
                "body": "Over to you",
                "mentioned_user_ids": [str(teammate.id)],
            },
        )
    created = _ok(response, status.HTTP_201_CREATED)["data"]
    now = datetime.now(UTC)
    window = {"from": _iso(now - timedelta(hours=1)), "to": _iso(now + timedelta(1))}
    listed = _ok(_get(key_client, project, **window))["data"]

    assert [row["id"] for row in listed] == [created["id"]]
    for row in (created, listed[0]):
        assert "email" not in set(_keys(row)), row
        assert row["author"] == {"id": str(user.id), "name": user.name}
        assert row["mentioned_users"] == [
            {"id": str(teammate.id), "name": teammate.name}
        ]
        assert user.email not in json.dumps(row)
        assert teammate.email not in json.dumps(row)


def test_mention_of_same_org_person_outside_the_workspace_400(
    key_client, live_targets, organization, user, project
):
    elsewhere = Workspace.no_workspace_objects.create(
        name="Elsewhere",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    # A Member of the organization who belongs to another workspace only.
    outsider = _person(organization, elsewhere, Level.MEMBER, Level.WORKSPACE_MEMBER)
    trace_id = _live(live_targets, project, "trace")

    with capture_mention_email() as email_helper:
        response = _post(
            key_client,
            project,
            {
                "trace_id": trace_id,
                "body": "hello",
                "mentioned_user_ids": [str(outsider.id)],
            },
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "invalid_mention"
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=project).exists()
    assert not _audits().exists()


def test_write_failure_has_its_own_message(
    key_client, live_targets, project, monkeypatch
):
    trace_id = _live(live_targets, project, "trace")

    def fail(**kwargs):
        raise DatabaseError("connection lost")

    monkeypatch.setattr("tracer.views.public_query.create_observe_comment", fail)

    response = _post(key_client, project, {"trace_id": trace_id, "body": "hi"})

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    body = response.json()
    assert body["code"] == "server_error"
    assert "The comment could not be saved. Please retry." in json.dumps(body)
    assert "Observe data could not be loaded." not in json.dumps(body)
    assert "connection lost" not in json.dumps(body)


# ---------------------------------------------------------------------------
# budgets
# ---------------------------------------------------------------------------


@pytest.fixture
def comment_budget():
    """A fresh per-person comment budget; set ``rate`` on the throttle."""
    cache = LocMemCache(f"public-comment-throttle-{uuid.uuid4().hex}", {})
    with patch.object(ObserveCommentCreateThrottle, "cache", cache):
        yield ObserveCommentCreateThrottle


def _post_once(client, project, live_targets):
    trace_id = _live(live_targets, project, "trace")
    return _post(client, project, {"trace_id": trace_id, "body": "budget"})


def test_post_spends_the_per_person_comment_budget_and_get_does_not(
    key_client, live_targets, project, comment_budget
):
    with patch.object(comment_budget, "rate", "2/min"):
        for _ in range(2):
            created = _post_once(key_client, project, live_targets)
            assert created.status_code == status.HTTP_201_CREATED, created.content
        refused = _post_once(key_client, project, live_targets)
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        for _ in range(3):
            listed = _get(key_client, project, **_window())
            assert listed.status_code == status.HTTP_200_OK, listed.content

    assert ObserveComment._base_manager.filter(project=project).count() == 2


def test_post_spends_the_public_key_budget(
    key_client, live_targets, project, comment_budget, settings
):
    settings.TRACER_PUBLIC_QUERY_KEY_THROTTLE_RATE = "2/min"

    for _ in range(2):
        created = _post_once(key_client, project, live_targets)
        assert created.status_code == status.HTTP_201_CREATED, created.content
    refused = _post_once(key_client, project, live_targets)

    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    # Reads share the key's budget.
    listed = _get(key_client, project, **_window())
    assert listed.status_code == status.HTTP_429_TOO_MANY_REQUESTS


def test_post_does_not_spend_the_trace_delete_budget(
    key_client, live_targets, project, comment_budget, settings
):
    settings.TRACER_PUBLIC_TRACE_DELETE_KEY_THROTTLE_RATE = "1/min"
    settings.TRACER_PUBLIC_TRACE_DELETE_ORG_THROTTLE_RATE = "1/min"

    for _ in range(3):
        created = _post_once(key_client, project, live_targets)
        assert created.status_code == status.HTTP_201_CREATED, created.content


def test_refused_comment_is_not_charged_to_the_key_budget(
    key_client, live_targets, project, comment_budget, settings
):
    settings.TRACER_PUBLIC_QUERY_KEY_THROTTLE_RATE = "4/min"

    with patch.object(comment_budget, "rate", "1/min"):
        first = _post_once(key_client, project, live_targets)
        assert first.status_code == status.HTTP_201_CREATED, first.content
        # Refused by the comment budget, which is asked first: the key's
        # budget is not charged for it.
        second = _post_once(key_client, project, live_targets)
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    # One of the key's four requests is spent: three reads pass, the fourth
    # is refused.
    for _ in range(3):
        listed = _get(key_client, project, **_window())
        assert listed.status_code == status.HTTP_200_OK, listed.content
    refused = _get(key_client, project, **_window())
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS


# ---------------------------------------------------------------------------
# comments follow their trace when it is erased
# ---------------------------------------------------------------------------


def _pg_trace(project):
    """A Postgres trace with one span; returns ``(trace_id, span_id)``."""
    trace = Trace.no_workspace_objects.create(project=project, name="erased?")
    span = ObservationSpan.no_workspace_objects.create(
        id=uuid.uuid4().hex,
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timezone.now() - timedelta(minutes=10),
    )
    return str(trace.id), str(span.id)


def _live_comment_ids(project):
    rows = ObserveComment._base_manager.filter(project=project, deleted=False)
    return {str(comment_id) for comment_id in rows.values_list("id", flat=True)}


def test_erased_trace_takes_its_comments_and_its_spans_comments(
    key_client, organization, workspace, user, project
):
    erased_trace, erased_span = _pg_trace(project)
    kept_trace, kept_span = _pg_trace(project)
    sibling = _project(organization, workspace, "Public Comments Erase Sibling")
    on_erased = [
        _comment(project, user, "trace", erased_trace),
        _comment(project, user, "span", erased_span),
    ]
    kept = [
        _comment(project, user, "trace", kept_trace),
        _comment(project, user, "span", kept_span),
        # Sessions are not retired with a trace: the session may hold others.
        _comment(project, user, "session", _target_id("session")),
    ]
    # The same trace id in another project is not that project's trace.
    elsewhere = _comment(sibling, user, "trace", erased_trace)

    response = key_client.post(
        f"{BASE}/{project.id}/traces/delete",
        {"trace_ids": [erased_trace]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["deleted"] == [erased_trace]
    listed = _ok(_get(key_client, project, **_window()))
    assert sorted(_ids(listed)) == sorted(kept)
    retired = ObserveComment._base_manager.filter(pk__in=on_erased)
    assert all(c.deleted and c.deleted_at is not None for c in retired)
    assert _live_comment_ids(sibling) == {elsewhere}


def _stub_collector(monkeypatch, trace_id, span_id):
    """``trace_id`` is a collector trace (ClickHouse only) with one span,
    ``span_id``: its live count and its tombstones are stood in for. The
    cascade after the tombstones runs for real."""
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(
        collector_tombstones,
        "live_span_counts",
        lambda project_id, ids, **_options: {t: 1 for t in ids if t == trace_id},
    )

    def tombstone(project, ch_ids, expected, cap, collect=None):
        collect.setdefault(trace_id, set()).add(span_id)
        return True

    monkeypatch.setattr(trace_delete, "_tombstone_ch_traces", tombstone)


def test_erased_collector_trace_takes_its_comments(
    organization, workspace, user, project, monkeypatch
):
    """A collector trace (ClickHouse only, no Postgres row): its comments and
    its spans' comments go once its tombstones are written."""
    erased_trace, erased_span = _target_id("trace"), _target_id("span")
    on_erased = [
        _comment(project, user, "trace", erased_trace),
        _comment(project, user, "span", erased_span),
    ]
    kept = {
        _comment(project, user, "trace", _target_id("trace")),
        # Made after the deletion: a trace sent again keeps its new comments.
        _comment(project, user, "trace", erased_trace, at=NOW + timedelta(days=1)),
    }
    # The same trace and span ids in another project belong to that project.
    sibling = _project(organization, workspace, "Public Comments Collector Sibling")
    elsewhere = {
        _comment(sibling, user, "trace", erased_trace),
        _comment(sibling, user, "span", erased_span),
    }
    _stub_collector(monkeypatch, erased_trace, erased_span)

    deleted, failed = trace_delete.delete_traces(
        project, [erased_trace], actor=user, source="public_api"
    )

    assert (deleted, failed) == ([erased_trace], [])
    assert _live_comment_ids(project) == kept
    assert _live_comment_ids(sibling) == elsewhere
    retired = ObserveComment._base_manager.filter(pk__in=on_erased)
    assert all(c.deleted and c.deleted_at is not None for c in retired)


def test_collector_comment_retirement_failure_is_retried(
    user, project, monkeypatch, django_capture_on_commit_callbacks
):
    from tracer.tasks import trace_delete_cascade

    erased_trace, erased_span = _target_id("trace"), _target_id("span")
    on_erased = {
        _comment(project, user, "trace", erased_trace),
        _comment(project, user, "span", erased_span),
    }
    _stub_collector(monkeypatch, erased_trace, erased_span)
    real = trace_delete._retire_comments
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DatabaseError("lock timeout")
        return real(*args, **kwargs)

    queued = []
    monkeypatch.setattr(trace_delete, "_retire_comments", flaky)
    monkeypatch.setattr(
        trace_delete_cascade.retire_ch_only_dependents_task,
        "delay",
        lambda *args, **kwargs: queued.append((args, kwargs)),
    )

    with django_capture_on_commit_callbacks(execute=True):
        deleted, failed = trace_delete.delete_traces(
            project, [erased_trace], actor=user, source="public_api"
        )

    assert (deleted, failed) == ([erased_trace], [])
    # The failed cascade, comments included, is queued for a retry.
    assert _live_comment_ids(project) == on_erased
    [(args, kwargs)] = queued
    assert args == (str(project.id), [erased_trace])

    # the activity body; the wrapper would close the test's connection
    trace_delete_cascade.retire_ch_only_dependents_task._original_func(*args, **kwargs)

    assert _live_comment_ids(project) == set()


# ---------------------------------------------------------------------------
# trace ids in other spellings, and the Observe UI's delete
# ---------------------------------------------------------------------------


def test_erase_retires_comments_on_other_spellings_of_the_trace_id(
    key_client, organization, workspace, user, project
):
    erased_trace, _span = _pg_trace(project)
    spellings = [erased_trace.upper(), uuid.UUID(erased_trace).hex]
    on_erased = [_comment(project, user, "trace", form) for form in spellings]
    # Another project's comment on the same spelling stays.
    sibling = _project(organization, workspace, "Public Comments Spelling Sibling")
    elsewhere = _comment(sibling, user, "trace", erased_trace.upper())

    response = key_client.post(
        f"{BASE}/{project.id}/traces/delete",
        {"trace_ids": [erased_trace]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _live_comment_ids(project) == set()
    retired = ObserveComment._base_manager.filter(pk__in=on_erased)
    assert len(retired) == 2
    assert all(c.deleted for c in retired)
    assert _live_comment_ids(sibling) == {elsewhere}


@pytest.mark.parametrize(
    "target_type,spell",
    [
        ("trace", str.upper),
        ("trace", lambda value: uuid.UUID(value).hex),
        ("session", str.upper),
    ],
    ids=["trace-upper", "trace-hex", "session-upper"],
)
def test_ui_post_stores_uuid_targets_canonically(
    auth_client, live_targets, project, target_type, spell
):
    canonical = _target_id(target_type)
    sent = spell(canonical)
    # Live in either spelling, so only the stored form is under test.
    _live(live_targets, project, target_type, canonical)
    _live(live_targets, project, target_type, sent)

    response = auth_client.post(
        "/tracer/observe-comments/",
        {
            "project_id": str(project.id),
            "target_type": target_type,
            "target_id": sent,
            "body": "spelled differently",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    stored = ObserveComment._base_manager.get(project=project)
    assert stored.target_id == canonical


def test_observe_ui_trace_delete_retires_comments(
    auth_client, organization, workspace, user, project
):
    erased_trace, erased_span = _pg_trace(project)
    kept_trace, _kept_span = _pg_trace(project)
    on_erased = [
        _comment(project, user, "trace", erased_trace),
        _comment(project, user, "span", erased_span),
    ]
    kept = _comment(project, user, "trace", kept_trace)
    sibling = _project(organization, workspace, "Public Comments UI Delete Sibling")
    elsewhere = _comment(sibling, user, "trace", erased_trace)

    response = auth_client.delete(f"/tracer/trace/{erased_trace}/")

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
    assert _live_comment_ids(project) == {kept}
    retired = ObserveComment._base_manager.filter(pk__in=on_erased)
    assert all(c.deleted and c.deleted_at is not None for c in retired)
    assert _live_comment_ids(sibling) == {elsewhere}
