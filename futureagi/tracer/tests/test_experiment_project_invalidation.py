"""Collector invalidation hooks when projects are renamed,
or Experiment projects are created.
"""

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from rest_framework.test import APIRequestFactory

from tracer.models.project import Project
from tracer.utils.otel import get_or_create_project
from tracer.views.project import ProjectView


@pytest.mark.parametrize(
    ("trace_type", "old_name", "new_name", "should_publish"),
    [
        ("experiment", "old-exp", "new-exp", True),
        ("experiment", "same-exp", "same-exp", False),
        ("observe", "old-obs", "new-obs", True),
        ("observe", "same-obs", "same-obs", False),
    ],
)
def test_update_project_name_invalidation_on_rename(
    trace_type, old_name, new_name, should_publish
):
    project_id = uuid.uuid4()
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    project = SimpleNamespace(
        id=project_id,
        name=old_name,
        trace_type=trace_type,
        organization_id=org_id,
        workspace_id=ws_id,
        save=Mock(),
    )

    view = ProjectView()
    view.action_map = {"post": "update_project_name"}
    request = view.initialize_request(
        APIRequestFactory().post(
            "/projects/update_project_name/",
            {"project_id": str(project_id), "name": new_name},
            format="json",
        )
    )
    view.request = request
    view.format_kwarg = None

    callbacks = []
    with (
        patch.object(view, "_get_project_in_scope", return_value=project),
        patch.object(view, "_invalidate_pii_cache"),
        patch(
            "tracer.views.project.transaction.on_commit",
            side_effect=callbacks.append,
        ),
        patch(
            "tracer.views.project.project_deletion.publish_project_invalidation"
        ) as publish,
    ):
        response = view.update_project_name(request)
        # The view registers a lambda that looks the publisher up when the
        # transaction commits, so the callbacks run while the patch is active.
        for cb in callbacks:
            cb()

    assert response.status_code == 200
    if should_publish:
        publish.assert_called_once_with(
            [str(project_id)],
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
    else:
        publish.assert_not_called()


def test_update_project_name_unicode_rename_tolerates_invalidation_errors():
    """Renaming succeeds even when collector invalidation cannot be scheduled."""
    project_id = uuid.uuid4()
    minimal_project = SimpleNamespace(name="old", trace_type="observe", save=Mock())
    view = ProjectView()
    view.action_map = {"post": "update_project_name"}
    request = view.initialize_request(
        APIRequestFactory().post(
            "/projects/update_project_name/",
            {"project_id": str(project_id), "name": "プロジェクト-α"},
            format="json",
        )
    )
    view.request = request
    view.format_kwarg = None

    with patch.object(view, "_get_project_in_scope", return_value=minimal_project):
        response = view.update_project_name(request)
    assert response.status_code == 200
    assert minimal_project.name == "プロジェクト-α"

    full_project = SimpleNamespace(
        id=project_id,
        name="old",
        trace_type="observe",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        save=Mock(),
    )
    with (
        patch.object(view, "_get_project_in_scope", return_value=full_project),
        patch.object(view, "_invalidate_pii_cache"),
        patch(
            "tracer.views.project.transaction.on_commit",
            side_effect=RuntimeError("broker unavailable"),
        ),
    ):
        response = view.update_project_name(request)
    assert response.status_code == 200
    assert full_project.name == "プロジェクト-α"


@pytest.mark.parametrize(
    ("project_type", "should_publish"),
    [
        ("experiment", True),
        ("observe", False),
    ],
)
def test_get_or_create_project_invalidation_on_experiment_create(
    project_type, should_publish
):
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    project_id = uuid.uuid4()
    org = SimpleNamespace(id=org_id)
    ws = SimpleNamespace(id=ws_id)
    created = SimpleNamespace(
        id=project_id,
        name="proj-a",
        trace_type=project_type,
        organization_id=org_id,
        workspace_id=ws_id,
    )

    callbacks = []
    with (
        patch("tracer.utils.otel.Organization.objects.get", return_value=org),
        patch("tracer.utils.otel.Workspace.objects.get", return_value=ws),
        patch(
            "tracer.utils.otel.Project.no_workspace_objects.get",
            side_effect=Project.DoesNotExist,
        ),
        patch(
            "tracer.utils.otel.Project.no_workspace_objects.create",
            return_value=created,
        ),
        patch("tracer.utils.otel.transaction.atomic", return_value=nullcontext()),
        patch(
            "tracer.utils.otel.transaction.on_commit",
            side_effect=callbacks.append,
        ),
        patch(
            "tracer.services.project_deletion.publish_project_invalidation"
        ) as publish,
    ):
        result = get_or_create_project(
            project_name="proj-a",
            organization_id=str(org_id),
            project_type=project_type,
            user_id=str(uuid.uuid4()),
            workspace_id=str(ws_id),
        )
        # Run the on_commit callbacks while the publisher patch is active.
        for cb in callbacks:
            cb()

    assert result is created
    if should_publish:
        publish.assert_called_once_with(
            [str(project_id)],
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
    else:
        publish.assert_not_called()
