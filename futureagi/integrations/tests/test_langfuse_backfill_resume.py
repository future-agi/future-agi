"""Resumable multi-page backfill and transient-error recovery for Langfuse sync."""

from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from integrations.models import ConnectionStatus, SyncLog, SyncStatus
from integrations.serializers.integration_connection import (
    IntegrationConnectionDetailSerializer,
)
from integrations.serializers.sync_log import SyncLogSerializer
from integrations.services.credentials import CredentialManager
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

    def __init__(self, pages, *, fail_once_on_page=None, fail_details=()):
        super().__init__()
        self.pages = pages
        self.fail_once_on_page = fail_once_on_page
        self.fail_details = set(fail_details)
        self.failed_pages = set()
        self.list_requests = []

    def details_read(self):
        """The ids of the traces whose detail was asked for, in order."""
        prefix = "/api/public/traces/"
        return [
            path.removeprefix(prefix)
            for path, _ in self.calls
            if path.startswith(prefix)
        ]

    def __call__(self, method, url, params=None, **kwargs):
        if urlsplit(url).path.rsplit("/", 1)[1] in self.fail_details:
            return _response(500, {"message": "temporary upstream error"})
        if urlsplit(url).path == "/api/public/traces":
            params_dict = dict(params or {})
            page_num = int(params_dict.get("page", 1))
            self.list_requests.append(params_dict)
            if self.fail_once_on_page == page_num and page_num not in self.failed_pages:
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


def _start_backfill(connection):
    connection.last_synced_at = None
    connection.backfill_completed = False
    connection.save(update_fields=["last_synced_at", "backfill_completed"])


def _sync(connection, server, *, retry=False):
    with patch(REQUEST, side_effect=server):
        sync_integration_connection(str(connection.id), retry=retry)
    connection.refresh_from_db()


def _imported(connection):
    return set(
        Trace.no_workspace_objects.filter(project=connection.project).values_list(
            "external_id", flat=True
        )
    )


def _fail_redaction_of(monkeypatch, *trace_ids):
    """Redaction raises for these traces until their ids leave the returned set."""
    failing = set(trace_ids)
    store = activities._trace_to_store

    def trace_to_store(full_trace, *args):
        if full_trace["id"] in failing:
            raise activities.PIIScrubError("redaction failed")
        return store(full_trace, *args)

    monkeypatch.setattr(activities, "_trace_to_store", trace_to_store)
    return failing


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

    @pytest.mark.parametrize("changed", ["host_url", "encrypted_credentials"])
    @patch("time.sleep")
    def test_a_page_saved_for_another_host_or_keys_is_not_used(
        self, mock_sleep, integration_connection, changed
    ):
        connection = integration_connection
        _start_backfill(connection)
        first = PagedLangfuse3([[SUPPORT], [RECENT]], fail_once_on_page=2)
        _sync(connection, first)
        assert connection.sync_cursor[IMPORT_RESUME_KEY]["pages_completed"] == 1

        new_value = {
            "host_url": "https://other-langfuse.example.com",
            "encrypted_credentials": CredentialManager.encrypt(
                {"public_key": "pk-lf-other", "secret_key": "sk-lf-other"}
            ),
        }[changed]
        setattr(connection, changed, new_value)
        connection.save(update_fields=[changed])

        # The new source's first page is read too, not only what follows page 1.
        other = PagedLangfuse3([[RAG], [RECENT]])
        _sync(connection, other)

        assert [int(req["page"]) for req in other.list_requests] == [1, 2]
        assert connection.backfill_completed is True
        assert _imported(connection) == {SUPPORT, RAG, RECENT}

    @patch("time.sleep")
    def test_a_saved_page_the_source_refuses_is_dropped(
        self, mock_sleep, integration_connection
    ):
        """A server error keeps the saved page. A server that no longer serves the
        trace list refuses it: the sync after that lists the window from its
        first page, through the newer reads."""
        connection = integration_connection
        _start_backfill(connection)
        old = PagedLangfuse3([[SUPPORT], [RAG]], fail_once_on_page=2)
        _sync(connection, old)
        old.failed_pages.clear()
        _sync(connection, old)
        assert connection.status == ConnectionStatus.ERROR
        assert connection.sync_cursor[IMPORT_RESUME_KEY]["next_page"]["page"] == 2

        new = Langfuse4()
        _sync(connection, new, retry=True)
        assert connection.status == ConnectionStatus.ERROR
        assert IMPORT_RESUME_KEY not in connection.sync_cursor
        assert connection.backfill_progress == {}
        assert connection.last_synced_at is None

        _sync(connection, new, retry=True)
        assert connection.status == ConnectionStatus.ACTIVE
        assert connection.backfill_completed is True
        assert _imported(connection) >= {SUPPORT, RAG}

    @patch("time.sleep")
    def test_a_trace_left_behind_the_saved_page_is_read_by_the_next_run(
        self, mock_sleep, integration_connection
    ):
        connection = integration_connection
        _start_backfill(connection)
        server = PagedLangfuse3(
            [[SUPPORT, RAG], [RECENT]], fail_once_on_page=2, fail_details=[SUPPORT]
        )
        _sync(connection, server)
        assert _imported(connection) == {RAG}
        resume = connection.sync_cursor[IMPORT_RESUME_KEY]
        assert resume["failed_trace_ids"] == [SUPPORT]

        server.fail_details.clear()
        _sync(connection, server)
        assert [int(req["page"]) for req in server.list_requests] == [1, 2, 2]
        assert connection.backfill_completed is True
        assert IMPORT_RESUME_KEY not in connection.sync_cursor
        assert _imported(connection) == {SUPPORT, RAG, RECENT}

    @pytest.mark.parametrize("retry_budget", [3000, 0])
    @patch("time.sleep")
    def test_a_run_at_its_time_budget_retries_failed_traces_until_the_retry_budget(
        self, mock_sleep, monkeypatch, integration_connection, retry_budget
    ):
        connection = integration_connection
        _start_backfill(connection)
        monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)
        monkeypatch.setattr(
            activities, "IMPORT_RETRY_TIME_BUDGET_SECONDS", retry_budget
        )
        server = PagedLangfuse3([[SUPPORT], [RAG]], fail_details=[SUPPORT])
        # The trace can be read again once the first page is done.
        mock_sleep.side_effect = lambda seconds: (
            server.fail_details.clear() if seconds == 5 else None
        )

        _sync(connection, server)
        resume = connection.sync_cursor[IMPORT_RESUME_KEY]
        if retry_budget:
            assert resume["failed_trace_ids"] == []
            assert _imported(connection) == {SUPPORT}
        else:
            assert resume["failed_trace_ids"] == [SUPPORT]
            assert _imported(connection) == set()

        _sync(connection, server)
        assert connection.backfill_completed is True
        assert _imported(connection) == {SUPPORT, RAG}

    @patch("time.sleep")
    def test_traces_without_spans_wait_for_the_run_that_reads_the_last_page(
        self, mock_sleep, monkeypatch, integration_connection
    ):
        connection = integration_connection
        _start_backfill(connection)
        monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)
        Trace.objects.create(project=connection.project, external_id=RECENT)
        server = PagedLangfuse3([[SUPPORT], [RAG]])

        _sync(connection, server)
        assert server.details_read() == [SUPPORT]

        _sync(connection, server)
        assert server.details_read() == [SUPPORT, RAG, RECENT]
        assert connection.backfill_completed is True

    @patch("time.sleep")
    def test_a_paused_import_says_that_it_goes_on(
        self, mock_sleep, monkeypatch, integration_connection
    ):
        """The page and Sync History show the pause as progress, and the answer
        leaves out where the import goes on from."""
        connection = integration_connection
        _start_backfill(connection)
        monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)
        _sync(connection, PagedLangfuse3([[SUPPORT], [RAG]]))

        note = "Backfill in progress: 1 page(s) completed, continuing on next sync."
        log = SyncLog.objects.filter(connection=connection).latest("started_at")
        assert SyncLogSerializer(log).data["error_message"] == note
        answer = IntegrationConnectionDetailSerializer(connection).data
        assert answer["status_message"] == note
        assert IMPORT_RESUME_KEY in connection.sync_cursor
        assert IMPORT_RESUME_KEY not in answer["sync_cursor"]

        # The next part has started: its row in Sync History has no message yet.
        SyncLog.objects.create(
            connection=connection,
            started_at=log.completed_at,
            sync_from=log.sync_from,
            sync_to=log.sync_to,
        )
        connection.refresh_from_db()
        answer = IntegrationConnectionDetailSerializer(connection).data
        assert answer["status_message"] == note

    @pytest.mark.parametrize("pauses", [False, True])
    @patch("time.sleep")
    def test_a_trace_that_failed_redaction_is_read_by_the_next_run(
        self, mock_sleep, monkeypatch, integration_connection, pauses
    ):
        connection = integration_connection
        _start_backfill(connection)
        if pauses:
            monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)
        failing = _fail_redaction_of(monkeypatch, SUPPORT)
        server = PagedLangfuse3(
            [[SUPPORT, RAG], [RECENT]], fail_once_on_page=None if pauses else 2
        )
        _sync(connection, server)
        assert _imported(connection) == {RAG}
        resume = connection.sync_cursor[IMPORT_RESUME_KEY]
        assert resume["failed_trace_ids"] == [SUPPORT]

        failing.clear()
        _sync(connection, server)
        assert connection.backfill_completed is True
        assert _imported(connection) == {SUPPORT, RAG, RECENT}

    @patch("time.sleep")
    def test_a_trace_that_fails_redaction_again_stays_with_the_saved_page(
        self, mock_sleep, monkeypatch, integration_connection
    ):
        connection = integration_connection
        _start_backfill(connection)
        monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)
        failing = _fail_redaction_of(monkeypatch, SUPPORT)
        server = PagedLangfuse3([[SUPPORT], [RAG], [RECENT]])
        for _ in range(2):
            _sync(connection, server)
            resume = connection.sync_cursor[IMPORT_RESUME_KEY]
            assert resume["failed_trace_ids"] == [SUPPORT]
        assert _imported(connection) == {RAG}

        failing.clear()
        _sync(connection, server)
        assert connection.backfill_completed is True
        assert _imported(connection) == {SUPPORT, RAG, RECENT}
