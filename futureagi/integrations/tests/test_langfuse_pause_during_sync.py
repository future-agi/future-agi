"""A Langfuse connection paused while its import runs stays paused.

The import stops at its next checkpoint, keeps the page it saved last and goes
on from there once the connection is resumed.
"""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from django.db import OperationalError, connections, transaction

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    SyncLog,
    SyncStatus,
)
from integrations.serializers.sync_log import SyncLogSerializer
from integrations.services.diagnostic_projection import PAUSED_DURING_SYNC
from integrations.temporal import activities
from integrations.temporal.activities import (
    IMPORT_RESUME_KEY,
    poll_active_integrations,
)
from tracer.models.trace import Trace

from .test_langfuse_backfill_resume import (
    PagedLangfuse3,
    _imported,
    _start_backfill,
    _sync,
)
from .test_langfuse_newer_reads import RAG, RECENT, SUPPORT


class ActingLangfuse3(PagedLangfuse3):
    """Runs *act* once, while it serves list page or trace detail *at*."""

    def __init__(self, pages, *, at, act, **kwargs):
        super().__init__(pages, **kwargs)
        self.at = at
        self.act = act

    def __call__(self, method, url, params=None, **kwargs):
        asked = urlsplit(url).path.rsplit("/", 1)[1]
        if asked == "traces":
            asked = int((params or {}).get("page", 1))
        if self.act and asked == self.at:
            act, self.act = self.act, None
            act()
        return super().__call__(method, url, params=params, **kwargs)

    def pages_read(self):
        return [int(request["page"]) for request in self.list_requests]


def _pause(connection):
    """What the pause endpoint writes."""
    row = IntegrationConnection.no_workspace_objects.get(id=connection.id)
    row.status = ConnectionStatus.PAUSED
    row.save(update_fields=["status", "updated_at"])


def _resume(connection):
    """What the resume endpoint writes."""
    row = IntegrationConnection.no_workspace_objects.get(id=connection.id)
    row.status = ConnectionStatus.ACTIVE
    row.status_message = ""
    row.save(update_fields=["status", "status_message", "updated_at"])


def _delete(connection):
    """What the delete endpoint does."""
    IntegrationConnection.no_workspace_objects.get(id=connection.id).delete()


def _unlink(connection):
    """What deleting the target project does to the row."""
    IntegrationConnection.no_workspace_objects.filter(id=connection.id).update(
        project=None
    )


def _relink(connection):
    IntegrationConnection.no_workspace_objects.filter(id=connection.id).update(
        project_id=connection.project_id
    )


CLAIM = 1
EXIT = 2


def _act_ahead_of_lock(monkeypatch, number, act):
    """Run *act* right ahead of the run's row lock *number*: CLAIM or EXIT."""
    lock = activities._lock_connection
    taken = []

    def act_then_lock(connection_id):
        taken.append(connection_id)
        if len(taken) == number:
            act()
        return lock(connection_id)

    monkeypatch.setattr(activities, "_lock_connection", act_then_lock)


def _is_locked(connection):
    """Whether another database session finds the connection's row locked."""

    def probe():
        rows = IntegrationConnection.no_workspace_objects.select_for_update(nowait=True)
        try:
            with transaction.atomic():
                rows.get(id=connection.id)
        except OperationalError:
            return True
        finally:
            connections.close_all()
        return False

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(probe).result()


def _log(connection):
    return SyncLog.objects.filter(connection=connection).latest("started_at")


def _assert_stays_paused(connection):
    assert connection.status == ConnectionStatus.PAUSED
    assert not connection.status_message
    assert _log(connection).completed_at is not None
    with patch.object(activities, "dispatch_connection_sync") as dispatch:
        poll_active_integrations()
    dispatch.assert_not_called()


@pytest.fixture(autouse=True)
def sleep():
    with patch("time.sleep") as mock_sleep:
        yield mock_sleep


@pytest.fixture
def connection(integration_connection):
    _start_backfill(integration_connection)
    return integration_connection


@pytest.mark.django_db(transaction=True)
class TestPauseDuringSync:
    def test_the_import_stops_ahead_of_the_next_page_and_resumes_there(
        self, connection
    ):
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: _pause(connection)
        )
        _sync(connection, server)

        _assert_stays_paused(connection)
        assert server.pages_read() == [1]
        assert _imported(connection) == {SUPPORT}
        resume = connection.sync_cursor[IMPORT_RESUME_KEY]
        assert resume["next_page"] == {"kind": "int", "page": 2}
        assert connection.last_synced_at is None
        assert connection.backfill_completed is False
        assert connection.total_traces_synced == 1
        log = _log(connection)
        assert log.status == SyncStatus.PARTIAL
        assert log.traces_fetched == 1
        assert SyncLogSerializer(log).data["error_message"] == PAUSED_DURING_SYNC

        _resume(connection)
        _sync(connection, server)

        assert server.pages_read() == [1, 2]
        assert _imported(connection) == {SUPPORT, RAG}
        assert connection.status == ConnectionStatus.ACTIVE
        assert connection.last_synced_at is not None
        assert connection.backfill_completed is True
        assert IMPORT_RESUME_KEY not in connection.sync_cursor
        assert connection.total_traces_synced == 2

    def test_a_pause_on_the_last_page_keeps_the_finished_progress(self, connection):
        server = ActingLangfuse3(
            [[SUPPORT]], at=SUPPORT, act=lambda: _pause(connection)
        )
        _sync(connection, server)

        _assert_stays_paused(connection)
        assert connection.last_synced_at is not None
        assert connection.backfill_completed is True
        assert connection.total_traces_synced == 1
        assert _log(connection).status == SyncStatus.SUCCESS

    def test_a_pause_in_a_run_that_reaches_its_time_budget(
        self, monkeypatch, connection
    ):
        monkeypatch.setattr(activities, "IMPORT_RUN_TIME_BUDGET_SECONDS", 0)
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: _pause(connection)
        )
        _sync(connection, server)

        _assert_stays_paused(connection)
        assert connection.last_synced_at is None
        assert connection.sync_cursor[IMPORT_RESUME_KEY]["next_page"]["page"] == 2

    @pytest.mark.parametrize(
        ("page", "log_status"), [(1, SyncStatus.FAILED), (2, SyncStatus.PARTIAL)]
    )
    def test_an_error_after_the_pause_leaves_it_paused(
        self, connection, page, log_status
    ):
        """The page read that fails is the one the pause lands on."""
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]],
            at=page,
            act=lambda: _pause(connection),
            fail_once_on_page=page,
        )
        _sync(connection, server)

        _assert_stays_paused(connection)
        assert server.failed_pages == {page}
        assert connection.last_synced_at is None
        assert _log(connection).status == log_status

        _resume(connection)
        _sync(connection, server)
        assert connection.status == ConnectionStatus.ACTIVE
        assert _imported(connection) == {SUPPORT, RAG}

    def test_a_pause_stops_the_retries_of_failed_traces(self, connection, sleep):
        server = PagedLangfuse3([[SUPPORT, RAG]], fail_details=[SUPPORT, RAG])

        def pause_ahead_of_the_retries(seconds):
            if seconds == 5:
                server.fail_details.clear()
                _pause(connection)

        sleep.side_effect = pause_ahead_of_the_retries
        _sync(connection, server)

        _assert_stays_paused(connection)
        assert server.details_read() == []
        assert connection.last_synced_at is None

        sleep.side_effect = None
        _resume(connection)
        _sync(connection, server)
        assert connection.status == ConnectionStatus.ACTIVE
        assert _imported(connection) == {SUPPORT, RAG}

    def test_a_pause_stops_the_reads_of_traces_without_spans(self, connection, sleep):
        Trace.objects.create(project=connection.project, external_id=RECENT)
        server = PagedLangfuse3([[SUPPORT]])

        def pause_ahead_of_the_reads(seconds):
            if seconds == 5:
                _pause(connection)

        sleep.side_effect = pause_ahead_of_the_reads
        _sync(connection, server)

        _assert_stays_paused(connection)
        assert server.details_read() == [SUPPORT]

        sleep.side_effect = None
        _resume(connection)
        _sync(connection, server)
        assert connection.status == ConnectionStatus.ACTIVE
        assert server.details_read() == [SUPPORT, SUPPORT, RECENT]

    def test_a_pause_while_the_redaction_engines_are_unavailable(
        self, monkeypatch, connection
    ):
        def pause_then_fail(*args, **kwargs):
            _pause(connection)
            raise activities.PIIScrubError("engines unavailable")

        monkeypatch.setattr(
            activities, "langfuse_pii_redaction_enabled", lambda project: True
        )
        monkeypatch.setattr(activities, "redact_langfuse_traces", pause_then_fail)
        server = PagedLangfuse3([[SUPPORT]])
        _sync(connection, server)

        _assert_stays_paused(connection)
        assert server.list_requests == []

    @pytest.mark.parametrize(
        ("change", "status", "message"),
        [
            (_pause, ConnectionStatus.PAUSED, None),
            (_delete, ConnectionStatus.ACTIVE, None),
            (
                _unlink,
                ConnectionStatus.PAUSED,
                "Target project was deleted. Please reconfigure.",
            ),
        ],
    )
    def test_a_change_between_the_read_and_the_claim_starts_no_import(
        self, monkeypatch, connection, change, status, message
    ):
        _act_ahead_of_lock(monkeypatch, CLAIM, lambda: change(connection))
        server = PagedLangfuse3([[SUPPORT]])
        _sync(connection, server)

        assert connection.deleted is (change is _delete)
        assert connection.status == status
        assert connection.status_message == message
        assert server.list_requests == []
        assert not SyncLog.objects.filter(connection=connection).exists()

    def test_the_claim_holds_the_row_lock_and_the_import_does_not(
        self, monkeypatch, connection
    ):
        save = IntegrationConnection.save
        at_claim, at_import = [], []

        def probed_save(row, *args, **kwargs):
            if kwargs.get("update_fields") == ["status", "updated_at"]:
                at_claim.append((row.status, _is_locked(row)))
            return save(row, *args, **kwargs)

        monkeypatch.setattr(IntegrationConnection, "save", probed_save)
        server = ActingLangfuse3(
            [[SUPPORT]], at=1, act=lambda: at_import.append(_is_locked(connection))
        )
        _sync(connection, server)

        assert at_claim == [(ConnectionStatus.SYNCING, True)]
        assert at_import == [False]
        assert connection.status == ConnectionStatus.ACTIVE

    @pytest.mark.parametrize("stop", [_pause, _unlink])
    def test_a_stopped_run_closes_its_log_under_the_row_lock(
        self, monkeypatch, connection, stop
    ):
        save = SyncLog.save
        locked = []

        def probed_save(log, *args, **kwargs):
            locked.append(_is_locked(connection))
            return save(log, *args, **kwargs)

        monkeypatch.setattr(SyncLog, "save", probed_save)
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: stop(connection)
        )
        _sync(connection, server)

        # The log is created with the row free and closed with it locked.
        assert locked == [False, True]
        assert server.pages_read() == [1]

    def test_a_resume_while_the_run_stops_keeps_the_connection_active(
        self, monkeypatch, connection
    ):
        _act_ahead_of_lock(monkeypatch, EXIT, lambda: _resume(connection))
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: _pause(connection)
        )
        _sync(connection, server)

        assert server.pages_read() == [1]
        assert connection.status == ConnectionStatus.ACTIVE
        assert connection.total_traces_synced == 1
        log = _log(connection)
        assert log.status == SyncStatus.PARTIAL
        assert log.completed_at is not None
        assert log.error_message == PAUSED_DURING_SYNC

        _sync(connection, server)
        assert server.pages_read() == [1, 2]
        assert _imported(connection) == {SUPPORT, RAG}
        assert connection.backfill_completed is True
        assert connection.total_traces_synced == 2

    def test_a_delete_while_a_paused_run_stops_closes_the_log_only(
        self, monkeypatch, connection
    ):
        _act_ahead_of_lock(monkeypatch, EXIT, lambda: _delete(connection))
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: _pause(connection)
        )
        _sync(connection, server)

        assert connection.deleted is True
        assert connection.status == ConnectionStatus.PAUSED
        assert connection.total_traces_synced == 0
        log = _log(connection)
        assert log.status == SyncStatus.PARTIAL
        assert log.completed_at is not None
        assert log.traces_fetched == 1

    @pytest.mark.parametrize("paused", [False, True])
    def test_a_deleted_project_pauses_the_connection_with_its_reason(
        self, monkeypatch, connection, paused
    ):
        if paused:
            _act_ahead_of_lock(monkeypatch, EXIT, lambda: _pause(connection))
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: _unlink(connection)
        )
        _sync(connection, server)

        assert server.pages_read() == [1]
        assert connection.status == ConnectionStatus.PAUSED
        assert connection.status_message == (
            "Target project was deleted during sync. Please reconfigure."
        )
        log = _log(connection)
        assert log.status == SyncStatus.PARTIAL
        assert log.completed_at is not None
        assert log.error_message == "Project deleted during sync"

    def test_a_connection_deleted_with_its_project_is_left_as_it_is(
        self, monkeypatch, connection
    ):
        _act_ahead_of_lock(monkeypatch, EXIT, lambda: _delete(connection))
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: _unlink(connection)
        )
        _sync(connection, server)

        assert server.pages_read() == [1]
        assert connection.deleted is True
        assert connection.status == ConnectionStatus.SYNCING
        assert connection.status_message is None
        log = _log(connection)
        assert log.completed_at is not None
        assert log.error_message == "Connection deleted during sync"

    def test_a_project_linked_again_ahead_of_the_lock_lets_the_import_go_on(
        self, monkeypatch, connection
    ):
        _act_ahead_of_lock(monkeypatch, EXIT, lambda: _relink(connection))
        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=SUPPORT, act=lambda: _unlink(connection)
        )
        _sync(connection, server)

        assert server.pages_read() == [1, 2]
        assert connection.status == ConnectionStatus.ACTIVE
        assert not connection.status_message
        assert connection.backfill_completed is True
        assert _log(connection).status == SyncStatus.SUCCESS

    def test_an_error_after_a_delete_writes_nothing_on_the_row(self, connection):
        server = ActingLangfuse3(
            [[SUPPORT]],
            at=1,
            act=lambda: _delete(connection),
            fail_once_on_page=1,
        )
        _sync(connection, server)

        assert connection.deleted is True
        assert connection.status == ConnectionStatus.SYNCING
        assert connection.status_message is None

    @pytest.mark.parametrize("paused_and_resumed", [False, True])
    @pytest.mark.parametrize(
        ("fail_page", "status"),
        [(None, ConnectionStatus.ACTIVE), (1, ConnectionStatus.ERROR)],
    )
    def test_a_connection_that_is_not_paused_shows_how_the_run_ended(
        self, connection, paused_and_resumed, fail_page, status
    ):
        def act():
            if paused_and_resumed:
                _pause(connection)
                _resume(connection)

        server = ActingLangfuse3(
            [[SUPPORT], [RAG]], at=1, act=act, fail_once_on_page=fail_page
        )
        _sync(connection, server)

        assert connection.status == status
        assert bool(connection.status_message) is (status == ConnectionStatus.ERROR)
        assert connection.backfill_completed is (fail_page is None)
        assert _imported(connection) == (set() if fail_page else {SUPPORT, RAG})
