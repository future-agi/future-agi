"""Regression tests for concurrent default annotation queue creation races."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    FULL_ACCESS_QUEUE_ROLES,
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueStatusChoices,
)
from model_hub.models.choices import AnnotatorRole
from model_hub.utils.annotation_queue_helpers import (
    _ensure_default_queue_annotator,
    _ensure_default_queue_member_can_manage,
    create_default_queue_atomic,
    default_queue_name,
    resolve_default_queue_for_source,
)
from tracer.models.project import Project

GET_OR_CREATE_DEFAULT_URL = "/model-hub/annotation-queues/get-or-create-default/"


def _make_project(organization, workspace, name: str) -> Project:
    return Project.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _make_active_default_queue(project, organization, workspace) -> AnnotationQueue:
    return AnnotationQueue.objects.create(
        is_default=True,
        project=project,
        name=default_queue_name(project.name),
        description=f"Default annotation queue for {project.name}",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.django_db
def test_resolve_default_queue_recovers_from_concurrent_create_inside_atomic(
    organization, workspace, user
):
    project = _make_project(organization, workspace, "ConcurrentResolve")
    winner = _make_active_default_queue(project, organization, workspace)

    original_filter = AnnotationQueue.objects.filter
    skipped_initial_lookup = False

    def racing_filter(*args, **kwargs):
        nonlocal skipped_initial_lookup
        if (
            not skipped_initial_lookup
            and kwargs.get("is_default") is True
            and kwargs.get("deleted") is False
            and kwargs.get("project") == project
        ):
            skipped_initial_lookup = True
            return AnnotationQueue.objects.none()
        return original_filter(*args, **kwargs)

    with (
        patch.object(AnnotationQueue.objects, "filter", side_effect=racing_filter),
        transaction.atomic(),
    ):
        queue = resolve_default_queue_for_source(
            "trace", SimpleNamespace(project=project), organization, user
        )
        # Outer transaction must remain usable after savepoint rollback.
        assert AnnotationQueue.objects.filter(pk=queue.pk).exists()

    assert skipped_initial_lookup is True
    assert queue.pk == winner.pk
    assert (
        AnnotationQueue.objects.filter(
            project=project, is_default=True, deleted=False
        ).count()
        == 1
    )
    membership = AnnotationQueueAnnotator.objects.get(
        queue=winner, user=user, deleted=False
    )
    assert membership.role == AnnotatorRole.ANNOTATOR.value
    assert AnnotatorRole.MANAGER.value not in membership.normalized_roles


@pytest.mark.django_db
def test_get_or_create_default_recovers_from_concurrent_create(
    auth_client, organization, workspace, user
):
    project = _make_project(organization, workspace, "ConcurrentEndpoint")
    winner = _make_active_default_queue(project, organization, workspace)

    original_filter = AnnotationQueue.objects.filter
    skipped_initial_lookup = False

    def racing_filter(*args, **kwargs):
        nonlocal skipped_initial_lookup
        if (
            not skipped_initial_lookup
            and kwargs.get("is_default") is True
            and kwargs.get("deleted") is False
            and kwargs.get("project") == project
        ):
            skipped_initial_lookup = True
            return AnnotationQueue.objects.none()
        return original_filter(*args, **kwargs)

    with patch.object(AnnotationQueue.objects, "filter", side_effect=racing_filter):
        response = auth_client.post(
            GET_OR_CREATE_DEFAULT_URL,
            {"project_id": str(project.id)},
            format="json",
        )

    assert skipped_initial_lookup is True
    assert response.status_code == status.HTTP_200_OK, response.data
    result = response.data["result"]
    assert result["queue"]["id"] == str(winner.id)
    assert result["action"] == "fetched"
    assert result["created"] is False
    assert (
        AnnotationQueue.objects.filter(
            project=project, is_default=True, deleted=False
        ).count()
        == 1
    )
    membership = AnnotationQueueAnnotator.objects.get(
        queue=winner, user=user, deleted=False
    )
    assert membership.role == AnnotatorRole.ANNOTATOR.value


@pytest.mark.django_db
def test_create_default_queue_atomic_reraises_unrelated_integrity_error(
    organization, workspace, user
):
    project = _make_project(organization, workspace, "UnrelatedIntegrityError")

    with (
        patch.object(
            AnnotationQueue.objects,
            "create",
            side_effect=IntegrityError("unrelated constraint"),
        ),
        pytest.raises(IntegrityError, match="unrelated constraint"),
    ):
        create_default_queue_atomic(
            lookup={"project": project},
            organization=organization,
            workspace=workspace,
            scope_name=project.name,
            created_by=user,
        )


@pytest.mark.django_db
def test_default_queue_annotator_recovers_from_concurrent_create_inside_atomic(
    organization, workspace, user
):
    project = _make_project(organization, workspace, "ConcurrentAnnotator")
    queue = _make_active_default_queue(project, organization, workspace)
    existing = AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=user,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
    )

    original_filter = AnnotationQueueAnnotator.objects.filter

    def _run_race(helper_fn):
        skipped_initial = False

        def racing_filter(*args, **kwargs):
            nonlocal skipped_initial
            if (
                not skipped_initial
                and kwargs.get("queue") == queue
                and kwargs.get("user") == user
                and kwargs.get("deleted") is False
            ):
                skipped_initial = True
                return AnnotationQueueAnnotator.objects.none()
            return original_filter(*args, **kwargs)

        with (
            patch.object(
                AnnotationQueueAnnotator.objects,
                "filter",
                side_effect=racing_filter,
            ),
            patch.object(
                AnnotationQueueAnnotator.all_objects,
                "filter",
                return_value=AnnotationQueueAnnotator.all_objects.none(),
            ),
            transaction.atomic(),
        ):
            recovered = helper_fn(queue, user)
            # Outer transaction must remain usable after savepoint rollback.
            assert AnnotationQueueAnnotator.objects.filter(pk=recovered.pk).exists()
        assert skipped_initial is True
        return recovered

    annotator = _run_race(_ensure_default_queue_annotator)
    assert annotator.pk == existing.pk
    assert annotator.role == AnnotatorRole.ANNOTATOR.value

    manager = _run_race(_ensure_default_queue_member_can_manage)
    assert manager.pk == existing.pk
    assert manager.role == AnnotatorRole.MANAGER.value
    assert manager.normalized_roles == FULL_ACCESS_QUEUE_ROLES
    assert (
        AnnotationQueueAnnotator.objects.filter(
            queue=queue, user=user, deleted=False
        ).count()
        == 1
    )
