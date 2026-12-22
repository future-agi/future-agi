"""Request log sort order across pages, and export of the first rows of a large match."""

import csv
import io
import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccRequestLog
from agentcc.views.request_log import LOG_ORDERINGS, SESSION_ORDERINGS


def _create_log(organization, workspace, request_id, **fields):
    return AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id=request_id,
        model=fields.pop("model", "gpt-4o"),
        provider=fields.pop("provider", "openai"),
        **fields,
    )


def _page_through(client, url, page_size, params):
    seen: list[str] = []
    page = 1
    while True:
        response = client.get(url, {**params, "limit": page_size, "page": page})
        assert response.status_code == status.HTTP_200_OK, response.content
        payload = response.json()
        seen.extend(row["request_id"] for row in payload["results"])
        if not payload.get("next"):
            return seen
        page += 1


def _csv_request_ids(response):
    body = b"".join(response.streaming_content).decode()
    rows = list(csv.DictReader(io.StringIO(body)))
    return [row["request_id"] for row in rows]


def _json_request_ids(response):
    body = b"".join(response.streaming_content).decode()
    return [json.loads(line)["request_id"] for line in body.splitlines() if line]


@pytest.mark.unit
class TestOrderingTables:
    @pytest.mark.parametrize("ordering", sorted(LOG_ORDERINGS))
    def test_every_log_ordering_ends_on_the_primary_key(self, ordering):
        assert LOG_ORDERINGS[ordering][-1] in ("id", "-id")

    @pytest.mark.parametrize("ordering", sorted(SESSION_ORDERINGS))
    def test_every_session_ordering_ends_on_the_session_id(self, ordering):
        assert SESSION_ORDERINGS[ordering][-1] == "session_id"

    def test_sortable_columns_are_unchanged(self):
        columns = {"started_at", "latency_ms", "cost", "total_tokens", "status_code"}
        expected = columns | {f"-{column}" for column in columns}
        assert set(LOG_ORDERINGS) == expected


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogOrderingAcrossPages:
    @pytest.mark.parametrize(
        "ordering", ["status_code", "-status_code", "total_tokens", "-latency_ms"]
    )
    def test_tied_rows_appear_once_each_in_newest_then_id_order(
        self, auth_client, organization, workspace, ordering
    ):
        started_at = timezone.now()
        logs = [
            _create_log(
                organization,
                workspace,
                f"tie-{index}",
                status_code=200,
                total_tokens=50,
                latency_ms=300,
                started_at=started_at,
            )
            for index in range(7)
        ]

        seen = _page_through(
            auth_client,
            "/agentcc/request-logs/",
            page_size=2,
            params={"ordering": ordering},
        )

        expected = [
            log.request_id for log in sorted(logs, key=lambda log: log.id, reverse=True)
        ]
        assert seen == expected

    def test_unsorted_rows_stored_at_one_time_page_without_repeats(
        self, auth_client, organization, workspace
    ):
        logs = [
            _create_log(organization, workspace, f"unsorted-{index}")
            for index in range(5)
        ]
        AgentccRequestLog.no_workspace_objects.filter(
            id__in=[log.id for log in logs]
        ).update(created_at=timezone.now())

        seen = _page_through(
            auth_client, "/agentcc/request-logs/", page_size=2, params={}
        )

        expected = [
            log.request_id for log in sorted(logs, key=lambda log: log.id, reverse=True)
        ]
        assert seen == expected

    def test_ties_on_the_sorted_column_list_newest_first(
        self, auth_client, organization, workspace
    ):
        now = timezone.now()
        for index, minutes_ago in enumerate([5, 1, 3]):
            _create_log(
                organization,
                workspace,
                f"status-{index}",
                status_code=429,
                started_at=now - timedelta(minutes=minutes_ago),
            )
        _create_log(
            organization, workspace, "status-ok", status_code=200, started_at=now
        )

        seen = _page_through(
            auth_client,
            "/agentcc/request-logs/",
            page_size=1,
            params={"ordering": "-status_code"},
        )

        assert seen == ["status-1", "status-2", "status-0", "status-ok"]

    def test_tied_sessions_page_without_repeats(
        self, auth_client, organization, workspace
    ):
        started_at = timezone.now()
        session_ids = [f"sess-{uuid.uuid4().hex[:8]}" for _ in range(5)]
        for index, session_id in enumerate(session_ids):
            _create_log(
                organization,
                workspace,
                f"sess-req-{index}",
                session_id=session_id,
                started_at=started_at,
            )

        seen: list[str] = []
        page = 1
        while True:
            response = auth_client.get(
                "/agentcc/request-logs/sessions/",
                {"ordering": "-request_count", "limit": 2, "page": page},
            )
            assert response.status_code == status.HTTP_200_OK, response.content
            payload = response.json()
            seen.extend(row["session_id"] for row in payload["results"])
            if not payload.get("next"):
                break
            page += 1

        assert seen == sorted(session_ids)


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogExportRowCap:
    @pytest.fixture
    def four_logs(self, organization, workspace):
        now = timezone.now()
        return [
            _create_log(
                organization,
                workspace,
                f"export-{index}",
                started_at=now - timedelta(minutes=index),
            )
            for index in range(4)
        ]

    @pytest.mark.parametrize(
        "export_format,read_ids",
        [("csv", _csv_request_ids), ("json", _json_request_ids)],
    )
    def test_max_rows_over_the_cap_streams_the_first_rows_in_table_order(
        self, auth_client, four_logs, export_format, read_ids
    ):
        with patch("agentcc.views.request_log.MAX_EXPORT_ROWS", 2):
            response = auth_client.get(
                "/agentcc/request-logs/export/",
                {
                    "export_format": export_format,
                    "ordering": "-started_at",
                    "max_rows": 10000,
                },
            )

        assert response.status_code == status.HTTP_200_OK
        assert read_ids(response) == ["export-0", "export-1"]

    def test_max_rows_below_the_cap_limits_the_export(self, auth_client, four_logs):
        response = auth_client.get(
            "/agentcc/request-logs/export/",
            {"export_format": "csv", "ordering": "started_at", "max_rows": 3},
        )

        assert response.status_code == status.HTTP_200_OK
        assert _csv_request_ids(response) == ["export-3", "export-2", "export-1"]

    def test_without_max_rows_an_export_over_the_cap_is_refused(
        self, auth_client, four_logs
    ):
        with patch("agentcc.views.request_log.MAX_EXPORT_ROWS", 2):
            response = auth_client.get(
                "/agentcc/request-logs/export/", {"export_format": "csv"}
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Export limited to 2 rows" in response.content.decode()

    @pytest.mark.parametrize("max_rows", ["0", "-5", "ten", ""])
    def test_invalid_max_rows_is_refused(self, auth_client, four_logs, max_rows):
        response = auth_client.get(
            "/agentcc/request-logs/export/",
            {"export_format": "csv", "max_rows": max_rows},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "max_rows" in response.content.decode()

    def test_max_rows_with_no_matching_rows_is_refused(self, auth_client, four_logs):
        response = auth_client.get(
            "/agentcc/request-logs/export/",
            {"model": "no-such-model", "max_rows": 10000},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "No data to export" in response.content.decode()
