"""The arrival pager pages a DateTime64 arrival column exactly.

clickhouse-driver binds a ``datetime`` parameter in whole seconds. The pager
used to bind the last row's ``_peerdb_synced_at`` back as a ``datetime``, so
once at least a page of rows (200) shared one second, the next page repeated
the last one and the read never advanced. It now orders, pages and bounds a
DateTime64 arrival column by its integer epoch microseconds, and raises when a
page does not advance.

The live tests run the real pager on the ClickHouse sidecar against bursts
that share one microsecond and one second.
"""

from __future__ import annotations

import os
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.selectors.eval_tasks import continuous_candidates as pager
from tracer.services.derived_metrics import changes

PAGE = pager._RELATION_PAGE_SIZE
ARRIVAL = "toUnixTimestamp64Micro(_peerdb_synced_at)"


class _Result:
    def __init__(self, data):
        self.data = data


def _budget():
    return pager._ReadBudget(pager.time.monotonic() + 30)


def _read(analytics, *, floor, ceiling):
    return pager._read_relation_refs_paged(
        analytics,
        project_id=str(uuid.uuid4()),
        table="tracer_eval_logger",
        arrival_column="_peerdb_synced_at",
        arrival_predicate=pager._arrival_window_sql("_peerdb_synced_at"),
        bounds=pager._arrival_window_bounds(floor, ceiling),
        project_predicate="",
        budget=_budget(),
    )


def _row(arrival_us, relation_id, trace_id):
    return {
        "arrival_order": arrival_us,
        "relation_id": relation_id,
        "trace_id": trace_id,
        "span_id": "",
        "session_id": "",
    }


@pytest.mark.unit
def test_keyset_binds_integer_microseconds(monkeypatch):
    monkeypatch.setattr(
        pager, "_expand_relation_ref_page", lambda *_, refs, **__: list(refs)
    )
    arrival_us = 1_796_400_000_123_456
    ids = sorted(str(uuid.uuid4()) for _ in range(PAGE + 1))
    calls = []

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            calls.append((query, dict(params)))
            if len(calls) == 1:
                return _Result(
                    [_row(arrival_us, i, f"t{n}") for n, i in enumerate(ids[:PAGE])]
                )
            return _Result([_row(arrival_us, ids[PAGE], "last")])

    floor = datetime(2026, 12, 4, 1, 0, 0, 250_000, tzinfo=UTC)
    refs = _read(Analytics(), floor=floor, ceiling=floor + timedelta(seconds=1))

    assert len(refs) == PAGE + 1
    first, second = calls
    assert f"{ARRIVAL} AS arrival_order" in first[0]
    assert f"{ARRIVAL} >= %(arrival_floor_us)s" in first[0]
    assert first[1]["arrival_floor_us"] == 1_796_346_000_250_000
    assert second[1]["relation_after"] == (
        arrival_us,
        ids[PAGE - 1],
        f"t{PAGE - 1}",
        "",
        "",
    )


@pytest.mark.unit
def test_a_page_that_does_not_advance_fails_closed(monkeypatch):
    monkeypatch.setattr(
        pager, "_expand_relation_ref_page", lambda *_, refs, **__: list(refs)
    )
    page = [_row(7, f"id-{n:03d}", f"t{n}") for n in range(PAGE)]

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            return _Result(page)

    floor = datetime(2026, 12, 4, tzinfo=UTC)
    with pytest.raises(pager.ContinuousCandidateReadError, match="did not advance"):
        _read(Analytics(), floor=floor, ceiling=floor + timedelta(hours=1))


@pytest.mark.unit
def test_annotation_window_is_bound_in_integer_microseconds():
    observed = {}

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            observed.update(query=query, params=dict(params))
            return _Result([])

    floor = datetime(2026, 12, 4, 1, 0, 0, 250_000, tzinfo=UTC)
    pager._read_changed_annotation_refs(
        Analytics(),
        project_id=str(uuid.uuid4()),
        floor=floor,
        ceiling=floor + timedelta(seconds=1),
        budget=_budget(),
    )

    assert "FROM model_hub_score" in observed["query"]
    assert f"{ARRIVAL} < %(arrival_ceiling_us)s" in observed["query"]
    assert observed["params"]["arrival_floor_us"] == 1_796_346_000_250_000
    assert observed["params"]["arrival_ceiling_us"] == 1_796_346_001_250_000


def _remap_row(version_us, old_id, new_id):
    return {"arrival_order": version_us, "old_id": old_id, "new_id": new_id}


@pytest.mark.unit
def test_remap_keyset_binds_integer_microseconds():
    version_us = 1_796_400_000_654_321
    olds = sorted(str(uuid.uuid4()) for _ in range(PAGE + 1))
    calls = []

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            calls.append((query, dict(params)))
            if len(calls) == 1:
                return _Result([_remap_row(version_us, o, "n") for o in olds[:PAGE]])
            return _Result([_remap_row(version_us, olds[PAGE], "n")])

    floor = datetime(2026, 12, 4, tzinfo=UTC)
    ids = pager._read_changed_remap_ids(
        Analytics(),
        table="trace_session_id_remap",
        floor=floor,
        ceiling=floor + timedelta(hours=1),
        budget=_budget(),
    )

    assert set(ids) == {*olds, "n"}
    first, second = calls
    assert "toUnixTimestamp64Micro(version) AS arrival_order" in first[0]
    assert "toUnixTimestamp64Micro(version) >= %(arrival_floor_us)s" in first[0]
    assert "toUnixTimestamp64Micro(version) > %(remap_after_version)s" in second[0]
    assert second[1]["remap_after_version"] == version_us
    assert second[1]["remap_after_old"] == olds[PAGE - 1]


@pytest.mark.unit
def test_a_remap_page_that_does_not_advance_fails_closed():
    page = [_remap_row(7, f"old-{n:03d}", "new") for n in range(PAGE)]

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            return _Result(page)

    floor = datetime(2026, 12, 4, tzinfo=UTC)
    with pytest.raises(pager.ContinuousCandidateReadError, match="did not advance"):
        pager._read_changed_remap_ids(
            Analytics(),
            table="end_user_id_remap",
            floor=floor,
            ceiling=floor + timedelta(hours=1),
            budget=_budget(),
        )


@pytest.mark.unit
def test_version_arrival_stays_integer_nanoseconds():
    assert pager._arrival_order_sql("_version") == "_version"
    assert pager._arrival_order_sql("_peerdb_synced_at") == ARRIVAL


@pytest.mark.unit
def test_end_user_window_is_bound_in_integer_microseconds():
    observed = {}

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            observed.update(query=query, params=dict(params))
            return _Result([])

    floor = datetime(2026, 12, 4, 1, 0, 0, 250_000, tzinfo=UTC)
    pager._read_changed_end_user_ids(
        Analytics(),
        project_id=str(uuid.uuid4()),
        floor=floor,
        ceiling=floor + timedelta(seconds=1),
        budget=_budget(),
    )

    assert "FROM end_users" in observed["query"]
    arrival = "toUnixTimestamp64Micro(greatest(version, first_seen))"
    assert f"{arrival} >= %(arrival_floor_us)s" in observed["query"]
    assert f"{arrival} < %(arrival_ceiling_us)s" in observed["query"]
    assert observed["params"]["arrival_floor_us"] == 1_796_346_000_250_000
    assert observed["params"]["arrival_ceiling_us"] == 1_796_346_001_250_000


@pytest.mark.unit
@pytest.mark.parametrize(
    ("table", "order_sql", "floor", "ceiling"),
    [
        (
            "tracer_eval_logger",
            ARRIVAL,
            1_796_346_000_250_000,
            1_796_346_600_750_000,
        ),
        (
            "tracer_eval_logger_v2",
            "_version",
            1_796_346_000_250_000_000,
            1_796_346_600_750_000_000,
        ),
    ],
)
def test_derived_metric_eval_window_is_bound_in_integers(
    settings, table, order_sql, floor, ceiling
):
    settings.CH25_EVAL_LOGGER_TABLE = table
    calls = []

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            calls.append((query, dict(params)))
            return _Result([])

    analytics = Analytics()
    # The window floor is the watermark less the five-minute overlap.
    watermark = datetime(2026, 12, 4, 1, 5, 0, 250_000, tzinfo=UTC)
    refs, aliases = changes._relation_refs(
        analytics,
        analytics,
        {"project_id": str(uuid.uuid4()), "committed_attempts": ()},
        eval_watermark_ns=changes.ns(watermark),
        remap_cursor_ns=0,
        ceiling=datetime(2026, 12, 4, 1, 10, 0, 750_000, tzinfo=UTC),
        eval_config_ids=(str(uuid.uuid4()),),
        budget=changes.MetricReadBudget(),
    )

    assert (refs, aliases) == ([], ())
    (query, params), *_ = [c for c in calls if "metric_floor" in c[1]]
    assert f"FROM {table}\n" in query
    assert f"{order_sql} >= %(metric_floor)s" in query
    assert f"{order_sql} < %(metric_ceiling)s" in query
    assert type(params["metric_floor"]) is int
    assert type(params["metric_ceiling"]) is int
    assert params["metric_floor"] == floor
    assert params["metric_ceiling"] == ceiling


class _LiveAnalytics:
    def __init__(self, client):
        self.client = client
        self.queries = 0

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.queries += 1
        rows, columns = self.client.execute(
            query, params, with_column_types=True, settings=settings
        )
        names = [name for name, _ in columns]
        return _Result([dict(zip(names, row, strict=True)) for row in rows])


@pytest.fixture
def ch():
    with ExitStack() as stack:
        try:
            database = stack.enter_context(_ch_test_owned_database("test_arrival_"))
            client = stack.enter_context(_ch_test_native_client(database=database))
        except pytest.skip.Exception as exc:
            # The CI job names its sidecar, so a skip there would hide the check.
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(f"ClickHouse sidecar required in CI: {exc}")
            raise
        yield client


@pytest.mark.integration
@pytest.mark.parametrize("precision", [6, 9])
def test_live_bursts_in_one_second_are_read_once(ch, monkeypatch, precision):
    monkeypatch.setattr(
        pager, "_expand_relation_ref_page", lambda *_, refs, **__: list(refs)
    )
    ch.execute(
        "CREATE TABLE tracer_eval_logger (id UUID, trace_id Nullable(UUID), "
        "observation_span_id Nullable(String), trace_session_id Nullable(UUID), "
        f"_peerdb_synced_at DateTime64({precision})) "
        "ENGINE = MergeTree ORDER BY id"
    )
    second = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    same_micro = second + timedelta(microseconds=123_456)
    relation = uuid.uuid4()
    rows = [(relation, uuid.uuid4(), None, None, same_micro) for _ in range(250)]
    rows += [
        (uuid.uuid4(), uuid.uuid4(), None, None, second + timedelta(microseconds=n))
        for n in range(PAGE)
    ]
    ch.execute(
        "INSERT INTO tracer_eval_logger "
        "(id, trace_id, observation_span_id, trace_session_id, _peerdb_synced_at) "
        "VALUES",
        rows,
    )
    expected = sorted(str(r[1]) for r in rows)
    if precision == 9:
        # Below one microsecond: truncation keeps [floor, ceiling) exact.
        inside, outside = uuid.uuid4(), uuid.uuid4()
        for trace, literal in (
            (inside, "2026-12-04 05:00:00.999999500"),
            (outside, "2026-12-04 05:00:01.000000500"),
        ):
            ch.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id, _peerdb_synced_at) "
                f"SELECT generateUUIDv4(), toUUID('{trace}'), "
                f"toDateTime64('{literal}', 9, 'UTC')"
            )
        expected = sorted([*expected, str(inside)])
    analytics = _LiveAnalytics(ch)

    refs = _read(analytics, floor=second, ceiling=second + timedelta(seconds=1))

    assert sorted(trace for trace, _, _ in refs) == expected
    # 450 or 451 rows in pages of 200: three pages, each one query.
    assert analytics.queries == 3


@pytest.mark.integration
def test_live_remap_burst_in_one_microsecond_is_read_once(ch):
    ch.execute(
        "CREATE TABLE trace_session_id_remap (old_id UUID, new_id UUID, "
        "version DateTime64(6, 'UTC')) "
        "ENGINE = ReplacingMergeTree(version) ORDER BY old_id"
    )
    built = datetime(2026, 12, 4, 5, 0, 0, 654_321, tzinfo=UTC)
    rows = [(uuid.uuid4(), uuid.uuid4(), built) for _ in range(450)]
    ch.execute(
        "INSERT INTO trace_session_id_remap (old_id, new_id, version) VALUES", rows
    )
    analytics = _LiveAnalytics(ch)

    ids = pager._read_changed_remap_ids(
        analytics,
        table="trace_session_id_remap",
        floor=built - timedelta(seconds=1),
        ceiling=built + timedelta(seconds=1),
        budget=_budget(),
    )

    assert set(ids) == {str(value) for row in rows for value in row[:2]}
    assert analytics.queries == 3


@pytest.mark.unit
@pytest.mark.parametrize("source", ["eval", "annotation"])
def test_cdc_window_falls_back_inside_one_parenthesized_predicate(
    monkeypatch, settings, source
):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    monkeypatch.setattr(
        "tracer.selectors.eval_tasks.row_resolver.project_eval_config_ids",
        lambda _, *, include_retired: (str(uuid.uuid4()),),
    )
    calls = []

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            calls.append((query, dict(params)))
            return _Result([])

    read = getattr(pager, f"_read_changed_{source}_refs")
    floor = datetime(2026, 12, 4, 1, 0, 0, 250_000, tzinfo=UTC)
    read(
        Analytics(),
        project_id=str(uuid.uuid4()),
        floor=floor,
        ceiling=floor + timedelta(seconds=1),
        budget=_budget(),
    )

    # One statement per page, as before: the fallback is a predicate only.
    ((query, params),) = calls
    fallback = "toUnixTimestamp64Micro(updated_at)"
    # The whole window is one parenthesized term, so the tenant and keyset
    # predicates ANDed after it bound both of its branches.
    where = query.split("WHERE", 1)[1].lstrip()
    assert where.startswith(f"(({ARRIVAL} >= %(arrival_floor_us)s")
    assert f"{ARRIVAL} < {pager._CDC_UNSET_SYNCED_AT_BEFORE_US}" in query
    assert f"{fallback} >= %(arrival_floor_us)s" in query
    assert f"{fallback} < %(arrival_ceiling_us)s" in query
    expected = {
        "arrival_floor_us",
        "arrival_ceiling_us",
        "project_id",
        "nil_uuid",
        "relation_page_size",
    }
    if source == "eval":
        expected.add("relation_config_ids")
    assert set(params) == expected


@pytest.mark.integration
@pytest.mark.django_db
def test_only_owned_retired_results_revisit_project_spans(
    ch, custom_eval_config, observe_project, settings
):
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.selectors.eval_tasks.row_resolver import project_eval_config_ids

    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    project_id = custom_eval_config.project_id
    foreign = CustomEvalConfig.objects.create(
        project=observe_project, eval_template=custom_eval_config.eval_template
    )
    custom_eval_config.delete()
    foreign.delete()
    assert str(custom_eval_config.pk) not in project_eval_config_ids(str(project_id))

    ch.execute(
        "CREATE TABLE tracer_eval_logger (id UUID, custom_eval_config_id UUID, "
        "deleted UInt8, trace_id Nullable(UUID), observation_span_id Nullable(String), "
        "trace_session_id Nullable(UUID), updated_at DateTime64(6), "
        "_peerdb_synced_at DateTime64(6)) ENGINE = MergeTree ORDER BY id"
    )
    ch.execute(
        "CREATE TABLE spans (project_id UUID, trace_id String, id String, "
        "trace_session_id Nullable(UUID)) ENGINE = MergeTree ORDER BY id"
    )
    floor = datetime(2026, 12, 4, tzinfo=UTC)
    ch.execute(
        "INSERT INTO tracer_eval_logger "
        "(id, custom_eval_config_id, deleted, observation_span_id, updated_at) VALUES",
        [
            (uuid.uuid4(), custom_eval_config.pk, 1, "owned", floor),
            (uuid.uuid4(), foreign.pk, 1, "shared", floor),
        ],
    )
    ch.execute(
        "INSERT INTO spans (project_id, trace_id, id) VALUES",
        [(project_id, "trace", span) for span in ("owned", "shared")],
    )
    assert pager._read_changed_eval_refs(
        _LiveAnalytics(ch),
        project_id=str(project_id),
        floor=floor,
        ceiling=floor + timedelta(seconds=1),
        budget=_budget(),
    ) == [("trace", "owned", pager.NIL_UUID)]


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("source", ["eval", "annotation"])
def test_live_row_without_landing_time_is_windowed_on_its_change_time(
    ch, custom_eval_config, observe_project, monkeypatch, settings, source
):
    """A CDC row whose landing time was never filled keeps the 1970 column
    zero. It is read when its own ``updated_at`` is in the window; a row with
    a real landing time is judged on that time alone."""

    monkeypatch.setattr(
        pager, "_expand_relation_ref_page", lambda *_, refs, **__: list(refs)
    )
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    table = "tracer_eval_logger" if source == "eval" else "model_hub_score"
    owner_column = "custom_eval_config_id" if source == "eval" else "tracer_project_id"
    # No DEFAULT on the landing time: an insert that omits it stores 1970.
    ch.execute(
        f"CREATE TABLE {table} (id UUID, trace_id Nullable(UUID), "
        "observation_span_id Nullable(String), trace_session_id Nullable(UUID), "
        f"{owner_column} UUID, updated_at DateTime64(6, 'UTC'), "
        "_peerdb_synced_at DateTime64(6, 'UTC')) "
        "ENGINE = MergeTree ORDER BY id"
    )
    project = custom_eval_config.project_id
    owner = custom_eval_config.pk if source == "eval" else project
    other_owner = observe_project.id
    if source == "eval":
        from tracer.models.custom_eval_config import CustomEvalConfig

        other_owner = CustomEvalConfig.objects.create(
            project=observe_project, eval_template=custom_eval_config.eval_template
        ).pk
    floor = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    ceiling = floor + timedelta(minutes=10)
    inside, outside = floor + timedelta(minutes=3), floor - timedelta(hours=1)
    names = (
        "unset_inside",
        "unset_outside",
        "unset_at_ceiling",
        "real_inside",
        "real_outside_fallback_inside",
        "other_project_unset_inside",
        "other_project_real_inside",
    )
    traces = {name: uuid.uuid4() for name in names}
    unset = [
        ("unset_inside", owner, inside),
        ("unset_outside", owner, outside),
        ("unset_at_ceiling", owner, ceiling),
        ("other_project_unset_inside", other_owner, inside),
    ]
    ch.execute(
        f"INSERT INTO {table} (id, trace_id, {owner_column}, updated_at) VALUES",
        [(uuid.uuid4(), traces[name], proj, at) for name, proj, at in unset],
    )
    real = [
        ("real_inside", owner, inside, outside),
        ("real_outside_fallback_inside", owner, outside, inside),
        ("other_project_real_inside", other_owner, inside, inside),
    ]
    ch.execute(
        f"INSERT INTO {table} "
        f"(id, trace_id, {owner_column}, _peerdb_synced_at, updated_at) VALUES",
        [
            (uuid.uuid4(), traces[name], proj, synced, updated)
            for name, proj, synced, updated in real
        ],
    )
    # The omitted landing time really is the 1970 column zero.
    unset_rows = ch.execute(
        f"SELECT count() FROM {table} "
        "WHERE toUnixTimestamp64Micro(_peerdb_synced_at) = 0"
    )
    assert unset_rows == [(len(unset),)]
    analytics = _LiveAnalytics(ch)
    read = getattr(pager, f"_read_changed_{source}_refs")

    refs = read(
        analytics,
        project_id=str(project),
        floor=floor,
        ceiling=ceiling,
        budget=_budget(),
    )

    expected = {"unset_inside", "real_inside"}
    assert sorted(trace for trace, _, _ in refs) == sorted(
        str(traces[name]) for name in expected
    )
    assert analytics.queries == 1
