# ruff: noqa: F811 -- shared isolated CH/PG fixtures
"""A topic of 13,000 sessions narrows the Sessions and Trace lists.

The list readers QA saw fail (the session slice page and the trace list's
bounded filter page) run here against the test ClickHouse through the real
``ClickHouseClient``. A topic's 10,000 newest ids (here 13,000, all of the
topic) bind as one ``session_id in`` filter; each statement the readers send
must stay under ClickHouse's ``max_query_size`` (262,144 bytes), and the page
must be exactly the page the same statements select with the ids as
literals (``max_query_size`` raised for that run).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.selectors.session_candidate_slice import read_candidate_slice_page
from tracer.services.clickhouse import client as client_module
from tracer.services.clickhouse.client import ClickHouseClient
from tracer.services.clickhouse.external_id_sets import externalize_id_sets
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.tests._base_list_parity import source_row
from tracer.tests.test_base_list_current_publication_clickhouse import (  # noqa: F401
    current_writer,
    live_writer,
    metric_ch,
    publication_store,
)

pytestmark = pytest.mark.integration

MAX_QUERY_SIZE = 262_144
TOPIC_SIZE = 13_000
SESSIONS = 30
START = datetime(2026, 12, 3, tzinfo=UTC)
END = START + timedelta(days=7)


def _window():
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START.isoformat(), END.isoformat()],
        },
    }


def _topic_filter(ids):
    return {
        "column_id": "session_id",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": list(ids),
        },
    }


@pytest.fixture
def seeded(current_writer):
    """30 sessions in the window, two traces each; 15 of them in the topic,
    which holds 12,985 more sessions this project has no spans for."""
    writer = current_writer
    sessions = [uuid4() for _ in range(SESSIONS)]
    for index, session in enumerate(sessions):
        at = END - timedelta(hours=3 * index + 1)
        for trace in range(2):
            source_row(
                writer,
                session=session,
                at=at + timedelta(minutes=trace),
                span=f"root-{index}-{trace}",
                trace=f"trace-{index}-{trace}",
            )
    in_topic = [str(s) for i, s in enumerate(sessions) if i % 2 == 0]
    topic = in_topic + [str(uuid4()) for _ in range(TOPIC_SIZE - len(in_topic))]
    return writer, topic, in_topic


@pytest.fixture
def app_client(seeded):
    writer, _, _ = seeded
    driver = writer.store.client
    client = ClickHouseClient(
        host=driver.connection.host,
        port=driver.connection.port,
        database=driver.connection.database,
        user=driver.connection.user,
        password=driver.connection.password,
        server_enforced_readonly=False,
    )
    try:
        yield client
    finally:
        client.close()


class _Sizes:
    """Records each statement's rendered size as the driver would send it."""

    def __init__(self, monkeypatch, driver, *, literal=False):
        self.sizes: list[int] = []
        self.external = 0

        def recorded(query, params):
            sent, bound, tables = (
                (query, params, []) if literal else externalize_id_sets(query, params)
            )
            rendered = driver.substitute_params(
                sent, bound or {}, driver.connection.context
            )
            self.sizes.append(len(rendered))
            self.external += len(tables)
            return sent, bound, tables

        monkeypatch.setattr(client_module, "externalize_id_sets", recorded)


def _session_page(client, project_id, filters, *, raise_parser_limit=False):
    builder = SessionListQueryBuilderV2(
        project_id=str(project_id),
        filters=filters,
        page_number=0,
        page_size=10,
        bounded_internal_scan=True,
    )
    assert builder.supports_candidate_cursor_page()

    def settings(max_result_rows):
        values = {"max_result_rows": max_result_rows, "use_query_cache": 0}
        if raise_parser_limit:
            values["max_query_size"] = 16 * 1024 * 1024
        return values

    page = read_candidate_slice_page(
        builder=builder,
        analytics=AnalyticsQueryService(ch_client=client),
        deadline=ReadDeadline.start(60_000),
        read_settings=settings,
        query_timeout_ms=30_000,
    )
    return [str(row["session_id"]) for row in page.rows], page.remaining_count


@pytest.mark.django_db(transaction=True)
def test_a_13k_topic_pages_the_session_list_exactly(seeded, app_client, monkeypatch):
    writer, topic, in_topic = seeded
    project_id = writer.lease.project_id
    driver = writer.store.client
    filters = [_window(), _topic_filter(topic)]

    sent = _Sizes(monkeypatch, driver)
    page, remaining = _session_page(app_client, project_id, filters)
    assert sent.external > 0
    assert max(sent.sizes) < MAX_QUERY_SIZE, sent.sizes

    # The same statements with the 13,000 ids as literals.
    literal = _Sizes(monkeypatch, driver, literal=True)
    expected, expected_remaining = _session_page(
        app_client, project_id, filters, raise_parser_limit=True
    )
    assert max(literal.sizes) > MAX_QUERY_SIZE

    assert page == expected
    assert remaining == expected_remaining
    # The newest ten sessions of the topic, newest first.
    assert page == in_topic[:10]
