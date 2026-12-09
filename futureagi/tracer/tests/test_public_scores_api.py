# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Endpoint tests for the public scores read API.

``GET /tracer/public/v1/projects/<project_id>/scores/`` lists the scores of
every source (human, api, end_user, auto, imported) given in one project over a
required half-open ``[from, to)`` window, oldest first, with a signed cursor.
Machine evaluation results (eval runs and eval logs) are not scores and live in
other routes; scores on archived labels are left out.

Scores are read from Postgres, the store every Score write lands in first; a
score whose ``tracer_project_id`` is NULL never belongs to a project.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db.migrations.loader import MigrationLoader
from django.db.models import Q
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tfc.constants.levels import Level
from tracer.models.trace import Trace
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
NOW = datetime.now(UTC).replace(microsecond=0)
FROM = NOW - timedelta(hours=3)
TO = NOW
INSIDE = NOW - timedelta(hours=2)

LABEL_SETTINGS = {
    AnnotationTypeChoices.THUMBS_UP_DOWN.value: {},
    AnnotationTypeChoices.STAR.value: {"no_of_stars": 5},
    AnnotationTypeChoices.NUMERIC.value: {
        "min": 0,
        "max": 10,
        "step_size": 0.5,
        "display_type": "slider",
    },
    AnnotationTypeChoices.TEXT.value: {
        "placeholder": "Why?",
        "max_length": 500,
        "min_length": 1,
    },
    AnnotationTypeChoices.CATEGORICAL.value: {
        "rule_prompt": "",
        "multi_choice": True,
        "options": [{"label": "Good"}, {"label": "Short"}, {"label": "Bad"}],
        "auto_annotate": False,
        "strategy": None,
    },
}


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _url(project):
    return f"{BASE}/{project.id}/scores/"


def _window(**params):
    return {"from": _iso(FROM), "to": _iso(TO), **params}


def _get(client, project, **params):
    return client.get(_url(project), params)


def _ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _ids(body):
    return [row["id"] for row in body["data"]]


def _label(project, kind="thumbs_up_down", name=None):
    return AnnotationsLabels.objects.create(
        name=name or f"label-{uuid.uuid4().hex[:8]}",
        type=kind,
        settings=LABEL_SETTINGS[kind],
        organization=project.organization,
        workspace=project.workspace,
        project=project,
    )


def _score(
    project,
    label,
    value,
    *,
    at=INSIDE,
    source="human",
    trace_id=None,
    span_id=None,
    session_id=None,
    tracer_project="project",
    deleted=False,
    notes=None,
):
    """One Score row as the annotation and feedback writes leave it."""
    if session_id is not None:
        source_fk = {"source_type": "trace_session", "trace_session_id": session_id}
    elif span_id is not None:
        source_fk = {"source_type": "observation_span", "observation_span_id": span_id}
    else:
        source_fk = {"source_type": "trace", "trace_id": trace_id or uuid.uuid4()}
    score = Score.no_workspace_objects.create(
        label=label,
        value=value,
        score_source=source,
        notes=notes,
        organization=project.organization,
        workspace=project.workspace,
        tracer_project_id=(
            project.id if tracer_project == "project" else tracer_project
        ),
        deleted=deleted,
        **source_fk,
    )
    # created_at is auto_now_add: place the score in time afterwards.
    Score._base_manager.filter(pk=score.pk).update(created_at=at)
    return str(score.id)


def _other_org_project(name):
    """A project in a second organization, with its own owner and workspace."""
    other_org = Organization.objects.create(name=f"{name} Org")
    other_user = User.objects.create_user(
        email=f"ps-{uuid.uuid4().hex[:8]}@futureagi.com",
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
    return _project(other_org, other_workspace, name)


@pytest.fixture
def project(db, organization, workspace):
    return _project(organization, workspace, "Public Scores")


# Tenancy holds in both modes; updated_at also reads deleted rows, so its
# cases put deleted rows on the wrong side of each boundary too.
WINDOW_MODES = ("created_at", "updated_at")


# ---------------------------------------------------------------------------
# what is listed
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_lists_only_this_projects_scores_in_window(
    key_client, organization, workspace, project
):
    label = _label(project, name="helpfulness")
    trace_id = uuid.uuid4()
    first = _score(
        project,
        label,
        {"value": "up"},
        at=INSIDE,
        trace_id=trace_id,
        notes="spot on",
    )
    second = _score(project, label, {"value": "down"}, at=INSIDE + timedelta(minutes=1))
    # Another project of the same organization, with its own label.
    sibling = _project(organization, workspace, "Public Scores Sibling")
    _score(sibling, _label(sibling), {"value": "up"})
    # Outside the half-open window: before `from`, and exactly at `to`.
    _score(project, label, {"value": "up"}, at=FROM - timedelta(seconds=1))
    _score(project, label, {"value": "up"}, at=TO)

    body = _ok(_get(key_client, project, **_window()))

    assert _ids(body) == [first, second]
    assert body["has_more"] is False
    assert body["next_cursor"] is None
    row = body["data"][0]
    assert row == {
        "id": first,
        "name": "helpfulness",
        "label_id": str(label.id),
        "data_type": "thumbs_up_down",
        "value": True,
        "source": "human",
        "trace_id": str(trace_id),
        "span_id": None,
        "session_id": None,
        "comment": "spot on",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted": False,
    }
    assert datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")) == INSIDE


@pytest.mark.django_db
def test_filter_by_name_and_source_end_user(key_client, project):
    helpfulness = _label(project, name="helpfulness")
    quality = _label(project, kind="star", name="quality")
    _score(project, helpfulness, {"value": "up"}, source="human")
    wanted = _score(
        project,
        helpfulness,
        {"value": "down"},
        source="end_user",
        at=INSIDE + timedelta(minutes=1),
    )
    other_label = _score(
        project,
        quality,
        {"rating": 4},
        source="end_user",
        at=INSIDE + timedelta(minutes=2),
    )

    both = _ok(
        _get(key_client, project, **_window(name="helpfulness", source="end_user"))
    )
    assert _ids(both) == [wanted]
    end_user = _ok(_get(key_client, project, **_window(source="end_user")))
    assert _ids(end_user) == [wanted, other_label]
    assert _get(key_client, project, **_window(source="robot")).status_code == 400


@pytest.mark.django_db
def test_filter_by_trace_and_session(key_client, project):
    label = _label(project)
    trace_id, session_id = uuid.uuid4(), uuid.uuid4()
    on_trace = _score(project, label, {"value": "up"}, trace_id=trace_id)
    on_session = _score(
        project,
        label,
        {"value": "up"},
        session_id=session_id,
        at=INSIDE + timedelta(minutes=1),
    )
    on_span = _score(
        project,
        label,
        {"value": "down"},
        span_id=uuid.uuid4().hex[:16],
        at=INSIDE + timedelta(minutes=2),
    )

    by_trace = _ok(_get(key_client, project, **_window(trace_id=str(trace_id))))
    assert _ids(by_trace) == [on_trace]
    by_session = _ok(_get(key_client, project, **_window(session_id=str(session_id))))
    assert _ids(by_session) == [on_session]
    assert by_session["data"][0]["session_id"] == str(session_id)
    everything = _ok(_get(key_client, project, **_window()))
    span_row = next(row for row in everything["data"] if row["id"] == on_span)
    assert span_row["span_id"] and span_row["trace_id"] is None


@pytest.mark.django_db
def test_deleted_scores_absent(key_client, project):
    label = _label(project)
    live = _score(project, label, {"value": "up"})
    _score(project, label, {"value": "down"}, deleted=True)

    assert _ids(_ok(_get(key_client, project, **_window()))) == [live]


@pytest.mark.django_db
@pytest.mark.parametrize("window_on", WINDOW_MODES)
def test_null_project_scores_absent(key_client, project, window_on):
    label = _label(project)
    live = _score(project, label, {"value": "up"})
    orphans = [
        _score(project, label, {"value": "down"}, tracer_project=None),
        _score(project, _label(project), {"value": "up"}, tracer_project=None),
    ]
    _touch([live, *orphans], INSIDE)
    _touch(orphans[1:], INSIDE, deleted=True)

    body = _ok(_get(key_client, project, **_window(window_on=window_on)))

    assert _ids(body) == [live]


@pytest.mark.django_db
def test_value_normalized_per_label_type(key_client, project):
    cases = [
        ("thumbs_up_down", {"value": "up"}, True),
        ("thumbs_up_down", {"value": "down"}, False),
        ("numeric", {"value": 7.5}, 7.5),
        ("star", {"rating": 4}, 4),
        ("categorical", {"selected": ["Good", "Short"]}, ["Good", "Short"]),
        ("text", {"text": "Too long"}, "Too long"),
    ]
    expected = {}
    for index, (kind, stored, value) in enumerate(cases):
        score_id = _score(
            project,
            _label(project, kind=kind),
            stored,
            at=INSIDE + timedelta(seconds=index),
        )
        expected[score_id] = (kind, value)

    body = _ok(_get(key_client, project, **_window()))

    got = {row["id"]: (row["data_type"], row["value"]) for row in body["data"]}
    assert got == expected
    for row in body["data"]:
        if row["data_type"] == "thumbs_up_down":
            assert isinstance(row["value"], bool)


@pytest.mark.django_db
@pytest.mark.parametrize("window_on", WINDOW_MODES)
def test_other_org_score_naming_this_project_absent(key_client, project, window_on):
    live = _score(project, _label(project), {"value": "up"})
    # Rows filed in another organization that still name this project's id,
    # one of them deleted.
    foreign = _other_org_project("Foreign Scores Writer")
    foreign_label = _label(foreign)
    theirs = [
        _score(foreign, foreign_label, {"value": "down"}, tracer_project=project.id),
        _score(foreign, foreign_label, {"value": "up"}, tracer_project=project.id),
    ]
    _touch([live, *theirs], INSIDE)
    _touch(theirs[1:], INSIDE, deleted=True)

    body = _ok(_get(key_client, project, **_window(window_on=window_on)))

    assert _ids(body) == [live]


@pytest.mark.django_db
@pytest.mark.parametrize("window_on", WINDOW_MODES)
def test_sibling_project_score_on_same_trace_absent(
    key_client,
    organization,
    workspace,
    project,
    window_on,
):
    trace_id = uuid.uuid4()
    mine = _score(project, _label(project), {"value": "up"}, trace_id=trace_id)
    sibling = _project(organization, workspace, "Public Scores Same Trace")
    # A sibling project's scores on the same trace, one of them deleted.
    theirs = [
        _score(
            sibling,
            _label(sibling),
            {"value": "down"},
            trace_id=trace_id,
            at=INSIDE + timedelta(minutes=1),
        ),
        _score(
            sibling,
            _label(sibling),
            {"value": "up"},
            trace_id=trace_id,
            at=INSIDE + timedelta(minutes=2),
        ),
    ]
    _touch([mine, *theirs], INSIDE)
    _touch(theirs[1:], INSIDE, deleted=True)

    body = _ok(
        _get(
            key_client,
            project,
            **_window(trace_id=str(trace_id), window_on=window_on),
        )
    )
    everything = _ok(_get(key_client, project, **_window(window_on=window_on)))

    assert _ids(body) == [mine]
    assert _ids(everything) == [mine]


@pytest.mark.django_db
@pytest.mark.parametrize("window_on", WINDOW_MODES)
def test_denied_workspace_scope_lists_nothing(project, window_on):
    from types import SimpleNamespace

    from tfc.middleware.workspace_context import set_workspace_context
    from tracer.services.public_query.scores import list_scores

    label = _label(project)
    live = _score(project, label, {"value": "up"})
    gone = _score(project, label, {"value": "down"}, at=INSIDE + timedelta(minutes=1))
    _touch([live, gone], INSIDE)
    _touch([gone], INSIDE, deleted=True)
    request = SimpleNamespace(user=None, auth=None, workspace=None)

    def listed():
        page = list_scores(
            request,
            project,
            start_time=FROM,
            end_time=TO,
            window_on=window_on,
        )
        return [row["id"] for row in page.data]

    # Without a request scope (a background read) the rows are there ...
    expected = [live, gone] if window_on == "updated_at" else [live]
    assert sorted(listed()) == sorted(expected)
    # ... and an authenticated request with no workspace landing reads none.
    set_workspace_context(workspace=None, require_workspace=True)
    try:
        assert listed() == []
    finally:
        set_workspace_context(workspace=None, require_workspace=False)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind,stored",
    [
        ("thumbs_up_down", {"value": "maybe"}),
        ("thumbs_up_down", {}),
        ("thumbs_up_down", "maybe"),
        ("star", {"rating": "abc"}),
        ("star", {"rating": "1e999"}),
        ("star", "1e999"),
        ("star", "abc"),
        ("numeric", {"note": "n/a"}),
        ("categorical", 7),
    ],
    ids=[
        "thumbs-maybe",
        "thumbs-missing-key",
        "thumbs-bare-maybe",
        "star-not-a-number",
        "star-overflow",
        "star-bare-overflow",
        "star-bare-not-a-number",
        "numeric-missing-key",
        "categorical-bare-number",
    ],
)
def test_malformed_stored_value_reads_as_null(key_client, project, kind, stored):
    score_id = _score(project, _label(project, kind=kind), stored)

    body = _ok(_get(key_client, project, **_window()))

    assert [(row["id"], row["value"]) for row in body["data"]] == [(score_id, None)]


@pytest.mark.django_db
def test_scores_on_archived_labels_absent(key_client, project):
    live = _score(project, _label(project, name="kept"), {"value": "up"})
    archived = _label(project, name="archived")
    _score(project, archived, {"value": "down"}, at=INSIDE + timedelta(minutes=1))
    AnnotationsLabels.all_objects.filter(pk=archived.pk).update(deleted=True)

    assert _ids(_ok(_get(key_client, project, **_window()))) == [live]
    by_name = _ok(_get(key_client, project, **_window(name="archived")))
    assert _ids(by_name) == []


@pytest.mark.django_db
def test_filter_by_span(key_client, project):
    helpfulness, quality = _label(project), _label(project)
    span_a, span_b = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    on_a = [
        _score(project, helpfulness, {"value": "up"}, span_id=span_a),
        _score(
            project,
            quality,
            {"value": "down"},
            span_id=span_a,
            at=INSIDE + timedelta(minutes=1),
        ),
    ]
    _score(
        project,
        helpfulness,
        {"value": "down"},
        span_id=span_b,
        at=INSIDE + timedelta(minutes=2),
    )
    _score(project, helpfulness, {"value": "up"}, at=INSIDE + timedelta(minutes=3))

    body = _ok(_get(key_client, project, **_window(span_id=span_a)))

    assert _ids(body) == on_a
    assert {row["span_id"] for row in body["data"]} == {span_a}
    # The span filter is part of the query a cursor is bound to.
    first = _ok(_get(key_client, project, **_window(span_id=span_a, limit=1)))
    assert first["next_cursor"]
    other = _get(
        key_client,
        project,
        **_window(span_id=span_b, limit=1, cursor=first["next_cursor"]),
    )
    assert other.status_code == 400
    assert other.json()["code"] == "cursor_mismatch"


@pytest.mark.django_db
def test_items_carry_label_id_and_updated_at(key_client, project):
    label = _label(project)
    score_id = _score(project, label, {"value": "up"})
    edited = NOW - timedelta(minutes=5)
    Score._base_manager.filter(pk=score_id).update(updated_at=edited)

    row = _ok(_get(key_client, project, **_window()))["data"][0]

    assert row["id"] == score_id
    assert row["label_id"] == str(label.id)
    updated = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))
    assert updated == edited


# ---------------------------------------------------------------------------
# paging
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_limit_capped_and_cursor_pages_without_overlap(key_client, project):
    label = _label(project)
    created = [
        _score(project, label, {"value": "up"}, at=INSIDE + timedelta(seconds=n))
        for n in range(5)
    ]
    # Two scores at the same instant are still ordered, by id.
    tie = INSIDE + timedelta(seconds=10)
    created += sorted(
        _score(project, label, {"value": "down"}, at=tie) for _ in range(2)
    )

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
        assert _get(key_client, project, **_window(limit=limit)).status_code == 400
    default = _ok(_get(key_client, project, **_window()))
    assert len(default["data"]) == len(created)

    # A cursor belongs to its query: another filter refuses it.
    first = _ok(_get(key_client, project, **_window(limit=2)))
    other = _get(
        key_client,
        project,
        **_window(limit=2, source="end_user", cursor=first["next_cursor"]),
    )
    assert other.status_code == 400
    assert other.json()["code"] == "cursor_mismatch"


@pytest.mark.django_db
def test_garbage_cursor_400_invalid_cursor(key_client, project):
    _score(project, _label(project), {"value": "up"})

    response = _get(key_client, project, **_window(cursor="not-a-cursor"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "invalid_cursor"


@pytest.mark.django_db
def test_cursor_from_another_project_refused(
    key_client, organization, workspace, project
):
    sibling = _project(organization, workspace, "Public Scores Cursor Sibling")
    sibling_label = _label(sibling)
    for n in range(3):
        _score(
            sibling,
            sibling_label,
            {"value": "up"},
            at=INSIDE + timedelta(seconds=n),
        )
    _score(project, _label(project), {"value": "up"})
    page = _ok(_get(key_client, sibling, **_window(limit=2)))
    assert page["next_cursor"]

    # Same window, filters and page size: only the project differs.
    response = _get(key_client, project, **_window(limit=2, cursor=page["next_cursor"]))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "cursor_mismatch"


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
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


@pytest.mark.django_db
def test_unknown_query_field_400(key_client, project):
    response = _get(key_client, project, **_window(score="1"))
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["status"] is False


# ---------------------------------------------------------------------------
# access
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_cross_org_project_404(key_client, organization, user, project):
    other_org = Organization.objects.create(name="Other Public Scores Org")
    other_user = User.objects.create_user(
        email=f"ps-{uuid.uuid4().hex[:8]}@futureagi.com",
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
    foreign = _project(other_org, other_workspace, "Foreign Scores")
    _score(foreign, _label(foreign), {"value": "up"})
    hidden_workspace = Workspace.no_workspace_objects.create(
        name="Hidden Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden = _project(organization, hidden_workspace, "Hidden Scores")

    for target in (foreign, hidden, type("Missing", (), {"id": uuid.uuid4()})):
        # Not found comes first: a valid window, no window at all, or an
        # unknown field all answer 404, so the query never reveals the project.
        for params in (_window(), {}, _window(score="1")):
            response = _get(key_client, target, **params)
            assert response.status_code == status.HTTP_404_NOT_FOUND, (
                target,
                params,
                response.content,
            )
            assert response.json()["code"] == "not_found"


@pytest.mark.django_db
def test_read_scoped_key_allowed(api_client, organization, user, project):
    key, secret = _new_key(organization, user, name="Read-only scores key")
    OrgApiKey._base_manager.filter(pk=key.pk).update(scope="observe:read")
    client = _client_for(type(api_client), key, secret)
    score_id = _score(project, _label(project), {"value": "up"})

    body = _ok(_get(client, project, **_window()))

    assert _ids(body) == [score_id]
    # Read-only stays read-only on this route too.
    assert client.post(_url(project), {}, format="json").status_code in (403, 405)


@pytest.mark.django_db
def test_viewer_key_can_read(organization, workspace, user, project):
    viewer = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)
    key = _mint(viewer, organization, workspace)
    score_id = _score(project, _label(project), {"value": "up"})

    body = _ok(_get(key.client, project, **_window()))

    assert _ids(body) == [score_id]


# ---------------------------------------------------------------------------
# following updates and deletes (window_on=updated_at)
# ---------------------------------------------------------------------------


def _touch(score_ids, at, **fields):
    """Place scores' last change at ``at`` (updated_at is auto_now on save)."""
    Score._base_manager.filter(pk__in=score_ids).update(updated_at=at, **fields)


def _since(start):
    """A window from ``start`` to a minute from now, for writes made just now."""
    return {
        "from": _iso(start),
        "to": _iso(datetime.now(UTC) + timedelta(minutes=1)),
    }


@pytest.mark.django_db
def test_edit_to_old_score_listed_by_update_time_not_creation_time(key_client, project):
    label = _label(project)
    created = FROM - timedelta(days=2)
    old = _score(project, label, {"value": "up"}, at=created)
    start = datetime.now(UTC) - timedelta(seconds=1)
    score = Score.no_workspace_objects.get(pk=old)
    score.value = {"value": "down"}
    score.save()
    edit_window = _since(start)

    by_update = _ok(_get(key_client, project, window_on="updated_at", **edit_window))

    assert _ids(by_update) == [old]
    row = by_update["data"][0]
    assert row["value"] is False
    assert row["deleted"] is False
    edited = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))
    assert edited >= start
    # By creation time the edit is not in the window of the edit ...
    assert _ids(_ok(_get(key_client, project, **edit_window))) == []
    by_creation = _get(key_client, project, window_on="created_at", **edit_window)
    assert _ids(_ok(by_creation)) == []
    # ... and by update time it is no longer in the window it was created in.
    created_window = {
        "from": _iso(created - timedelta(hours=1)),
        "to": _iso(created + timedelta(hours=1)),
    }
    assert _ids(_ok(_get(key_client, project, **created_window))) == [old]
    moved = _get(key_client, project, window_on="updated_at", **created_window)
    assert _ids(_ok(moved)) == []


@pytest.mark.django_db
def test_soft_deleted_score_listed_once_by_update_time_without_content(
    key_client, project
):
    label = _label(project, name="helpfulness")
    trace_id = uuid.uuid4()
    gone = _score(
        project,
        label,
        {"value": "up"},
        trace_id=trace_id,
        notes="private note",
    )
    live = _score(project, label, {"value": "down"}, at=INSIDE + timedelta(minutes=1))
    _touch([gone, live], INSIDE + timedelta(minutes=1))
    start = datetime.now(UTC) - timedelta(seconds=1)
    Score.no_workspace_objects.get(pk=gone).delete()

    body = _ok(_get(key_client, project, window_on="updated_at", **_since(start)))

    assert _ids(body) == [gone]
    row = body["data"][0]
    assert row["deleted"] is True
    assert row["value"] is None
    assert row["comment"] is None
    assert row["label_id"] == str(label.id)
    assert row["name"] == "helpfulness"
    assert row["trace_id"] == str(trace_id)
    deleted_at = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))
    assert deleted_at >= start
    # The delete moved the score out of its earlier update-time window.
    earlier = _ok(_get(key_client, project, **_window(window_on="updated_at")))
    assert _ids(earlier) == [live]
    assert earlier["data"][0]["deleted"] is False


@pytest.mark.django_db
def test_update_time_mode_leaves_out_scores_on_archived_labels(key_client, project):
    kept = _label(project, name="kept")
    archived = _label(project, name="archived")
    live = _score(project, kept, {"value": "up"})
    on_archived = _score(
        project,
        archived,
        {"value": "down"},
        at=INSIDE + timedelta(minutes=1),
    )
    deleted_on_archived = _score(
        project,
        archived,
        {"value": "up"},
        at=INSIDE + timedelta(minutes=2),
    )
    _touch([live, on_archived], INSIDE)
    _touch([deleted_on_archived], INSIDE, deleted=True)
    AnnotationsLabels.all_objects.filter(pk=archived.pk).update(deleted=True)

    body = _ok(_get(key_client, project, **_window(window_on="updated_at")))

    assert _ids(body) == [live]


@pytest.mark.django_db
def test_default_mode_unchanged_and_never_lists_deleted(key_client, project):
    label = _label(project)
    live = [
        _score(project, label, {"value": "up"}, at=INSIDE + timedelta(seconds=n))
        for n in range(3)
    ]
    deleted = _score(
        project,
        label,
        {"value": "down"},
        at=INSIDE + timedelta(seconds=1),
        deleted=True,
    )
    # Even when its delete falls inside the window, the default mode skips it.
    _touch([deleted], INSIDE + timedelta(seconds=1), deleted=True)

    default = _ok(_get(key_client, project, **_window()))
    explicit = _ok(_get(key_client, project, **_window(window_on="created_at")))

    assert _ids(default) == _ids(explicit) == live
    assert [row["deleted"] for row in default["data"]] == [False, False, False]
    # The default and an explicit created_at are one query: their cursors
    # are interchangeable.
    first = _ok(_get(key_client, project, **_window(limit=1)))
    second = _ok(
        _get(
            key_client,
            project,
            **_window(limit=1, window_on="created_at", cursor=first["next_cursor"]),
        )
    )
    assert _ids(first) + _ids(second) == live[:2]
    third = _ok(
        _get(key_client, project, **_window(limit=1, cursor=second["next_cursor"]))
    )
    assert _ids(third) == live[2:]


@pytest.mark.django_db
def test_cursor_from_one_window_mode_refused_in_the_other(key_client, project):
    label = _label(project)
    scores = [
        _score(project, label, {"value": "up"}, at=INSIDE + timedelta(seconds=n))
        for n in range(3)
    ]
    _touch(scores, INSIDE + timedelta(minutes=5))
    by_creation = _ok(_get(key_client, project, **_window(limit=1)))
    by_update = _ok(
        _get(key_client, project, **_window(limit=1, window_on="updated_at"))
    )
    assert by_creation["next_cursor"] and by_update["next_cursor"]

    crossings = [
        _window(limit=1, window_on="updated_at", cursor=by_creation["next_cursor"]),
        _window(limit=1, cursor=by_update["next_cursor"]),
        _window(limit=1, window_on="created_at", cursor=by_update["next_cursor"]),
    ]
    for params in crossings:
        response = _get(key_client, project, **params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == "cursor_mismatch"
    # Each cursor still continues its own mode.
    same = _get(
        key_client,
        project,
        **_window(limit=1, window_on="updated_at", cursor=by_update["next_cursor"]),
    )
    assert _ids(_ok(same)) == sorted(scores)[1:2]


@pytest.mark.django_db
@pytest.mark.parametrize("window_on", ["deleted_at", "UPDATED_AT", "created"])
def test_unknown_window_on_400(key_client, project, window_on):
    _score(project, _label(project), {"value": "up"})
    # Both known values are accepted ...
    for known in ("created_at", "updated_at"):
        _ok(_get(key_client, project, **_window(window_on=known)))

    # ... and anything else is refused.
    response = _get(key_client, project, **_window(window_on=window_on))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["status"] is False


@pytest.mark.django_db
def test_update_time_paging_with_equal_timestamps_has_no_overlap_or_gap(
    key_client, project
):
    label = _label(project)
    # Creation order is the reverse of update order, so the order seen below
    # can only come from updated_at.
    made = [
        _score(project, label, {"value": "up"}, at=INSIDE - timedelta(seconds=n))
        for n in range(7)
    ]
    early, later, *tied = made
    _touch([early], INSIDE)
    _touch([later], INSIDE + timedelta(seconds=1))
    tie = INSIDE + timedelta(seconds=30)
    _touch(tied[:4], tie)
    # A deleted score at the same instant pages with the live ones.
    _touch(tied[4:], tie, deleted=True)
    # Outside the half-open window by update time: at `to`, and before `from`.
    outside = [
        _score(project, label, {"value": "up"}),
        _score(project, label, {"value": "up"}),
    ]
    _touch(outside[:1], TO)
    _touch(outside[1:], FROM - timedelta(seconds=1))
    expected = [early, later, *sorted(tied)]

    ids, cursor, pages = [], None, 0
    while True:
        params = _window(
            limit=2,
            window_on="updated_at",
            **({"cursor": cursor} if cursor else {}),
        )
        body = _ok(_get(key_client, project, **params))
        assert len(body["data"]) <= 2
        assert body["has_more"] == (body["next_cursor"] is not None)
        ids += _ids(body)
        pages += 1
        cursor = body["next_cursor"]
        if not cursor:
            break
        assert pages < 10, "pagination did not terminate"

    assert ids == expected
    assert len(set(ids)) == len(ids)
    assert pages == 4
    whole = _ok(_get(key_client, project, **_window(window_on="updated_at")))
    assert [row["id"] for row in whole["data"] if row["deleted"]] == tied[4:]


# ---------------------------------------------------------------------------
# every bulk delete of scores moves updated_at
# ---------------------------------------------------------------------------


def _listed_as_deleted_since(client, project, start, score_id):
    """The score is deleted, and listed once by update time since ``start``."""
    row = Score._base_manager.get(pk=score_id)
    assert row.deleted is True
    # One delete, one instant: the delete time is the change time.
    assert row.deleted_at == row.updated_at
    body = _ok(_get(client, project, window_on="updated_at", **_since(start)))
    assert _ids(body) == [score_id]
    assert body["data"][0]["deleted"] is True


@pytest.mark.django_db
def test_score_removed_with_its_queue_item_listed_by_update_time(
    key_client, organization, workspace, user, project
):
    from model_hub.views.annotation_queues import QueueItemViewSet

    trace_id = uuid.uuid4()
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Scores sync {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type="trace",
        trace_id=trace_id,
        organization=organization,
        workspace=workspace,
    )
    gone = _score(project, _label(project), {"value": "up"}, trace_id=trace_id)
    _touch([gone], INSIDE, queue_item=item)
    start = datetime.now(UTC) - timedelta(seconds=1)

    QueueItemViewSet()._soft_delete_items_and_children(
        QueueItem.no_workspace_objects.filter(pk=item.pk)
    )

    _listed_as_deleted_since(key_client, project, start, gone)


@pytest.mark.django_db
def test_score_deleted_with_its_postgres_trace_listed_by_update_time(
    key_client, project
):
    from tracer.views.trace import _soft_delete_trace_tree

    trace = Trace.no_workspace_objects.create(project=project, name="scored trace")
    gone = _score(project, _label(project), {"value": "up"}, trace_id=trace.id)
    _touch([gone], INSIDE)
    start = datetime.now(UTC) - timedelta(seconds=1)

    _soft_delete_trace_tree([trace])

    _listed_as_deleted_since(key_client, project, start, gone)


@pytest.mark.django_db
def test_score_retired_with_its_collector_only_trace_listed_by_update_time(
    key_client, project
):
    from tracer.services.trace_delete import _retire_ch_only_dependents

    trace_id = uuid.uuid4()
    gone = _score(project, _label(project), {"value": "up"}, trace_id=trace_id)
    _touch([gone], INSIDE)
    start = datetime.now(UTC) - timedelta(seconds=1)

    _retire_ch_only_dependents(project, [str(trace_id)])

    _listed_as_deleted_since(key_client, project, start, gone)


@pytest.mark.django_db
def test_label_delete_stamps_its_scores_deleted_at_and_updated_at(auth_client, project):
    label = _label(project)
    score_id = _score(project, label, {"value": "up"})
    _touch([score_id], INSIDE)
    start = datetime.now(UTC) - timedelta(seconds=1)

    response = auth_client.delete(
        f"/tracer/observation-span/delete_annotation_label/?label_id={label.id}",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    row = Score._base_manager.get(pk=score_id)
    assert row.deleted is True
    assert row.deleted_at is not None
    assert row.deleted_at == row.updated_at
    assert row.updated_at >= start


# ---------------------------------------------------------------------------
# index
# ---------------------------------------------------------------------------

PROJECT_TIME_FIELDS = ["tracer_project_id", "created_at", "id"]


def test_project_time_index_declared_and_built_concurrently():
    declared = [
        index
        for index in Score._meta.indexes
        if list(index.fields) == PROJECT_TIME_FIELDS
    ]
    assert len(declared) == 1, Score._meta.indexes
    index = declared[0]
    assert index.condition == Q(deleted=False)
    assert len(index.name) <= 30

    loader = MigrationLoader(None, ignore_no_migrations=True)
    built = [
        (migration, operation)
        for (app, _name), migration in loader.disk_migrations.items()
        if app == "model_hub"
        for operation in migration.operations
        if isinstance(operation, AddIndexConcurrently)
        and operation.model_name == "score"
        and operation.index.name == index.name
    ]
    assert len(built) == 1, built
    migration, operation = built[0]
    assert migration.atomic is False
    assert list(operation.index.fields) == PROJECT_TIME_FIELDS
    assert operation.index.condition == Q(deleted=False)


PROJECT_UPDATED_FIELDS = ["tracer_project_id", "updated_at", "id"]
UPDATED_INDEX_CONDITION = Q(tracer_project_id__isnull=False)


def test_project_update_time_index_declared_and_built_concurrently():
    declared = [
        index
        for index in Score._meta.indexes
        if list(index.fields) == PROJECT_UPDATED_FIELDS
    ]
    assert len(declared) == 1, Score._meta.indexes
    index = declared[0]
    # Deleted rows are listed by update time too, so the index keeps them; a
    # score with no project is never listed, so it is left out.
    assert index.condition == UPDATED_INDEX_CONDITION
    assert len(index.name) <= 30

    loader = MigrationLoader(None, ignore_no_migrations=True)
    built = [
        (migration, operation)
        for (app, _name), migration in loader.disk_migrations.items()
        if app == "model_hub"
        for operation in migration.operations
        if isinstance(operation, AddIndexConcurrently)
        and operation.model_name == "score"
        and operation.index.name == index.name
    ]
    assert len(built) == 1, built
    migration, operation = built[0]
    assert migration.atomic is False
    assert list(operation.index.fields) == PROJECT_UPDATED_FIELDS
    assert operation.index.condition == UPDATED_INDEX_CONDITION
