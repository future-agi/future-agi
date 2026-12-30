import csv
import io
import json
import uuid
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from django.http import StreamingHttpResponse
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.tests._asgi_stream import asgi_bodies
from tracer.serializers.trace import UsersTableRowSerializer
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.users_list_manager import (
    USER_EXPORT_PAGE_SIZE,
    USERS_EXPORT_COLUMNS,
    UserCursorRead,
    UsersListManager,
)

pytestmark = [pytest.mark.integration, pytest.mark.api]


_SPAN_KIND_AGENT_FILTERS = [
    {
        "column_id": "start_time",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                "2026-03-25T00:00:00+00:00",
                "2026-09-25T00:00:00+00:00",
            ],
        },
    },
    {
        "column_id": "gen_ai.span.kind",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "AGENT",
        },
    },
]


def _ch_stub(rows):
    return MagicMock(data=rows)


def _row(
    *,
    user_id,
    user_id_type="email",
    user_id_hash="hash",
    activated_at=None,
    last_active=None,
    num_traces=1,
    num_sessions=1,
    avg_session_duration=3.0,
    total_tokens=18,
    total_cost=0.123456,
    avg_trace_latency=300.0,
    num_llm_calls=1,
    num_guardrails_triggered=0,
    bool_eval_pass_rate=0.0,
    input_tokens=11,
    output_tokens=7,
    project_id=None,
    end_user_id=None,
    total_count=1,
):
    return {
        "user_id": user_id,
        "user_id_type": user_id_type,
        "user_id_hash": user_id_hash,
        "activated_at": activated_at or datetime.utcnow(),
        "last_active": last_active,
        "num_traces": num_traces,
        "num_sessions": num_sessions,
        "avg_session_duration": avg_session_duration,
        "total_tokens": total_tokens,
        "total_cost": total_cost,
        "avg_trace_latency": avg_trace_latency,
        "num_llm_calls": num_llm_calls,
        "num_guardrails_triggered": num_guardrails_triggered,
        "bool_eval_pass_rate": bool_eval_pass_rate,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "project_id": project_id or uuid.uuid4(),
        "end_user_id": end_user_id or uuid.uuid4(),
        "num_active_days": 1,
        "num_traces_with_errors": 0,
        "avg_output_float": 0.0,
        "total_count": total_count,
    }


# Header order is the frontend contract; if the view drifts, these tests catch it.
_EXPECTED_HEADER = [
    "User ID",
    "User ID Type",
    "User ID Hash",
    "First Active",
    "Last Active",
    "No. of Traces",
    "No. of Sessions",
    "Avg Session Duration (s)",
    "Total Tokens",
    "Total Cost ($)",
    "Avg Latency / Trace (ms)",
    "No. of LLM Calls",
    "Guardrails Triggered",
    "Evals Pass Rate (%)",
    "Input Tokens",
    "Output Tokens",
    "Project",
    "Cost coverage",
    "Known cost subtotal ($)",
    "Known cost fact count",
    "Unknown cost fact count",
]


def _parse_csv(response):
    body = b"".join(response.streaming_content).decode("utf-8")
    return list(csv.reader(io.StringIO(body)))


class TestUsersExport:
    def test_export_preserves_the_bounded_streaming_csv_contract(
        self, auth_client, organization, workspace, observe_project
    ):
        cursor_read = MagicMock(spec=UserCursorRead)
        cursor_read.payload = {"table": [{"user_id": "user-1"}]}
        with (
            patch.object(
                UsersListManager,
                "iter_export_csv",
                return_value=iter(["User ID\r\n", "user-1\r\n"]),
            ) as export_csv,
            patch.object(
                UsersListManager,
                "list_cursor_payload",
                return_value=cursor_read,
            ) as cursor_page,
        ):
            response = auth_client.get(
                "/tracer/users/",
                {
                    "project_id": str(observe_project.id),
                    "export": "true",
                },
            )
            body = b"".join(response.streaming_content).decode("utf-8")

        assert response.status_code == status.HTTP_200_OK
        assert isinstance(response, StreamingHttpResponse)
        assert response["Content-Type"].startswith("text/csv")
        assert response["Content-Disposition"] == "attachment"
        assert body == "User ID\r\nuser-1\r\n"
        cursor_page.assert_called_once_with(
            page_size=USER_EXPORT_PAGE_SIZE,
            cursor=None,
            page_wall=False,
        )
        export_csv.assert_called_once_with(cursor_read=cursor_read)

    def test_open_export_stops_once_the_member_is_removed(
        self, auth_client, user, organization, workspace, observe_project, settings
    ):
        settings.STREAM_ACCESS_RECHECK_SECONDS = 0

        def remove_member():
            OrganizationMembership.no_workspace_objects.filter(
                user=user, organization=organization
            ).update(is_active=False)

        with (
            patch.object(
                UsersListManager,
                "iter_export_csv",
                return_value=iter(["User ID\r\n", "user-1\r\n", "user-2\r\n"]),
            ),
            patch.object(
                UsersListManager,
                "list_cursor_payload",
                return_value=MagicMock(spec=UserCursorRead),
            ),
        ):
            response = auth_client.get(
                "/tracer/users/",
                {"project_id": str(observe_project.id), "export": "true"},
            )
            assert response.status_code == status.HTTP_200_OK
            # Sent through Django's ASGI handler, as production serves it.
            assert asgi_bodies(response, remove_member) == [b"User ID\r\n"]

    def test_export_read_failure_is_a_typed_503_before_csv_starts(
        self, auth_client, organization, workspace, observe_project
    ):
        with (
            patch.object(
                UsersListManager,
                "list_cursor_payload",
                side_effect=ReadDeadlineExceeded("read deadline exceeded"),
            ),
            patch.object(UsersListManager, "iter_export_csv") as export_csv,
        ):
            response = auth_client.get(
                "/tracer/users/",
                {
                    "project_id": str(observe_project.id),
                    "export": "true",
                },
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response["Content-Type"].startswith("application/json")
        assert response.json()["code"] == "service_unavailable"
        export_csv.assert_not_called()


    def test_sorted_export_is_rejected_before_cursor_read(
        self, auth_client, organization, workspace, observe_project
    ):
        sort_params = [{"column_id": "num_traces", "direction": "desc"}]
        with patch.object(
            UsersListManager,
            "list_cursor_payload",
        ) as cursor_page:
            response = auth_client.get(
                "/tracer/users/",
                {
                    "project_id": str(observe_project.id),
                    "export": "true",
                    "sort_params": json.dumps(sort_params),
                },
            )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json()["code"] == "cursor_sort_unsupported"
        cursor_page.assert_not_called()

    def test_export_requires_authentication(self, api_client, observe_project):
        response = api_client.get(
            "/tracer/users/",
            {"project_id": str(observe_project.id), "export": "true"},
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_supported_sort_uses_the_bounded_numbered_list_path(
        self, auth_client, organization, workspace, observe_project
    ):
        payload = {"table": [], "total_count": 0, "total_pages": 0}
        sort_params = [{"column_id": "num_traces", "direction": "desc"}]
        with patch("tracer.views.trace.UsersListManager") as manager_cls:
            manager_cls.return_value.list_payload.return_value = payload
            response = auth_client.get(
                "/tracer/users/",
                {
                    "project_id": str(observe_project.id),
                    "sort_params": json.dumps(sort_params),
                },
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == payload
        assert manager_cls.call_args.kwargs["sort_params"] == sort_params
        manager_cls.return_value.list_payload.assert_called_once_with(
            page_size=30, current_page=0
        )


    def test_cursor_sort_is_rejected_before_any_clickhouse_read(
        self, auth_client, organization, workspace, observe_project
    ):
        with patch.object(TrajectDbQueryService, "execute") as execute_query:
            response = auth_client.get(
                "/tracer/users/",
                {
                    "project_id": str(observe_project.id),
                    "cursor_mode": "true",
                    "sort_params": json.dumps(
                        [{"column_id": "num_traces", "direction": "desc"}]
                    ),
                },
            )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json()["code"] == "cursor_sort_unsupported"
        execute_query.assert_not_called()


    @pytest.mark.parametrize("method", ["get", "post"])
    def test_users_endpoint_documents_bounded_failures(self, method):
        from tfc.utils.api_serializers import ApiErrorResponseSerializer
        from tracer.views.trace import UsersView

        responses = UsersView.get._swagger_auto_schema[method]["responses"]
        assert {422, 503} <= responses.keys()
        assert responses[422] is ApiErrorResponseSerializer
        assert responses[503] is ApiErrorResponseSerializer


class TestUsersExportStreaming:
    """Manager-level serialization behaviour (no HTTP / no ClickHouse)."""

    @staticmethod
    def _manager(*, requested_columns=None, attribute_keys=None):
        pid = str(uuid.uuid4())
        return UsersListManager(
            organization_id=str(uuid.uuid4()),
            allowed_project_ids=[pid],
            project_id=pid,
            requested_columns=requested_columns or [],
            attribute_keys=attribute_keys or [],
        )

    @staticmethod
    def _cursor_read(*, rows, **metadata):
        payload = {
            "table": rows,
            "has_more": False,
            "count_is_lower_bound": False,
            "query_complete": True,
            "query_exact": True,
            "ordering_exact": True,
            "approximate_fields": [],
            **metadata,
        }
        return UserCursorRead(
            payload=payload,
            window_start=datetime.utcnow(),
            window_end=datetime.utcnow(),
            checkpoint_order=None,
            seen_rows=len(rows),
            has_more=bool(payload["has_more"]),
            unseen_row_proven=False,
        )


    def test_export_marks_bounded_inexact_and_approximate_page(self):
        manager = self._manager()
        page_rows = [
            {"user_id": f"u{i}", "end_user_id": uuid.uuid4()}
            for i in range(USER_EXPORT_PAGE_SIZE)
        ]
        cursor_read = self._cursor_read(
            rows=page_rows,
            has_more=True,
            count_is_lower_bound=True,
            query_exact=False,
            ordering_exact=False,
            approximate_fields=["num_sessions"],
        )
        body = "".join(manager.iter_export_csv(cursor_read=cursor_read))

        rows = [r for r in csv.reader(io.StringIO(body)) if r]
        data_rows = rows[1:]  # drop header
        marker = data_rows[-1]
        assert marker == [
            f"# export truncated after {USER_EXPORT_PAGE_SIZE} rows; "
            "refine filters to export a complete bounded page; "
            "candidate membership or ordering is inexact; "
            "approximate fields: num_sessions"
        ]
        assert len(data_rows[:-1]) == USER_EXPORT_PAGE_SIZE

    def test_export_keeps_formula_guard_and_fixed_columns(self):
        manager = self._manager()
        cursor_read = self._cursor_read(
            rows=[{"user_id": '=HYPERLINK("https://invalid")'}]
        )

        body = "".join(manager.iter_export_csv(cursor_read=cursor_read))
        rows = list(csv.reader(io.StringIO(body)))

        assert rows[0] == [header for header, _ in USERS_EXPORT_COLUMNS]
        assert rows[1][0] == '\'=HYPERLINK("https://invalid")'
        assert len(rows[1]) == len(USERS_EXPORT_COLUMNS)


    def test_export_columns_match_serializer_fields(self):
        # The CSV columns must stay a subset of the JSON contract's serializer
        # fields, so the export can't silently drift from the list response.
        serializer = UsersTableRowSerializer()
        for _, field_path in USERS_EXPORT_COLUMNS:
            fields = serializer.fields
            for index, field in enumerate(field_path.split(".")):
                assert field in fields, f"export column not on serializer: {field_path}"
                if index < len(field_path.split(".")) - 1:
                    fields = fields[field].fields
