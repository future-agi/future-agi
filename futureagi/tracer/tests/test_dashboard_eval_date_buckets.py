"""Exercise dashboard elections against physical ClickHouse rows."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.schema import (
    CDC_USAGE_APICALLLOG,
    SPANS_TABLE,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_narrow_replay_ch25 import _SPANS_DDL
from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import (
    _REMAP_DDL,
    _TRACES_DDL,
)
from tracer.tests.test_users_native_cost_coverage import _END_USERS_DDL

pytestmark = pytest.mark.integration

MONDAY = datetime(2026, 10, 19, tzinfo=UTC)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
PRIMARY, SECONDARY, SESSION = (str(uuid4()) for _ in range(3))


def _bound(offset):
    if isinstance(offset, int):
        offset = offset * DAY
    return (MONDAY + offset).isoformat()


def _filter(kind, name, value):
    return {
        "metric_type": kind,
        "metric_name": name,
        "operator": "equal_to",
        "value": value,
    }


def _stage_filter(stage):
    return {
        **_filter("custom_attribute", "stage", stage),
        "canonical_filter": {
            "column_id": "stage",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": stage,
            },
        },
    }


def _seeded_eval_buckets(builder_cls):
    project, workspace, trace, stored_session = (str(uuid4()) for _ in range(4))
    with (
        _ch_test_owned_database("test_dashboard_eval_buckets_") as database,
        _ch_test_native_client(
            database=database, settings={"optimize_on_insert": 0}
        ) as client,
    ):
        client.execute(_TRACES_DDL)
        client.execute(_to_single_node_engine(CDC_USAGE_APICALLLOG))
        if builder_cls is DashboardQueryBuilder:
            client.execute(_to_single_node_engine(SPANS_TABLE))
            attr_col, version_col = "span_attr_str", "_peerdb_version"
        else:
            client.execute(
                f"CREATE TABLE spans ({_SPANS_DDL}, INDEX idx_trace_id trace_id "
                "TYPE bloom_filter(0.001) GRANULARITY 1) "
                "ENGINE=ReplacingMergeTree(_version, is_deleted) "
                "PARTITION BY toDate(start_time) PRIMARY KEY (project_id, "
                "observation_type, service_name, toStartOfHour(start_time)) "
                "ORDER BY (project_id, observation_type, service_name, "
                "toStartOfHour(start_time), trace_id, id) SETTINGS index_granularity=64"
            )
            attr_col, version_col = "attrs_string", "_version"
        client.execute("SYSTEM STOP MERGES spans")
        client.execute("SYSTEM STOP MERGES usage_apicalllog")
        client.execute(
            "INSERT INTO traces (id, project_id, _version) VALUES",
            [(trace, project, 1)],
        )
        client.execute(_REMAP_DDL)
        client.execute(
            "INSERT INTO trace_session_id_remap (old_id, new_id) VALUES",
            [(SESSION, stored_session)],
        )
        user, stored_user = (str(uuid4()) for _ in range(2))
        client.execute(
            _REMAP_DDL.replace("trace_session_id_remap", "end_user_id_remap")
        )
        client.execute(
            "INSERT INTO end_user_id_remap (old_id, new_id) VALUES",
            [(user, stored_user)],
        )
        client.execute(_END_USERS_DDL)
        client.execute(
            "INSERT INTO end_users (project_id, end_user_id, user_id, version) VALUES",
            [(project, user, "root-user", 1)],
        )
        sunday = MONDAY - timedelta(minutes=45)
        if builder_cls is DashboardQueryBuilder:
            earliest = sunday - 2 * MINUTE
            client.execute(
                "INSERT INTO spans (project_id, trace_id, id, created_at, start_time, "
                "status, span_attr_str, _peerdb_version, _peerdb_is_deleted) VALUES",
                [
                    (
                        project,
                        trace,
                        "retired",
                        earliest,
                        earliest,
                        "ERROR",
                        {"stage": "retired"},
                        version,
                        deleted,
                    )
                    for version, deleted in ((1, 0), (2, 1))
                ],
            )
        roots = [
            ("a", sunday - timedelta(minutes=1), "OK", "first", stored_session, 1),
            ("a", sunday, "ERROR", "first", stored_session, 2),
            ("b", sunday, "OK", "peer", None, 1),
            ("a", MONDAY, "OK", "other_hour", None, 1),
            ("later", MONDAY, "ERROR", "later", None, 1),
        ]
        client.execute(
            "INSERT INTO spans (project_id, trace_id, id, created_at, start_time, "
            f"status, {attr_col}, trace_session_id, end_user_id, {version_col}) VALUES",
            [
                (
                    project,
                    trace,
                    span,
                    start,
                    start,
                    status,
                    {"stage": stage},
                    sid,
                    stored_user if sid else None,
                    ver,
                )
                for span, start, status, stage, sid, ver in roots
            ],
        )
        # Day eight includes a status correction for each template.
        attempts = [
            (1, PRIMARY, timedelta(0), 0.125, 1, "success"),
            (2, PRIMARY, MINUTE, 0.25, 1, "success"),
            (3, PRIMARY, DAY, 0.5, 1, "success"),
            (4, PRIMARY, 5 * DAY - MINUTE, 0.75, 1, "success"),
            (5, PRIMARY, 8 * DAY, 0.875, 1, "success"),
            (6, PRIMARY, 8 * DAY + MINUTE, 1, 1, "success"),
            (6, PRIMARY, 8 * DAY + MINUTE, 1, 2, "failed"),
            (7, SECONDARY, timedelta(0), 0, 1, "success"),
            (8, SECONDARY, MINUTE, 1, 1, "success"),
            (9, SECONDARY, DAY, 0, 1, "success"),
            (10, SECONDARY, 5 * DAY + MINUTE, 1, 1, "success"),
            (11, SECONDARY, 8 * DAY + MINUTE, 1, 1, "success"),
            (11, SECONDARY, 8 * DAY + MINUTE, 1, 2, "failed"),
            (12, PRIMARY, 20 * DAY, 0.625, 1, "success"),
            (13, SECONDARY, 17 * DAY, 1, 1, "success"),
            (14, SECONDARY, 21 * DAY, 0, 1, "success"),
            (15, SECONDARY, 14 * DAY, 0, 1, "success"),
            (16, PRIMARY, 14 * DAY, 0.25, 1, "success"),
            (17, PRIMARY, 14 * DAY + timedelta(microseconds=1), 0.5, 1, "success"),
        ]
        rows = []
        for row_id, template, offset, score, version, status in attempts:
            payload = {
                "project_id": project,
                "trace_id": trace,
                "output": {"output": score},
            }
            rows.append(
                (
                    row_id,
                    workspace,
                    template,
                    MONDAY + offset,
                    status,
                    json.dumps(json.dumps(payload)),
                    version,
                )
            )
        client.execute(
            "INSERT INTO usage_apicalllog (id, workspace_id, source_id, created_at, "
            "status, config, _peerdb_version) VALUES",
            rows,
        )

        def query(
            *,
            start=0,
            end=1,
            filters=(),
            breakdowns=(),
            aggregation="avg",
            granularity="day",
            statement_only=False,
        ):
            metric = {
                "type": "eval_metric",
                "config_id": PRIMARY,
                "aggregation": aggregation,
            }
            builder = builder_cls(
                {
                    "metrics": [metric],
                    "project_ids": [project],
                    "workspace_id": workspace,
                    "time_range": {
                        "custom_start": _bound(start),
                        "custom_end": _bound(end),
                    },
                    "granularity": granularity,
                    "filters": list(filters),
                    "breakdowns": list(breakdowns),
                }
            )
            if isinstance(builder, DashboardQueryBuilderV2):
                sql, params = builder._build_metric_query_for_snapshot_mode(
                    metric, latest_state=True
                )
            else:
                sql, params = builder.build_metric_query(metric)
            if statement_only:
                return sql, params
            return [
                (bucket.toordinal() - MONDAY.toordinal(), *rest)
                for bucket, *rest in client.execute(sql, params)
            ]

        yield client, query


@pytest.fixture(scope="module")
def eval_buckets(request):
    yield from _seeded_eval_buckets(getattr(request, "param", DashboardQueryBuilderV2))


@pytest.fixture
def monthly_eval_buckets():
    yield from _seeded_eval_buckets(DashboardQueryBuilderV2)


def test_cross_eval_prefers_same_bucket(eval_buckets):
    _, query = eval_buckets
    passed = {**_filter("eval_metric", SECONDARY, "Passed"), "output_type": "PASS_FAIL"}
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    # Day four's only secondary finishes just after the exclusive end of the window.
    assert query(end=5, filters=[passed]) == [(0, 0.25), (4, 0.75)]
    assert query(end=5, breakdowns=[outcome]) == [
        (0, 0.25, "Passed"),
        (1, 0.5, "Failed"),
        (4, 0.75, "Passed"),
    ]
    weekly = query(end=5, granularity="week", breakdowns=[outcome])
    assert weekly == [(0, 0.75, "Passed")]


def test_cross_eval_breakdown_uses_half_open_microsecond_window(eval_buckets):
    _, query = eval_buckets
    monday = 14 * DAY
    tick = timedelta(microseconds=1)
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    weekly = {"granularity": "week", "breakdowns": [outcome]}
    # Monday's two executions share Thursday's companion but not a request window.
    assert query(start=monday, end=monday + tick, **weekly) == [(14, 0.25, "Passed")]
    assert query(start=monday + tick, end=monday + 2 * tick, **weekly) == [
        (14, 0.5, "Passed")
    ]
    assert query(start=monday + 2 * tick, end=monday + 3 * tick, **weekly) == []


def test_companion_uses_the_trace_on_its_current_version(eval_buckets):
    client, query = eval_buckets
    [(workspace, project, trace)] = client.execute(
        "SELECT workspace_id, JSONExtractString(JSONExtractString(config), "
        "'project_id'), eval_trace_id FROM usage_apicalllog WHERE id = 1"
    )
    other_trace = str(uuid4())
    rows = []
    for row_id, template, owner, version in (
        (20, PRIMARY, trace, 1),
        (21, SECONDARY, trace, 1),
        (21, SECONDARY, other_trace, 2),
    ):
        payload = {"project_id": project, "trace_id": owner, "output": {"output": 1}}
        rows.append(
            (
                row_id,
                workspace,
                template,
                MONDAY + 50 * DAY,
                "success",
                json.dumps(json.dumps(payload)),
                version,
            )
        )
    client.execute(
        "INSERT INTO usage_apicalllog (id, workspace_id, source_id, created_at, "
        "status, config, _peerdb_version) VALUES",
        rows,
    )
    assert client.execute(
        "SELECT eval_trace_id FROM usage_apicalllog WHERE id = 21 "
        "ORDER BY _peerdb_version"
    ) == [(trace,), (other_trace,)]
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    assert query(start=50, end=51, breakdowns=[outcome]) == [(50, 1, "(not set)")]


@pytest.mark.parametrize(("day", "status"), [(60, "failed"), (64, "success")])
def test_eval_attempts_use_their_current_workspace(eval_buckets, day, status):
    client, query = eval_buckets
    [(workspace, retained), (_, moved)] = client.execute(
        "SELECT workspace_id, config FROM usage_apicalllog WHERE id IN (1, 2) "
        "ORDER BY id"
    )
    start = MONDAY + day * DAY
    rows = [(day, workspace, PRIMARY, start, "success", retained, 1)]
    for index, template in enumerate((PRIMARY, SECONDARY), start=1):
        for version, owner, state in ((1, workspace, "success"), (2, None, status)):
            rows.append(
                (day + index, owner, template, start + MINUTE, state, moved, version)
            )
    client.execute(
        "INSERT INTO usage_apicalllog (id, workspace_id, source_id, created_at, "
        "status, config, _peerdb_version) VALUES",
        rows,
    )
    assert (
        client.execute(
            "SELECT _peerdb_version, isNull(workspace_id), status FROM usage_apicalllog "
            "WHERE id IN %(ids)s ORDER BY id, _peerdb_version",
            {"ids": (day + 1, day + 2)},
        )
        == [(1, 0, "success"), (2, 1, status)] * 2
    )
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    # The bucket keeps the earlier primary; neither moved row is eligible.
    assert query(start=day, end=day + 1, breakdowns=[outcome]) == [
        (day, 0.125, "(not set)")
    ]


def test_sunday_uses_its_full_calendar_week(eval_buckets):
    _, query = eval_buckets
    passed = {**_filter("eval_metric", SECONDARY, "Passed"), "output_type": "PASS_FAIL"}
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    sunday = {"start": 20, "end": 21, "granularity": "week"}
    assert query(**sunday, filters=[passed]) == [(14, 0.625)]
    assert query(**sunday, breakdowns=[outcome]) == [(14, 0.625, "Passed")]
    # An empty week can use the following Monday, but not its Thursday.
    assert query(start=8, end=21, granularity="week", breakdowns=[outcome]) == [
        (7, 0.875, "Failed"),
        (14, 0.625, "Passed"),
    ]


def test_dense_minute_series_matches_one_companion_per_bucket(eval_buckets):
    client, query = eval_buckets
    client.execute("""
        INSERT INTO usage_apicalllog
            (id, workspace_id, source_id, created_at, status, config, _peerdb_version)
        SELECT seed.id * 10080 + minute, seed.workspace_id, seed.source_id,
               toStartOfDay(seed.created_at) + INTERVAL 28 DAY
                   + toIntervalMinute(minute),
               seed.status, seed.config, 1
        FROM (SELECT * FROM usage_apicalllog WHERE id IN (2, 7, 8)) AS seed
        ARRAY JOIN range(10080) AS minute
        WHERE seed.id = 2 OR seed.id = 7 + modulo(minute, 2)
    """)
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    sql, params = query(
        start=28,
        end=35,
        granularity="minute",
        breakdowns=[outcome],
        statement_only=True,
    )
    assert "GROUP BY owner_project, companion_trace, bucket" in sql
    assert sql.count("ASOF INNER JOIN") == 1
    assert sql.count("ORDER BY usage_cross_ev_bd0_scan._peerdb_version DESC") == 1
    rows = client.execute(sql, params)
    first_minute = MONDAY + 28 * DAY
    actual = [(bucket.replace(tzinfo=UTC), *values) for bucket, *values in rows]
    assert actual == [
        (first_minute + timedelta(minutes=i), 0.25, "Passed" if i % 2 else "Failed")
        for i in range(10080)
    ]


def test_monthly_companion_read_is_scoped_to_primary_traces(monthly_eval_buckets):
    client, query = monthly_eval_buckets
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    passed = {**_filter("eval_metric", SECONDARY, "Passed"), "output_type": "PASS_FAIL"}
    sql, params = query(
        end=MINUTE,
        granularity="month",
        breakdowns=[outcome],
        filters=[passed],
        statement_only=True,
    )
    assert sql.count("FROM usage_apicalllog AS usage_cross_") == 1
    assert sql.count("ASOF INNER JOIN") == 1

    def rows_read():
        rows = client.execute(
            sql,
            params,
            settings={
                "max_rows_to_group_by": 4096,
                "max_rows_to_sort": 4096,
                "use_query_cache": 0,
            },
        )
        assert [(value, label) for _, value, label in rows] == [(0.125, "Passed")]
        return client.last_query.progress.rows

    baseline = rows_read()
    assert baseline > 0
    unrelated = 131072
    seed_params = {
        "workspace_id": params["workspace_id"],
        "project": params["project_ids"][0],
        "created": MONDAY + 7 * DAY,
        "secondary": SECONDARY,
        "unrelated": unrelated,
    }
    client.execute(
        """
        INSERT INTO usage_apicalllog
            (id, workspace_id, source_id, created_at, status, config, _peerdb_version)
        SELECT 1000000 + number, toUUID(%(workspace_id)s), %(secondary)s,
               %(created)s, 'success', toJSONString(toJSONString(map(
                   'project_id', %(project)s, 'trace_id', toString(generateUUIDv4())
               ))), 1
        FROM numbers(%(unrelated)s)
        """,
        seed_params,
    )
    client.execute(
        "INSERT INTO traces (id, project_id, _version) "
        "SELECT toUUID(eval_trace_id), toUUID(%(project)s), 1 FROM usage_apicalllog "
        "WHERE id >= 1000000 AND id < 1000000 + %(unrelated)s",
        seed_params,
    )
    [(attempts, traces)] = client.execute(
        "SELECT count(), uniqExact(eval_trace_id) FROM usage_apicalllog "
        "WHERE id >= 1000000 AND id < 1000000 + %(unrelated)s",
        seed_params,
    )
    assert attempts == traces == unrelated
    # Allow one scan for physical witnesses plus boundary granules. Visibility
    # and version election should not each read the month's unrelated rows.
    assert rows_read() < baseline + unrelated + unrelated // 2

    # Each of 256 visible traces has 24 daily companions and a primary
    # corrected to failed. Their 6,144 trace-days are outside the chart.
    client.execute(
        """
        INSERT INTO usage_apicalllog
            (id, workspace_id, source_id, created_at, status, config, _peerdb_version)
        SELECT id * 32 + attempt, workspace_id,
               if(attempt = 0, %(primary)s, source_id),
               if(attempt = 0, toDateTime(%(start)s),
                  toStartOfMonth(created_at) + toIntervalDay(attempt)),
               status, config, 1
        FROM usage_apicalllog ARRAY JOIN range(25) AS attempt
        WHERE id >= 1000000 AND id < 1000000 + 256
        """,
        {"primary": PRIMARY, "start": MONDAY},
    )
    client.execute(
        """
        INSERT INTO usage_apicalllog
            (id, workspace_id, source_id, created_at, status, config, _peerdb_version)
        SELECT id, workspace_id, source_id, created_at, 'failed', config, 2
        FROM usage_apicalllog WHERE source_id = %(primary)s AND id >= 1000000
        """,
        {"primary": PRIMARY},
    )
    assert client.execute(
        "SELECT _peerdb_version, status, count() FROM usage_apicalllog "
        "WHERE source_id = %(primary)s AND id >= 1000000 "
        "GROUP BY _peerdb_version, status ORDER BY _peerdb_version",
        {"primary": PRIMARY},
    ) == [(1, "success", 256), (2, "failed", 256)]
    rows_read()


def test_companion_read_does_not_repeat_the_primary_election(monthly_eval_buckets):
    client, query = monthly_eval_buckets
    # A third template with the secondary's results, so a second companion
    # matches the same rows and the chart's answer does not change.
    tertiary = str(uuid4())
    client.execute(
        """
        INSERT INTO usage_apicalllog
            (id, workspace_id, source_id, created_at, status, config, _peerdb_version)
        SELECT 3000000 + id, workspace_id, %(tertiary)s, created_at, status, config,
               _peerdb_version
        FROM usage_apicalllog WHERE source_id = %(secondary)s
        """,
        {"tertiary": tertiary, "secondary": SECONDARY},
    )
    outcome = {"type": "eval_metric", "name": SECONDARY, "output_type": "PASS_FAIL"}
    passed = {**_filter("eval_metric", SECONDARY, "Passed"), "output_type": "PASS_FAIL"}
    also_passed = {
        **_filter("eval_metric", tertiary, "Passed"),
        "output_type": "PASS_FAIL",
    }
    sql, params = query(
        end=MINUTE,
        granularity="month",
        breakdowns=[outcome],
        filters=[passed],
        statement_only=True,
    )
    two_sql, two_params = query(
        end=MINUTE,
        granularity="month",
        breakdowns=[outcome],
        filters=[passed, also_passed],
        statement_only=True,
    )
    assert sql.count("FROM usage_apicalllog AS usage_cross_") == 1
    assert two_sql.count("FROM usage_apicalllog AS usage_cross_") == 2

    alone_sql, alone_params = query(
        end=MINUTE, granularity="month", statement_only=True
    )

    def rows_read(statement=sql, statement_params=params):
        rows = client.execute(
            statement, statement_params, settings={"use_query_cache": 0}
        )
        assert [(value, label) for _, value, label in rows] == [(0.125, "Passed")]
        return client.last_query.progress.rows

    def rows_read_alone():
        client.execute(alone_sql, alone_params, settings={"use_query_cache": 0})
        return client.last_query.progress.rows

    baseline = rows_read()
    two_baseline = rows_read(two_sql, two_params)
    alone_baseline = rows_read_alone()
    # Successful reruns of the winning trace in the same bucket, each a distinct
    # storage key with the winner's score. The trace, bucket and companion are
    # unchanged, so only the primary election grows.
    reruns = 4096
    client.execute(
        """
        INSERT INTO usage_apicalllog
            (id, workspace_id, source_id, created_at, status, config, _peerdb_version)
        SELECT 2000000 + rerun.number, seed.workspace_id, seed.source_id,
               seed.created_at + toIntervalMicrosecond(rerun.number + 1),
               seed.status, seed.config, 1
        FROM (SELECT * FROM usage_apicalllog WHERE id = 1) AS seed
        CROSS JOIN numbers(%(reruns)s) AS rerun
        """,
        {"reruns": reruns},
    )
    # The chart without a companion runs one election, which reads each rerun
    # twice: the request slice that finds the storage keys, and the scan of
    # their versions. With a companion, the election also reads the request
    # slice of candidate traces that narrows the visible-trace lookup, so it
    # reads each rerun three times. The companion chart runs two such
    # elections, its own and the one that fixes the companion targets, and
    # no more.
    alone_growth = rows_read_alone() - alone_baseline
    growth = rows_read() - baseline
    two_growth = rows_read(two_sql, two_params) - two_baseline
    assert alone_growth == 2 * reruns
    assert growth == 2 * 3 * reruns
    # A second companion reads only its own template's rows. Any further
    # election would read every rerun at least once more.
    assert growth <= two_growth < growth + reruns


def test_bucket_uses_canonical_root(eval_buckets):
    _, query = eval_buckets
    assert query(breakdowns=[{"type": "custom_attribute", "name": "stage"}]) == [
        (0, 0.25, "first")
    ]
    assert query(filters=[_filter("custom_attribute", "stage", "later")]) == []


@pytest.mark.parametrize(
    "eval_buckets",
    [DashboardQueryBuilder, DashboardQueryBuilderV2],
    ids=["legacy", "v2"],
    indirect=True,
)
def test_two_matching_roots_count_once(eval_buckets):
    _, query = eval_buckets
    error = _filter("system_metric", "status", "ERROR")
    stage = {"type": "custom_attribute", "name": "stage"}
    for start in (-1, 0):
        assert query(
            start=start, filters=[error], breakdowns=[stage], aggregation="count"
        ) == [(0, 1, "first")]


def test_latest_root_with_unmerged_versions(eval_buckets):
    client, query = eval_buckets
    versions = client.execute(
        "SELECT _version, status FROM spans WHERE id = 'a' "
        "AND start_time < %(monday)s ORDER BY _version",
        {"monday": MONDAY},
    )
    assert versions == [(1, "OK"), (2, "ERROR")]
    ok = _filter("system_metric", "status", "OK")
    error = _filter("system_metric", "status", "ERROR")
    for start in (-1, 0):
        assert query(start=start, filters=[ok]) == []
        assert query(start=start, filters=[error]) == [(0, 0.25)]


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        pytest.param("first", [(0, 0.25)], id="attribute"),
        pytest.param("peer", [], id="other_root_attribute"),
        pytest.param("other_hour", [], id="same_id_attribute"),
        pytest.param(None, [(0, 0.25)], id="session"),
    ],
)
def test_out_of_window_root_filter(eval_buckets, stage, expected):
    _, query = eval_buckets
    if stage is None:
        predicate = _filter("system_metric", "session", SESSION)
    else:
        predicate = _stage_filter(stage)
    for start in (-1, 0):
        sql, _ = query(start=start, filters=[predicate], statement_only=True)
        if stage is None:
            assert "FROM trace_session_id_remap" in sql
        else:
            estimate = DashboardQueryBuilderV2.candidate_estimate_statement(sql)
            assert estimate is not None
            assert estimate.removeprefix("EXPLAIN ESTIMATE ") in sql
            key = (
                "project_id, observation_type, service_name, "
                "toStartOfHour(start_time), trace_id, id"
            )
            assert f"({key}) IN (" in estimate
            assert f"SELECT DISTINCT {key}" in estimate
            assert "LIMIT 1 BY s.project_id, s.trace_id" in estimate
        assert query(start=start, filters=[predicate]) == expected


def test_equal_version_child_attribute_does_not_match_root(eval_buckets):
    client, query = eval_buckets
    window = {"start": 40, "end": 41, "aggregation": "count"}
    filters = [_stage_filter("peer")]
    _, params = query(**window, filters=filters, statement_only=True)
    project = params["project_ids"][0]
    traces = [str(uuid4()), str(uuid4())]
    client.execute(
        "INSERT INTO traces (id, project_id, _version) VALUES",
        [(trace, project, 1) for trace in traces],
    )
    attempts = []
    for row_id, trace in enumerate(traces, start=18):
        payload = {"project_id": project, "trace_id": trace, "output": {"output": 1}}
        attempts.append(
            (
                row_id,
                params["workspace_id"],
                PRIMARY,
                MONDAY + 40 * DAY,
                "success",
                json.dumps(json.dumps(payload)),
                1,
            )
        )
    client.execute(
        "INSERT INTO usage_apicalllog (id, workspace_id, source_id, created_at, "
        "status, config, _peerdb_version) VALUES",
        attempts,
    )
    # Give the two traces opposite insertion orders for the same version.
    for parents in (("", "parent"), ("parent", "")):
        client.execute(
            "INSERT INTO spans (project_id, trace_id, id, start_time, "
            "parent_span_id, attrs_string, _version) VALUES",
            [
                (
                    project,
                    trace,
                    "tied",
                    MONDAY,
                    parent,
                    {"stage": "peer" if parent else "root"},
                    1,
                )
                for trace, parent in zip(traces, parents, strict=True)
            ],
        )
    assert client.execute(
        "SELECT count(), uniqExact(parent_span_id) FROM spans WHERE id = 'tied' "
        "GROUP BY project_id, observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id, _version"
    ) == [(2, 2), (2, 2)]
    live_roots = client.execute(
        "SELECT trace_id FROM spans FINAL "
        "PREWHERE project_id = toUUID(%(project)s) AND id = 'tied' "
        "WHERE ifNull(parent_span_id, '') = '' AND is_deleted = 0",
        {"project": project},
    )
    assert len(live_roots) == 1 and live_roots[0][0] in traces
    assert query(**window, filters=[_stage_filter("root")]) == [(40, len(live_roots))]
    assert query(**window, filters=filters) == []


def test_root_key_set_includes_only_physical_root_candidates(eval_buckets):
    client, query = eval_buckets
    sql, params = query(
        end=MINUTE,
        aggregation="count",
        filters=[_filter("system_metric", "status", "ERROR")],
        statement_only=True,
    )
    [(trace,)] = client.execute("SELECT eval_trace_id FROM usage_apicalllog WHERE id=1")
    project = params["project_ids"][0]
    start = MONDAY - 2 * DAY
    columns = "project_id, trace_id, id, start_time, parent_span_id, status, _version"
    client.execute(
        f"INSERT INTO spans ({columns}) "
        "SELECT toUUID(%(project)s), %(trace)s, concat('child-', toString(number)), "
        "%(start)s, 'a', 'OK', 1 FROM numbers(4096)",
        {"project": project, "trace": trace, "start": start},
    )
    for version, parent in enumerate(("", "a"), start=1):
        client.execute(
            f"INSERT INTO spans ({columns}) VALUES",
            [(project, trace, "reparented", start, parent, "OK", version)],
        )
    assert client.execute(
        "SELECT parent_span_id FROM spans WHERE id = 'reparented' ORDER BY _version"
    ) == [("",), ("a",)]
    rows = client.execute(
        sql, params, settings={"max_rows_in_set": 32, "set_overflow_mode": "throw"}
    )
    assert [count for _, count in rows] == [1]


@pytest.mark.parametrize("dimensions", ["status", "user-session"])
def test_filtered_eval_prunes_historical_span_parts(eval_buckets, dimensions):
    client, query = eval_buckets
    filters = (
        [_filter("system_metric", "status", "ERROR")]
        if dimensions == "status"
        else [
            _filter("system_metric", "user", "root-user"),
            _filter("system_metric", "session", SESSION),
        ]
    )
    sql, params = query(
        end=MINUTE, aggregation="count", filters=filters, statement_only=True
    )
    assert sql.count("LIMIT 1 BY s.project_id, s.trace_id") == 1

    def rows_read():
        rows = client.execute(sql, params, settings={"use_query_cache": 0})
        assert [count for _, count in rows] == [1]
        return client.last_query.progress.rows

    baseline = rows_read()
    assert baseline > 0
    prefix = f"history-{dimensions}-"
    # Each row has its own trace. With one trace per part, every granule of a
    # part held the same tiny bloom filter, so a single false positive read the
    # whole part (2,048 rows) in each of the four candidate reads.
    client.execute(
        """
        INSERT INTO spans
            (project_id, start_time, trace_id, id, end_user_id,
             trace_session_id, _version)
        SELECT toUUID(%(project)s), toDateTime64(%(monday)s, 6, 'UTC')
                   - toIntervalDay(100 + intDiv(number, 2048)),
               concat(%(prefix)s, toString(number)), toString(number),
               generateUUIDv4(), generateUUIDv4(), 1
        FROM numbers(49152)
        """,
        {"project": params["project_ids"][0], "monday": MONDAY, "prefix": prefix},
    )
    [(parts, unrelated)] = client.execute(
        "SELECT uniqExact(_part), count() FROM spans WHERE startsWith(trace_id, %(p)s)",
        {"p": prefix},
    )
    assert parts >= 24 and unrelated == 49152
    # Allow boundary granules and bloom positives, not a read of the history.
    assert rows_read() < baseline + unrelated // 8


def test_superseded_usage_is_not_success(eval_buckets):
    client, query = eval_buckets
    assert client.execute(
        "SELECT id, status FROM usage_apicalllog WHERE id IN (6, 11) "
        "ORDER BY id, _peerdb_version"
    ) == [(6, "success"), (6, "failed"), (11, "success"), (11, "failed")]
    assert query(start=4, end=9) == [(4, 0.75), (8, 0.875)]
    passed = _filter("eval_metric", SECONDARY, 1)
    assert query(start=4, end=9, filters=[passed]) == [(4, 0.75)]
