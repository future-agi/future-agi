import csv
import io
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest
from rest_framework import status

from tracer.serializers.topics_assignments import TraceVoiceCallListTopicQuerySerializer
from tracer.serializers.trace import (
    TraceExportQuerySerializer,
    TraceVoiceCallListQuerySerializer,
)
from tracer.tests import test_trace_bookmarks as bookmark_tests
from tracer.tests import test_traces_of_session_pagination as pagination_tests
from tracer.utils.helper import (
    FieldConfig,
    get_default_span_config,
    get_default_trace_config,
    update_column_config_based_on_eval_config,
)
from tracer.views.observation_span import ObservationSpanView
from tracer.views.trace import TraceView, _voice_call_export_projection
from tracer.views.trace_session import TraceSessionView

pytestmark = pytest.mark.unit

TRACE_EXPORT_URL = "/tracer/trace/get_trace_export_data/"


def _request(query_params):
    request = MagicMock()
    request.query_params = query_params
    request.validated_query_data = {}
    request.user.organization = SimpleNamespace(id="org-1")
    return request


def _rows(response):
    body = (
        b"".join(response.streaming_content)
        if getattr(response, "streaming", False)
        else response.content
    )
    return list(csv.reader(io.StringIO(body.decode())))


def test_trace_export_returns_bounded_csv_and_marks_partial_page():
    request = _request({"project_id": "00000000-0000-0000-0000-000000000001"})
    project = SimpleNamespace(name="Observe")
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": [{"trace_id": "trace-1", "cost": 1.25}],
                "metadata": {"has_more": True, "total_rows_is_lower_bound": True},
            }
        },
    )

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch(
            "tracer.views.trace._has_voice_conversation_roots", return_value=False
        ) as voice_detection,
        patch.object(TraceView, "list_traces_of_session", return_value=page) as listing,
    ):
        projects.return_value.filter.return_value.first.return_value = project
        response = TraceView().get_trace_export_data(request)

    assert response.status_code == status.HTTP_200_OK
    assert (
        response["Content-Disposition"] == 'attachment; filename="Observe_traces.csv"'
    )
    assert _rows(response) == [
        ["trace_id", "cost"],
        ["trace-1", "1.25"],
        [
            "# export truncated after 1 rows; refine filters to export a complete bounded page"
        ],
    ]
    list_request = listing.call_args.args[0]
    assert listing.call_args.kwargs == {
        "bounded_export": True,
        "read_deadline": ANY,
    }
    assert (
        voice_detection.call_args.kwargs["read_deadline"]
        is listing.call_args.kwargs["read_deadline"]
    )
    assert list_request is request


def test_trace_export_keeps_requested_attribute_header_when_page_has_no_value():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "attribute_keys": ["prompt_slug"],
    }
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": [{"trace_id": "trace-1"}],
                "metadata": {"has_more": False, "query_complete": True},
            }
        },
    )

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=False),
        patch.object(TraceView, "list_traces_of_session", return_value=page),
    ):
        projects.return_value.filter.return_value.first.return_value = SimpleNamespace(
            name="Observe"
        )
        view = TraceView()
        response = view.get_trace_export_data.__wrapped__(view, request)

    assert _rows(response) == [["trace_id", "prompt_slug"], ["trace-1", ""]]


EVAL_ID = "42789fb6-e1a8-4a61-b030-00ea1a412dfc"
OTHER_EVAL_ID = "7a1d0f7a-93a5-4f0e-8a5e-3a7e2d1c9b10"
LABEL_ID = "f701b069-6224-46e8-9c8f-5d2b8c1a7e33"


def _eval_columns(default_columns, *evals):
    """The list's columns with its evals, built as the trace and span lists do."""
    return update_column_config_based_on_eval_config(
        default_columns,
        [
            SimpleNamespace(
                id=eval_id,
                name=name,
                eval_template=SimpleNamespace(
                    id="template-1", choices=None, config={"output": output}
                ),
            )
            for eval_id, name, output in evals
        ],
        skip_choices=True,
        count_mode=True,
    )


def _export_traces(table, config):
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "attribute_keys": [],
    }
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": table,
                "config": config,
                "metadata": {"has_more": False, "query_complete": True},
            }
        },
    )
    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=False),
        patch.object(TraceView, "list_traces_of_session", return_value=page),
    ):
        projects.return_value.filter.return_value.first.return_value = SimpleNamespace(
            name="Observe"
        )
        view = TraceView()
        return view.get_trace_export_data.__wrapped__(view, request)


def test_trace_export_heads_eval_columns_with_the_names_the_table_shows():
    config = _eval_columns(
        get_default_trace_config(),
        (EVAL_ID, "clk_words", "Pass/Fail"),
        (OTHER_EVAL_ID, "Tone", "score"),
    )

    response = _export_traces(
        [{"trace_id": "trace-1", EVAL_ID: 88, OTHER_EVAL_ID: 0.5}], config
    )

    # Only the eval ids are replaced; the standard columns keep their keys.
    assert _rows(response) == [
        ["trace_id", "clk_words", "Avg. Tone"],
        ["trace-1", "88", "0.5"],
    ]


def test_trace_export_keeps_the_id_beside_a_name_two_columns_share():
    config = _eval_columns(
        get_default_trace_config(),
        (EVAL_ID, "status", "Pass/Fail"),
        (OTHER_EVAL_ID, "Tone", "Pass/Fail"),
        (LABEL_ID, "Tone", "Pass/Fail"),
    )

    response = _export_traces(
        [{"status": "OK", EVAL_ID: 1, OTHER_EVAL_ID: 2, LABEL_ID: 3}], config
    )

    assert _rows(response) == [
        [
            "status",
            f"status ({EVAL_ID})",
            f"Tone ({OTHER_EVAL_ID})",
            f"Tone ({LABEL_ID})",
        ],
        ["OK", "1", "2", "3"],
    ]


def test_span_export_heads_eval_columns_with_the_names_the_table_shows():
    first = _span_page([{"span_id": "span-1"}], next_cursor="c1")
    last = _span_page([{"span_id": "span-2", EVAL_ID: 88}])
    for page in (first, last):
        page.data["result"]["config"] = _eval_columns(
            get_default_span_config(include_user_fields=True),
            (EVAL_ID, "clk_words", "Pass/Fail"),
        )

    response, _listing = _export_spans([first, last])

    assert _rows(response) == [
        ["span_id", "clk_words"],
        ["span-1", ""],
        ["span-2", "88"],
    ]


def test_session_export_heads_label_columns_with_their_names():
    # A project saved before labels had columns, plus the label the list adds.
    config = [
        {"id": "session_id", "name": "Session Id", "is_visible": True},
        asdict(
            FieldConfig(
                id=LABEL_ID,
                name="Helpful?",
                group_by="Annotation Metrics",
                is_visible=True,
            )
        ),
    ]
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": [{"session_id": "session-1", LABEL_ID: None}],
                "config": config,
                "metadata": {"has_more": False, "query_complete": True},
            }
        },
    )
    with (
        patch.object(TraceSessionView, "list_sessions", return_value=page),
        patch("tracer.views.trace_session._project_queryset_for_request") as projects,
    ):
        projects.return_value.get.return_value = SimpleNamespace(name="Observe")
        response = TraceSessionView().get_trace_session_export_data(
            _request({"project_id": "00000000-0000-0000-0000-000000000001"})
        )

    assert _rows(response) == [["session_id", "Helpful?"], ["session-1", ""]]


def test_voice_trace_export_preserves_legacy_schema_on_one_bounded_page():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "attribute_keys": ["prompt_slug", "missing.attribute"],
    }
    project = SimpleNamespace(name="Voice")
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "count": 1,
            "count_is_lower_bound": True,
            "has_more": True,
            "query_complete": False,
            "results": [
                {
                    "id": "trace-1",
                    "call_id": "call-1",
                    "phone_number": "+15551234567",
                    "call_type": "inbound",
                    "status": "completed",
                    "started_at": "2026-08-11T12:00:00Z",
                    "ended_at": "2026-08-11T12:01:00Z",
                    "duration_seconds": 60,
                    "recording": {
                        "mono": {"combined_url": "https://example.test/mono.wav"},
                        "stereo_url": "https://example.test/stereo.wav",
                    },
                    "call_summary": "Resolved",
                    "overall_score": 0.9,
                    "response_time_ms": 250,
                    "cost_cents": 3.5,
                    "ended_reason": "customer-ended-call",
                    "transcript": [
                        {"role": "assistant", "content": "Hello"},
                        {"role": "user", "content": "Hi"},
                    ],
                    "prompt_slug": "agent_5_scores_narrative",
                    "eval_outputs": {
                        "eval-b": {
                            "name": "Quality",
                            "output": 88,
                            "reason": "Strong answer",
                        },
                        "eval-a": {
                            "name": "Accuracy",
                            "output": True,
                            "reason": "Grounded",
                        },
                    },
                }
            ],
            "_export_eval_names": ["Coverage", "Quality"],
        },
    )

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=True),
        patch.object(TraceView, "list_voice_calls", return_value=page) as listing,
    ):
        projects.return_value.filter.return_value.first.return_value = project
        view = TraceView()
        response = view.get_trace_export_data.__wrapped__(view, request)

    assert response.status_code == status.HTTP_200_OK
    assert (
        response["Content-Disposition"]
        == 'attachment; filename="Voice_voice_calls.csv"'
    )
    rows = _rows(response)
    assert rows[0] == [
        "ID",
        "Call ID",
        "Phone Number",
        "Call Type",
        "Status",
        "Started At",
        "Ended At",
        "Duration (s)",
        "Recording URL",
        "Stereo Recording URL",
        "Call Summary",
        "Overall Score",
        "Response Time (ms)",
        "Cost (cents)",
        "Ended Reason",
        "Transcript",
        "Accuracy",
        "Accuracy_reason",
        "Coverage",
        "Coverage_reason",
        "Quality",
        "Quality_reason",
        "prompt_slug",
        "missing.attribute",
    ]
    assert rows[1] == [
        "trace-1",
        "call-1",
        "'+15551234567",
        "inbound",
        "completed",
        "2026-08-11T12:00:00Z",
        "2026-08-11T12:01:00Z",
        "60",
        "https://example.test/mono.wav",
        "https://example.test/stereo.wav",
        "Resolved",
        "0.9",
        "250",
        "3.5",
        "customer-ended-call",
        "assistant: Hello\nuser: Hi",
        "True",
        "Grounded",
        "",
        "",
        "88",
        "Strong answer",
        "agent_5_scores_narrative",
        "",
    ]
    assert rows[-1] == [
        "# export truncated after 1 rows; refine filters to export a complete bounded page; candidate membership or ordering is inexact"
    ]
    listing.assert_called_once_with(
        request,
        bounded_export=True,
        read_deadline=ANY,
    )


def test_voice_export_writes_count_tiles_as_the_list_shows_them():
    rows, _fieldnames = _voice_call_export_projection(
        [
            {
                "id": "trace-1",
                "eval_outputs": {
                    "helpful": {
                        "name": "Helpful",
                        "output": 50.0,
                        "counts": {"pass": 1, "fail": 1},
                    },
                    "tone": {
                        "name": "Tone",
                        "output": ["neutral"],
                        "output_type": "str_list",
                        "counts": {"neutral": 1, "joy": 0},
                    },
                    "relevance": {"name": "Relevance", "output": 72.5},
                },
            }
        ]
    )

    assert rows[0]["Helpful"] == '{"pass": 1, "fail": 1}'
    assert rows[0]["Tone"] == '{"neutral": 1, "joy": 0}'
    assert rows[0]["Relevance"] == "72.5"


def test_simulator_voice_export_skips_the_expensive_modality_probe():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "attribute_keys": [],
    }
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "count": 1,
            "has_more": True,
            "query_complete": False,
            "results": [{"id": "trace-1"}],
        },
    )

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch(
            "tracer.views.trace._has_configured_voice_agent", return_value=True
        ) as configured_voice,
        patch(
            "tracer.views.trace._has_voice_conversation_roots",
            side_effect=AssertionError("simulator projects need no CH modality probe"),
        ) as voice_detection,
        patch.object(TraceView, "list_voice_calls", return_value=page) as listing,
    ):
        projects.return_value.filter.return_value.first.return_value = SimpleNamespace(
            id="00000000-0000-0000-0000-000000000001",
            name="Voice",
            source="simulator",
        )
        view = TraceView()
        response = view.get_trace_export_data.__wrapped__(view, request)

    assert response.status_code == status.HTTP_200_OK
    assert len(_rows(response)) == 3
    assert _rows(response)[-1][0].startswith("# export truncated after 1 rows")
    configured_voice.assert_called_once()
    voice_detection.assert_not_called()
    listing.assert_called_once_with(
        request,
        bounded_export=True,
        read_deadline=ANY,
    )


def test_configured_voice_signal_requires_a_voice_agent_not_source_alone():
    from tracer.views.trace import _has_configured_voice_agent

    project = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        source="simulator",
    )

    with patch(
        "simulate.models.agent_definition.AgentDefinition.objects.filter"
    ) as agents:
        agents.return_value.exists.return_value = False
        assert not _has_configured_voice_agent(project)

    agents.assert_called_once_with(
        deleted=False,
        agent_type="voice",
        observability_provider__deleted=False,
        observability_provider__project_id=project.id,
    )


def test_text_simulator_export_uses_the_legacy_voice_compatibility_probe():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "attribute_keys": [],
    }
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": [{"trace_id": "trace-1"}],
                "metadata": {"has_more": False, "query_complete": True},
            }
        },
    )

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch(
            "tracer.views.trace._has_configured_voice_agent", return_value=False
        ) as configured_voice,
        patch(
            "tracer.views.trace._has_voice_conversation_roots", return_value=False
        ) as voice_detection,
        patch.object(TraceView, "list_traces_of_session", return_value=page),
    ):
        project = SimpleNamespace(
            id="00000000-0000-0000-0000-000000000001",
            name="Text simulator",
            source="simulator",
        )
        projects.return_value.filter.return_value.first.return_value = project
        view = TraceView()
        response = view.get_trace_export_data.__wrapped__(view, request)

    assert _rows(response) == [["trace_id"], ["trace-1"]]
    configured_voice.assert_called_once_with(project)
    voice_detection.assert_called_once_with(
        str(project.id),
        read_deadline=ANY,
    )


def test_empty_voice_trace_export_still_has_legacy_headers():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "attribute_keys": ["prompt_slug"],
    }
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "count": 0,
            # Numbered voice responses intentionally report only a lower-bound
            # count even when the selector proves this page is exhausted. That
            # flag alone must not fabricate an export-truncation marker.
            "count_is_lower_bound": True,
            "has_more": False,
            "query_complete": True,
            "results": [],
        },
    )

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=True),
        patch.object(TraceView, "list_voice_calls", return_value=page),
    ):
        projects.return_value.filter.return_value.first.return_value = SimpleNamespace(
            name="Voice"
        )
        view = TraceView()
        response = view.get_trace_export_data.__wrapped__(view, request)

    assert _rows(response) == [
        [
            "ID",
            "Call ID",
            "Phone Number",
            "Call Type",
            "Status",
            "Started At",
            "Ended At",
            "Duration (s)",
            "Recording URL",
            "Stereo Recording URL",
            "Call Summary",
            "Overall Score",
            "Response Time (ms)",
            "Cost (cents)",
            "Ended Reason",
            "Transcript",
            "prompt_slug",
        ]
    ]


def test_trace_export_surfaces_voice_detection_read_failure_as_retryable():
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "attribute_keys": [],
    }

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch(
            "tracer.views.trace._has_voice_conversation_roots",
            side_effect=ReadDeadlineExceeded("bounded detection expired"),
        ),
    ):
        projects.return_value.filter.return_value.first.return_value = SimpleNamespace(
            name="Observe"
        )
        view = TraceView()
        response = view.get_trace_export_data.__wrapped__(view, request)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data["result"] == (
        "Trace export data is temporarily unavailable. Please retry."
    )


def test_voice_modality_detection_is_one_tightly_bounded_select():
    from tracer.views.trace import _has_voice_conversation_roots

    deadline = MagicMock()
    deadline.remaining_ms.return_value = 1_234
    analytics = MagicMock()
    analytics.execute_ch_query.return_value = SimpleNamespace(data=[{"present": 1}])

    with patch("tracer.views.trace.V2AnalyticsQueryService", return_value=analytics):
        assert _has_voice_conversation_roots(
            "00000000-0000-0000-0000-000000000001",
            read_deadline=deadline,
        )

    deadline.remaining_ms.assert_called_once_with(1_500)
    query, params = analytics.execute_ch_query.call_args.args
    assert query.startswith("SELECT 1 AS present FROM spans FINAL")
    assert query.endswith("LIMIT 1")
    assert params == {"project_id": "00000000-0000-0000-0000-000000000001"}
    kwargs = analytics.execute_ch_query.call_args.kwargs
    assert kwargs["timeout_ms"] == 1_234
    assert kwargs["settings"]["max_result_rows"] == 1
    assert kwargs["settings"]["max_bytes_to_read"] == 512 * 1024 * 1024


def test_bounded_csv_cells_are_stable_and_formula_safe():
    from tracer.utils.bounded_csv import bounded_page_csv_response

    response = bounded_page_csv_response(
        rows=[
            {
                "payload": {"z": 2, "a": [1, True]},
                "created_at": datetime(2026, 8, 11, 12, 30, tzinfo=UTC),
                "customer": "=SUM(1,1)",
                "empty": None,
            }
        ],
        filename="safe.csv",
    )

    assert _rows(response) == [
        ["payload", "created_at", "customer", "empty"],
        [
            '{"a":[1,true],"z":2}',
            "2026-08-11T12:30:00+00:00",
            "'=SUM(1,1)",
            "",
        ],
    ]


def test_bounded_csv_headers_are_formula_safe():
    from tracer.utils.bounded_csv import bounded_page_csv_response

    response = bounded_page_csv_response(
        rows=[{"=dangerous-header": "safe"}],
        fieldnames=["=dangerous-header"],
        filename="safe.csv",
    )

    assert _rows(response) == [["'=dangerous-header"], ["safe"]]


def test_trace_list_forces_export_bound_after_request_revalidation():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "page_number": 9,
        "page_size": 1,
    }
    project = SimpleNamespace(trace_type="observe")
    sentinel = object()

    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch("tracer.views.trace.V2AnalyticsQueryService"),
        patch.object(
            TraceView,
            "_list_traces_of_session_clickhouse",
            return_value=sentinel,
        ) as internal_list,
    ):
        projects.return_value.filter.return_value.first.return_value = project
        response = TraceView.list_traces_of_session.__wrapped__(
            TraceView(), request, bounded_export=True
        )

    assert response is sentinel
    internal_data = internal_list.call_args.args[2]
    assert internal_data["page_number"] == 0
    assert internal_data["page_size"] == 100
    assert internal_data["cursor_mode"] is False


def test_voice_list_forces_export_bound_and_retains_csv_fields():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "page": 9,
        "page_size": 1,
        "cursor_mode": True,
        "allow_sampled": False,
    }
    view = TraceView()
    view.request = request
    sentinel = object()

    with (
        patch("tracer.views.trace.request_project_queryset") as project_qs,
        patch("tracer.views.trace.V2AnalyticsQueryService"),
        patch.object(
            TraceView,
            "_list_voice_calls_clickhouse",
            return_value=sentinel,
        ) as internal_list,
    ):
        project_qs.return_value.filter.return_value.first.return_value = object()
        response = TraceView.list_voice_calls.__wrapped__(
            view, request, bounded_export=True
        )

    assert response is sentinel
    internal_data = internal_list.call_args.args[2]
    assert internal_data["page"] == 1
    assert internal_data["page_size"] == 100
    assert internal_data["cursor_mode"] is False
    assert internal_data["allow_sampled"] is True
    assert internal_list.call_args.kwargs == {
        "include_export_fields": True,
        "read_deadline": None,
    }


def test_span_list_forces_cursor_export_bound_after_request_revalidation():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "page_number": 9,
        "page_size": 1,
        "cursor_mode": False,
    }
    view = ObservationSpanView()
    view.request = request
    sentinel = object()

    with (
        patch("tracer.views.observation_span.Project.objects.get"),
        patch("tracer.views.observation_span.V2AnalyticsQueryService"),
        patch.object(
            ObservationSpanView,
            "_list_spans_clickhouse",
            return_value=sentinel,
        ) as internal_list,
    ):
        response = ObservationSpanView.list_spans_observe.__wrapped__(
            view, request, bounded_export=True
        )

    assert response is sentinel
    internal_data = internal_list.call_args.args[2]
    assert internal_data["page_number"] == 0
    assert internal_data["page_size"] == 20
    assert internal_data["cursor_mode"] is True


def test_session_list_forces_cursor_export_bound_after_request_revalidation():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "page_number": 9,
        "page_size": 1,
        "cursor_mode": False,
    }
    view = TraceSessionView()
    view.request = request
    project = SimpleNamespace(source="observe")
    sentinel = object()

    with (
        patch("tracer.views.trace_session._project_queryset_for_request") as projects,
        patch("tracer.views.trace_session.V2AnalyticsQueryService"),
        patch.object(
            TraceSessionView,
            "_build_bookmark_filter",
            return_value=None,
        ),
        patch.object(
            TraceSessionView,
            "_list_sessions_clickhouse",
            return_value=sentinel,
        ) as internal_list,
    ):
        projects.return_value.get.return_value = project
        response = TraceSessionView.list_sessions.__wrapped__(
            view, request, bounded_export=True
        )

    assert response is sentinel
    internal_data = internal_list.call_args.args[4]
    assert internal_data["page_number"] == 0
    assert internal_data["page_size"] == 20
    assert internal_data["cursor_mode"] is True


def test_span_export_propagates_list_failure_before_starting_csv():
    request = _request({"project_id": "00000000-0000-0000-0000-000000000001"})
    failure = SimpleNamespace(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    project = SimpleNamespace(name="Observe")
    with (
        patch("tracer.views.observation_span.Project.objects.filter") as projects,
        patch.object(
            ObservationSpanView, "list_spans_observe", return_value=failure
        ) as listing,
    ):
        projects.return_value.first.return_value = project
        response = ObservationSpanView().get_spans_export_data(request)

    assert response is failure
    assert listing.call_args.kwargs == {
        "bounded_export": True,
        "read_deadline": ANY,
        "export_cursor": None,
    }


def test_span_export_preserves_partial_hydrated_rows_and_marks_truncation():
    request = _request({"project_id": "00000000-0000-0000-0000-000000000001"})
    project = SimpleNamespace(name="Observe")
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": [
                    {
                        "span_id": "span-1",
                        "input": {"prompt": "classified"},
                        "output": {"answer": "hydrated"},
                    }
                ],
                "metadata": {
                    "has_more": True,
                    "query_complete": True,
                    "total_rows_is_lower_bound": True,
                },
            }
        },
    )

    with (
        patch("tracer.views.observation_span.Project.objects.filter") as projects,
        patch.object(
            ObservationSpanView, "list_spans_observe", return_value=page
        ) as listing,
    ):
        projects.return_value.first.return_value = project
        response = ObservationSpanView().get_spans_export_data(request)

    assert response.status_code == status.HTTP_200_OK
    assert _rows(response) == [
        ["span_id", "input", "output"],
        [
            "span-1",
            '{"prompt":"classified"}',
            '{"answer":"hydrated"}',
        ],
        [
            "# export truncated after 1 rows; refine filters to export a complete bounded page"
        ],
    ]
    assert listing.call_args.kwargs == {
        "bounded_export": True,
        "read_deadline": ANY,
        "export_cursor": None,
    }


def test_session_export_marks_lower_bound_page_in_band():
    request = _request({"project_id": "00000000-0000-0000-0000-000000000001"})
    project = SimpleNamespace(name="Observe")
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": [{"session_id": "session-1"}],
                "metadata": {"total_rows_is_lower_bound": True},
            }
        },
    )

    with (
        patch.object(TraceSessionView, "list_sessions", return_value=page) as listing,
        patch("tracer.views.trace_session._project_queryset_for_request") as projects,
    ):
        projects.return_value.get.return_value = project
        response = TraceSessionView().get_trace_session_export_data(request)

    assert response.status_code == status.HTTP_200_OK
    assert _rows(response)[-1][0].startswith("# export truncated after 1 rows")
    assert listing.call_args.kwargs == {"bounded_export": True}


def test_session_export_marks_inexact_cursor_partial_page_in_band():
    request = _request({"project_id": "00000000-0000-0000-0000-000000000001"})
    project = SimpleNamespace(name="Observe")
    page = SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": [
                    {
                        "session_id": "session-1",
                        "first_message": "classified",
                        "last_message": "hydrated",
                    }
                ],
                "metadata": {
                    "total_rows_exact": 21,
                    "total_rows_is_lower_bound": False,
                    "has_more": True,
                    "next_cursor": "signed-continuation",
                    "query_complete": True,
                    "query_exact": False,
                    "query_provenance": "spans_per_session_candidate",
                    "ordering_exact": False,
                },
            }
        },
    )

    with (
        patch.object(TraceSessionView, "list_sessions", return_value=page) as listing,
        patch("tracer.views.trace_session._project_queryset_for_request") as projects,
    ):
        projects.return_value.get.return_value = project
        response = TraceSessionView().get_trace_session_export_data(request)

    assert response.status_code == status.HTTP_200_OK
    assert _rows(response) == [
        ["session_id", "first_message", "last_message"],
        ["session-1", "classified", "hydrated"],
        [
            "# export truncated after 1 rows; refine filters to export a complete bounded page; candidate membership or ordering is inexact"
        ],
    ]
    assert listing.call_args.kwargs == {"bounded_export": True}


def test_bounded_csv_marks_inexact_candidate_order_without_truncation():
    from tracer.utils.bounded_csv import bounded_page_csv_response

    response = bounded_page_csv_response(
        rows=[{"session_id": "session-1"}],
        filename="sessions.csv",
        metadata={
            "has_more": False,
            "query_complete": True,
            "query_exact": True,
            "ordering_exact": False,
        },
    )

    assert _rows(response)[-1] == [
        "# export candidate membership or ordering is inexact; results are not an exact ordered population"
    ]


def _span_page(rows, *, next_cursor=None, **metadata):
    return SimpleNamespace(
        status_code=status.HTTP_200_OK,
        data={
            "result": {
                "table": rows,
                "metadata": {
                    "has_more": next_cursor is not None,
                    "next_cursor": next_cursor,
                    "query_complete": True,
                    **metadata,
                },
            }
        },
    )


def _export_spans(pages):
    request = _request({"project_id": "00000000-0000-0000-0000-000000000001"})
    with (
        patch("tracer.views.observation_span.Project.objects.filter") as projects,
        patch.object(
            ObservationSpanView, "list_spans_observe", side_effect=pages
        ) as listing,
    ):
        projects.return_value.first.return_value = SimpleNamespace(name="Observe")
        response = ObservationSpanView().get_spans_export_data(request)
    return response, listing


def test_span_export_walks_every_cursor_page_beyond_the_first():
    response, listing = _export_spans(
        [
            _span_page(
                [{"span_id": "span-1"}, {"span_id": "span-2"}], next_cursor="c1"
            ),
            _span_page([{"span_id": "span-3"}], next_cursor="c2"),
            _span_page([{"span_id": "span-4"}], total_rows=4, total_rows_exact=4),
        ]
    )

    assert response.status_code == status.HTTP_200_OK
    assert _rows(response) == [
        ["span_id"],
        ["span-1"],
        ["span-2"],
        ["span-3"],
        ["span-4"],
    ]
    calls = listing.call_args_list
    assert [call.kwargs["export_cursor"] for call in calls] == [None, "c1", "c2"]
    assert all(call.kwargs["bounded_export"] is True for call in calls)
    # One wall bounds the whole export, not one wall per page.
    deadlines = {id(call.kwargs["read_deadline"]) for call in calls}
    assert len(deadlines) == 1


def test_span_export_marks_truncation_at_the_row_cap(settings):
    settings.TRACER_SPAN_EXPORT_MAX_ROWS = 3
    response, listing = _export_spans(
        [
            _span_page(
                [{"span_id": "span-1"}, {"span_id": "span-2"}], next_cursor="c1"
            ),
            _span_page(
                [{"span_id": "span-3"}, {"span_id": "span-4"}], next_cursor="c2"
            ),
            _span_page([{"span_id": "never-read"}]),
        ]
    )

    assert _rows(response) == [
        ["span_id"],
        ["span-1"],
        ["span-2"],
        ["span-3"],
        [
            "# export truncated after 3 rows; refine filters to export a complete bounded page"
        ],
    ]
    assert listing.call_count == 2


def test_span_export_at_the_cap_with_no_more_rows_is_complete(settings):
    settings.TRACER_SPAN_EXPORT_MAX_ROWS = 2
    response, _listing = _export_spans(
        [_span_page([{"span_id": "span-1"}, {"span_id": "span-2"}])]
    )

    assert _rows(response) == [["span_id"], ["span-1"], ["span-2"]]


def test_span_export_bounds_cells_when_new_attributes_widen_earlier_pages():
    with patch("tracer.views.observation_span.SPAN_EXPORT_MAX_CELLS", 16):
        response, listing = _export_spans(
            [
                _span_page(
                    [{"span_id": "1", "a": 10}, {"span_id": "2", "a": 20}],
                    next_cursor="c1",
                ),
                _span_page(
                    [{"span_id": "3", "b": 30}, {"span_id": "4", "c": 40}],
                    next_cursor="c2",
                ),
                _span_page([{"span_id": "never-read"}]),
            ]
        )

    # Header + three rows use 12 cells. Adding column c would require 20,
    # even though the new row itself has only two keys.
    assert listing.call_count == 2
    assert _rows(response) == [
        ["span_id", "a", "b"],
        ["1", "10", ""],
        ["2", "20", ""],
        ["3", "", "30"],
        [
            "# export truncated after 3 rows; refine filters to export a complete bounded page"
        ],
    ]


def test_span_export_at_the_cell_limit_is_complete():
    with patch("tracer.views.observation_span.SPAN_EXPORT_MAX_CELLS", 6):
        response, _listing = _export_spans(
            [
                _span_page([{"span_id": "1", "a": 10}], next_cursor="c1"),
                _span_page([{"span_id": "2", "a": 20}]),
            ]
        )

    assert _rows(response) == [["span_id", "a"], ["1", "10"], ["2", "20"]]


def test_span_export_keeps_earlier_pages_when_a_later_page_fails():
    failure = SimpleNamespace(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    response, _listing = _export_spans(
        [_span_page([{"span_id": "span-1"}], next_cursor="c1"), failure]
    )

    assert response.status_code == status.HTTP_200_OK
    assert _rows(response) == [
        ["span_id"],
        ["span-1"],
        [
            "# export truncated after 1 rows; refine filters to export a complete bounded page"
        ],
    ]


@pytest.mark.parametrize(
    "scope_status",
    [
        # What the list view actually answers for a lost project, a cursor
        # that no longer verifies, or a lost filter principal.
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    ],
)
def test_span_export_fails_closed_when_a_later_page_loses_scope(scope_status):
    failure = SimpleNamespace(status_code=scope_status)
    response, _listing = _export_spans(
        [_span_page([{"span_id": "span-1"}], next_cursor="c1"), failure]
    )

    # No earlier rows are released once the scope check fails mid-walk.
    assert response is failure


def test_span_export_continues_when_page_and_request_walls_are_equal():
    with (
        patch("tracer.views.observation_span.SPAN_LIST_PAGE_WALL_MS", 60_000),
        patch("tracer.views.observation_span.SPAN_LIST_WALL_DEADLINE_MS", 60_000),
        patch("tracer.views.observation_span.ReadDeadline.elapsed_ms", return_value=10),
    ):
        response, listing = _export_spans(
            [
                _span_page([{"span_id": "span-1"}], next_cursor="c1"),
                _span_page([{"span_id": "span-2"}]),
            ]
        )

    assert [call.kwargs["export_cursor"] for call in listing.call_args_list] == [
        None,
        "c1",
    ]
    assert _rows(response) == [["span_id"], ["span-1"], ["span-2"]]


def test_span_export_marks_truncation_when_the_shared_deadline_is_exhausted():
    with (
        patch("tracer.views.observation_span.SPAN_LIST_WALL_DEADLINE_MS", 60_000),
        patch(
            "tracer.views.observation_span.ReadDeadline.elapsed_ms", return_value=60_000
        ),
    ):
        response, listing = _export_spans(
            [
                _span_page([{"span_id": "span-1"}], next_cursor="c1"),
                _span_page([{"span_id": "never-read"}]),
            ]
        )

    assert listing.call_count == 1
    assert _rows(response) == [
        ["span_id"],
        ["span-1"],
        [
            "# export truncated after 1 rows; refine filters to export a complete bounded page"
        ],
    ]


def test_span_export_resuming_an_empty_scan_checkpoint_finishes_without_a_marker():
    response, listing = _export_spans(
        [
            _span_page([{"span_id": "span-1"}], next_cursor="c1"),
            _span_page(
                [],
                next_cursor="c2",
                query_complete=False,
                query_exact=False,
                ordering_exact=False,
            ),
            _span_page([{"span_id": "span-2"}], query_exact=True, ordering_exact=True),
        ]
    )

    assert [call.kwargs["export_cursor"] for call in listing.call_args_list] == [
        None,
        "c1",
        "c2",
    ]
    assert _rows(response) == [["span_id"], ["span-1"], ["span-2"]]


@pytest.mark.parametrize("stop", ["deadline", "later-failure"])
def test_span_export_stopping_after_an_empty_checkpoint_is_not_inexact(stop):
    checkpoint = _span_page(
        [],
        next_cursor="c2",
        query_complete=False,
        query_exact=False,
        ordering_exact=False,
    )
    first = _span_page([{"span_id": "span-1"}], next_cursor="c1")
    if stop == "deadline":
        # The shared wall runs out once the checkpoint page has been read, so
        # the walk stops before page three.
        served = []

        def page(*_args, **_kwargs):
            served.append(1)
            return [first, checkpoint][len(served) - 1]

        with (
            patch("tracer.views.observation_span.SPAN_LIST_WALL_DEADLINE_MS", 60_000),
            patch(
                "tracer.views.observation_span.ReadDeadline.elapsed_ms",
                side_effect=lambda: 60_000 if len(served) >= 2 else 0,
            ),
        ):
            response, listing = _export_spans(page)
        assert listing.call_count == 2
    else:
        failure = SimpleNamespace(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
        response, _listing = _export_spans([first, checkpoint, failure])

    # Truncated, but the only exported row came from an exact page.
    assert _rows(response) == [
        ["span_id"],
        ["span-1"],
        [
            "# export truncated after 1 rows; refine filters to export a complete bounded page"
        ],
    ]


def test_span_export_does_not_start_a_page_it_cannot_finish():
    with (
        patch("tracer.views.observation_span.SPAN_LIST_WALL_DEADLINE_MS", 60_000),
        patch("tracer.views.observation_span.SPAN_EXPORT_MIN_PAGE_MS", 2_000),
        patch(
            "tracer.views.observation_span.ReadDeadline.elapsed_ms", return_value=59_000
        ),
    ):
        response, listing = _export_spans(
            [
                _span_page([{"span_id": "span-1"}], next_cursor="c1"),
                _span_page([{"span_id": "never-read"}]),
            ]
        )

    # One second left is under the two-second floor: page two never starts.
    assert listing.call_count == 1
    assert _rows(response)[-1] == [
        "# export truncated after 1 rows; refine filters to export a complete bounded page"
    ]


def test_span_export_bounds_the_text_it_holds():
    with patch("tracer.views.observation_span.SPAN_EXPORT_MAX_TEXT_CHARS", 10):
        response, listing = _export_spans(
            [
                _span_page(
                    [
                        {"span_id": "1", "input": "abcd"},
                        {"span_id": "2", "input": "efgh"},
                    ],
                    next_cursor="c1",
                ),
                _span_page([{"span_id": "never-read"}]),
            ]
        )

    # Rows one and two hold five characters each, exactly the budget; the
    # third row would exceed it, so the walk stops there.
    assert listing.call_count == 2
    assert _rows(response) == [
        ["span_id", "input"],
        ["1", "abcd"],
        ["2", "efgh"],
        [
            "# export truncated after 2 rows; refine filters to export a complete bounded page"
        ],
    ]


def test_span_export_discloses_an_inexact_page_anywhere_in_the_walk():
    response, _listing = _export_spans(
        [
            _span_page([{"span_id": "span-1"}], next_cursor="c1", query_exact=False),
            _span_page([{"span_id": "span-2"}], query_exact=True),
        ]
    )

    assert _rows(response)[-1] == [
        "# export candidate membership or ordering is inexact; "
        "results are not an exact ordered population"
    ]


def test_span_list_resumes_the_export_cursor_with_the_same_bounded_query():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [{"column_id": "status", "filter_config": {}}],
        "page_number": 0,
        "page_size": 30,
    }
    view = ObservationSpanView()
    view.request = request
    sentinel = object()

    with (
        patch("tracer.views.observation_span.Project.objects.get"),
        patch("tracer.views.observation_span.V2AnalyticsQueryService"),
        patch(
            "tracer.views.observation_span.bind_request_my_annotations_principal",
            side_effect=lambda _request, filters: filters,
        ),
        patch.object(
            ObservationSpanView,
            "_list_spans_clickhouse",
            return_value=sentinel,
        ) as internal_list,
    ):
        response = ObservationSpanView.list_spans_observe.__wrapped__(
            view, request, bounded_export=True, export_cursor="signed-cursor"
        )

    assert response is sentinel
    internal_data = internal_list.call_args.args[2]
    assert internal_data["cursor"] == "signed-cursor"
    assert internal_data["page_size"] == 20
    assert internal_data["cursor_mode"] is True
    assert internal_data["page_wall"] is False
    assert internal_data["filters"] == [{"column_id": "status", "filter_config": {}}]


def test_span_list_ignores_export_cursor_outside_an_export():
    request = _request({})
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "page_number": 0,
        "page_size": 30,
    }
    view = ObservationSpanView()
    view.request = request

    with (
        patch("tracer.views.observation_span.Project.objects.get"),
        patch("tracer.views.observation_span.V2AnalyticsQueryService"),
        patch.object(
            ObservationSpanView, "_list_spans_clickhouse", return_value=object()
        ) as internal_list,
    ):
        ObservationSpanView.list_spans_observe.__wrapped__(
            view, request, export_cursor="signed-cursor"
        )

    assert "cursor" not in internal_list.call_args.args[2]


def test_bounded_csv_marks_a_legacy_total_beyond_the_page():
    from tracer.utils.bounded_csv import bounded_page_csv_response

    partial = bounded_page_csv_response(
        rows=[{"trace_id": "trace-1"}],
        metadata={"total_rows": 150},
        filename="partial.csv",
    )
    complete = bounded_page_csv_response(
        rows=[{"trace_id": "trace-1"}],
        metadata={"total_rows": 1},
        filename="complete.csv",
    )
    bounded_contract = bounded_page_csv_response(
        rows=[{"trace_id": "trace-1"}],
        # A bounded page states its own completeness; a display total that
        # differs from it is not re-interpreted.
        metadata={"total_rows": 150, "has_more": False, "query_complete": True},
        filename="bounded.csv",
    )

    assert _rows(partial)[-1] == [
        "# export truncated after 1 rows; refine filters to export a complete bounded page"
    ]
    assert _rows(complete) == [["trace_id"], ["trace-1"]]
    assert _rows(bounded_contract) == [["trace_id"], ["trace-1"]]


def test_bounded_csv_sanitizes_header_unsafe_filenames():
    from tracer.utils.bounded_csv import (
        bounded_page_csv_response,
        sanitize_csv_filename,
    )

    assert sanitize_csv_filename("Observe_traces.csv") == "Observe_traces.csv"
    assert sanitize_csv_filename("Prod\nUS_spans.csv") == "Prod_US_spans.csv"
    assert sanitize_csv_filename('Prod "US"\\a/b;c.csv') == "Prod _US_a_b_c.csv"
    assert sanitize_csv_filename("") == "export.csv"

    response = bounded_page_csv_response(
        rows=[{"trace_id": "trace-1"}],
        metadata={"has_more": False, "query_complete": True},
        filename='Prod\r\n"US"_traces.csv',
    )
    assert response.status_code == 200
    assert (
        response["Content-Disposition"] == 'attachment; filename="Prod_US__traces.csv"'
    )


def test_trace_export_query_accepts_bookmarked():
    project_id = "00000000-0000-0000-0000-000000000001"

    serializer = TraceExportQuerySerializer(
        data={"project_id": project_id, "bookmarked": "true"}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["bookmarked"] is True

    serializer = TraceExportQuerySerializer(data={"project_id": project_id})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data.get("bookmarked") is None


@pytest.mark.parametrize(
    "serializer_class",
    [TraceVoiceCallListQuerySerializer, TraceVoiceCallListTopicQuerySerializer],
)
def test_voice_call_queries_refuse_bookmarked(serializer_class):
    serializer = serializer_class(
        data={
            "project_id": "00000000-0000-0000-0000-000000000001",
            "bookmarked": "true",
        }
    )

    assert not serializer.is_valid()
    assert serializer.errors == {"bookmarked": ["Unknown field."]}


def _export_traces_over_http(auth_client, project, rows, **params):
    """GET the trace export over HTTP with ClickHouse replaced by a reader
    that applies the builder's ``trace_id in`` predicate to ``rows``."""
    analytics = pagination_tests.TestTracesOfSessionPagination()._routing_analytics(
        trace_rows=rows
    )
    builder_filters: list[list[dict]] = []

    def read_page(**kwargs):
        filters = list(kwargs["builder"].filters)
        builder_filters.append(filters)
        wanted = next(
            (
                set(item["filter_config"]["filter_value"])
                for item in filters
                if item.get("column_id") == "trace_id"
                and item["filter_config"]["filter_op"] == "in"
            ),
            None,
        )
        page_rows = [row for row in rows if wanted is None or row["trace_id"] in wanted]
        return bookmark_tests._bounded_page(page_rows, total=len(page_rows))

    with (
        patch("tracer.views.trace._has_configured_voice_agent", return_value=False),
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=False),
        patch("tracer.views.trace.V2AnalyticsQueryService", return_value=analytics),
        patch("tracer.views.trace.CustomEvalConfig") as eval_configs,
        patch("tracer.views.trace.get_annotation_labels_for_project", return_value=[]),
        patch("tracer.views.trace._build_annotation_map_from_scores", return_value={}),
        patch(
            "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
            side_effect=read_page,
        ),
    ):
        eval_configs.objects.filter.return_value.select_related.return_value = []
        response = auth_client.get(
            TRACE_EXPORT_URL, {"project_id": str(project.id), **params}
        )
    return response, builder_filters


def _exported_trace_ids(response):
    header, *body = _rows(response)
    column = header.index("trace_id")
    return [row[column] for row in body if len(row) == len(header)]


def _trace_id_filters(filters):
    return [item for item in filters if item.get("column_id") == "trace_id"]


@pytest.mark.django_db
def test_bookmarked_trace_export_lists_only_bookmarked_traces(
    auth_client, observe_project
):
    starred, plain = str(uuid.uuid4()), str(uuid.uuid4())
    bookmark_tests._overlay(observe_project.id, starred)
    rows = [
        {"project_id": str(observe_project.id), "trace_id": trace_id}
        for trace_id in (starred, plain)
    ]

    response, builder_filters = _export_traces_over_http(
        auth_client, observe_project, rows, bookmarked="true"
    )

    assert response.status_code == status.HTTP_200_OK
    (trace_filter,) = _trace_id_filters(builder_filters[-1])
    assert trace_filter["filter_config"]["filter_op"] == "in"
    assert trace_filter["filter_config"]["filter_value"] == [starred]
    assert _exported_trace_ids(response) == [starred]

    response, builder_filters = _export_traces_over_http(
        auth_client, observe_project, rows
    )

    assert response.status_code == status.HTTP_200_OK
    assert _trace_id_filters(builder_filters[-1]) == []
    assert sorted(_exported_trace_ids(response)) == sorted([starred, plain])


@pytest.mark.django_db
def test_bookmarked_voice_export_is_refused_not_exported_unscoped(
    auth_client, observe_project
):
    with (
        patch("tracer.views.trace._has_configured_voice_agent", return_value=True),
        patch.object(TraceView, "_list_voice_calls_clickhouse") as voice_list,
    ):
        response = auth_client.get(
            TRACE_EXPORT_URL,
            {"project_id": str(observe_project.id), "bookmarked": "true"},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not response.get("Content-Type", "").startswith("text/csv")
    assert "bookmarked" in response.content.decode()
    voice_list.assert_not_called()
