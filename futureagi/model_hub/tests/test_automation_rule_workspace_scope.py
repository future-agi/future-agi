"""Workspace scoping tests for annotation queue automation rules.

AutomationRule rows belong to a workspace through their parent
AnnotationQueue. Listing, retrieving, mutating, and invoking actions on
automation rules must only expose rules whose parent queue is visible in
the caller's organization and workspace.
"""

import importlib.util
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
)
from model_hub.models.choices import AnnotatorRole, QueueItemSourceType
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    create_workspace_viewer,
    jwt_workspace_client,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

pytestmark = pytest.mark.django_db

QUEUE_URL = "/model-hub/annotation-queues/"
PASSWORD = "testpassword123"


def _rules_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/automation-rules/"


def _rule_detail_url(queue_id, rule_id):
    return f"{QUEUE_URL}{queue_id}/automation-rules/{rule_id}/"


def _create_workspace(organization, creator, *, name, is_default=False):
    return Workspace.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )


def _create_queue(organization, workspace, *, name, deleted=False):
    return AnnotationQueue.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )


def _create_rule(queue, *, name):
    return AutomationRule.objects.create(
        name=name,
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        conditions={},
        enabled=True,
        organization=queue.organization,
    )


def _jwt_get(client, path):
    try:
        return client.get(path)
    finally:
        clear_workspace_context()


def _dispatch_request(
    method,
    path,
    *,
    user,
    organization,
    workspace,
    data=None,
    no_workspace_access=False,
):
    """Dispatch directly to the resolved view with explicit request scope."""
    clear_workspace_context()
    factory = APIRequestFactory()
    builder = getattr(factory, method)
    if data is None:
        request = builder(path)
    else:
        request = builder(path, data, format="json")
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


def _allow_automation_rule_entitlements():
    """Allow rule creation in EE shards while staying compatible with OSS stubs."""
    stack = ExitStack()
    try:
        has_entitlements = (
            importlib.util.find_spec("ee.usage.services.entitlements") is not None
        )
    except (ModuleNotFoundError, ValueError):
        # ValueError: OSS stub in root conftest has __spec__=None.
        has_entitlements = False
    if has_entitlements:
        stack.enter_context(
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                return_value=SimpleNamespace(allowed=True, reason=None),
            )
        )
    return stack


def _create_org_user(organization, *, email_prefix, name, org_level, org_role):
    member = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=name,
        organization=organization,
        organization_role=org_role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": org_role,
            "level": org_level,
            "is_active": True,
        },
    )
    return member


def _create_seatless_member(organization):
    return _create_org_user(
        organization,
        email_prefix="seatless",
        name="Seatless Member",
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
    )


@pytest.mark.parametrize(
    "user_factory",
    [
        pytest.param(create_workspace_member, id="member"),
        pytest.param(create_workspace_viewer, id="viewer"),
    ],
)
def test_workspace_member_and_viewer_see_only_own_workspace_rules(
    organization, user, user_factory
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-A")
    ws_b = _create_workspace(organization, user, name="WS-B")
    queue_a = _create_queue(organization, ws_a, name="Queue A")
    queue_b = _create_queue(organization, ws_b, name="Queue B")
    rule_a = _create_rule(queue_a, name="Rule in WS-A")
    rule_b = _create_rule(queue_b, name="Rule in WS-B")

    actor = user_factory(organization, ws_a, email_prefix="rule-scope")
    client = jwt_workspace_client(actor, organization, ws_a)

    # Control: caller reads rules on their own workspace's queue.
    own_list = _jwt_get(client, _rules_url(queue_a.id))
    assert own_list.status_code == status.HTTP_200_OK, own_list.data
    assert own_list.data["count"] == 1
    assert [row["id"] for row in own_list.data["results"]] == [str(rule_a.id)]

    own_detail = _jwt_get(client, _rule_detail_url(queue_a.id, rule_a.id))
    assert own_detail.status_code == status.HTTP_200_OK, own_detail.data
    assert own_detail.data["id"] == str(rule_a.id)

    # Other workspace: list is empty and retrieve is 404.
    other_list = _jwt_get(client, _rules_url(queue_b.id))
    assert other_list.status_code == status.HTTP_200_OK, other_list.data
    assert other_list.data["count"] == 0
    assert other_list.data["results"] == []

    other_detail = _jwt_get(client, _rule_detail_url(queue_b.id, rule_b.id))
    assert other_detail.status_code == status.HTTP_404_NOT_FOUND


def test_default_and_non_default_workspace_rule_visibility(
    organization, workspace, user
):
    clear_workspace_context()
    ws_other = _create_workspace(organization, user, name="WS-Other")
    queue_default = _create_queue(organization, workspace, name="Default Queue")
    queue_null = _create_queue(organization, None, name="Legacy Queue")
    queue_other = _create_queue(organization, ws_other, name="Other Queue")
    rule_default = _create_rule(queue_default, name="Default rule")
    rule_null = _create_rule(queue_null, name="Legacy rule")
    rule_other = _create_rule(queue_other, name="Other rule")

    default_member = create_workspace_member(
        organization, workspace, email_prefix="default-ws"
    )
    default_client = jwt_workspace_client(default_member, organization, workspace)

    # Default workspace sees default-workspace and null-workspace queues only.
    for queue, rule in ((queue_default, rule_default), (queue_null, rule_null)):
        listed = _jwt_get(default_client, _rules_url(queue.id))
        assert listed.status_code == status.HTTP_200_OK, listed.data
        assert [row["id"] for row in listed.data["results"]] == [str(rule.id)]

        detail = _jwt_get(default_client, _rule_detail_url(queue.id, rule.id))
        assert detail.status_code == status.HTTP_200_OK, detail.data

    other_list = _jwt_get(default_client, _rules_url(queue_other.id))
    assert other_list.status_code == status.HTTP_200_OK, other_list.data
    assert other_list.data["count"] == 0
    other_detail = _jwt_get(
        default_client, _rule_detail_url(queue_other.id, rule_other.id)
    )
    assert other_detail.status_code == status.HTTP_404_NOT_FOUND

    # Non-default workspace does not see default-workspace or null-workspace rules.
    other_member = create_workspace_member(
        organization, ws_other, email_prefix="other-ws"
    )
    other_client = jwt_workspace_client(other_member, organization, ws_other)

    own_list = _jwt_get(other_client, _rules_url(queue_other.id))
    assert own_list.status_code == status.HTTP_200_OK, own_list.data
    assert [row["id"] for row in own_list.data["results"]] == [str(rule_other.id)]

    for queue, rule in ((queue_default, rule_default), (queue_null, rule_null)):
        listed = _jwt_get(other_client, _rules_url(queue.id))
        assert listed.status_code == status.HTTP_200_OK, listed.data
        assert listed.data["count"] == 0

        detail = _jwt_get(other_client, _rule_detail_url(queue.id, rule.id))
        assert detail.status_code == status.HTTP_404_NOT_FOUND


def test_caller_without_workspace_reads_no_rules_below_admin(organization, user):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-NoWs")
    queue_a = _create_queue(organization, ws_a, name="NoWs Queue")
    rule_a = _create_rule(queue_a, name="Hidden rule")

    member = create_workspace_member(organization, ws_a, email_prefix="nows-mem")
    viewer = create_workspace_viewer(organization, ws_a, email_prefix="nows-view")

    # Direct view call with workspace=None for non-admin callers.
    for actor in (member, viewer):
        listed = _dispatch_request(
            "get",
            _rules_url(queue_a.id),
            user=actor,
            organization=organization,
            workspace=None,
        )
        assert listed.status_code == status.HTTP_200_OK, listed.data
        assert listed.data["count"] == 0
        assert listed.data["results"] == []

        detail = _dispatch_request(
            "get",
            _rule_detail_url(queue_a.id, rule_a.id),
            user=actor,
            organization=organization,
            workspace=None,
        )
        assert detail.status_code == status.HTTP_404_NOT_FOUND

    # Marked no_workspace_access request yields no rows even at the view layer.
    marked_list = _dispatch_request(
        "get",
        _rules_url(queue_a.id),
        user=user,
        organization=organization,
        workspace=None,
        no_workspace_access=True,
    )
    assert marked_list.status_code == status.HTTP_200_OK, marked_list.data
    assert marked_list.data["count"] == 0

    marked_detail = _dispatch_request(
        "get",
        _rule_detail_url(queue_a.id, rule_a.id),
        user=user,
        organization=organization,
        workspace=None,
        no_workspace_access=True,
    )
    assert marked_detail.status_code == status.HTTP_404_NOT_FOUND

    # Seatless member through full JWT authentication is rejected with 403.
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

    seatless_list = _jwt_get(client, _rules_url(queue_a.id))
    assert seatless_list.status_code == status.HTTP_403_FORBIDDEN
    assert seatless_list.json().get("code") == NO_WORKSPACE_ACCESS_CODE
    assert rule_a.name not in seatless_list.content.decode()

    seatless_detail = _jwt_get(client, _rule_detail_url(queue_a.id, rule_a.id))
    assert seatless_detail.status_code == status.HTTP_403_FORBIDDEN
    assert seatless_detail.json().get("code") == NO_WORKSPACE_ACCESS_CODE


@pytest.mark.parametrize(
    ("org_level", "org_role"),
    [
        pytest.param(Level.OWNER, OrganizationRoles.OWNER, id="owner"),
        pytest.param(Level.ADMIN, OrganizationRoles.ADMIN, id="admin"),
    ],
)
def test_org_admin_and_owner_without_workspace_read_own_org_rules(
    organization, user, org_level, org_role
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-OrgA")
    ws_b = _create_workspace(organization, user, name="WS-OrgB")
    queue_a = _create_queue(organization, ws_a, name="Org Queue A")
    queue_b = _create_queue(organization, ws_b, name="Org Queue B")
    rule_a = _create_rule(queue_a, name="Org Rule A")
    rule_b = _create_rule(queue_b, name="Org Rule B")

    other_org_name = f"Other Org {uuid.uuid4().hex[:8]}"
    other_org = Organization.objects.create(name=other_org_name)
    other_ws = _create_workspace(other_org, user, name="WS-OtherOrg")
    other_queue = _create_queue(other_org, other_ws, name="Other Org Queue")
    other_rule = _create_rule(other_queue, name="Other Org Rule")

    actor = _create_org_user(
        organization,
        email_prefix=f"nows-{org_role.lower()}",
        name=f"Org {org_role}",
        org_level=org_level,
        org_role=org_role,
    )

    # Organization Admin/Owner with active membership reads all org workspaces.
    for queue, rule in ((queue_a, rule_a), (queue_b, rule_b)):
        listed = _dispatch_request(
            "get",
            _rules_url(queue.id),
            user=actor,
            organization=organization,
            workspace=None,
        )
        assert listed.status_code == status.HTTP_200_OK, listed.data
        assert [row["id"] for row in listed.data["results"]] == [str(rule.id)]

        detail = _dispatch_request(
            "get",
            _rule_detail_url(queue.id, rule.id),
            user=actor,
            organization=organization,
            workspace=None,
        )
        assert detail.status_code == status.HTTP_200_OK, detail.data

    # Other organization remains invisible.
    other_list = _dispatch_request(
        "get",
        _rules_url(other_queue.id),
        user=actor,
        organization=organization,
        workspace=None,
    )
    assert other_list.status_code == status.HTTP_200_OK, other_list.data
    assert other_list.data["count"] == 0

    other_detail = _dispatch_request(
        "get",
        _rule_detail_url(other_queue.id, other_rule.id),
        user=actor,
        organization=organization,
        workspace=None,
    )
    assert other_detail.status_code == status.HTTP_404_NOT_FOUND

    # Legacy role without an active OrganizationMembership reads nothing.
    legacy_actor = User.objects.create_user(
        email=f"legacy-{org_role.lower()}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=f"Legacy {org_role}",
        organization=organization,
        organization_role=org_role,
    )
    legacy_list = _dispatch_request(
        "get",
        _rules_url(queue_a.id),
        user=legacy_actor,
        organization=organization,
        workspace=None,
    )
    assert legacy_list.status_code == status.HTTP_200_OK, legacy_list.data
    assert legacy_list.data["count"] == 0

    legacy_detail = _dispatch_request(
        "get",
        _rule_detail_url(queue_a.id, rule_a.id),
        user=legacy_actor,
        organization=organization,
        workspace=None,
    )
    assert legacy_detail.status_code == status.HTTP_404_NOT_FOUND


def test_archived_queue_and_mismatched_workspace_hide_rules(organization, user):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-Arch")
    archived_queue = _create_queue(
        organization, ws_a, name="Archived Queue", deleted=True
    )
    archived_rule = _create_rule(archived_queue, name="Archived Queue Rule")

    active_queue = _create_queue(organization, ws_a, name="Active Queue")
    active_rule = _create_rule(active_queue, name="Active Queue Rule")

    # Archived parent queue hides its rules from list and retrieve.
    archived_list = _dispatch_request(
        "get",
        _rules_url(archived_queue.id),
        user=user,
        organization=organization,
        workspace=ws_a,
    )
    assert archived_list.status_code == status.HTTP_200_OK, archived_list.data
    assert archived_list.data["count"] == 0

    archived_detail = _dispatch_request(
        "get",
        _rule_detail_url(archived_queue.id, archived_rule.id),
        user=user,
        organization=organization,
        workspace=ws_a,
    )
    assert archived_detail.status_code == status.HTTP_404_NOT_FOUND

    # Request carrying a workspace from another organization sees no rules.
    other_org_name = f"Mismatch Org {uuid.uuid4().hex[:8]}"
    other_org = Organization.objects.create(name=other_org_name)
    other_ws = _create_workspace(other_org, user, name="WS-Mismatch")

    mismatch_list = _dispatch_request(
        "get",
        _rules_url(active_queue.id),
        user=user,
        organization=organization,
        workspace=other_ws,
    )
    assert mismatch_list.status_code == status.HTTP_200_OK, mismatch_list.data
    assert mismatch_list.data["count"] == 0

    mismatch_detail = _dispatch_request(
        "get",
        _rule_detail_url(active_queue.id, active_rule.id),
        user=user,
        organization=organization,
        workspace=other_ws,
    )
    assert mismatch_detail.status_code == status.HTTP_404_NOT_FOUND


def test_write_and_action_endpoints_scope_parent_queue_to_request_workspace(
    organization, user
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-WriteA")
    ws_b = _create_workspace(organization, user, name="WS-WriteB")
    queue_b = _create_queue(organization, ws_b, name="Write Queue B")
    rule_b = _create_rule(queue_b, name="Original Rule Name")

    member = create_workspace_member(organization, ws_a, email_prefix="ws-write-a")
    ws_b_manager = create_workspace_member(
        organization, ws_b, email_prefix="ws-write-b"
    )
    for manager in (member, ws_b_manager):
        AnnotationQueueAnnotator.objects.create(
            queue=queue_b,
            user=manager,
            role=AnnotatorRole.MANAGER.value,
            roles=[AnnotatorRole.MANAGER.value],
        )

    # Create: cross-workspace 404 beside in-scope 201 control.
    with _allow_automation_rule_entitlements():
        create_resp = _dispatch_request(
            "post",
            _rules_url(queue_b.id),
            user=member,
            organization=organization,
            workspace=ws_a,
            data={
                "name": "Cross workspace rule",
                "source_type": QueueItemSourceType.TRACE.value,
                "conditions": {},
            },
        )
        assert create_resp.status_code == status.HTTP_404_NOT_FOUND

        own_create = _dispatch_request(
            "post",
            _rules_url(queue_b.id),
            user=ws_b_manager,
            organization=organization,
            workspace=ws_b,
            data={
                "name": "Created in own workspace",
                "source_type": QueueItemSourceType.TRACE.value,
                "conditions": {},
            },
        )
    assert own_create.status_code == status.HTTP_201_CREATED, own_create.data
    created_rule_id = own_create.data["id"]

    # Patch: cross-workspace 404 beside in-scope 200 control.
    patch_resp = _dispatch_request(
        "patch",
        _rule_detail_url(queue_b.id, rule_b.id),
        user=member,
        organization=organization,
        workspace=ws_a,
        data={"name": "Updated from wrong workspace"},
    )
    assert patch_resp.status_code == status.HTTP_404_NOT_FOUND
    rule_b.refresh_from_db()
    assert rule_b.name == "Original Rule Name"

    own_patch = _dispatch_request(
        "patch",
        _rule_detail_url(queue_b.id, rule_b.id),
        user=ws_b_manager,
        organization=organization,
        workspace=ws_b,
        data={"name": "Updated in own workspace"},
    )
    assert own_patch.status_code == status.HTTP_200_OK, own_patch.data
    rule_b.refresh_from_db()
    assert rule_b.name == "Updated in own workspace"

    # Evaluate and preview: cross-workspace 404s beside in-scope 200 controls.
    eval_result = {"matched": 0, "added": 0, "duplicates": 0}
    with patch(
        "model_hub.views.annotation_queues.evaluate_rule",
        return_value=eval_result,
    ):
        eval_resp = _dispatch_request(
            "post",
            f"{_rule_detail_url(queue_b.id, rule_b.id)}evaluate/",
            user=member,
            organization=organization,
            workspace=ws_a,
            data={},
        )
        assert eval_resp.status_code == status.HTTP_404_NOT_FOUND

        own_eval = _dispatch_request(
            "post",
            f"{_rule_detail_url(queue_b.id, rule_b.id)}evaluate/",
            user=ws_b_manager,
            organization=organization,
            workspace=ws_b,
            data={},
        )
        assert own_eval.status_code == status.HTTP_200_OK, own_eval.data
        assert own_eval.data["result"] == eval_result

        preview_resp = _dispatch_request(
            "get",
            f"{_rule_detail_url(queue_b.id, rule_b.id)}preview/",
            user=member,
            organization=organization,
            workspace=ws_a,
        )
        assert preview_resp.status_code == status.HTTP_404_NOT_FOUND

        own_preview = _dispatch_request(
            "get",
            f"{_rule_detail_url(queue_b.id, rule_b.id)}preview/",
            user=ws_b_manager,
            organization=organization,
            workspace=ws_b,
        )
        assert own_preview.status_code == status.HTTP_200_OK, own_preview.data
        assert own_preview.data["result"] == eval_result

    # Delete: cross-workspace 404 beside in-scope 204 control.
    delete_resp = _dispatch_request(
        "delete",
        _rule_detail_url(queue_b.id, rule_b.id),
        user=member,
        organization=organization,
        workspace=ws_a,
    )
    assert delete_resp.status_code == status.HTTP_404_NOT_FOUND
    rule_b.refresh_from_db()
    assert rule_b.deleted is False

    own_delete = _dispatch_request(
        "delete",
        _rule_detail_url(queue_b.id, created_rule_id),
        user=ws_b_manager,
        organization=organization,
        workspace=ws_b,
    )
    assert own_delete.status_code == status.HTTP_204_NO_CONTENT
    assert AutomationRule.all_objects.get(pk=created_rule_id).deleted is True


def test_evaluate_scheduler_failure_returns_fixed_message(organization, user):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-SchedErr")
    queue_a = _create_queue(organization, ws_a, name="SchedErr Queue")
    rule_a = _create_rule(queue_a, name="SchedErr Rule")

    manager = create_workspace_member(organization, ws_a, email_prefix="sched-err")
    AnnotationQueueAnnotator.objects.create(
        queue=queue_a,
        user=manager,
        role=AnnotatorRole.MANAGER.value,
        roles=[AnnotatorRole.MANAGER.value],
    )
    sentinel = f"internal-temporal-endpoint-{uuid.uuid4().hex}"

    with (
        capture_logs() as logs,
        patch(
            "model_hub.views.annotation_queues.evaluate_rule",
            return_value={"truncated": True},
        ),
        patch(
            "tfc.temporal.drop_in.runner.start_activity_sync",
            side_effect=RuntimeError(sentinel),
        ),
    ):
        resp = _dispatch_request(
            "post",
            f"{_rule_detail_url(queue_a.id, rule_a.id)}evaluate/",
            user=manager,
            organization=organization,
            workspace=ws_a,
            data={},
        )

    assert resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert resp.data["message"] == "Failed to schedule rule run. Please retry."
    assert resp.data["result"] == "Failed to schedule rule run. Please retry."
    assert sentinel not in str(resp.data)
    [logged] = [
        entry
        for entry in logs
        if entry["event"] == "automation_rule_manual_run_schedule_failed"
    ]
    assert logged["rule_id"] == str(rule_a.pk)
    assert logged["error"] == sentinel
