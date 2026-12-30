"""Traces a Langfuse import cannot read are kept, and later syncs try them again."""

from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from integrations.models import ConnectionStatus, SyncLog, SyncStatus
from integrations.serializers.integration_connection import (
    IntegrationConnectionDetailSerializer,
)
from integrations.serializers.sync_log import SyncLogSerializer
from integrations.services.credentials import CredentialManager
from integrations.services.diagnostic_projection import (
    IMPORT_NOTE,
    PAUSED_DURING_SYNC,
    public_sync_message,
)
from integrations.temporal import activities
from integrations.temporal.activities import (
    FAILED_TRACE_MAX_RUNS,
    IMPORT_FAILED_TRACES_KEY,
    IMPORT_RESUME_KEY,
)

from .test_langfuse_backfill_resume import (
    PagedLangfuse3,
    _fail_redaction_of,
    _imported,
    _start_backfill,
    _sync,
)
from .test_langfuse_newer_reads import HOST, RAG, RECENT, SUPPORT
from .test_langfuse_pause_during_sync import _pause, _resume

TRIED_AGAIN = "1 trace was not imported. The next sync tries it again."
SKIPPED = "1 trace could not be imported and is skipped."


class CountingLangfuse3(PagedLangfuse3):
    """Records every trace detail asked for, the ones it fails too."""

    def __init__(self, pages, **kwargs):
        super().__init__(pages, **kwargs)
        self.asked = []

    def __call__(self, method, url, params=None, **kwargs):
        name = urlsplit(url).path.rsplit("/", 1)[1]
        if name != "traces":
            self.asked.append(name)
        return super().__call__(method, url, params=params, **kwargs)

    def lists_nothing_new(self):
        """The window has moved past every trace, so the list is empty."""
        self.pages = [[]]
        self.asked = []


def _kept(connection):
    """The traces kept for the next sync, with their number of failed runs."""
    return connection.sync_cursor.get(IMPORT_FAILED_TRACES_KEY, {}).get("traces", {})


def _last_sync(connection):
    """The status and the message Sync History shows for the latest sync."""
    log = SyncLog.objects.filter(connection=connection).latest("started_at")
    return log.status, SyncLogSerializer(log).data["error_message"]


@pytest.fixture(autouse=True)
def sleep():
    with patch("time.sleep") as mock_sleep:
        yield mock_sleep


@pytest.fixture
def connection(integration_connection):
    _start_backfill(integration_connection)
    return integration_connection


@pytest.fixture
def server():
    return CountingLangfuse3([[SUPPORT, RAG]], fail_details=[SUPPORT])


@pytest.mark.django_db(transaction=True)
class TestFailedTraces:
    @pytest.mark.parametrize("page", [[SUPPORT, RAG], [SUPPORT]])
    def test_a_trace_that_fails_twice_is_kept_and_reported(self, connection, page):
        server = CountingLangfuse3([page], fail_details=[SUPPORT])
        _sync(connection, server)

        assert server.asked.count(SUPPORT) == 2
        assert _imported(connection) == set(page) - {SUPPORT}
        assert _kept(connection) == {SUPPORT: 1}
        assert connection.status == ConnectionStatus.ACTIVE
        assert connection.last_synced_at is not None
        assert connection.backfill_completed is True
        assert _last_sync(connection) == (SyncStatus.PARTIAL, TRIED_AGAIN)
        answer = IntegrationConnectionDetailSerializer(connection).data
        assert answer["status_message"] == TRIED_AGAIN
        assert IMPORT_FAILED_TRACES_KEY not in answer["sync_cursor"]

    def test_the_next_sync_imports_a_kept_trace(self, connection, server):
        _sync(connection, server)
        server.fail_details.clear()
        server.lists_nothing_new()
        _sync(connection, server)

        assert server.asked == [SUPPORT]
        assert _imported(connection) == {SUPPORT, RAG}
        assert IMPORT_FAILED_TRACES_KEY not in connection.sync_cursor
        assert connection.total_traces_synced == 2
        assert not connection.status_message
        assert _last_sync(connection) == (SyncStatus.SUCCESS, None)

        _sync(connection, server)
        assert server.asked == [SUPPORT]
        assert _last_sync(connection) == (SyncStatus.NO_NEW_DATA, None)

    def test_a_kept_trace_the_list_names_again_is_read_once(self, connection, server):
        _sync(connection, server)
        server.fail_details.clear()
        server.asked = []
        _sync(connection, server)

        assert server.asked == [SUPPORT, RAG]
        assert IMPORT_FAILED_TRACES_KEY not in connection.sync_cursor
        assert _last_sync(connection) == (SyncStatus.SUCCESS, None)

    def test_a_trace_that_fails_in_every_sync_is_skipped_at_the_cap(
        self, connection, server
    ):
        _sync(connection, server)
        server.lists_nothing_new()
        for failed_runs in range(1, FAILED_TRACE_MAX_RUNS):
            assert _kept(connection) == {SUPPORT: failed_runs}
            assert _last_sync(connection) == (SyncStatus.PARTIAL, TRIED_AGAIN)
            _sync(connection, server)

        assert IMPORT_FAILED_TRACES_KEY not in connection.sync_cursor
        assert _last_sync(connection) == (SyncStatus.PARTIAL, SKIPPED)
        assert server.asked == [SUPPORT] * (FAILED_TRACE_MAX_RUNS - 1)

        _sync(connection, server)
        assert len(server.asked) == FAILED_TRACE_MAX_RUNS - 1
        assert _last_sync(connection) == (SyncStatus.NO_NEW_DATA, None)

    def test_traces_above_the_queue_size_are_reported_as_skipped(
        self, monkeypatch, connection, server
    ):
        monkeypatch.setattr(activities, "MAX_FAILED_TRACES", 1)
        server.fail_details.add(RAG)
        _sync(connection, server)

        assert len(_kept(connection)) == 1
        assert _last_sync(connection) == (
            SyncStatus.PARTIAL,
            f"{TRIED_AGAIN} {SKIPPED}",
        )

    @pytest.mark.parametrize(
        ("limit", "value"),
        [("IMPORT_RUN_TIME_BUDGET_SECONDS", 0), ("MAX_FAILED_TRACES", 1)],
    )
    def test_a_run_that_stops_at_a_saved_page_keeps_its_failed_traces(
        self, monkeypatch, connection, limit, value
    ):
        """It stops there at its time budget, and once the queue is full."""
        monkeypatch.setattr(activities, limit, value)
        server = CountingLangfuse3([[SUPPORT], [RAG], [RECENT]], fail_details=[SUPPORT])
        _sync(connection, server)

        assert connection.sync_cursor[IMPORT_RESUME_KEY]["next_page"]["page"] == 2
        assert connection.sync_cursor[IMPORT_RESUME_KEY]["failed_trace_ids"] == []
        assert _kept(connection) == {SUPPORT: 1}
        note = (
            "Backfill in progress: 1 page(s) completed, continuing on next sync. "
            f"{TRIED_AGAIN}"
        )
        assert _last_sync(connection) == (SyncStatus.PARTIAL, note)
        answer = IntegrationConnectionDetailSerializer(connection).data
        assert answer["status_message"] == note

        server.fail_details.clear()
        _sync(connection, server)
        assert _imported(connection) == {SUPPORT, RAG}
        assert IMPORT_FAILED_TRACES_KEY not in connection.sync_cursor

        _sync(connection, server)
        assert _imported(connection) == {SUPPORT, RAG, RECENT}
        assert connection.backfill_completed is True
        assert _last_sync(connection) == (SyncStatus.SUCCESS, None)

    def test_a_kept_trace_not_tried_in_time_stays_as_it_was(
        self, monkeypatch, connection, server
    ):
        _sync(connection, server)
        server.lists_nothing_new()
        monkeypatch.setattr(activities, "IMPORT_RETRY_TIME_BUDGET_SECONDS", 0)
        _sync(connection, server)

        assert server.asked == []
        assert _kept(connection) == {SUPPORT: 1}
        assert _last_sync(connection) == (SyncStatus.PARTIAL, TRIED_AGAIN)

    def test_a_pause_ahead_of_the_retries_keeps_the_traces(
        self, connection, server, sleep
    ):
        _sync(connection, server)
        server.fail_details.clear()
        server.lists_nothing_new()
        synced_at = connection.last_synced_at

        def pause_ahead_of_the_retries(seconds):
            if seconds == 5:
                _pause(connection)

        sleep.side_effect = pause_ahead_of_the_retries
        _sync(connection, server)

        assert connection.status == ConnectionStatus.PAUSED
        assert server.asked == []
        assert _kept(connection) == {SUPPORT: 1}
        assert connection.last_synced_at == synced_at
        assert _last_sync(connection) == (SyncStatus.PARTIAL, PAUSED_DURING_SYNC)

        sleep.side_effect = None
        _resume(connection)
        _sync(connection, server)
        assert _imported(connection) == {SUPPORT, RAG}
        assert IMPORT_FAILED_TRACES_KEY not in connection.sync_cursor

    def test_an_error_after_the_last_page_keeps_the_window(
        self, connection, server, sleep
    ):
        def fail_after_the_first_retry(seconds):
            if seconds == 1:
                raise RuntimeError("stopped")

        sleep.side_effect = fail_after_the_first_retry
        _sync(connection, server)

        assert _imported(connection) == {RAG}
        assert connection.last_synced_at is None
        assert connection.backfill_completed is False

        sleep.side_effect = None
        server.fail_details.clear()
        _sync(connection, server)
        assert _imported(connection) == {SUPPORT, RAG}
        assert connection.backfill_completed is True

    def test_a_kept_trace_that_fails_redaction_does_not_hold_the_window(
        self, monkeypatch, connection, server
    ):
        _sync(connection, server)
        synced_at = connection.last_synced_at
        server.fail_details.clear()
        server.lists_nothing_new()
        _fail_redaction_of(monkeypatch, SUPPORT)
        _sync(connection, server)

        assert _kept(connection) == {SUPPORT: 2}
        assert connection.last_synced_at > synced_at
        assert "redaction_held_runs" not in connection.sync_cursor
        assert _last_sync(connection) == (SyncStatus.PARTIAL, TRIED_AGAIN)

    def test_new_keys_for_the_same_host_keep_the_traces(self, connection, server):
        _sync(connection, server)
        connection.encrypted_credentials = CredentialManager.encrypt(
            {"public_key": "pk-lf-other", "secret_key": "sk-lf-other"}
        )
        connection.save(update_fields=["encrypted_credentials"])
        server.fail_details.clear()
        server.lists_nothing_new()
        _sync(connection, server)

        assert _imported(connection) == {SUPPORT, RAG}
        assert _last_sync(connection) == (SyncStatus.SUCCESS, None)

    def test_another_host_is_not_asked_for_the_traces(self, connection, server):
        _sync(connection, server)
        connection.host_url = "https://other-langfuse.example.com"
        connection.save(update_fields=["host_url"])
        server.lists_nothing_new()
        _sync(connection, server)

        assert server.asked == []
        assert IMPORT_FAILED_TRACES_KEY not in connection.sync_cursor
        assert _last_sync(connection) == (SyncStatus.PARTIAL, SKIPPED)


def test_the_queue_keeps_the_traces_that_failed_least(monkeypatch):
    monkeypatch.setattr(activities, "MAX_FAILED_TRACES", 2)
    connection = SimpleNamespace(id=1, host_url=HOST, sync_cursor={"page": 3})
    message = activities._keep_failed_traces(
        connection, {"often": 3, "once": 1, "twice": 2, "x" * 256: 1}
    )

    assert connection.sync_cursor == {
        "page": 3,
        IMPORT_FAILED_TRACES_KEY: {
            "host_url": HOST,
            "traces": {"once": 1, "twice": 2},
        },
    }
    assert message == (
        "2 traces were not imported. The next sync tries them again. "
        "2 traces could not be imported and are skipped."
    )


@pytest.mark.parametrize("retried", [0, 1, 2])
@pytest.mark.parametrize("skipped", [0, 1, 1200])
@pytest.mark.parametrize("refused", [0, 1, 2])
def test_sync_history_shows_the_notice_and_nothing_added_to_it(
    retried, skipped, refused
):
    parts = [activities._failed_traces_message(retried, skipped)]
    if refused:
        parts.append(activities._refused_rows_sentence(refused))
    message = " ".join(filter(None, parts))

    assert public_sync_message(SimpleNamespace(error_message=message)) == message
    assert IMPORT_NOTE.fullmatch(f"{message} https://user:key@host") is None
