"""Annotation-queue exports never hand out a stored preview as span content.

A collector span whose input is only its stored preview (its trajectory
items could not be read: ``content_state`` records the side as missing) is:

- exported to JSON with the side marked (``content_unavailable`` plus the
  fixed preview prefix on the value);
- refused by export-to-dataset (no row is written for it, and the response
  reports the refused items), while the other items are still exported.

A span whose items are not readable yet (``TrajectoryHydrationUnavailable``)
is not a deleted span: the source reads raise, and both exports answer a
retryable 503 instead of writing blank rows or exporting the item as
deleted. Only the add path, which reads a source for its identity and status
alone, keeps its fail-open. A ClickHouse error that is not a trajectory read
error keeps the exports' fail-open read. The items list page marks such an
item (``content_pending``) and renders the rest, and the preview backfill
skips only the chunk that holds it.

A span whose content was rebuilt in full, and an inline span, export as
before. The CH reader is stubbed as in ``test_annotation_queues_ch_sources``.
"""

import uuid
from dataclasses import replace
from unittest import mock

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from model_hub.models.annotation_queues import QueueItem
from model_hub.models.choices import QueueItemSourceType, QueueItemStatus
from model_hub.models.develop_dataset import Cell, Dataset, Row
from model_hub.tests.test_annotation_queues_ch_sources import (
    CH_READER_PATH,
    QUEUE_URL,
    _make_chspan,
    _MultiSpanReaderCM,
    _project,
    _queue,
    _result,
    _span_item,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_HYDRATED,
    CONTENT_INLINE,
    CONTENT_MISSING,
    CONTENT_UNAVAILABLE_KEY,
    CSV_UNAVAILABLE_PREFIX,
    ENCODING_ITEMS_V1,
    TrajectoryHydrationUnavailable,
)

PREVIEW = "[preview]"
FULL_INPUT = '{"messages": [{"role": "user", "content": "the full question"}]}'


def _spans(project_id):
    """(missing, hydrated, inline) spans as the hydrating reader returns them."""
    missing = replace(
        _make_chspan(project_id=project_id),
        input=PREVIEW,
        payload_encoding=ENCODING_ITEMS_V1,
        content_state=(CONTENT_MISSING, CONTENT_INLINE),
    )
    hydrated = replace(
        _make_chspan(project_id=project_id),
        input=FULL_INPUT,
        payload_encoding=ENCODING_ITEMS_V1,
        content_state=(CONTENT_HYDRATED, CONTENT_INLINE),
    )
    inline = replace(_make_chspan(project_id=project_id), input=FULL_INPUT)
    return missing, hydrated, inline


class _ItemsNotVisibleReaderCM(_MultiSpanReaderCM):
    """The hydrating reader while an items_v1 span's items are not visible
    on this replica yet: every span read raises (retryable)."""

    def _not_yet_visible(self, *_args, **_kwargs):
        raise TrajectoryHydrationUnavailable("items_not_yet_visible")

    list_by_ids = get = roots_by_trace_ids = _not_yet_visible


class _OneSpanNotVisibleReaderCM(_MultiSpanReaderCM):
    """The hydrating reader while one items_v1 span's items are not visible on
    this replica yet: a batch read that includes that span raises."""

    def __init__(self, spans, lagging_id):
        super().__init__(spans)
        self._lagging_id = str(lagging_id)

    def list_by_ids(self, span_ids, **kwargs):
        if self._lagging_id in {str(span_id) for span_id in span_ids}:
            raise TrajectoryHydrationUnavailable("items_not_yet_visible")
        return super().list_by_ids(span_ids, **kwargs)


class _SpanReadsFailReaderCM(_MultiSpanReaderCM):
    """Every span read fails with a ClickHouse error that is not a trajectory
    read error."""

    def _unreachable(self, *_args, **_kwargs):
        raise RuntimeError("Code: 210. Connection refused")

    list_by_ids = get = roots_by_trace_ids = _unreachable


@pytest.mark.django_db
class TestExportMarksUnavailableContent:
    def test_json_export_marks_only_the_unavailable_side(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        spans = _spans(project.id)
        items = [
            _span_item(organization, workspace, queue, span, project) for span in spans
        ]

        with mock.patch(CH_READER_PATH, return_value=_MultiSpanReaderCM(list(spans))):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        by_item = {row["item_id"]: row["source"] for row in _result(resp)}
        missing, hydrated, inline = (by_item[str(item.id)] for item in items)

        assert missing[CONTENT_UNAVAILABLE_KEY] == ["input"]
        assert missing["input"] == CSV_UNAVAILABLE_PREFIX + PREVIEW
        # The output side is full content and stays unmarked.
        assert missing["output"] == {"role": "assistant", "content": "hello"}

        for source in (hydrated, inline):
            assert CONTENT_UNAVAILABLE_KEY not in source
            assert source["input"] == {
                "messages": [{"role": "user", "content": "the full question"}]
            }


@pytest.mark.django_db
class TestExportToDatasetRefusesUnavailableContent:
    def test_unavailable_row_is_refused_and_others_are_written(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        spans = _spans(project.id)
        items = [
            _span_item(
                organization,
                workspace,
                queue,
                span,
                project,
                status=QueueItemStatus.COMPLETED.value,
            )
            for span in spans
        ]

        with (
            mock.patch(CH_READER_PATH, return_value=_MultiSpanReaderCM(list(spans))),
            capture_logs() as logs,
        ):
            resp = auth_client.post(
                f"{QUEUE_URL}{queue.id}/export-to-dataset/",
                {
                    "dataset_name": "Unavailable content export",
                    "column_mapping": [
                        {"field": "input", "column": "input"},
                        {"field": "span_id", "column": "span_id"},
                    ],
                },
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        result = _result(resp)
        assert result["rows_created"] == 2
        # The refusal is reported to the caller, not only logged.
        assert result["rows_refused"] == 1
        assert result["refused_item_ids"] == [str(items[0].id)]

        rows = Row.objects.filter(dataset_id=result["dataset_id"], deleted=False)
        written = {row.metadata["queue_item_id"]: row for row in rows}
        assert set(written) == {str(items[1].id), str(items[2].id)}
        for item, span in zip(items[1:], spans[1:], strict=True):
            cells = {
                cell.column.name: cell.value
                for cell in Cell.objects.filter(
                    row=written[str(item.id)], deleted=False
                ).select_related("column")
            }
            assert cells["span_id"] == str(span.id)
            assert "the full question" in cells["input"]
            assert PREVIEW not in cells["input"]
        # No cell anywhere carries the preview.
        assert not Cell.objects.filter(
            dataset_id=result["dataset_id"], value__contains=PREVIEW
        ).exists()

        refused = [
            log
            for log in logs
            if log["event"] == "annotation_queue_export_content_unavailable"
        ]
        assert len(refused) == 1
        assert refused[0]["count"] == 1
        assert refused[0]["item_ids"] == [str(items[0].id)]


@pytest.mark.django_db
class TestPreviewBackfillSkipsUnavailableContent:
    def test_backfill_never_stamps_a_preview_of_unavailable_content(
        self, organization, workspace, user
    ):
        from model_hub.management.commands.backfill_queue_item_source_preview import (
            backfill_queue_item_source_previews,
        )

        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        spans = _spans(project.id)
        items = [
            _span_item(organization, workspace, queue, span, project) for span in spans
        ]
        QueueItem.all_objects.filter(id__in=[i.id for i in items]).update(
            source_preview=None
        )

        with mock.patch(CH_READER_PATH, return_value=_MultiSpanReaderCM(list(spans))):
            stamped, skipped, failed = backfill_queue_item_source_previews(
                queue_id=queue.id
            )

        assert (stamped, skipped, failed) == (2, 1, 0)
        for item in items:
            item.refresh_from_db()
        missing, hydrated, inline = items
        # Left NULL so the live read keeps marking it.
        assert missing.source_preview is None
        for item in (hydrated, inline):
            assert item.source_preview["type"] == "observation_span"
            assert CONTENT_UNAVAILABLE_KEY not in item.source_preview
            assert "the full question" in item.source_preview["input_preview"]


@pytest.mark.django_db
class TestItemsNotVisibleIsNotADeletedSource:
    def test_source_reads_raise_instead_of_reading_as_deleted(
        self, organization, workspace
    ):
        from model_hub.utils.annotation_queue_helpers import (
            _batch_ch_spans,
            _batch_ch_trace_roots,
            _ch_root_span_for_trace,
            _ch_span_for_item,
            _resolve_ch_source_object,
        )

        project = _project(organization, workspace)
        missing, hydrated, _inline = _spans(project.id)
        pid = str(project.id)

        # The hydrated items_v1 span resolves as itself.
        with mock.patch(CH_READER_PATH, return_value=_MultiSpanReaderCM([hydrated])):
            assert _ch_span_for_item(hydrated.id, project_ids=[pid]) == hydrated
            assert _batch_ch_spans([hydrated.id], project_id=pid) == {
                str(hydrated.id): hydrated
            }

        lagging = _ItemsNotVisibleReaderCM([missing])
        with mock.patch(CH_READER_PATH, return_value=lagging):
            for read in (
                lambda: _ch_span_for_item(missing.id, project_ids=[pid]),
                lambda: _ch_root_span_for_trace(missing.trace_id, project_ids=[pid]),
                lambda: _resolve_ch_source_object(
                    QueueItemSourceType.OBSERVATION_SPAN.value,
                    missing.id,
                    organization=organization,
                    workspace=workspace,
                    project_id=project.id,
                ),
                lambda: _batch_ch_spans([missing.id], project_id=pid),
                lambda: _batch_ch_trace_roots([missing.trace_id], project_id=pid),
            ):
                with pytest.raises(TrajectoryHydrationUnavailable):
                    read()
            # The add path reads a source for identity and status only: it
            # keeps the fail-open (no preview is persisted from it).
            assert (
                _batch_ch_spans([missing.id], project_id=pid, caller="add_items") == {}
            )

    def test_export_to_dataset_answers_503_and_writes_nothing(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        spans = _spans(project.id)
        for span in spans:
            _span_item(
                organization,
                workspace,
                queue,
                span,
                project,
                status=QueueItemStatus.COMPLETED.value,
            )

        with mock.patch(
            CH_READER_PATH, return_value=_ItemsNotVisibleReaderCM(list(spans))
        ):
            resp = auth_client.post(
                f"{QUEUE_URL}{queue.id}/export-to-dataset/",
                {
                    "dataset_name": "Items not visible export",
                    "column_mapping": [
                        {"field": "input", "column": "input"},
                        {"field": "span_id", "column": "span_id"},
                    ],
                },
                format="json",
            )

        # Retryable, and never blank rows or an empty new dataset.
        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.data
        assert resp["Retry-After"] == "5"
        assert not Dataset.objects.filter(name="Items not visible export").exists()
        assert not Row.objects.filter(metadata__queue_id=str(queue.id)).exists()

    def test_export_annotations_answers_503_not_deleted_items(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        spans = _spans(project.id)
        for span in spans:
            _span_item(organization, workspace, queue, span, project)

        with mock.patch(
            CH_READER_PATH, return_value=_ItemsNotVisibleReaderCM(list(spans))
        ):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.data
        assert resp["Retry-After"] == "5"

    def test_other_clickhouse_errors_fail_the_export_as_unavailable(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        spans = _spans(project.id)
        for span in spans:
            _span_item(organization, workspace, queue, span, project)

        # A ClickHouse outage fails the export too (the strict export read
        # cannot establish its sources), never exports the items as deleted.
        # It is the export's own 503, not the trajectory store's.
        with mock.patch(
            CH_READER_PATH, return_value=_SpanReadsFailReaderCM(list(spans))
        ):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.data
        assert "Retry-After" not in resp
        assert (
            resp.data["message"] == "Export is temporarily unavailable. Please retry."
        )


@pytest.mark.django_db
class TestQueueItemListShowsAnUnreadableItem:
    def test_one_item_not_visible_yet_does_not_fail_the_page(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        spans = _spans(project.id)
        items = [
            _span_item(organization, workspace, queue, span, project) for span in spans
        ]
        QueueItem.all_objects.filter(id__in=[i.id for i in items]).update(
            source_preview=None
        )
        lagging = _OneSpanNotVisibleReaderCM(list(spans), spans[0].id)

        with mock.patch(CH_READER_PATH, return_value=lagging):
            resp = auth_client.get(f"{QUEUE_URL}{queue.id}/items/", {"limit": 50})

        assert resp.status_code == status.HTTP_200_OK, resp.data
        previews = {row["id"]: row["source_preview"] for row in resp.data["results"]}
        # Marked as not readable yet: never deleted, never the preview.
        pending = previews[str(items[0].id)]
        assert pending["content_pending"] is True
        assert pending[CONTENT_UNAVAILABLE_KEY] == ["input", "output"]
        assert "deleted" not in pending
        assert PREVIEW not in str(pending)
        # The rest of the page renders as usual.
        for item in items[1:]:
            preview = previews[str(item.id)]
            assert preview["type"] == "observation_span"
            assert "the full question" in preview["input_preview"]


@pytest.mark.django_db
class TestPreviewBackfillSkipsOnlyAnUnreadableChunk:
    def test_the_group_continues_after_a_chunk_not_visible_yet(
        self, organization, workspace, user
    ):
        from model_hub.management.commands.backfill_queue_item_source_preview import (
            backfill_queue_item_source_previews,
        )

        project = _project(organization, workspace)
        queue = _queue(organization, workspace, user, project)
        _missing, hydrated, inline = _spans(project.id)
        unreadable = _make_chspan(project_id=project.id)
        # The lowest id: the group's first chunk is the unreadable one.
        first = QueueItem.objects.create(
            id=uuid.UUID(int=1),
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=unreadable.id,
            project=project,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.PENDING.value,
        )
        others = [
            _span_item(organization, workspace, queue, span, project)
            for span in (hydrated, inline)
        ]
        QueueItem.all_objects.filter(queue=queue).update(source_preview=None)
        reader = _OneSpanNotVisibleReaderCM(
            [unreadable, hydrated, inline], unreadable.id
        )

        with mock.patch(CH_READER_PATH, return_value=reader):
            stamped, skipped, failed = backfill_queue_item_source_previews(
                queue_id=queue.id, chunk_size=1
            )

        # Only that chunk failed; the next chunks of the group were stamped.
        assert (stamped, skipped, failed) == (2, 0, 1)
        first.refresh_from_db()
        assert first.source_preview is None
        for item in others:
            item.refresh_from_db()
            assert "the full question" in item.source_preview["input_preview"]
