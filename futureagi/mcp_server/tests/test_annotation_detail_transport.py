"""Queue item reads and reservations over Streamable HTTP."""

import pytest

from mcp_server.oauth_utils import generate_oauth_token
from mcp_server.tests.test_streamable_transport import (
    oauth_protocol_client as oauth_protocol_client,
)
from mcp_server.tests.test_streamable_transport import (
    protocol_client as protocol_client,
)
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemAssignment,
)
from model_hub.tests.test_annotation_workflow_api import _create_workspace_viewer_user
from model_hub.tests.test_annotation_workflow_api import dataset_rows as dataset_rows
from model_hub.tests.test_annotation_workflow_api import label as label

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def manual_item(organization, workspace, user, label, dataset_rows):
    queue = AnnotationQueue.objects.create(
        name="Manual review",
        organization=organization,
        workspace=workspace,
        created_by=user,
        auto_assign=False,
        status="active",
    )
    AnnotationQueueLabel.objects.create(queue=queue, label=label)
    item = QueueItem.objects.create(
        queue=queue,
        organization=organization,
        workspace=workspace,
        source_type="dataset_row",
        dataset_row=dataset_rows[1][0],
    )
    tokens = []
    for prefix in ("assigned", "unassigned"):
        viewer = _create_workspace_viewer_user(
            organization, workspace, email_prefix=prefix
        )
        AnnotationQueueAnnotator.objects.create(
            queue=queue, user=viewer, role="annotator", roles=["annotator"]
        )
        if prefix == "assigned":
            QueueItemAssignment.objects.create(queue_item=item, user=viewer)
        token, _ = generate_oauth_token(
            viewer.pk,
            organization.pk,
            workspace.pk,
            "queue-client",
            "annotations",
            session_hash=viewer.get_session_auth_hash(),
        )
        tokens.append(token)
    return item, tokens


async def _reservation(item):
    await item.arefresh_from_db()
    return item.reserved_by_id, item.reserved_at, item.reservation_expires_at


async def test_annotation_detail_read_checks_assignment_without_reserving(
    manual_item, label, oauth_protocol_client
):
    item, (assigned, unassigned) = manual_item
    args = {"queue_id": str(item.queue_id), "id": str(item.id)}
    async with oauth_protocol_client(token=assigned) as client:
        for options in ({}, {"reserve": False}):
            detail = await client.call_tool(
                "get_annotation_item_detail", args | options
            )
            assert not detail.isError, detail
            [returned] = detail.structuredContent["labels"]
            assert returned["label_id"] == str(label.id)
            assert returned["settings"] == label.settings
            assert await _reservation(item) == (None, None, None)

    async with oauth_protocol_client(token=unassigned) as client:
        denied = await client.call_tool("get_annotation_item_detail", args)
    assert denied.isError
    error = denied.structuredContent["error"]
    assert error["code"] == "HTTP_403"
    assert "assigned to another annotator" in error["message"]
    assert await _reservation(item) == (None, None, None)


async def test_annotation_detail_reservation_requires_workspace_write(
    manual_item, oauth_protocol_client, protocol_client, user
):
    item, (assigned, _) = manual_item
    args = {"queue_id": str(item.queue_id), "id": str(item.id), "reserve": True}
    async with oauth_protocol_client(token=assigned) as client:
        denied = await client.call_tool("get_annotation_item_detail", args)
    assert denied.isError
    assert denied.structuredContent["error"]["code"] == "HTTP_403"
    assert await _reservation(item) == (None, None, None)

    async with protocol_client() as client:
        reserved = await client.call_tool("get_annotation_item_detail", args)
    assert not reserved.isError, reserved
    owner, start, expiry = await _reservation(item)
    assert owner == user.pk
    assert start is not None and expiry > start
