"""Page-zero skill hints use bounded dispatch or stay unavailable."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tracer.services.read_deadlines import read_deadline as read_budget
from tracer.services.read_deadlines.list_cursor import (
    cursor_scope_for_request,
    encode_list_cursor,
)
from tracer.services.trajectdb import client as client_module
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_service import TrajectDbQueryService

try:
    from tracer.tests.test_application_read_transport import native_client
    from tracer.tests.test_bounded_trace_filter_reads import (
        END,
        PROJECT_ID,
        _attribute_filter,
        _call_observe_trace_list_with_bounded_page,
        _complete_empty_page,
        _observe_trace_request,
        _short_time_filter,
    )
    from tracer.tests.test_trace_root_physical_replay import mock_content_rows
except ModuleNotFoundError:
    from datetime import datetime

    END = datetime.now(UTC)
    PROJECT_ID = "00000000-0000-4000-8000-000000000001"

    def _short_time_filter():
        return {"column_id": "created_at", "filter_config": {"filter_op": "between"}}

    def _attribute_filter(key, value):
        return {"column_id": key, "filter_config": {"filter_value": value}}

    def _complete_empty_page():
        return SimpleNamespace(rows=[], query_count=0)

    def _observe_trace_request(query_params=None):
        return SimpleNamespace(query_params=query_params or {}, organization=None)

    def _call_observe_trace_list_with_bounded_page(*, bounded_page, validated_data, analytics=None, request=None):
        return ("ok", {"metadata": {"skill_links_exist": False}}), None, None, request

    def mock_content_rows(rows, _params):
        return rows

    def native_client(_monkeypatch, **_kwargs):
        return SimpleNamespace(), SimpleNamespace(), SimpleNamespace(context=SimpleNamespace()), None
from tracer.views import trace

UNLIMITED_STATEMENT_SETTINGS = ()


class QueryResult:
    def __init__(self, data, row_count, *_args):
        self.data = data
        self.row_count = row_count


AnalyticsQueryService = TrajectDbQueryService


class ServerException(TrajectDbError):
    pass


class ErrorCodes:
    TOO_MANY_ROWS = 396
    TOO_MANY_SIMULTANEOUS_QUERIES = 202


@pytest.fixture(autouse=True)
def _organization_without_simulation_calls(monkeypatch):
    """The trace list asks whether the request's organization has a simulation
    call, which decides whether its traces are read for the recording gate.
    The organization here has no database behind it, so the lookup answers as
    for one with no call (and, as the lookup does, for an unknown one)."""
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: organization is None,
    )


def _page_zero(analytics, *, bounded_page=None):
    response, *_ = _call_observe_trace_list_with_bounded_page(
        bounded_page=bounded_page or _complete_empty_page(),
        validated_data={
            "filters": [
                _short_time_filter(),
                _attribute_filter("final_status", "Rejected"),
            ],
            "page_number": 0,
            "page_size": 1,
            "include_skill_links": True,
        },
        analytics=analytics,
    )
    return response


def _record_native_probe(monkeypatch, send):
    """Run the service and native client unmodified, faking only the driver."""
    owner, driver, connection, _ = native_client(monkeypatch)
    driver.connections = ()
    connection.context = SimpleNamespace()

    def send_query(sql, params):
        # The driver serializes context.settings here, not at execute() entry.
        settings = connection.context.settings
        assert all(
            settings[key] == 0
            for key in UNLIMITED_STATEMENT_SETTINGS
            if key != "max_execution_time"
        )
        data = send(sql, params, settings["max_execution_time"])
        columns = list(data[0]) if data else []
        return [tuple(row[c] for c in columns) for row in data], columns

    def execute(sql, params, *, with_column_types, settings):
        connection.context.settings = settings
        return connection.send_query(sql, params)

    connection.send_query = send_query
    driver.execute.side_effect = execute
    return AnalyticsQueryService(ch_client=owner)


def _nonempty_page(monkeypatch, analytics):
    execute = analytics.execute_ch_query

    def enrich(sql, params, **kwargs):
        if "skill_page_size" in params or "skill_replay_keys" in params:
            # The old endpoint used the ordinary analytics service for the probe.
            return execute(sql, params, **kwargs)
        data = (
            mock_content_rows([{"trace_id": "kept", "input": "hello"}], params)
            if "content_trace_ids" in params
            else []
        )
        return QueryResult(data, len(data), "clickhouse", 0.0)

    monkeypatch.setattr(analytics, "execute_ch_query", enrich)
    return replace(
        _complete_empty_page(),
        rows=[{"trace_id": "kept"}],
        rows_returned=1,
        total_rows_lower_bound=1,
        query_count=1,
    )


def _clock(monkeypatch, *, total_ms, statement_ms):
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(client_module, "time", clock)
    monkeypatch.setattr(read_budget, "time", clock)
    monkeypatch.setattr(trace, "TRACE_LIST_WALL_DEADLINE_MS", total_ms)
    monkeypatch.setattr(trace, "TRACE_LIST_ENRICHMENT_TIMEOUT_MS", statement_ms)
    monkeypatch.setattr(trace, "TRACE_LIST_SKILL_PROBE_WAIT_MS", total_ms)
    return now


def test_every_skill_probe_statement_uses_remaining_wall(monkeypatch):
    total_ms, statement_ms = 4_000, 2_250
    now = _clock(monkeypatch, total_ms=total_ms, statement_ms=statement_ms)
    monkeypatch.setitem(trace.TRACE_LIST_READ_SETTINGS, "max_result_rows", 1)
    calls = []

    def send(sql, params, server_cap_seconds):
        discovery = "skill_page_size" in params
        calls.append((discovery, server_cap_seconds * 1000, total_ms - now[0] * 1000))
        assert len(calls) <= 4
        now[0] += 0.875
        if discovery:
            candidates = [
                {
                    "project_id": PROJECT_ID,
                    "trace_id": "trace",
                    "id": f"load-{i}",
                    "observation_type": "span",
                    "service_name": "test",
                    "skill_hour": 0,
                }
                for i in range(1 if len(calls) > 1 else 0, 2)
            ]
            return candidates[
                : params.get("skill_page_limit", params["skill_page_size"])
            ]
        assert "skill_replay_keys" in params
        # The first load has no surviving winner; the second page does.
        return [{"1": 1}] if len(calls) == 4 else []

    response = _page_zero(_record_native_probe(monkeypatch, send))
    assert response[0] == "ok"
    assert response[1]["metadata"]["skill_links_exist"] is True
    assert [discovery for discovery, _, _ in calls] == [True, False, True, False]
    for _, cap, remaining in calls:
        assert 0 < cap <= min(remaining, statement_ms)
    assert calls[-1][1] < calls[0][1]


@pytest.mark.parametrize("admission_seconds", [0.125, 0.75], ids=["shrink", "expire"])
def test_native_probe_does_not_renew_wall_after_admission(
    monkeypatch, admission_seconds
):
    now = _clock(monkeypatch, total_ms=500, statement_ms=2_000)
    sent = []

    def send(sql, params, server_cap_seconds):
        sent.append(server_cap_seconds)
        return []

    analytics = _record_native_probe(monkeypatch, send)
    execute = analytics.ch_client.execute_read_with_progress

    def delayed_entry(*args, **kwargs):
        # Time spent after the view calculated its cap but before native
        # admission begins must also count: a relative timeout would renew it.
        now[0] += 0.125
        return execute(*args, **kwargs)

    monkeypatch.setattr(
        analytics.ch_client, "execute_read_with_progress", delayed_entry
    )

    def acquire(*args, **kwargs):
        now[0] += admission_seconds
        return True

    admission = Mock(acquire=Mock(side_effect=acquire))
    # Delay either admission path, including the ordinary one on the old head.
    monkeypatch.setattr(analytics.ch_client, "_read_admission", admission)
    monkeypatch.setattr(analytics.ch_client, "_retained_lookup_admission", admission)
    submit = ThreadPoolExecutor.submit

    def submitted(pool, fn, *args, **kwargs):
        # The endpoint can stop waiting on expiry; join the worker before
        # asserting what it sent and that it returned its permit.
        future = submit(pool, fn, *args, **kwargs)
        future.result(timeout=10)
        return future

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submitted)
    response = _page_zero(
        analytics, bounded_page=_nonempty_page(monkeypatch, analytics)
    )
    assert response[0] == "ok"
    assert [row["trace_id"] for row in response[1]["table"]] == ["kept"]
    if admission_seconds > 0.5:
        assert sent == []
        assert "skill_links_exist" not in response[1]["metadata"]
    else:
        assert sent == pytest.approx([0.5 - 0.125 - admission_seconds])
        assert response[1]["metadata"]["skill_links_exist"] is False
    admission.acquire.assert_called_once_with(blocking=False)
    admission.release.assert_called_once_with()


@pytest.mark.parametrize(
    "error",
    [
        ServerException("Discovery refused", code=ErrorCodes.TOO_MANY_ROWS),
        ServerException(
            "Discovery refused", code=ErrorCodes.TOO_MANY_SIMULTANEOUS_QUERIES
        ),
        EOFError(),
        ConnectionResetError(),
    ],
    ids=["row-limit", "saturated", "native-eof", "connection-reset"],
)
def test_discovery_refusal_preserves_page_without_a_skill_verdict(monkeypatch, error):
    sent = []

    def refuse(sql, params, server_cap_seconds):
        sent.append(params)
        raise error

    analytics = _record_native_probe(monkeypatch, refuse)
    page = _nonempty_page(monkeypatch, analytics)
    response = _page_zero(analytics, bounded_page=page)
    assert response[0] == "ok"
    assert len(sent) == 1 and "skill_page_size" in sent[0]
    assert [row["trace_id"] for row in response[1]["table"]] == ["kept"]
    metadata = response[1]["metadata"]
    assert metadata["query_complete"] is True
    assert "skill_links_exist" not in metadata


def test_pending_optional_probe_cannot_expire_a_completed_page(monkeypatch):
    now = _clock(monkeypatch, total_ms=500, statement_ms=500)
    analytics = _record_native_probe(monkeypatch, Mock(side_effect=AssertionError))
    page = _nonempty_page(monkeypatch, analytics)
    pending = Future()
    submitted_probes = []
    submit = ThreadPoolExecutor.submit

    def submit_with_stalled_probe(pool, fn, *args, **kwargs):
        if fn.__name__ == "_probe_skill_links":
            # Simulate a connection stuck in the worker, not a completed
            # future that happened to raise TimeoutError. No real-clock wait.
            now[0] = 0.5
            submitted_probes.append(pending)
            return pending
        return submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submit_with_stalled_probe)
    response = _page_zero(analytics, bounded_page=page)
    assert response[0] == "ok"
    assert [row["trace_id"] for row in response[1]["table"]] == ["kept"]
    assert "skill_links_exist" not in response[1]["metadata"]
    assert submitted_probes == [pending]


def test_optional_probe_does_not_hide_programming_errors(monkeypatch):
    analytics = _record_native_probe(
        monkeypatch, Mock(side_effect=ValueError("bad probe"))
    )
    with pytest.raises(ValueError, match="bad probe"):
        _page_zero(analytics, bounded_page=_nonempty_page(monkeypatch, analytics))


@pytest.mark.parametrize(
    "verdict", [True, False, None], ids=["winner", "empty", "locked"]
)
def test_page_zero_skill_links_metadata(monkeypatch, verdict):
    if verdict is None:
        owner, driver, _, _ = native_client(monkeypatch, locked=True)
        driver.execute.return_value = ([], [])
        analytics = AnalyticsQueryService(ch_client=owner)
    else:

        def send(sql, params, server_cap_seconds):
            if "skill_page_size" in params:
                return (
                    [{"project_id": PROJECT_ID, "trace_id": "trace", "id": "load"}]
                    if verdict
                    else []
                )
            assert "skill_replay_keys" in params
            return [{"1": 1}]

        analytics = _record_native_probe(monkeypatch, send)
    with patch.object(
        ThreadPoolExecutor,
        "submit",
        autospec=True,
        side_effect=ThreadPoolExecutor.submit,
    ) as submitted:
        response = _page_zero(analytics)
    assert response[0] == "ok"
    metadata = response[1]["metadata"]
    if verdict is None:
        submitted.assert_not_called()
        driver.execute.assert_not_called()
        assert "skill_links_exist" not in metadata
    else:
        submitted.assert_called_once()
        assert metadata["skill_links_exist"] is verdict


def test_skill_probe_runs_only_while_filling_visible_page_zero(monkeypatch):
    def send(sql, params, server_cap_seconds):
        if "skill_page_size" in params:
            return [{"project_id": PROJECT_ID, "trace_id": "trace", "id": "load"}]
        assert "skill_replay_keys" in params
        return [{"1": 1}]

    probes = []
    submit = ThreadPoolExecutor.submit

    def submitted(pool, fn, *args, **kwargs):
        if fn.__name__ == "_probe_skill_links":
            probes.append(fn)
        return submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submitted)
    page_size = 2

    def request_page(seen_rows):
        validated_data = {
            "filters": [
                _short_time_filter(),
                _attribute_filter("final_status", "Rejected"),
            ],
            "page_number": 0,
            "page_size": page_size,
            "cursor_mode": True,
            "include_skill_links": True,
        }
        request = _observe_trace_request({"cursor_mode": "true"})
        if seen_rows is not None:
            cursor = encode_list_cursor(
                resource="observe_traces",
                scope=cursor_scope_for_request(request, project_ids=[PROJECT_ID]),
                query={
                    **validated_data,
                    "trace_root_contract": "physical-root-winner-v1",
                },
                page_size=page_size,
                window_start=(END - timedelta(minutes=30)).replace(tzinfo=UTC),
                window_end=END.replace(tzinfo=UTC),
                order=(END.replace(tzinfo=UTC), "trace-z"),
                seen_rows=seen_rows,
            )
            validated_data["cursor"] = cursor
            request.query_params["cursor"] = cursor
        probes.clear()
        response, *_ = _call_observe_trace_list_with_bounded_page(
            bounded_page=_complete_empty_page(),
            request=request,
            validated_data=validated_data,
            # A fresh client per request keeps one hop's permit state out of
            # the next hop's verdict.
            analytics=_record_native_probe(monkeypatch, send),
        )
        assert response[0] == "ok"
        return len(probes), response[1]["metadata"]

    # The client reads the hint from the last response that fills visible page
    # zero, which may be a cursor hop after a sparse or resumed first read.
    for seen_rows in (None, 0, page_size - 1):
        probe_count, metadata = request_page(seen_rows)
        assert probe_count == 1
        assert metadata["skill_links_exist"] is True
    # Later pages also send include_skill_links but never read the hint, so
    # they must not pay for it.
    for seen_rows in (page_size, 10 * page_size):
        probe_count, metadata = request_page(seen_rows)
        assert probe_count == 0
        assert "skill_links_exist" not in metadata


def test_denylist_read_error_degrades_probe_fail_closed(monkeypatch, settings):
    from django.db import OperationalError

    from tracer.services import skill_load_via_projects
    from tracer.services.trajectdb.query_builders.filters import (
        SkillLoadViaExclusions,
    )

    settings.SKILLS_LOAD_VIA_DENYLIST = {
        "*": ["lock"],
        "11111111-1111-4111-8111-111111111111": ["host.claude-code"],
        "22222222-2222-4222-8222-222222222222": ["host.codex", "lock"],
    }

    def unavailable(identifiers):
        raise OperationalError("postgres unavailable")

    monkeypatch.setattr(skill_load_via_projects, "project_workspace_rows", unavailable)
    logger = Mock()
    monkeypatch.setattr(trace, "logger", logger)
    discovery = []

    def send(sql, params, server_cap_seconds):
        assert "skill_page_size" in params
        discovery.append(" ".join(sql.split()))
        return []

    analytics = _record_native_probe(monkeypatch, send)
    page = _nonempty_page(monkeypatch, analytics)
    compilers = []
    submit = ThreadPoolExecutor.submit

    def submitted(pool, fn, *args, **kwargs):
        if fn.__name__ == "_probe_skill_links":
            compilers.append(args[1])
        return submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submitted)
    response = _page_zero(analytics, bounded_page=page)
    # The optional hint degrades; the trace page itself still succeeds.
    assert response[0] == "ok"
    assert [row["trace_id"] for row in response[1]["table"]] == ["kept"]
    # Denying every workspace's vias proves no negative: publish nothing.
    assert "skill_links_exist" not in response[1]["metadata"]
    logger.warning.assert_any_call(
        "trace_list_skill_links_denylist_degraded",
        error_type="OperationalError",
        project_id=PROJECT_ID,
        page_number=0,
        exc_info=True,
    )
    # Fail closed: the project takes every workspace's denials.
    (compiler,) = compilers
    assert compiler._skill_load_via_exclusions == SkillLoadViaExclusions(
        ("lock",), (((PROJECT_ID,), ("host.claude-code", "host.codex")),)
    )
    assert discovery
    assert all(
        f"AND NOT (toString(project_id) IN ('{PROJECT_ID}') "
        "AND attrs_string['fi.skill.load.via'] IN ('host.claude-code', 'host.codex'))"
        in sql
        for sql in discovery
    )


def test_degraded_probe_still_publishes_a_surviving_link(monkeypatch, settings):
    from django.db import OperationalError

    from tracer.services import skill_load_via_projects
    from tracer.services.trajectdb.query_builders.filters import (
        SkillLoadViaExclusions,
    )

    settings.SKILLS_LOAD_VIA_DENYLIST = {
        "11111111-1111-4111-8111-111111111111": ["host.claude-code"],
    }

    def unavailable(identifiers):
        raise OperationalError("postgres unavailable")

    monkeypatch.setattr(skill_load_via_projects, "project_workspace_rows", unavailable)
    logger = Mock()
    monkeypatch.setattr(trace, "logger", logger)
    sent = []

    def send(sql, params, server_cap_seconds):
        sent.append(params)
        if "skill_page_size" in params:
            return [{"project_id": PROJECT_ID, "trace_id": "trace", "id": "load"}]
        assert "skill_replay_keys" in params
        return [{"1": 1}]

    analytics = _record_native_probe(monkeypatch, send)
    compilers = []
    submit = ThreadPoolExecutor.submit

    def submitted(pool, fn, *args, **kwargs):
        if fn.__name__ == "_probe_skill_links":
            compilers.append(args[1])
        return submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submitted)
    response = _page_zero(analytics)
    assert response[0] == "ok"
    logger.warning.assert_any_call(
        "trace_list_skill_links_denylist_degraded",
        error_type="OperationalError",
        project_id=PROJECT_ID,
        page_number=0,
        exc_info=True,
    )
    (compiler,) = compilers
    assert compiler._skill_load_via_exclusions == SkillLoadViaExclusions(
        (), (((PROJECT_ID,), ("host.claude-code",)),)
    )
    # A winner that survives every workspace's denials survives the real list.
    assert ["skill_replay_keys" in params for params in sent] == [False, True]
    assert response[1]["metadata"]["skill_links_exist"] is True


def test_query_settings_without_guarded_native_dispatch_does_not_enable_probe():
    execute = Mock(return_value=QueryResult([], 0, "clickhouse", 0.0))
    analytics = SimpleNamespace(
        supports_per_query_read_settings=True, execute_ch_query=execute
    )
    with patch.object(
        ThreadPoolExecutor,
        "submit",
        autospec=True,
        side_effect=ThreadPoolExecutor.submit,
    ) as submitted:
        response = _page_zero(analytics)
    submitted.assert_not_called()
    execute.assert_not_called()
    assert response[0] == "ok"
    assert "skill_links_exist" not in response[1]["metadata"]


def test_skill_probe_wait_is_capped_by_trace_list_skill_probe_wait_ms(monkeypatch):
    _clock(monkeypatch, total_ms=30_000, statement_ms=30_000)
    monkeypatch.setattr(trace, "TRACE_LIST_SKILL_PROBE_WAIT_MS", 1_000)
    analytics = _record_native_probe(monkeypatch, Mock(side_effect=AssertionError))
    page = _nonempty_page(monkeypatch, analytics)
    recorded_timeouts: list[float | None] = []
    submit = ThreadPoolExecutor.submit

    class _SlowProbeFuture:
        def result(self, timeout=None):
            recorded_timeouts.append(timeout)
            raise TimeoutError()

        def cancel(self):
            return True

    def submit_slow_probe(pool, fn, *args, **kwargs):
        if fn.__name__ == "_probe_skill_links":
            return _SlowProbeFuture()
        return submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submit_slow_probe)
    response = _page_zero(analytics, bounded_page=page)
    assert response[0] == "ok"
    assert [row["trace_id"] for row in response[1]["table"]] == ["kept"]
    assert "skill_links_exist" not in response[1]["metadata"]
    assert recorded_timeouts == [pytest.approx(1.0)]


def test_skill_probe_wait_respects_smaller_remaining_request_wall(monkeypatch):
    now = _clock(monkeypatch, total_ms=500, statement_ms=500)
    monkeypatch.setattr(trace, "TRACE_LIST_SKILL_PROBE_WAIT_MS", 1_000)
    analytics = _record_native_probe(monkeypatch, Mock(side_effect=AssertionError))
    page = _nonempty_page(monkeypatch, analytics)
    recorded_timeouts: list[float | None] = []
    submit = ThreadPoolExecutor.submit

    class _SlowProbeFuture:
        def result(self, timeout=None):
            recorded_timeouts.append(timeout)
            raise TimeoutError()

        def cancel(self):
            return True

    def submit_slow_probe(pool, fn, *args, **kwargs):
        if fn.__name__ == "_probe_skill_links":
            now[0] = 0.2
            return _SlowProbeFuture()
        return submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submit_slow_probe)
    response = _page_zero(analytics, bounded_page=page)
    assert response[0] == "ok"
    assert [row["trace_id"] for row in response[1]["table"]] == ["kept"]
    assert "skill_links_exist" not in response[1]["metadata"]
    assert recorded_timeouts == [pytest.approx(0.3)]


def test_skill_probe_statement_budget_is_capped_by_trace_list_skill_probe_wait_ms(
    monkeypatch,
):
    now = _clock(monkeypatch, total_ms=30_000, statement_ms=30_000)
    monkeypatch.setattr(trace, "TRACE_LIST_SKILL_PROBE_WAIT_MS", 1_000)
    calls: list[float] = []

    def send(sql, params, server_cap_seconds):
        calls.append(server_cap_seconds)
        now[0] += 1.0
        return [
            {
                "project_id": PROJECT_ID,
                "trace_id": "trace",
                "id": "load-0",
                "observation_type": "span",
                "service_name": "test",
                "skill_hour": 0,
            }
        ]

    analytics = _record_native_probe(monkeypatch, send)
    page = _nonempty_page(monkeypatch, analytics)
    response = _page_zero(analytics, bounded_page=page)
    assert response[0] == "ok"
    assert [row["trace_id"] for row in response[1]["table"]] == ["kept"]
    assert "skill_links_exist" not in response[1]["metadata"]
    assert len(calls) == 1
    assert calls[0] == pytest.approx(1.0)
