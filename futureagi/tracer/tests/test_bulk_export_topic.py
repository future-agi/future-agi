"""Unit tests for topic-filtered Observe bulk exports."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import serializers

from tracer.models.bulk_export import BulkExportJob
from tracer.serializers.bulk_export import validate_export_query
from tracer.services.bulk_export import read_observe_page
from tracer.services.bulk_export_topic import (
    EXPORT_TOPIC_MAX_IDS,
    TopicFilterUnavailable,
    TopicOverCap,
    effective_window,
    resolve_topic_filter,
    resolve_topic_filter_within_cap,
    topic_too_large_message,
)
from tracer.services.export_destination import ExportConfigurationError


@pytest.mark.unit
def test_validate_export_query_accepts_topic_for_traces_and_sessions_only():
    project_id = uuid.uuid4()
    topic = f"intent:{uuid.uuid4()}"

    traces = validate_export_query(
        "traces", {"filters": [], "attribute_keys": [], "topic": topic}, project_id
    )
    assert traces["topic"] == topic

    sessions = validate_export_query(
        "sessions", {"filters": [], "topic": topic}, project_id
    )
    assert sessions["topic"] == topic

    with pytest.raises(serializers.ValidationError):
        validate_export_query("spans", {"filters": [], "topic": topic}, project_id)


@pytest.mark.unit
def test_effective_window_intersects_multiple_date_filters():
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    filters = [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_op": "between",
                "filter_value": [
                    "2026-12-01T00:00:00Z",
                    "2026-12-20T00:00:00Z",
                ],
            },
        },
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_op": "between",
                "filter_value": [
                    "2026-12-10T00:00:00Z",
                    "2026-12-15T00:00:00Z",
                ],
            },
        },
    ]
    lo, hi = effective_window(filters, now=now)
    assert lo == datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    assert hi == datetime(2026, 12, 15, 0, 0, tzinfo=UTC)


@pytest.mark.unit
def test_resolve_topic_filter_raises_when_topics_disabled():
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    with patch("tracer.services.topics.gate.topics_enabled", return_value=False):
        with pytest.raises(TopicFilterUnavailable):
            resolve_topic_filter(
                SimpleNamespace(),
                str(uuid.uuid4()),
                f"intent:{uuid.uuid4()}",
                (now, now),
                EXPORT_TOPIC_MAX_IDS["traces"],
            )


@pytest.mark.unit
def test_read_observe_page_pins_topic_entries_and_fails_on_truncation():
    project_id = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4())
    workspace = SimpleNamespace(
        id=uuid.uuid4(),
        deleted=False,
        is_active=True,
        organization_id=org.id,
    )
    user = SimpleNamespace(
        is_active=True,
        can_access_organization=lambda _o: True,
        can_access_workspace=lambda _w: True,
        has_global_workspace_access=lambda _o: True,
    )
    project = SimpleNamespace(
        pk=project_id,
        id=project_id,
        organization=org,
        organization_id=org.id,
        workspace=workspace,
    )
    topic = f"intent:{uuid.uuid4()}"
    job = SimpleNamespace(
        project=project,
        project_id=project_id,
        created_by=user,
        row_type="traces",
        filters={"filters": [], "attribute_keys": [], "topic": topic},
    )
    pinned_entry = {
        "column_id": "trace_id",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": ["trace-1"],
        },
    }
    captured_options: list[dict] = []

    def fake_list(_view, request_obj, **_kwargs):
        captured_options.append(dict(request_obj.validated_query_data))
        return SimpleNamespace(
            status_code=200,
            data={"result": {"table": [], "config": [], "metadata": {}}},
        )

    fake_qs = MagicMock()
    fake_qs.filter.return_value.exists.return_value = True

    with (
        patch(
            "tracer.utils.workspace_scope.project_queryset_for_request",
            return_value=fake_qs,
        ),
        patch(
            "tracer.services.bulk_export_topic.resolve_topic_filter",
            return_value=([pinned_entry], {"topic_filter": {"truncated": False}}),
        ) as mock_resolve,
        patch(
            "tracer.views.trace.TraceView.list_traces_of_session",
            new=fake_list,
        ),
    ):
        read_observe_page(job, None)
        read_observe_page(job, cursor="next-cursor")

    assert mock_resolve.call_count == 1
    assert len(captured_options) == 2
    assert "topic" not in captured_options[0]
    assert captured_options[0]["filters"] == [pinned_entry]
    assert captured_options[1]["filters"] == [pinned_entry]

    truncated_job = SimpleNamespace(
        project=project,
        project_id=project_id,
        created_by=user,
        row_type="traces",
        filters={"filters": [], "attribute_keys": [], "topic": topic},
    )
    cap = EXPORT_TOPIC_MAX_IDS["traces"]
    with (
        patch(
            "tracer.utils.workspace_scope.project_queryset_for_request",
            return_value=fake_qs,
        ),
        patch(
            "tracer.services.bulk_export_topic.resolve_topic_filter",
            return_value=([pinned_entry], {"topic_filter": {"truncated": True}}),
        ),
    ):
        with pytest.raises(ExportConfigurationError) as exc_info:
            read_observe_page(truncated_job, None)
    assert str(exc_info.value) == topic_too_large_message(cap)


@pytest.mark.unit
def test_resolve_topic_filter_within_cap_raises_over_cap():
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    entry = {"column_id": "trace_id", "filter_config": {"filter_value": ["t1"]}}
    args = (SimpleNamespace(), str(uuid.uuid4()), f"intent:{uuid.uuid4()}", (now, now))

    with patch(
        "tracer.services.bulk_export_topic.resolve_topic_filter",
        return_value=([entry], {"topic_filter": {"truncated": True}}),
    ):
        with pytest.raises(TopicOverCap) as exc_info:
            resolve_topic_filter_within_cap(*args, 7)
    assert exc_info.value.cap == 7
    assert isinstance(exc_info.value, TopicFilterUnavailable)

    with patch(
        "tracer.services.bulk_export_topic.resolve_topic_filter",
        return_value=([entry], {"topic_filter": {"truncated": False}}),
    ) as mock_resolve:
        assert resolve_topic_filter_within_cap(*args, 7) == [entry]
    assert mock_resolve.call_args.args == (*args, 7)


@pytest.mark.unit
def test_topic_too_large_message_export_text_unchanged():
    cap = 1500
    assert topic_too_large_message(cap) == (
        "This topic has more than 1,500 units in the export window. "
        "Narrow the date range and export again."
    )
    text = topic_too_large_message(cap, where="list's window", retry="try again")
    assert text == (
        "This topic has more than 1,500 units in the list's window. "
        "Narrow the date range and try again."
    )


@pytest.mark.django_db
@pytest.mark.parametrize("truncated", [True, False], ids=["over_cap", "unavailable"])
def test_export_create_view_refuses_a_topic_it_cannot_export(
    auth_client, observe_project, truncated
):
    topic = f"intent:{uuid.uuid4()}"
    resolved = (
        {"return_value": ([], {"topic_filter": {"truncated": True}})}
        if truncated
        else {"side_effect": TopicFilterUnavailable("Topic is unknown or malformed.")}
    )

    with (
        patch("tracer.services.bulk_export_topic.resolve_topic_filter", **resolved),
        patch("tracer.views.bulk_export.process_bulk_export.delay") as mock_delay,
    ):
        response = auth_client.post(
            "/tracer/bulk-exports/",
            {
                "project_id": str(observe_project.id),
                "row_type": "traces",
                "filters": {"filters": [], "attribute_keys": [], "topic": topic},
                "format": "csv",
            },
            format="json",
        )

    assert response.status_code == 400, response.content
    expected = (
        topic_too_large_message(EXPORT_TOPIC_MAX_IDS["traces"])
        if truncated
        else "This topic is not available for export."
    )
    assert expected in response.content.decode()
    assert not BulkExportJob.objects.filter(project=observe_project).exists()
    mock_delay.assert_not_called()
