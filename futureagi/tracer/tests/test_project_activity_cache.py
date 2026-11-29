"""Repeated picker reads should not merge the same hourly trace sets again."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.tests._users_live_ch import LiveExecutor


@pytest.mark.integration
@pytest.mark.api
def test_repeat_project_list_reads_result_instead_of_hourly_states(
    auth_client, observe_project
):
    with (
        _ch_test_owned_database("test_activity_cache_") as database,
        _ch_test_native_client(database=database) as client,
        patch("tracer.views.project.V2AnalyticsQueryService") as service,
        patch(
            "tracer.views.project.timezone.now",
            return_value=datetime(2026, 8, 11, tzinfo=UTC),
        ),
    ):
        client.execute("""
            CREATE TABLE trace_count_rollup (
                project_id UUID, hour DateTime('UTC'),
                uniq_traces_state AggregateFunction(uniqExact, String)
            ) ENGINE = AggregatingMergeTree ORDER BY (project_id, hour)
        """)
        client.execute(
            "INSERT INTO trace_count_rollup SELECT toUUID(%(pid)s), "
            "toDateTime('2026-08-11', 'UTC') - toIntervalHour(number %% 256) AS hour, "
            "uniqExactState(toString(number)) FROM numbers(65536) GROUP BY hour",
            {"pid": str(observe_project.id)},
        )
        service.return_value.execute_ch_query.side_effect = LiveExecutor(
            client
        ).execute_ch_query

        def read():
            response = auth_client.get("/tracer/project/list_projects/")
            assert response.status_code == 200
            row = response.json()["result"]["table"][0]
            assert row["last_30_days_vol"] == 65536
            return row, client.last_query.progress.bytes

        cold_row, cold_bytes = read()
        warm_row, warm_bytes = read()
        assert cold_row == warm_row
        # Native progress on a cache hit includes the small cached result, but
        # not the hundreds of hourly states that were read on the cold call.
        assert warm_bytes < cold_bytes
        query_settings = service.return_value.execute_ch_query.call_args.kwargs[
            "settings"
        ]
        assert 0 < query_settings["query_cache_ttl"] <= 30
