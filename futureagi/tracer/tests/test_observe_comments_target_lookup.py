# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Observe comments: the trace check is a bounded point query, and a project
with no workspace limits mentions to the organization's default workspace."""

import re
import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from tracer.models.observe_comment import ObserveComment
from tracer.models.project import Project
from tracer.tests.test_observe_comments import (  # noqa: F401  (fixtures)
    _create,
    _member,
    capture_mention_email,
    comment_project,
    teammate,
)
from tracer.views.observe_comment import _target_exists

pytestmark = pytest.mark.django_db


class _Client:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def query(self, sql, parameters=None, **kwargs):
        self.queries.append((sql, parameters))
        return SimpleNamespace(result_rows=self.rows)


class _Reader:
    """A reader that answers only a point query on its client; any wide read
    of the trace's spans fails the test."""

    def __init__(self, client):
        self._client = client

    def list_by_trace_ids(self, *args, **kwargs):
        raise AssertionError("the trace check must not read the trace's spans")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def trace_client(monkeypatch):
    """Patch the ClickHouse reader; returns a function taking the rows the
    point query answers with, and giving back the client that records it."""

    def install(rows):
        client = _Client(rows)
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.get_reader", lambda: _Reader(client)
        )
        return client

    return install


def _words(sql):
    return re.sub(r"\s+", " ", sql).strip()


def test_trace_check_is_one_bounded_point_query(comment_project, trace_client):
    client = trace_client([(1,)])
    trace_id = str(uuid.uuid4())

    assert _target_exists(comment_project, "trace", trace_id) is True

    assert len(client.queries) == 1
    sql, parameters = client.queries[0]
    sql = _words(sql)
    assert sql.startswith("SELECT 1 FROM spans")
    assert sql.endswith("LIMIT 1")
    assert "project_id = %(pid)s" in sql
    assert "trace_id = %(tid)s" in sql
    assert "is_deleted = 0" in sql
    assert parameters == {"pid": str(comment_project.id), "tid": trace_id}
    lowered = sql.lower()
    assert "input" not in lowered
    assert "output" not in lowered
    assert "*" not in sql


def test_trace_with_no_live_span_is_not_a_target(comment_project, trace_client):
    trace_client([])

    assert _target_exists(comment_project, "trace", str(uuid.uuid4())) is False


def test_existing_trace_is_commented_without_reading_its_spans(
    auth_client, comment_project, trace_client
):
    trace_client([(1,)])

    response = _create(auth_client, comment_project, "trace", str(uuid.uuid4()))

    assert response.status_code == status.HTTP_201_CREATED


def test_soft_deleted_trace_is_refused_and_writes_nothing(
    auth_client, comment_project, teammate, trace_client
):
    # The point query filters is_deleted = 0, so a trace whose spans are all
    # deleted answers with no row.
    client = trace_client([])

    with capture_mention_email() as email_helper:
        response = _create(
            auth_client,
            comment_project,
            "trace",
            str(uuid.uuid4()),
            mentions=[teammate],
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "is_deleted = 0" in _words(client.queries[0][0])
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


@pytest.fixture(autouse=False)
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Second workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def legacy_project(organization, comment_project):
    """A project with no workspace: visible from the default workspace."""
    Project.no_workspace_objects.filter(pk=comment_project.pk).update(workspace=None)
    comment_project.refresh_from_db()
    assert comment_project.workspace is None
    return comment_project


@pytest.fixture(autouse=True)
def target_exists(monkeypatch):
    """Mentions are checked after the target; the trace tests above install
    their own reader."""
    original = _target_exists

    def check(project, target_type, target_id):
        if target_type == "trace":
            return original(project, target_type, target_id)
        return True

    monkeypatch.setattr("tracer.views.observe_comment._target_exists", check)


def test_member_outside_the_default_workspace_cannot_be_mentioned_on_a_null_workspace_project(
    auth_client, organization, legacy_project, other_workspace
):
    elsewhere = _member(
        organization,
        f"elsewhere-{uuid.uuid4().hex[:8]}@futureagi.com",
        "Elsewhere",
        workspace=other_workspace,
    )

    with capture_mention_email() as email_helper:
        response = _create(
            auth_client, legacy_project, "span", "span-1", mentions=[elsewhere]
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=legacy_project).exists()


def test_member_of_the_default_workspace_can_be_mentioned_on_a_null_workspace_project(
    auth_client, legacy_project, teammate
):
    with capture_mention_email() as email_helper:
        response = _create(
            auth_client, legacy_project, "span", "span-1", mentions=[teammate]
        )

    assert response.status_code == status.HTTP_201_CREATED
    email_helper.assert_called_once()
