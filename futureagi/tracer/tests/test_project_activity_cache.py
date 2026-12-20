"""Repeated picker reads should reuse only the requested projects' activity."""

from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.client import ClickHouseClient

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def activity_clients():
    with (
        _ch_test_owned_database("test_activity_cache_") as database,
        _ch_test_native_client(database=database) as admin,
    ):
        admin.execute("""
            CREATE TABLE trace_count_rollup (
                project_id UUID, hour DateTime('UTC'),
                uniq_traces_state AggregateFunction(uniqExact, String)
            ) ENGINE = AggregatingMergeTree ORDER BY (project_id, hour)
        """)
        # Bind the real V2 service to the same verified test target as the seed.
        connection = admin.connection
        with (
            closing(
                ClickHouseClient(
                    host=connection.host,
                    port=connection.port,
                    user=connection.user,
                    password=connection.password,
                    database=database,
                    server_enforced_readonly=False,
                )
            ) as reader,
            patch(
                "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
                return_value=reader,
            ),
            patch(
                "tracer.views.project.timezone.now",
                return_value=datetime(2026, 8, 11, tzinfo=UTC),
            ),
        ):
            yield admin, reader


def _seed(admin, project, volume):
    admin.execute(
        "INSERT INTO trace_count_rollup SELECT toUUID(%(pid)s), "
        "toDateTime('2026-08-11', 'UTC') - toIntervalHour(number %% 256) AS hour, "
        "uniqExactState(toString(number)) FROM numbers(%(volume)s) GROUP BY hour",
        {"pid": str(project.id), "volume": volume},
    )


def _read(auth_client, project, volume):
    response = auth_client.get("/tracer/project/list_projects/", {"name": project.name})
    assert response.status_code == 200
    (row,) = response.json()["result"]["table"]
    assert row["id"] == str(project.id)
    assert row["last_30_days_vol"] == volume
    return row


def test_repeat_project_list_reads_result_instead_of_hourly_states(
    auth_client, observe_project, activity_clients, mocker
):
    admin, reader = activity_clients
    _seed(admin, observe_project, 65536)
    read = mocker.spy(reader, "execute_read_with_progress")
    # A changing request budget must not become a changing native cache key.
    with patch("tracer.views.project.ReadDeadline") as deadline:
        deadline.start.return_value.remaining_ms.side_effect = [1900, 1700]
        cold_row = _read(auth_client, observe_project, 65536)
        cold_bytes = read.spy_return[-1]
        warm_row = _read(auth_client, observe_project, 65536)
        warm_bytes = read.spy_return[-1]
    assert cold_row == warm_row
    assert read.call_count == 2
    # Native progress on a hit excludes the hundreds of hourly states.
    assert warm_bytes < cold_bytes
    assert 0 < read.call_args.kwargs["settings"]["query_cache_ttl"] <= 30


def test_project_list_cache_isolated_by_project(
    auth_client, observe_project, project, activity_clients
):
    admin, _ = activity_clients
    _seed(admin, observe_project, 65536)
    _seed(admin, project, 4096)
    # Same database, user, date window and SQL; only the project parameter varies.
    _read(auth_client, observe_project, 65536)
    _read(auth_client, project, 4096)
    _read(auth_client, observe_project, 65536)
