"""One read deadline per public API request, not one per statement.

A public list request runs a page statement and then content, tag and
session-name lookups; ``metrics/daily`` runs two statements. All of them must
share the single wall the request started with: each statement's server cap is
what is left of it, and a statement that would start with nothing left is not
sent (``ReadDeadlineExceeded``, which the views answer with 503).

The analytics service is replaced by a spy and the monotonic clock by a fake
one, so nothing here reads ClickHouse.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse import read_budget
from tracer.services.clickhouse.read_budget import (
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.public_query import service
from tracer.services.public_query.fields import RUNS, THREADS, TRACES

pytestmark = pytest.mark.unit

BUDGET_MS = 30_000


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def advance_ms(self, ms):
        self.now += ms / 1000


class _Spy:
    """Stands in for ``V2AnalyticsQueryService``; records every statement."""

    def __init__(self, clock, responses, spend):
        self.clock = clock
        self.responses = list(responses)
        self.spend = spend
        self.calls = []

    def factory(self):
        return self

    def execute_ch_query(
        self,
        query,
        params=None,
        timeout_ms=None,
        settings=None,
        *,
        server_execution_cap_ms=None,
    ):
        self.calls.append(
            {
                "query": query,
                "params": params,
                "timeout_ms": timeout_ms,
                "settings": settings,
                "cap": server_execution_cap_ms,
                "at_ms": self.clock.now * 1000,
            }
        )
        index = len(self.calls) - 1
        self.clock.advance_ms(self.spend(index, server_execution_cap_ms))
        data = self.responses[index] if index < len(self.responses) else []
        return SimpleNamespace(data=data)


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(read_budget, "time", SimpleNamespace(monotonic=fake.monotonic))
    monkeypatch.setattr(service, "_timeout_ms", lambda: BUDGET_MS)
    monkeypatch.setattr(
        service, "_resolve_media_fields", lambda records, project, budget=None: records
    )
    return fake


@pytest.fixture
def install(monkeypatch, clock):
    def _install(responses, spend=lambda index, cap: 10_000):
        spy = _Spy(clock, responses, spend)
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
            spy.factory,
        )
        return spy

    return _install


@pytest.fixture
def project():
    return SimpleNamespace(id=uuid.uuid4())


@pytest.fixture
def request_stub():
    return SimpleNamespace(
        user=SimpleNamespace(pk=1, id=1, organization=None),
        organization=None,
        workspace=None,
        auth=None,
        org_api_key=None,
    )


def _span_row(project):
    return {
        "id": "s1",
        "trace_id": "t1",
        "public_start_us": 1,
        "project_id": str(project.id),
        "name": "root",
    }


def _traces_with_hydration(request_stub, project, **kwargs):
    # inputs -> content lookup, tags -> tag lookup: page + 2 hydration statements.
    return service.list_resource(
        request_stub, project, TRACES, select="id,inputs,tags", **kwargs
    )


def _traces_responses(project):
    row = _span_row(project)
    content = {"trace_id": "t1", "id": "s1", "public_start_us": 1}
    return [[row], [content], [{"trace_id": "t1", "tags": "[]"}]]


def test_traces_list_statement_caps_share_one_budget(install, request_stub, project):
    spy = install(_traces_responses(project))
    _traces_with_hydration(request_stub, project)

    assert len(spy.calls) == 3
    caps = [call["cap"] for call in spy.calls]
    assert all(cap is not None for cap in caps)
    assert all(0 < cap <= BUDGET_MS for cap in caps)
    # Each statement is capped at what is left once the earlier ones ran.
    assert caps == [30_000, 20_000, 10_000]
    assert caps == sorted(caps, reverse=True) and len(set(caps)) == 3


def test_traces_list_never_allows_more_than_one_budget_in_total(
    install, request_stub, project
):
    # Every statement runs for the whole time it is allowed.
    spy = install(_traces_responses(project), spend=lambda index, cap: cap)
    with pytest.raises(ReadDeadlineExceeded):
        _traces_with_hydration(request_stub, project)

    # The page used the whole wall; nothing was sent after it.
    assert [call["cap"] for call in spy.calls] == [BUDGET_MS]
    assert sum(call["cap"] for call in spy.calls) <= BUDGET_MS


def test_hydration_lookup_is_not_sent_once_the_budget_is_spent(
    install, request_stub, project
):
    spy = install(
        _traces_responses(project),
        # The page statement takes longer than the whole request wall.
        spend=lambda index, cap: BUDGET_MS + 1_000 if index == 0 else 0,
    )
    with pytest.raises(ReadDeadlineExceeded) as raised:
        _traces_with_hydration(request_stub, project)

    assert len(spy.calls) == 1  # the content lookup was never sent
    # The views answer a spent read budget with the existing sanitized 503.
    assert is_clickhouse_api_read_unavailable_error(raised.value)


@pytest.mark.parametrize("resource", [RUNS, TRACES, THREADS])
def test_get_resource_hydration_shares_the_request_budget(install, project, resource):
    row = _span_row(project)
    row.update(session_id=str(uuid.uuid4()))
    content = {"trace_id": "t1", "id": "s1", "public_start_us": 1}
    select = {
        RUNS: "id,inputs",
        TRACES: "id,inputs,tags",
        THREADS: "id,name",
    }[resource]
    spy = install(
        [
            [row],
            [content]
            if resource != THREADS
            else [{"session_id": row["session_id"], "name": "n"}],
            [{"trace_id": "t1", "tags": "[]"}],
        ]
    )
    service.get_resource(project, resource, "x", select=select)

    assert len(spy.calls) == {RUNS: 2, TRACES: 3, THREADS: 2}[resource]
    caps = [call["cap"] for call in spy.calls]
    assert caps[0] == BUDGET_MS
    assert caps == sorted(caps, reverse=True) and len(set(caps)) == len(caps)


def test_metrics_daily_statements_share_one_budget(install, project):
    now = datetime(2026, 1, 5, tzinfo=UTC)
    spy = install([[], []])
    service.daily_metrics(
        project, start_time=now - timedelta(days=3), end_time=now, limit=30
    )

    assert len(spy.calls) == 2
    assert [call["cap"] for call in spy.calls] == [30_000, 20_000]


def test_metrics_daily_second_statement_is_not_sent_when_budget_is_spent(
    install, project
):
    now = datetime(2026, 1, 5, tzinfo=UTC)
    spy = install([[], []], spend=lambda index, cap: BUDGET_MS + 1_000)
    with pytest.raises(ReadDeadlineExceeded):
        service.daily_metrics(
            project, start_time=now - timedelta(days=3), end_time=now, limit=30
        )

    assert len(spy.calls) == 1


def test_each_request_starts_its_own_budget(install, request_stub, project):
    spy = install(_traces_responses(project) * 2)
    _traces_with_hydration(request_stub, project)
    _traces_with_hydration(request_stub, project)

    assert [call["cap"] for call in spy.calls[:3]] == [30_000, 20_000, 10_000]
    # A new request: the clock kept running, but the wall restarted.
    assert spy.calls[3]["cap"] == BUDGET_MS


def test_execute_without_a_deadline_sends_what_it_always_sent(
    install, monkeypatch, clock
):
    spy = install([[{"a": 1}]])
    query, params = "SELECT 1", {"p": 1}
    assert service._execute(query, params) == [{"a": 1}]

    (call,) = spy.calls
    assert call["query"] == query
    assert call["params"] == params
    assert call["timeout_ms"] == BUDGET_MS
    assert call["settings"] == service._read_settings()
    # No request wall: the statement keeps its own server cap of one budget.
    assert call["cap"] == BUDGET_MS


def test_execute_with_a_deadline_caps_the_statement_at_what_is_left(install, clock):
    spy = install([[], []])
    deadline = read_budget.ReadDeadline.start(BUDGET_MS)
    clock.advance_ms(12_000)
    service._execute("SELECT 1", {}, deadline)

    (call,) = spy.calls
    assert call["cap"] == 18_000
    assert call["timeout_ms"] == BUDGET_MS
    assert call["settings"] == service._read_settings()


def test_execute_with_a_spent_deadline_sends_nothing(install, clock):
    spy = install([[]])
    deadline = read_budget.ReadDeadline.start(BUDGET_MS)
    clock.advance_ms(BUDGET_MS + 1)
    with pytest.raises(ReadDeadlineExceeded):
        service._execute("SELECT 1", {}, deadline)

    assert spy.calls == []


def test_execute_below_the_floor_sends_nothing(install, clock, settings):
    settings.EXACT_GRAPH_MIN_REMAINING_MS = 5_000
    spy = install([[]])
    deadline = read_budget.ReadDeadline.start(BUDGET_MS)
    clock.advance_ms(BUDGET_MS - 4_999)
    with pytest.raises(ReadDeadlineExceeded):
        service._execute("SELECT 1", {}, deadline)

    assert spy.calls == []


def test_execute_at_the_floor_is_sent(install, clock, settings):
    settings.EXACT_GRAPH_MIN_REMAINING_MS = 5_000
    spy = install([[]])
    deadline = read_budget.ReadDeadline.start(BUDGET_MS)
    clock.advance_ms(BUDGET_MS - 5_000)
    service._execute("SELECT 1", {}, deadline)

    assert [call["cap"] for call in spy.calls] == [5_000]
