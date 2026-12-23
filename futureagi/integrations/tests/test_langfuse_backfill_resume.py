"""Resumable multi-page backfill and transient-error recovery for Langfuse sync."""

from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from integrations.models import ConnectionStatus, SyncLog, SyncStatus
from integrations.temporal import activities
from integrations.temporal.activities import (
    IMPORT_RESUME_KEY,
    sync_integration_connection,
)
from tracer.models.trace import Trace

from .test_langfuse_newer_reads import (
    RAG,
    RECENT,
    REQUEST,
    SUPPORT,
    TRACE_BY_ID,
    WINDOW_ROWS,
    Langfuse3,
    Langfuse4,
    _response,
    _v1_trace_summary,
)


class PagedLangfuse3(Langfuse3):
    """Langfuse 3.x server returning one page per list call, with optional failure."""

    def __init__(self, pages, *, fail_once_on_page=None):
        super().__init__()
        self.pages = pages
        self.fail_once_on_page = fail_once_on_page
        self.failed_pages = set()
        self.list_requests = []

    def __call__(self, method, url, params=None, **kwargs):
        if urlsplit(url).path == "/api/public/traces":
            params_dict = dict(params or {})
            page_num = int(params_dict.get("page", 1))
            self.list_requests.append(params_dict)
            if (
                self.fail_once_on_page == page_num
                and page_num not in self.failed_pages
            ):
                self.failed_pages.add(page_num)
                return _response(500, {"message": "temporary upstream error"})
            trace_ids = self.pages[page_num - 1]
            summaries = [
                _v1_trace_summary(TRACE_BY_ID[trace_id]) for trace_id in trace_ids
            ]
            return _response(
                200,
                {
                    "data": summaries,
                    "meta": {
                        "page": page_num,
                        "limit": 100,
                        "totalItems": sum(len(p) for p in self.pages),
                        "totalPages": len(self.pages),
                    },
                },
            )
        return super().__call__(method, url, params=params, **kwargs)


@pytest.mark.django_db(transaction=True)
class TestLangfuseBackfillResume:
    @patch("time.sleep")
    def test_transient_error_on_page_2_keeps_watermark_and_resumes_page_2(
        self, mock_sleep, integration_connection
    ):
        """A 500 on list page 2 after page 1 succeeds must not advance
        last_synced_at; the next sync resumes at page 2 with the same window
        and imports all remaining traces."""
        integration_connection.last_synced_at = None
        integration_connection.backfill_completed = False
        integration_connection.save(
            update_fields=["last_synced_at", "backfill_completed"]
        )

        server = PagedLangfuse3(
            pages=[[SUPPORT], [RAG], [RECENT]],
            fail_once_on_page=2,
        )

        with patch(REQUEST, side_effect=server):
            sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.last_synced_at is None
        assert integration_connection.backfill_completed is False
        assert IMPORT_RESUME_KEY in integration_connection.sync_cursor
        assert integration_connection.sync_cursor[IMPORT_RESUME_KEY]["next_page"] == {
            "kind": "int",
            "page": 2,
        }
        assert set(
            Trace.no_workspace_objects.filter(
                project=integration_connection.project
            ).values_list("external_id", flat=True)
        ) == {SUPPORT}

        first_log = SyncLog.objects.filter(connection=integration_connection).latest(
            "started_at"
        )
        assert first_log.status == SyncStatus.PARTIAL
        assert first_log.traces_fetched == 1

        # Next run resumes directly from page 2 with the exact same window.
        with patch(REQUEST, side_effect=server):
            sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.last_synced_at is not None
        assert integration_connection.backfill_completed is True
        assert IMPORT_RESUME_KEY not in integration_connection.sync_cursor
        assert integration_connection.backfill_progress == {}
        assert set(
            Trace.no_workspace_objects.filter(
                project=integration_connection.project
            ).values_list("external_id", flat=True)
        ) == {SUPPORT, RAG, RECENT}

        pages_requested = [int(req["page"]) for req in server.list_requests]
        assert pages_requested == [1, 2, 2, 3]
        assert (
            server.list_requests[0]["fromTimestamp"]
            == server.list_requests[2]["fromTimestamp"]
        )
        assert (
            server.list_requests[0]["toTimestamp"]
            == server.list_requests[2]["toTimestamp"]
        )

    @patch("time.sleep")
    def test_time_budget_checkpoints_and_resumes_across_runs(
        self, mock_sleep, monkeypatch, integration_connection
    ):
        """When a large backfill hits the per-run time budget, it checkpoints
        the next page, returns cleanly without advancing last_synced_at, and
        the following run resumes from the saved page until complete."""
        integration_connection.last_synced_at = None
        integration_connection.backfill_completed = False
        integration_connection.save(
            update_fields=["last_synced_at", "backfill_completed"]
        )
        monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)

        server = PagedLangfuse3(pages=[[SUPPORT], [RAG], [RECENT]])

        # Chunk 1: page 1 -> yields with resume cursor at page 2.
        with patch(REQUEST, side_effect=server):
            sync_integration_connection(str(integration_connection.id))
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.last_synced_at is None
        assert integration_connection.backfill_completed is False
        assert integration_connection.sync_cursor[IMPORT_RESUME_KEY]["next_page"] == {
            "kind": "int",
            "page": 2,
        }

        # Chunk 2: page 2 -> yields with resume cursor at page 3.
        with patch(REQUEST, side_effect=server):
            sync_integration_connection(str(integration_connection.id))
        integration_connection.refresh_from_db()
        assert integration_connection.last_synced_at is None
        assert integration_connection.sync_cursor[IMPORT_RESUME_KEY]["next_page"] == {
            "kind": "int",
            "page": 3,
        }

        # Chunk 3: final page 3 -> completes backfill and clears cursor.
        with patch(REQUEST, side_effect=server):
            sync_integration_connection(str(integration_connection.id))
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.last_synced_at is not None
        assert integration_connection.backfill_completed is True
        assert IMPORT_RESUME_KEY not in integration_connection.sync_cursor
        assert integration_connection.backfill_progress == {}
        assert [int(req["page"]) for req in server.list_requests] == [1, 2, 3]
        assert set(
            Trace.no_workspace_objects.filter(
                project=integration_connection.project
            ).values_list("external_id", flat=True)
        ) == {SUPPORT, RAG, RECENT}

    @patch("time.sleep")
    def test_observations_v2_cursor_resumes_across_runs(
        self, mock_sleep, monkeypatch, integration_connection
    ):
        """Observations v2 cursor state serializes into sync_cursor and resumes
        on the next run without re-reading earlier cursor pages."""
        integration_connection.last_synced_at = None
        integration_connection.backfill_completed = False
        integration_connection.save(
            update_fields=["last_synced_at", "backfill_completed"]
        )
        monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)

        page1_rows = [row for row in WINDOW_ROWS if row["traceId"] == SUPPORT]
        page2_rows = [row for row in WINDOW_ROWS if row["traceId"] == RAG]
        server = Langfuse4(
            list_pages={
                None: {"data": page1_rows, "meta": {"cursor": "cursor-page-2"}},
                "cursor-page-2": {"data": page2_rows, "meta": {}},
            }
        )

        with patch(REQUEST, side_effect=server):
            sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.last_synced_at is None
        resume = integration_connection.sync_cursor[IMPORT_RESUME_KEY]
        assert resume["next_page"]["kind"] == "observations_v2"
        assert resume["next_page"]["cursor"] == "cursor-page-2"

        with patch(REQUEST, side_effect=server):
            sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.last_synced_at is not None
        assert integration_connection.backfill_completed is True
        assert IMPORT_RESUME_KEY not in integration_connection.sync_cursor
        assert set(
            Trace.no_workspace_objects.filter(
                project=integration_connection.project
            ).values_list("external_id", flat=True)
        ) == {SUPPORT, RAG}
