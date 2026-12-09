"""Nested queue automation-rule reads are scoped by the parent queue.

A rule's queue decides which workspace may read it, not the rule's optional
project. Legacy rules carry no project.
"""

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def _rule_ids(response):
    data = response.data
    results = data["results"] if isinstance(data, dict) else data
    return [str(item["id"]) for item in results]


def _queue_with_rule(organization, workspace, user, name):
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"{name} queue",
        organization=organization,
        workspace=workspace,
        created_by=user,
        auto_assign=False,
    )
    AnnotationQueueAnnotator.no_workspace_objects.update_or_create(
        queue=queue,
        user=user,
        defaults={"role": "manager", "roles": ["manager", "reviewer", "annotator"]},
    )
    rule = AutomationRule.no_workspace_objects.create(
        name=f"{name} legacy rule",
        queue=queue,
        organization=organization,
        created_by=user,
        source_type="dataset_row",
        conditions={"filter": []},
    )
    assert rule.project_id is None
    return queue, rule


@pytest.fixture
def sibling(organization, user):
    w2 = Workspace.no_workspace_objects.create(
        name="Rule scope sibling workspace",
        organization=organization,
        created_by=user,
        is_active=True,
        is_default=False,
    )
    assert user.can_access_workspace(w2)
    queue, rule = _queue_with_rule(organization, w2, user, "sibling")
    return w2, queue, rule


def test_legacy_queue_rule_visible_in_its_non_default_workspace(auth_client, sibling):
    w2, queue, rule = sibling
    auth_client.set_workspace(w2)
    base = f"/model-hub/annotation-queues/{queue.pk}/automation-rules/"

    listed = auth_client.get(base)
    assert listed.status_code == 200, listed.data
    assert str(rule.pk) in _rule_ids(listed)

    detail = auth_client.get(f"{base}{rule.pk}/")
    assert detail.status_code == 200, detail.data
    assert str(detail.data["id"]) == str(rule.pk)


def test_default_workspace_cannot_read_rules_of_other_workspace_queue(
    auth_client, sibling
):
    _, queue, rule = sibling
    base = f"/model-hub/annotation-queues/{queue.pk}/automation-rules/"

    listed = auth_client.get(base)
    assert listed.status_code == 404
    assert str(rule.pk) not in str(listed.data)

    detail = auth_client.get(f"{base}{rule.pk}/")
    assert detail.status_code == 404
    assert str(rule.pk) not in str(detail.data)


def test_default_workspace_still_lists_its_own_legacy_queue_rules(
    auth_client, organization, workspace, user
):
    queue, rule = _queue_with_rule(organization, workspace, user, "default")
    base = f"/model-hub/annotation-queues/{queue.pk}/automation-rules/"

    listed = auth_client.get(base)
    assert listed.status_code == 200, listed.data
    assert str(rule.pk) in _rule_ids(listed)

    detail = auth_client.get(f"{base}{rule.pk}/")
    assert detail.status_code == 200, detail.data
