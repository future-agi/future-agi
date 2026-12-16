# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Observe comments: the target must exist in the comment's project."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.observation_span import ObservationSpan
from tracer.models.observe_comment import ObserveComment
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.tests._ch_seed import seed_ch_spans, seed_ch_trace, seed_ch_trace_sessions
from tracer.tests.test_observe_comments import (  # noqa: F401  (fixtures)
    _create,
    _member,
    capture_mention_email,
    comment_project,
    teammate,
)

pytestmark = pytest.mark.django_db

TARGET_TYPES = ["span", "trace", "session"]


@pytest.fixture
def sibling_project(organization, workspace):
    return Project.objects.create(
        name="Sibling Project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _seed_trace_and_span(project):
    started = timezone.now() - timedelta(minutes=5)
    trace = Trace(
        id=uuid.uuid4(), project=project, name="commented", created_at=started
    )
    seed_ch_trace(trace)
    span = ObservationSpan(
        id=f"comment-{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="commented",
        observation_type="llm",
        parent_span_id=None,
        start_time=started,
        end_time=started + timedelta(seconds=1),
        created_at=timezone.now() - timedelta(seconds=1),
    )
    seed_ch_spans([span], version_from_created_at=True)
    return trace, span


def _seed_session(project):
    session = TraceSession.objects.create(project=project, name="commented")
    seed_ch_trace_sessions([session])
    return session


def _seed_target(project, target_type):
    """The id of a real span, trace or session in ``project``."""
    if target_type == "session":
        return str(_seed_session(project).id)
    trace, span = _seed_trace_and_span(project)
    return span.id if target_type == "span" else str(trace.id)


def _no_rows(project):
    return not ObserveComment._base_manager.filter(project=project).exists()


@pytest.mark.parametrize("target_type", TARGET_TYPES)
def test_unknown_target_is_refused_and_writes_nothing(
    auth_client, comment_project, teammate, target_type
):
    unknown = str(uuid.uuid4())

    with capture_mention_email() as email_helper:
        response = _create(
            auth_client,
            comment_project,
            target_type,
            unknown,
            mentions=[teammate],
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    email_helper.assert_not_called()
    assert _no_rows(comment_project)


@pytest.mark.parametrize("target_type", ["trace", "session"])
def test_target_id_that_is_not_an_id_is_refused(
    auth_client, comment_project, target_type
):
    response = _create(auth_client, comment_project, target_type, "../../settings")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert _no_rows(comment_project)


@pytest.mark.parametrize("target_type", TARGET_TYPES)
def test_target_in_another_project_of_the_org_is_refused(
    auth_client, comment_project, sibling_project, teammate, target_type
):
    target_id = _seed_target(sibling_project, target_type)

    with capture_mention_email() as email_helper:
        response = _create(
            auth_client,
            comment_project,
            target_type,
            target_id,
            mentions=[teammate],
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    email_helper.assert_not_called()
    assert _no_rows(comment_project)


@pytest.mark.parametrize("target_type", TARGET_TYPES)
def test_existing_target_in_the_project_is_commented(
    auth_client, comment_project, sibling_project, teammate, target_type
):
    target_id = _seed_target(comment_project, target_type)

    with capture_mention_email() as email_helper:
        response = _create(
            auth_client,
            comment_project,
            target_type,
            target_id,
            mentions=[teammate],
        )

    assert response.status_code == status.HTTP_201_CREATED
    email_helper.assert_called_once()
    assert ObserveComment._base_manager.filter(
        project=comment_project, target_type=target_type, target_id=target_id
    ).exists()


@pytest.mark.parametrize("target_type", TARGET_TYPES)
def test_target_present_in_both_projects_is_commented_in_its_own(
    auth_client, comment_project, sibling_project, target_type
):
    """A span id can be reused across projects; each project's own copy counts."""
    target_id = _seed_target(comment_project, target_type)
    if target_type == "span":
        other_trace = Trace(id=uuid.uuid4(), project=sibling_project, name="dup")
        seed_ch_trace(other_trace)
        dup = ObservationSpan(
            id=target_id,
            project=sibling_project,
            trace=other_trace,
            name="dup",
            observation_type="llm",
            parent_span_id=None,
            start_time=timezone.now(),
            end_time=timezone.now(),
            created_at=timezone.now(),
        )
        seed_ch_spans([dup], version_from_created_at=True)

    response = _create(auth_client, comment_project, target_type, target_id)

    assert response.status_code == status.HTTP_201_CREATED
