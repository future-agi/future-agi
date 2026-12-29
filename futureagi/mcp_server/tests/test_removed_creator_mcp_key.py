"""Workspace-bound MCP key seams for annotation detail and RL run tools."""

from uuid import uuid4

import pytest

from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_organization
from mcp_server import mcp_app
from mcp_server.api_executor import (
    APIExecutionError,
    MCPRequestContext,
    ensure_urlconf_loaded,
)
from mcp_server.generated_registry import registry
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemAssignment,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from simulate.models import HostedHarnessJob
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context, workspace_context

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _reset_request_context():
    clear_workspace_context()
    ensure_urlconf_loaded()
    yield
    mcp_app._clear_context()
    clear_workspace_context()


def _workspace(organization, created_by, *, name, is_default=False):
    return Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        created_by=created_by,
        is_active=True,
        is_default=is_default,
    )


def _grant(user, workspace, *, level):
    return create_workspace_membership(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(level),
        level=level,
        is_active=True,
    )


def _mcp_key(organization, workspace, user):
    return OrgApiKey.no_workspace_objects.create(
        name="MCP workspace key",
        organization=organization,
        workspace=workspace,
        type="mcp",
        user=user,
    )


def _authenticate(key, workspace_id=None):
    return mcp_app._authenticate_and_set_context(
        key.api_key, key.secret_key, workspace_id
    )


def _make_queue_item(organization, workspace, owner, *, assigned_to):
    with workspace_context(workspace=workspace, organization=organization, user=owner):
        label = AnnotationsLabels.objects.create(
            name="Sentiment",
            type="categorical",
            settings={
                "options": [{"label": "positive"}, {"label": "negative"}],
                "multi_choice": False,
                "rule_prompt": "",
                "auto_annotate": False,
                "strategy": None,
            },
            organization=organization,
            workspace=workspace,
        )
        dataset = Dataset.objects.create(
            name="Queue DS",
            organization=organization,
            workspace=workspace,
        )
        row = Row.objects.create(dataset=dataset, order=0)
        queue = AnnotationQueue.objects.create(
            name="Manual review",
            organization=organization,
            workspace=workspace,
            created_by=owner,
            auto_assign=False,
            status="active",
        )
        AnnotationQueueLabel.objects.create(queue=queue, label=label)
        item = QueueItem.objects.create(
            queue=queue,
            organization=organization,
            workspace=workspace,
            source_type="dataset_row",
            dataset_row=row,
        )
        AnnotationQueueAnnotator.objects.create(
            queue=queue,
            user=assigned_to,
            role="annotator",
            roles=["annotator"],
        )
        QueueItemAssignment.objects.create(queue_item=item, user=assigned_to)
    return queue, item, label


def _reservation(item):
    refreshed = QueueItem.no_workspace_objects.get(pk=item.pk)
    return (
        refreshed.reserved_by_id,
        refreshed.reserved_at,
        refreshed.reservation_expires_at,
    )


def _rl_run_args():
    return {
        "env_name": "missing@missing_base",
        "policy": {"base_url": "https://example.invalid/v1", "api_key": "k"},
        "trials": 1,
        "idempotency_key": str(uuid4()),
    }


@pytest.mark.parametrize(
    ("org_level", "workspace_level", "expected_status"),
    [
        (Level.VIEWER, Level.WORKSPACE_VIEWER, 403),
        (Level.MEMBER, Level.WORKSPACE_MEMBER, 404),
    ],
    ids=["viewer", "member"],
)
def test_annotation_detail_read_in_another_workspace_is_refused(
    org_level, workspace_level, expected_status
):
    org = make_organization()
    owner = add_user(org, level=Level.OWNER)
    default = _workspace(org, owner, name="Default workspace", is_default=True)
    bound = _workspace(org, owner, name="Bound workspace", is_default=False)
    actor = add_user(org, level=org_level)
    _grant(actor, bound, level=workspace_level)
    _grant(actor, default, level=workspace_level)
    queue, item, _ = _make_queue_item(org, default, owner, assigned_to=actor)
    key = _mcp_key(org, bound, actor)
    tool = registry.get("get_annotation_item_detail")
    assert tool is not None

    # The caller is an assigned annotator in ``default``; only the key's
    # binding to ``bound`` prevents reading the item from ``default``.
    context = _authenticate(key, str(default.id))
    assert context is not None
    assert context.workspace.id == bound.id

    with pytest.raises(APIExecutionError) as exc_info:
        mcp_app.executor.execute_sync(
            tool,
            {"queue_id": str(queue.id), "id": str(item.id)},
            context,
        )

    assert exc_info.value.status_code == expected_status
    assert _reservation(item) == (None, None, None)


def test_same_workspace_viewer_annotator_reads_annotation_detail():
    org = make_organization()
    owner = add_user(org, level=Level.OWNER)
    ws = _workspace(org, owner, name="Annotator workspace", is_default=False)
    viewer = add_user(org, level=Level.VIEWER)
    _grant(viewer, ws, level=Level.WORKSPACE_VIEWER)
    queue, item, label = _make_queue_item(org, ws, owner, assigned_to=viewer)
    key = _mcp_key(org, ws, viewer)
    tool = registry.get("get_annotation_item_detail")
    assert tool is not None

    context = _authenticate(key)
    assert context is not None
    assert context.workspace.id == ws.id

    args = {"queue_id": str(queue.id), "id": str(item.id)}
    for options in ({}, {"reserve": False}):
        detail = mcp_app.executor.execute_sync(tool, args | options, context)
        assert detail["item"]["id"] == str(item.id)
        assert detail["queue"]["id"] == str(queue.id)
        [returned] = detail["labels"]
        assert returned["label_id"] == str(label.id)
        assert returned["settings"] == label.settings
        assert _reservation(item) == (None, None, None)

    with pytest.raises(APIExecutionError) as exc_info:
        mcp_app.executor.execute_sync(tool, args | {"reserve": True}, context)
    assert exc_info.value.status_code == 403
    assert _reservation(item) == (None, None, None)


def test_bound_key_create_rl_run_naming_another_workspace_answers_403():
    org = make_organization()
    owner = add_user(org, level=Level.OWNER)
    default = _workspace(org, owner, name="Default workspace", is_default=True)
    bound = _workspace(org, owner, name="Bound workspace", is_default=False)
    key = _mcp_key(org, bound, owner)
    tool = registry.get("create_rl_run")
    assert tool is not None

    other_context = MCPRequestContext(
        user=owner, organization=org, workspace=default, api_key=key
    )
    with pytest.raises(APIExecutionError) as exc_info:
        mcp_app.executor.execute_sync(tool, _rl_run_args(), other_context)

    assert exc_info.value.status_code == 403
    assert not HostedHarnessJob.no_workspace_objects.filter(organization=org).exists()

    own_context = MCPRequestContext(
        user=owner, organization=org, workspace=bound, api_key=key
    )
    with pytest.raises(APIExecutionError) as own_exc:
        mcp_app.executor.execute_sync(tool, _rl_run_args(), own_context)

    assert own_exc.value.status_code == 404
    assert own_exc.value.data["error"] == "environment_not_found"


def test_unbound_member_key_create_rl_run_naming_other_workspace_answers_403():
    org = make_organization()
    owner = add_user(org, level=Level.OWNER)
    member = add_user(org, level=Level.MEMBER)
    own = _workspace(org, owner, name="Member workspace", is_default=True)
    other = _workspace(org, owner, name="Other workspace", is_default=False)
    _grant(member, own, level=Level.WORKSPACE_MEMBER)
    key = _mcp_key(org, None, member)
    assert key.workspace_id is None
    tool = registry.get("create_rl_run")
    assert tool is not None

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, str(other.id))

    other_context = MCPRequestContext(
        user=member, organization=org, workspace=other, api_key=key
    )
    with pytest.raises(APIExecutionError) as exc_info:
        mcp_app.executor.execute_sync(tool, _rl_run_args(), other_context)

    assert exc_info.value.status_code == 403
    assert not HostedHarnessJob.no_workspace_objects.filter(organization=org).exists()

    own_context = MCPRequestContext(
        user=member, organization=org, workspace=own, api_key=key
    )
    with pytest.raises(APIExecutionError) as own_exc:
        mcp_app.executor.execute_sync(tool, _rl_run_args(), own_context)

    assert own_exc.value.status_code == 404
    assert own_exc.value.data["error"] == "environment_not_found"


def test_bound_key_with_a_deactivated_workspace_answers_403():
    org = make_organization()
    owner = add_user(org, level=Level.OWNER)
    member = add_user(org, level=Level.MEMBER)
    bound = _workspace(org, owner, name="Bound workspace")
    preferred = _workspace(org, owner, name="Preferred workspace", is_default=True)
    _grant(member, bound, level=Level.WORKSPACE_MEMBER)
    _grant(member, preferred, level=Level.WORKSPACE_MEMBER)
    User.objects.filter(pk=member.pk).update(
        config={"orgWorkspaceMap": {str(org.id): str(preferred.id)}}
    )
    key = _mcp_key(org, bound, member)
    tool = registry.get("whoami")
    assert tool is not None

    # The context names no workspace, so the key alone decides which one is used.
    context = MCPRequestContext(
        user=member, organization=org, workspace=None, api_key=key
    )
    result = mcp_app.executor.execute_sync(tool, {}, context)
    assert result["default_workspace_id"] == str(bound.id)

    Workspace.no_workspace_objects.filter(pk=bound.pk).update(is_active=False)
    with pytest.raises(APIExecutionError) as exc_info:
        mcp_app.executor.execute_sync(tool, {}, context)

    assert exc_info.value.status_code == 403
    assert exc_info.value.data.code == "tenant_selection_unavailable"
