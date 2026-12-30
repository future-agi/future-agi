"""Single-leaf session graph witness and fail-closed fallback contracts."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.trajectdb import exact_graph_reads as graph

pytestmark = pytest.mark.unit
PROJECT = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 8, 28, 22, 36, 52)
END = datetime(2026, 9, 5, 6, 59, 59)


def _leaf(op="in", value=None, kind="text", key="company_id"):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": ["10000001", "10000002"] if value is None else value,
        },
    }


def _filters(*leaves):
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [START, END],
            },
        },
        *(leaves or [_leaf()]),
    ]


def _source(filters=None, enabled=True, lean=False):
    return graph._session_aggregate_source_sql(
        project_id=PROJECT,
        filters=filters or _filters(),
        start_date=START,
        end_date=END,
        include_trace_ids=False,
        anchor_by_session_start=True,
        use_scalar_witness=enabled,
        lean_graph_source=lean,
    )


class _Analytics:
    def __init__(self, errors=(), empty=False):
        self.errors = list(errors)
        self.calls = []
        self.empty = empty

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, dict(params), timeout_ms, dict(settings)))
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        return SimpleNamespace(
            data=[]
            if self.empty
            else [
                {
                    "time_bucket": START.replace(hour=0, minute=0, second=0),
                    "value": 17,
                    "primary_traffic": 2,
                }
            ],
            columns=["time_bucket", "value", "primary_traffic"],
        )


def _read(analytics, filters=None):
    return graph.read_exact_session_system_graph(
        analytics=analytics,
        project_id=PROJECT,
        filters=filters or _filters(),
        interval="day",
        metric_id="latency",
    )


def _message_leaf(column="last_message", op="contains", value="omega", key="column_id"):
    return {
        key: column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def _single_thread_settings():
    return dict(graph.EXACT_GRAPH_READ_SETTINGS)


def test_exhausted_empty_witness_is_complete_not_a_budget_failure():
    analytics = _Analytics(empty=True)
    result = _read(analytics)
    assert len(analytics.calls) == 1
    assert result["query_complete"] is True
    assert all(point["primary_traffic"] == 0 for point in result["data"])


@pytest.fixture
def physical_session_rows():
    """Reference fixtures paired with the six-key generated-SQL contract above."""

    def row(**changes):
        return {
            "project": PROJECT,
            "type": "span",
            "service": "agent",
            "trace": "child-trace",
            "id": "child",
            "start": START + timedelta(seconds=10),
            "version": 1,
            "deleted": False,
            "session": "new-ab",
            "company": "10000001",
            "root": False,
            "latency": 0,
            **changes,
        }

    roots = [
        row(
            id="root-a", trace="a", session="old-a", company=None, root=True, latency=10
        ),
        row(
            id="root-b", trace="b", session="old-b", company=None, root=True, latency=30
        ),
        row(
            id="root-c",
            trace="c",
            session="other-c",
            company=None,
            root=True,
            latency=50,
        ),
    ]
    return row, roots


@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, {"old-a": 20}),
        ({"company": "unselected"}, {}),
        ({"deleted": True, "company": None}, {}),
        ({"session": "other-c"}, {"other-c": 50}),
        ({"session": None}, {}),
        ({"session": "00000000-0000-0000-0000-000000000000"}, {}),
        ({"start": START - timedelta(seconds=1)}, {}),
        ({"start": START + timedelta(minutes=1)}, {"old-a": 20}),
        ({"service": "other", "deleted": True}, {"old-a": 20}),
        ({"type": "log", "deleted": True}, {"old-a": 20}),
        ({"project": "other-tenant", "deleted": True}, {"old-a": 20}),
        ({"start": START + timedelta(hours=1), "deleted": True}, {"old-a": 20}),
    ],
)
def test_physical_witness_fixture_matches_unpruned_membership_and_all_roots(
    physical_session_rows, change, expected
):
    row, roots = physical_session_rows
    rows = [*roots, row(), row(version=2, **change)]

    def identity(item):
        return (
            item["project"],
            item["type"],
            item["service"],
            item["start"].replace(minute=0, second=0, microsecond=0),
            item["trace"],
            item["id"],
        )

    def company_matches(item):
        return item["company"] in {"10000001", "10000002"}

    scan_start = START.replace(minute=0, second=0, microsecond=0)
    scan_end = END.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    physical = [
        item
        for item in rows
        if item["project"] == PROJECT and scan_start <= item["start"] < scan_end
    ]
    witness_ids = {identity(item) for item in physical if company_matches(item)}

    def latest(source):
        winners = {}
        for item in source:
            key = identity(item)
            if key not in winners or winners[key]["version"] < item["version"]:
                winners[key] = item
        return [
            item
            for item in winners.values()
            if not item["deleted"]
            and START <= item["start"] < END
            and item["session"] not in {None, "00000000-0000-0000-0000-000000000000"}
        ]

    aliases = dict.fromkeys(("old-a", "old-b", "new-ab"), "old-a")

    def canonical(item):
        return aliases.get(item["session"], item["session"])

    all_live_roots = [item for item in latest(physical) if item["root"]]

    def graph_values(source):
        selected = {canonical(item) for item in latest(source) if company_matches(item)}
        return {
            session: sum(
                item["latency"] for item in all_live_roots if canonical(item) == session
            )
            / len([item for item in all_live_roots if canonical(item) == session])
            for session in selected & {canonical(item) for item in all_live_roots}
        }

    assert graph_values(physical) == expected
    assert (
        graph_values([item for item in physical if identity(item) in witness_ids])
        == expected
    )
