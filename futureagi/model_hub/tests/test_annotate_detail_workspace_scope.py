"""Workspace scoping tests for ``QueueItemViewSet.annotate_detail``.

``annotate_detail`` must filter ``QueueItem`` lookups explicitly by the
request's organization and workspace (and parent queue organization/workspace)
instead of relying on the ambient model manager or default-workspace widening.
"""

import uuid

import pytest
from django.urls import resolve
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    create_workspace_viewer,
    jwt_workspace_client,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

pytestmark = pytest.mark.django_db

QUEUE_URL = "/model-hub/annotation-queues/"
PASSWORD = "testpassword123"


def _annotate_detail_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotate-detail/"


def _result(resp):
    return resp.data.get("result", resp.data)


def _create_workspace(organization, creator, *, name, is_default=False):
    clear_workspace_context()
    return Workspace.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )


def _create_queue(organization, workspace, *, name, deleted=False, auto_assign=True):
    clear_workspace_context()
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        auto_assign=auto_assign,
        deleted=deleted,
    )
    if workspace is None:
        assert queue.workspace_id is None
    return queue


def _attach_label(queue):
    clear_workspace_context()
    label = AnnotationsLabels.no_workspace_objects.create(
        name=f"Label-{uuid.uuid4().hex[:8]}",
        type="categorical",
        settings={
            "options": [{"label": "Yes"}, {"label": "No"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
        organization=queue.organization,
        workspace=queue.workspace,
    )
    AnnotationQueueLabel.no_workspace_objects.create(
        queue=queue,
        label=label,
        order=0,
        required=False,
    )
    return label


def _create_item(
    queue,
    *,
    organization=None,
    workspace=None,
    use_queue_workspace=True,
    order=0,
    assigned_to=None,
):
    clear_workspace_context()
    target_org = organization or queue.organization
    target_ws = queue.workspace if use_queue_workspace else workspace
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:8]}",
        organization=target_org,
        workspace=target_ws,
    )
    row = Row.no_workspace_objects.create(dataset=dataset, order=order)
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        organization=target_org,
        workspace=target_ws,
        status=QueueItemStatus.PENDING.value,
        order=order,
        assigned_to=assigned_to,
    )
    if target_ws is None:
        assert item.workspace_id is None
    else:
        assert item.workspace_id == target_ws.pk
    return item


def _jwt_get(client, path, query_params=None):
    try:
        return client.get(path, query_params or {})
    finally:
        clear_workspace_context()


def _dispatch_annotate_detail(
    path,
    *,
    user,
    organization,
    workspace,
    query_params=None,
    no_workspace_access=False,
    ambient_workspace=None,
    ambient_organization=None,
):
    """Dispatch directly to the resolved annotate-detail view with explicit scope."""
    clear_workspace_context()
    if ambient_workspace is not None or ambient_organization is not None:
        set_workspace_context(
            workspace=ambient_workspace,
            organization=ambient_organization or organization,
            user=user,
        )
    factory = APIRequestFactory()
    request = factory.get(path, query_params or {})
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        setattr(request, NO_WORKSPACE_ACCESS, True)
    force_authenticate(request, user=user)
    match = resolve(request.path)
    try:
        return match.func(request, **match.kwargs)
    finally:
        clear_workspace_context()


def _grant_workspace_membership(user, organization, workspace):
    org_membership = OrganizationMembership.no_workspace_objects.filter(
        user=user,
        organization=organization,
        is_active=True,
    ).first()
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )


def _create_seatless_member(organization):
    member = User.objects.create_user(
        email=f"seatless-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Seatless Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    return member


@pytest.mark.parametrize(
    "user_factory",
    [
        pytest.param(create_workspace_member, id="member"),
        pytest.param(create_workspace_viewer, id="viewer"),
    ],
)
def test_non_default_workspace_caller_reads_and_reserves_own_item(
    organization, user, user_factory
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-A")
    queue_a = _create_queue(organization, ws_a, name="Queue A")
    label_a = _attach_label(queue_a)
    actor = user_factory(organization, ws_a, email_prefix="ws-a-reader")
    item_a = _create_item(queue_a, assigned_to=actor)

    client = jwt_workspace_client(actor, organization, ws_a)

    resp = _jwt_get(client, _annotate_detail_url(queue_a.id, item_a.id))
    assert resp.status_code == status.HTTP_200_OK, resp.data
    result = _result(resp)
    assert result["item"]["id"] == str(item_a.id)
    assert result["queue"]["id"] == str(queue_a.id)
    assert [row["label_id"] for row in result["labels"]] == [str(label_a.id)]
    assert result["progress"]["total"] == 1
    assert result["progress"]["user_progress"]["total"] == 1
    assert result["next_item_id"] is None
    assert result["prev_item_id"] is None

    reserve_resp = _jwt_get(
        client,
        _annotate_detail_url(queue_a.id, item_a.id),
        {"reserve": "true"},
    )
    assert reserve_resp.status_code == status.HTTP_200_OK, reserve_resp.data
    refreshed = QueueItem.no_workspace_objects.get(pk=item_a.pk)
    assert refreshed.reserved_by_id == actor.id
    assert refreshed.reservation_expires_at is not None


def test_another_workspace_caller_cannot_read_or_reserve_item(organization, user):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-A")
    ws_b = _create_workspace(organization, user, name="WS-B")
    queue_a = _create_queue(organization, ws_a, name="Queue A")
    _attach_label(queue_a)

    member_b = create_workspace_member(organization, ws_b, email_prefix="ws-b-caller")
    # Even explicit queue membership and direct assignment must not cross workspaces.
    AnnotationQueueAnnotator.no_workspace_objects.create(
        queue=queue_a,
        user=member_b,
        role=AnnotatorRole.MANAGER.value,
        roles=[AnnotatorRole.MANAGER.value],
    )
    item_a = _create_item(queue_a, assigned_to=member_b)

    client_b = jwt_workspace_client(member_b, organization, ws_b)
    resp = _jwt_get(
        client_b,
        _annotate_detail_url(queue_a.id, item_a.id),
        {"reserve": "true"},
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.data
    assert QueueItem.no_workspace_objects.get(pk=item_a.pk).reserved_by_id is None

    # Org owner authenticated into ws_b also cannot read ws_a's item.
    _grant_workspace_membership(user, organization, ws_b)
    owner_ws_b_client = jwt_workspace_client(user, organization, ws_b)
    owner_resp = _jwt_get(
        owner_ws_b_client,
        _annotate_detail_url(queue_a.id, item_a.id),
        {"reserve": "true"},
    )
    assert owner_resp.status_code == status.HTTP_404_NOT_FOUND, owner_resp.data
    assert QueueItem.no_workspace_objects.get(pk=item_a.pk).reserved_by_id is None

    # Control: an authorized caller in ws_a reaches the same endpoint cleanly.
    _grant_workspace_membership(user, organization, ws_a)
    owner_ws_a_client = jwt_workspace_client(user, organization, ws_a)
    control_resp = _jwt_get(
        owner_ws_a_client,
        _annotate_detail_url(queue_a.id, item_a.id),
    )
    assert control_resp.status_code == status.HTTP_200_OK, control_resp.data
    assert _result(control_resp)["item"]["id"] == str(item_a.id)


def test_default_and_non_default_workspace_isolation_both_directions(
    organization, workspace, user
):
    clear_workspace_context()
    ws_non_default = _create_workspace(organization, user, name="WS-NonDefault")

    queue_default = _create_queue(organization, workspace, name="Default Queue")
    item_default = _create_item(queue_default)

    queue_legacy = _create_queue(organization, None, name="Legacy Queue")
    item_legacy = _create_item(queue_legacy, use_queue_workspace=False, workspace=None)

    queue_default_legacy = _create_queue(
        organization, workspace, name="Default Queue Legacy Item"
    )
    item_legacy_in_default = _create_item(
        queue_default_legacy,
        use_queue_workspace=False,
        workspace=None,
    )

    queue_non_default = _create_queue(
        organization, ws_non_default, name="NonDefault Queue"
    )
    item_non_default = _create_item(queue_non_default)

    default_member = create_workspace_member(
        organization, workspace, email_prefix="default-reader"
    )
    default_client = jwt_workspace_client(default_member, organization, workspace)

    # Default workspace sees default-workspace and legacy null-workspace rows.
    for queue, item in (
        (queue_default, item_default),
        (queue_legacy, item_legacy),
        (queue_default_legacy, item_legacy_in_default),
    ):
        resp = _jwt_get(default_client, _annotate_detail_url(queue.id, item.id))
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert _result(resp)["item"]["id"] == str(item.id)

    # Default workspace cannot reach a non-default workspace's item.
    hidden_from_default = _jwt_get(
        default_client,
        _annotate_detail_url(queue_non_default.id, item_non_default.id),
    )
    assert hidden_from_default.status_code == status.HTTP_404_NOT_FOUND

    # Non-default workspace sees only its own items, never default or null rows.
    non_default_member = create_workspace_member(
        organization, ws_non_default, email_prefix="nondefault-reader"
    )
    non_default_client = jwt_workspace_client(
        non_default_member, organization, ws_non_default
    )

    own_resp = _jwt_get(
        non_default_client,
        _annotate_detail_url(queue_non_default.id, item_non_default.id),
    )
    assert own_resp.status_code == status.HTTP_200_OK, own_resp.data
    assert _result(own_resp)["item"]["id"] == str(item_non_default.id)

    for queue, item in (
        (queue_default, item_default),
        (queue_legacy, item_legacy),
        (queue_default_legacy, item_legacy_in_default),
    ):
        denied = _jwt_get(non_default_client, _annotate_detail_url(queue.id, item.id))
        assert denied.status_code == status.HTTP_404_NOT_FOUND


def test_annotate_detail_rejects_mismatched_queue_workspace_and_deleted_queue(
    organization, user
):
    """Real HTTP proof: item lookup must also constrain parent queue scope/deleted."""
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-MatchA")
    ws_b = _create_workspace(organization, user, name="WS-MatchB")
    actor = create_workspace_member(organization, ws_a, email_prefix="ws-match")
    client_a = jwt_workspace_client(actor, organization, ws_a)

    # Mismatched parent queue workspace (queue in ws_b, item tagged ws_a).
    queue_b = _create_queue(organization, ws_b, name="Queue B")
    mismatched_ws_item = _create_item(
        queue_b,
        organization=organization,
        use_queue_workspace=False,
        workspace=ws_a,
    )
    resp_mismatch_ws = _jwt_get(
        client_a,
        _annotate_detail_url(queue_b.id, mismatched_ws_item.id),
    )
    assert resp_mismatch_ws.status_code == status.HTTP_404_NOT_FOUND

    # Soft-deleted parent queue in the same workspace.
    archived_queue = _create_queue(
        organization, ws_a, name="Archived Queue A", deleted=True
    )
    archived_item = _create_item(archived_queue)
    resp_archived = _jwt_get(
        client_a,
        _annotate_detail_url(archived_queue.id, archived_item.id),
    )
    assert resp_archived.status_code == status.HTTP_404_NOT_FOUND

    # Mismatched parent queue organization.
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_org_queue = _create_queue(other_org, None, name="Other Org Queue")
    mismatched_org_item = _create_item(
        other_org_queue,
        organization=organization,
        use_queue_workspace=False,
        workspace=ws_a,
    )
    resp_mismatch_org = _jwt_get(
        client_a,
        _annotate_detail_url(other_org_queue.id, mismatched_org_item.id),
    )
    assert resp_mismatch_org.status_code == status.HTTP_404_NOT_FOUND


def test_annotate_detail_filters_explicitly_without_ambient_workspace_context(
    organization, workspace, user
):
    """Explicit lookup must not depend on ambient manager or default widening."""
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-ExplicitA")
    ws_b = _create_workspace(organization, user, name="WS-ExplicitB")
    actor = create_workspace_member(organization, ws_a, email_prefix="ws-explicit")

    queue_a = _create_queue(organization, ws_a, name="Queue Explicit A")
    item_a = _create_item(queue_a)
    queue_b = _create_queue(organization, ws_b, name="Queue Explicit B")
    item_b = _create_item(queue_b)
    queue_default = _create_queue(organization, workspace, name="Queue Explicit Def")
    item_default = _create_item(queue_default)
    queue_legacy = _create_queue(organization, None, name="Queue Explicit Legacy")
    item_legacy = _create_item(queue_legacy, use_queue_workspace=False, workspace=None)

    # With ambient workspace context cleared, request.workspace=ws_a still
    # serves ws_a and rejects ws_b, default_ws, and legacy null-workspace items.
    own_resp = _dispatch_annotate_detail(
        _annotate_detail_url(queue_a.id, item_a.id),
        user=actor,
        organization=organization,
        workspace=ws_a,
        query_params={"reserve": "true"},
    )
    assert own_resp.status_code == status.HTTP_200_OK, own_resp.data
    assert _result(own_resp)["item"]["id"] == str(item_a.id)
    assert QueueItem.no_workspace_objects.get(pk=item_a.pk).reserved_by_id == actor.id

    for queue, item in (
        (queue_b, item_b),
        (queue_default, item_default),
        (queue_legacy, item_legacy),
    ):
        denied = _dispatch_annotate_detail(
            _annotate_detail_url(queue.id, item.id),
            user=actor,
            organization=organization,
            workspace=ws_a,
            query_params={"reserve": "true"},
        )
        assert denied.status_code == status.HTTP_404_NOT_FOUND
        assert QueueItem.no_workspace_objects.get(pk=item.pk).reserved_by_id is None

    # Even if ambient context holds the default workspace, request.workspace=ws_a
    # strictly reads ws_a and never widens to default_ws or null-workspace rows.
    ambient_resp = _dispatch_annotate_detail(
        _annotate_detail_url(queue_a.id, item_a.id),
        user=actor,
        organization=organization,
        workspace=ws_a,
        ambient_workspace=workspace,
        ambient_organization=organization,
    )
    assert ambient_resp.status_code == status.HTTP_200_OK, ambient_resp.data
    assert _result(ambient_resp)["item"]["id"] == str(item_a.id)

    for queue, item in (
        (queue_b, item_b),
        (queue_default, item_default),
        (queue_legacy, item_legacy),
    ):
        denied_ambient = _dispatch_annotate_detail(
            _annotate_detail_url(queue.id, item.id),
            user=actor,
            organization=organization,
            workspace=ws_a,
            ambient_workspace=workspace,
            ambient_organization=organization,
        )
        assert denied_ambient.status_code == status.HTTP_404_NOT_FOUND


def test_annotate_detail_progress_and_navigation_exclude_other_workspace_items(
    organization, user
):
    """Progress totals and prev/next navigation must stay in the caller's workspace."""
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-ProgA")
    ws_b = _create_workspace(organization, user, name="WS-ProgB")
    actor = create_workspace_member(organization, ws_a, email_prefix="ws-prog")

    queue_a = _create_queue(organization, ws_a, name="Progress Queue A")
    item_a = _create_item(queue_a, order=0, assigned_to=actor)
    # Stray item attached to queue_a but belonging to ws_b must not be counted
    # or exposed in next_item_id / prev_item_id.
    _create_item(
        queue_a,
        organization=organization,
        use_queue_workspace=False,
        workspace=ws_b,
        order=1,
        assigned_to=actor,
    )

    resp = _dispatch_annotate_detail(
        _annotate_detail_url(queue_a.id, item_a.id),
        user=actor,
        organization=organization,
        workspace=ws_a,
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    result = _result(resp)
    assert result["item"]["id"] == str(item_a.id)
    assert result["progress"]["total"] == 1
    assert result["progress"]["user_progress"]["total"] == 1
    assert result["next_item_id"] is None
    assert result["prev_item_id"] is None


def test_annotate_detail_no_workspace_and_cross_org_workspace_guards(
    organization, user
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-GuardA")
    ws_b = _create_workspace(organization, user, name="WS-GuardB")
    queue_a = _create_queue(organization, ws_a, name="Guard Queue A")
    item_a = _create_item(queue_a)
    queue_b = _create_queue(organization, ws_b, name="Guard Queue B")
    item_b = _create_item(queue_b)

    member = create_workspace_member(organization, ws_a, email_prefix="guard-mem")
    viewer = create_workspace_viewer(organization, ws_a, email_prefix="guard-view")

    # Non-admin callers without a workspace read no items.
    for actor in (member, viewer):
        denied = _dispatch_annotate_detail(
            _annotate_detail_url(queue_a.id, item_a.id),
            user=actor,
            organization=organization,
            workspace=None,
        )
        assert denied.status_code == status.HTTP_404_NOT_FOUND

    # Marked no_workspace_access requests read no items even for an org owner.
    marked = _dispatch_annotate_detail(
        _annotate_detail_url(queue_a.id, item_a.id),
        user=user,
        organization=organization,
        workspace=None,
        no_workspace_access=True,
    )
    assert marked.status_code == status.HTTP_404_NOT_FOUND

    # Seatless member through full JWT HTTP auth receives 403 NO_WORKSPACE_ACCESS.
    seatless = _create_seatless_member(organization)
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": seatless.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    seatless_resp = _jwt_get(client, _annotate_detail_url(queue_a.id, item_a.id))
    assert seatless_resp.status_code == status.HTTP_403_FORBIDDEN
    assert seatless_resp.json().get("code") == NO_WORKSPACE_ACCESS_CODE

    # Org owner without a workspace reads items in their own org only.
    other_org = Organization.objects.create(name=f"Guard Other {uuid.uuid4().hex[:8]}")
    other_ws = _create_workspace(other_org, user, name="WS-GuardOther")
    other_queue = _create_queue(other_org, other_ws, name="Guard Other Queue")
    other_item = _create_item(other_queue)

    for queue, item in ((queue_a, item_a), (queue_b, item_b)):
        owner_ok = _dispatch_annotate_detail(
            _annotate_detail_url(queue.id, item.id),
            user=user,
            organization=organization,
            workspace=None,
        )
        assert owner_ok.status_code == status.HTTP_200_OK, owner_ok.data
        assert _result(owner_ok)["item"]["id"] == str(item.id)

    owner_other_org = _dispatch_annotate_detail(
        _annotate_detail_url(other_queue.id, other_item.id),
        user=user,
        organization=organization,
        workspace=None,
    )
    assert owner_other_org.status_code == status.HTTP_404_NOT_FOUND

    # Request carrying a workspace from another organization is rejected.
    cross_org_ws = _dispatch_annotate_detail(
        _annotate_detail_url(queue_a.id, item_a.id),
        user=user,
        organization=organization,
        workspace=other_ws,
    )
    assert cross_org_ws.status_code == status.HTTP_404_NOT_FOUND
