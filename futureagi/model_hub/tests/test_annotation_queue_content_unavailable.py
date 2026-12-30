"""What an annotation queue answers while its spans cannot be read.

An export fails as unavailable: a span that could not be read is never exported
as deleted. The score locators (``span_locators_for_queue_item``, used by
annotation submit and import) need only a span's trace and project ids, and a
failed read never fails the score write.
"""

from unittest import mock

import pytest
from rest_framework import status

from model_hub.models.annotation_queues import QueueItem
from model_hub.tests.test_annotation_queues_ch_sources import (
    CH_READER_PATH,
    QUEUE_URL,
    _make_chspan,
    _MultiSpanReaderCM,
    _project,
    _queue,
    _span_item,
)
from model_hub.utils.annotation_queue_helpers import span_locators_for_queue_item
from tracer.services.trajectdb import TrajectDbConnectionError

pytestmark = pytest.mark.django_db


class _UnreachableReaderCM(_MultiSpanReaderCM):
    """The span reader while TrajectDB cannot be reached."""

    def _unreachable(self, *_args, **_kwargs):
        raise TrajectDbConnectionError("Connection refused")

    list_by_ids = get = roots_by_trace_ids = _unreachable
    newest_span_projects = scope_by_ids = _unreachable


def test_an_export_of_unreadable_spans_is_unavailable(
    auth_client, organization, workspace, user
):
    project = _project(organization, workspace)
    queue = _queue(organization, workspace, user, project)
    spans = [_make_chspan(project_id=project.id) for _ in range(2)]
    for span in spans:
        _span_item(organization, workspace, queue, span, project)

    with mock.patch(CH_READER_PATH, return_value=_UnreachableReaderCM(spans)):
        resp = auth_client.get(
            f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
        )

    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.data
    assert resp.data["message"] == "Export is temporarily unavailable. Please retry."


@pytest.mark.parametrize("readable", [True, False])
def test_score_locators_do_not_fail_when_the_span_cannot_be_read(
    organization, workspace, user, readable
):
    project = _project(organization, workspace)
    span = _make_chspan(project_id=project.id)
    queue = _queue(organization, workspace, user, project)
    item = _span_item(organization, workspace, queue, span, project)
    # An item added before its trace id was recorded needs a source read.
    QueueItem.all_objects.filter(id=item.id).update(source_preview=None, metadata={})
    item.refresh_from_db()
    reader = _MultiSpanReaderCM if readable else _UnreachableReaderCM

    with mock.patch(CH_READER_PATH, return_value=reader([span])):
        trace_id, project_id = span_locators_for_queue_item(
            item, organization=organization, workspace=workspace
        )

    assert trace_id == (str(span.trace_id) if readable else None)
    assert str(project_id) == str(project.id)
