"""Unit tests for server-side preview caps on the Observe sessions list."""

from __future__ import annotations

import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from simulate.utils.recording_visibility import preview_without_attachment_markers
from tracer.selectors.trace_filter_reads import BoundedFilterPage
from tracer.views.trace_session import (
    TraceSessionView,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a":"ok","fi.attachment.0":"uri…', '{"a":"ok","…'),
        ('{"a":"ok","fi\\u002eattachment.0":"uri…', '{"a":"ok","fi…'),
        ('{"a":"ok","fi%2Eattachment.0":"uri…', '{"a":"ok","fi…'),
        ('{"a":"ok","uri":"FI-ATTACHMENT:abc…', '{"a":"ok","uri":"…'),
    ],
)
def test_preview_without_attachment_markers_cuts_before_marker_in_json_text(
    raw, expected
):
    assert preview_without_attachment_markers(raw) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        123,
        None,
        ["fi.attachment.0"],
        '{"a":"ok","b":"plain…',
        "plain text with fi.attachment.0…",
        '"cut json string with fi.attachment.0…',
    ],
)
def test_preview_without_attachment_markers_leaves_non_matching_values_unchanged(
    value,
):
    assert preview_without_attachment_markers(value) == value


def _run_list_sessions_page(
    *,
    first_message,
    last_message,
    attribute_rows,
    content_unavailable=None,
    withheld_sessions=(),
    export=False,
):
    from tracer.services.trajectdb.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    project_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    start_time = datetime(2026, 7, 31, 12, 0)

    view = TraceSessionView.__new__(TraceSessionView)
    view._gm = SimpleNamespace(
        success_response=lambda payload: SimpleNamespace(
            status_code=200, data={"result": payload}
        ),
        custom_error_response=lambda status, message, code: SimpleNamespace(
            status_code=status, data={"message": message, "code": code}
        ),
        bad_request=lambda message: SimpleNamespace(
            status_code=400, data={"message": message}
        ),
    )
    organization = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        query_params={},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )

    builder = mock.MagicMock()
    builder.supports_candidate_first_page.return_value = export
    builder.supports_candidate_cursor_page.return_value = False
    builder.prefers_bounded_filter_page.return_value = False
    builder.supports_bounded_filter_scan.return_value = not export
    builder.recommended_filter_classify_batch_size.return_value = 50
    builder.build_candidate_page_query.return_value = ("candidate page", {})
    builder.build_page_hydration_query.return_value = ("page hydration", {})
    builder.expand_page_attribute_rows.return_value = [
        {"session_id": session_id, **row} for row in attribute_rows
    ]
    builder.format_sessions.side_effect = lambda rows, columns: [
        dict(zip(columns, row, strict=True)) for row in rows
    ]

    factory = mock.MagicMock(wraps=SessionListQueryBuilderV2)

    def _construct(**params):
        builder.page_number = params.get("page_number", 0)
        builder.page_size = params.get("page_size", 30)
        return builder

    factory.side_effect = _construct

    hydration_row = {
        "session_id": session_id,
        "session_start": start_time,
        "session_end": start_time,
        "duration": 0,
        "total_cost": 0,
        "total_tokens": 0,
        "traces_count": 1,
        "first_message": first_message,
        "last_message": last_message,
    }
    if content_unavailable is not None:
        hydration_row["content_unavailable"] = content_unavailable

    analytics = mock.MagicMock()

    def _execute_ch_query(query, *_args, **_kwargs):
        if query == "candidate page":
            return SimpleNamespace(
                data=[
                    {
                        "session_id": session_id,
                        "start_time": start_time,
                        "total_count": 1,
                    }
                ]
            )
        return SimpleNamespace(data=[hydration_row])

    analytics.execute_ch_query.side_effect = _execute_ch_query
    view._fetch_session_names = mock.MagicMock(return_value={})
    view._fetch_end_user_info = mock.MagicMock(return_value={})

    bounded = BoundedFilterPage(
        rows=[{"session_id": session_id, "start_time": start_time}],
        has_more=False,
        complete=True,
        status="complete",
        error_code=None,
        total_rows_lower_bound=1,
        elapsed_ms=5.0,
        query_count=1,
        rows_returned=1,
        result_payload_bytes=64,
        attempts=(),
    )

    with (
        mock.patch("tracer.views.trace_session.SessionListQueryBuilderV2", factory),
        mock.patch(
            "tracer.views.trace_session.read_bounded_filter_page",
            return_value=bounded,
        ),
        mock.patch(
            "tracer.views.trace_session._withheld_page_sessions",
            return_value=set(withheld_sessions),
        ),
        mock.patch(
            "tracer.views.trace_session.AnnotationsLabels.objects.filter",
            return_value=[],
        ),
    ):
        response = TraceSessionView._list_sessions_clickhouse(
            view,
            request,
            project_id=project_id,
            project=None,
            analytics=analytics,
            validated_data={
                "filters": [
                    {
                        "column_id": "final_status",
                        "filter_config": {
                            "col_type": "SPAN_ATTRIBUTE",
                            "filter_type": "text",
                            "filter_op": "in",
                            "filter_value": ["OK"],
                        },
                    }
                ],
                "sort_params": [],
                "page_number": 0,
                "page_size": 10,
            },
            export=export,
        )
    return session_id, response


