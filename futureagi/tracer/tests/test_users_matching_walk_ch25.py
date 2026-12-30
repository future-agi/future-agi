"""Two-page cursor proof of the matching-activity walk on live ClickHouse 25.

One seeded population carries every mutation the walk must survive - a witness
only on an older version, a latest version handed to another user, a
tombstone, a remap alias, a case-variant value and an uncurated user - plus
activity outside the newest slice, so the published totals can only be right
if they come from the whole-window replay. The manager is driven end to end
through a table-binding executor; slices are forced to two users so the page
walks several slices and the cursor is resumed twice.
"""

import re
import uuid
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.read_deadlines.list_cursor import ListCursor
from tracer.services.users_list_manager import UsersListManager

PROJECT = str(uuid.UUID(int=71))
ORGANIZATION = str(uuid.UUID(int=72))
USER_A, USER_B, USER_C, USER_D = (str(uuid.UUID(int=n)) for n in (81, 82, 83, 84))
USER_E, USER_F, USER_G, USER_H = (str(uuid.UUID(int=n)) for n in (85, 86, 87, 88))
ALIAS_OF_E = str(uuid.UUID(int=89))
WINDOW_START = datetime(2026, 8, 1, tzinfo=UTC)
WINDOW_END = WINDOW_START + timedelta(days=3)
SERVICE = "tracer.services.users_list_manager.V2AnalyticsQueryService"


def _bind(sql, tables):
    spans, end_users, remap = tables
    sql = sql.replace("FROM end_users AS eu", f"FROM {end_users} AS eu")
    sql = sql.replace("FROM end_user_id_remap", f"FROM {remap}")
    return re.sub(r"\bspans\b", spans, sql)


class _LiveExecutor:
    """Runs the manager's statements as they are, on the seeded tables."""

    def __init__(self, client, tables):
        self.client = client
        self.tables = tables
        self.statements: list[str] = []

    def execute_ch_query(
        self,
        query,
        params=None,
        timeout_ms=None,
        settings=None,
        *,
        server_execution_cap_ms=None,
    ):
        self.statements.append(query)
        started = monotonic()
        rows, columns = self.client.execute(
            _bind(query, self.tables), params or {}, with_column_types=True
        )
        elapsed_ms = (monotonic() - started) * 1000.0
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows],
            columns=names,
            query_time_ms=elapsed_ms,
        )


@pytest.mark.unit
@pytest.mark.parametrize("elapsed_seconds", [0.0, 0.025, 1.25])
def test_live_executor_reports_measured_query_time(elapsed_seconds):
    client = SimpleNamespace(
        execute=lambda *args, **kwargs: ([(7,)], [("value", "UInt64")])
    )
    executor = _LiveExecutor(
        client, ("fixture_spans", "fixture_users", "fixture_remap")
    )
    with patch(f"{__name__}.monotonic", side_effect=(50.0, 50.0 + elapsed_seconds)):
        result = executor.execute_ch_query("SELECT 7 AS value")
    assert result.query_time_ms == pytest.approx(elapsed_seconds * 1000)
    assert result.data == [{"value": 7}]
    assert result.columns == ["value"]


def _manager(
    *, value="gold", window_start=WINDOW_START, window_end=WINDOW_END, project=PROJECT
):
    return UsersListManager(
        organization_id=ORGANIZATION,
        allowed_project_ids=[project],
        project_id=project,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [window_start.isoformat(), window_end.isoformat()],
                },
            },
            {
                "column_id": "tag",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": value,
                },
            },
        ],
        requested_columns=[],
        attribute_keys=[],
    )


def _never_seed(**kwargs):
    raise AssertionError("the whole-window candidate statement must never run")


def _cursor(read):
    assert read.has_more and read.checkpoint_order is not None
    return ListCursor(
        window_start=read.window_start,
        window_end=read.window_end,
        order=tuple(read.checkpoint_order),
        seen_rows=read.seen_rows,
    )




