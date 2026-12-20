"""Regression tests for KB detail status aggregation and completed-queue review."""

import inspect
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from model_hub.models.choices import StatusType
from model_hub.views.annotation_queues import QueueItemViewSet
from model_hub.views.develop_dataset import ExistingKnowledgeBaseView


def _make_kb_queryset(file_rows, kb_status=StatusType.FAILED.value):
    """Build a minimal queryset double for ExistingKnowledgeBaseView.post."""
    now = datetime(2026, 12, 12, 0, 0, 0, tzinfo=UTC)

    class _FileQS:
        def __init__(self, rows):
            self._rows = list(rows)

        def filter(self, *args, **kwargs):
            rows = self._rows
            if "deleted" in kwargs:
                rows = [r for r in rows if r["deleted"] == kwargs["deleted"]]
            if "status" in kwargs:
                rows = [r for r in rows if r["status"] == kwargs["status"]]
            if "status__in" in kwargs:
                allowed = set(kwargs["status__in"])
                rows = [r for r in rows if r["status"] in allowed]
            return _FileQS(rows)

        def exclude(self, **kwargs):
            rows = self._rows
            if "status" in kwargs:
                rows = [r for r in rows if r["status"] != kwargs["status"]]
            return _FileQS(rows)

        def all(self):
            return self

        def count(self):
            return len(self._rows)

        def __iter__(self):
            return iter(self._rows)

    kb_obj = SimpleNamespace(
        id="kb-1",
        status=kb_status,
        updated_at=now,
        files=_FileQS(file_rows),
    )

    class _KBQS:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return kb_obj

        def __bool__(self):
            return True

    return _KBQS()


def _invoke_existing_kb_post(file_rows, kb_status=StatusType.FAILED.value):
    view = ExistingKnowledgeBaseView()
    request = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        user=SimpleNamespace(organization=SimpleNamespace(id="org-1")),
        validated_data={
            "kb_id": "kb-1",
            "search": None,
            "sort": [],
            "page_number": 0,
            "page_size": 10,
        },
    )
    serialized = [
        {
            "id": r["id"],
            "name": r["name"],
            "status": r["status"],
            "updated_at": "2026-12-12T00:00:00.000000Z",
            "updated_by": "Owner",
            "metadata": {"size": 128, "error": r.get("error")},
        }
        for r in file_rows
        if r["status"] != StatusType.DELETING.value
    ]
    kb_qs = _make_kb_queryset(file_rows, kb_status=kb_status)
    with (
        patch(
            "model_hub.views.develop_dataset.KnowledgeBaseFile.objects.prefetch_related",
            return_value=kb_qs,
        ),
        patch(
            "model_hub.views.develop_dataset.FileSerializer",
            return_value=SimpleNamespace(data=serialized),
        ),
    ):
        # Call unwrapped method body directly (bypassing validated_request decorator)
        raw_post = inspect.unwrap(ExistingKnowledgeBaseView.post)
        return raw_post(view, request)


def test_kb_detail_reports_failed_when_every_file_failed():
    resp = _invoke_existing_kb_post(
        [
            {
                "id": "f1",
                "name": "a.txt",
                "status": StatusType.FAILED.value,
                "deleted": False,
                "error": "embed failed",
            },
            {
                "id": "f2",
                "name": "b.md",
                "status": StatusType.FAILED.value,
                "deleted": False,
                "error": "unsupported",
            },
        ]
    )
    assert resp.status_code == 200
    result = resp.data["result"]
    assert result["status"] == StatusType.FAILED.value
    assert result["status_count"] == 2


def test_kb_detail_reports_partial_completed_when_mixed():
    resp = _invoke_existing_kb_post(
        [
            {
                "id": "f1",
                "name": "a.txt",
                "status": StatusType.COMPLETED.value,
                "deleted": False,
            },
            {
                "id": "f2",
                "name": "b.md",
                "status": StatusType.FAILED.value,
                "deleted": False,
                "error": "unsupported",
            },
        ],
        kb_status=StatusType.PARTIAL_COMPLETED.value,
    )
    assert resp.status_code == 200
    result = resp.data["result"]
    assert result["status"] == StatusType.PARTIAL_COMPLETED.value
    assert result["status_count"] == 1


def test_kb_detail_reports_completed_when_all_completed():
    resp = _invoke_existing_kb_post(
        [
            {
                "id": "f1",
                "name": "a.txt",
                "status": StatusType.COMPLETED.value,
                "deleted": False,
            },
        ],
        kb_status=StatusType.COMPLETED.value,
    )
    assert resp.status_code == 200
    result = resp.data["result"]
    assert result["status"] == StatusType.COMPLETED.value
    assert result["status_count"] == 0


def test_get_next_pending_item_keeps_scored_items_when_include_completed():
    source = inspect.getsource(QueueItemViewSet._get_next_pending_item)
    assert "if user and is_review_mode and not include_completed:" in source
