"""ADD110 C5B RED-first contracts for the isolated database test lane.

Continues the bound C5 module, correcting its topology and RED validity. The
writer ran static validation only. EXPECTATIONS.json contains predictions, not
executed database results. Tests intentionally are not xfailed.

EVERY executed route uses canonical v2 spans and the lifecycle-capable CDC eval
logger. Base-class names identify code, not a historical physical schema. The
superseded base filter is compile-only; private V2 _agg rewrite bypasses are not
executed. SQL is executed unchanged. The storage predicate is a seed oracle,
never injected into production SQL. Only real dimension dictionary names are
patched, following test_nk20_raw_metrics_ch.py. No PG mirror or fake FK is used.

The continuation brief binds not_assessed_count and the shared upstream skip
reason fi.trial.after_deadline. It does not imply producer changes have landed.
"""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.query_builders.eval_metrics import (
    EvalMetricsQueryBuilder,
)
from tracer.services.clickhouse.schema import CDC_EVAL_LOGGER, _to_single_node_engine
from tracer.services.clickhouse.v2.query_builders.eval_metrics import (
    EvalMetricsQueryBuilderV2,
)
from tracer.tests._ch_seed import seed_ch_span, seed_ch_spans

KEY = "fi.trial.after_deadline"
LATE_SKIP_REASON = KEY
START = datetime.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(
    hours=1
)
END = START + timedelta(hours=2)
PROJECT = UUID(int=110501)
OTHER_PROJECT = UUID(int=110502)
ORGANIZATION = UUID(int=110503)
ABSENT = object()

# Byte-exact canonical-v2 oracle from the bound ADD110-STORAGE packet.
# Numeric 1 matches ONLY when the producer preserved bool type in attrs_bool.
LATE_SQL = (
    "((mapContains(attrs_bool, %(late_key)s) AND "
    "attrs_bool[%(late_key)s] = %(late_bool_one)s) OR "
    "(mapContains(attrs_string, %(late_key)s) AND "
    "attrs_string[%(late_key)s] = %(late_string_true)s))"
)
LATE_PARAMS = {"late_key": KEY, "late_bool_one": 1, "late_string_true": "true"}


@dataclass(frozen=True)
class Route:
    name: str
    builder_version: str
    kind: str = "SCORE"
    entry: str = "build"
    membership: str = "none"


ROUTES = (
    Route("base-score", "base"),
    Route("base-pass-fail", "base", "PASS_FAIL"),
    Route("base-choices-list", "base", "CHOICES"),
    Route("base-choices-scalar", "base", "CHOICES_SCALAR"),
    Route("base-score-agg-alias", "base", entry="_build_score_agg"),
    Route("base-pass-fail-agg-alias", "base", "PASS_FAIL", "_build_pass_fail_agg"),
    Route("base-fallback", "base", "FALLBACK"),
    Route("v2-score", "v2"),
    Route("v2-pass-fail", "v2", "PASS_FAIL"),
    Route("v2-choices-list", "v2", "CHOICES"),
    Route("v2-choices-scalar", "v2", "CHOICES_SCALAR"),
    Route("v2-fallback", "v2", "FALLBACK"),
    Route("v2-trace-filter", "v2", membership="trace"),
    Route("v2-span-filter", "v2", membership="span"),
    Route("v2-session-membership", "v2", membership="session"),
    Route("v2-user-membership", "v2", membership="user"),
)
CORE_ROUTES = (ROUTES[0], ROUTES[7])
LATE_VALUES = (("bool-true", True), ("string-true", "true"))
FLOW_VALUES = (
    ("absent", ABSENT),
    ("bool-false", False),
    ("string-True", "True"),
    ("string-one", "1"),
    ("number-one", 1),
)
EXTRA_CONTROLS = (
    ("null", None),
    ("zero", 0),
    ("two", 2),
    ("upper", "TRUE"),
    ("padded", " true "),
    ("false-string", "false"),
    ("empty-list", []),
    ("true-list", [True]),
    ("empty-object", {}),
    ("nested", {"nested": True}),
)
OTHER_SKIP_REASONS = (
    ("absent", None),
    ("empty", ""),
    ("missing-input", "missing input"),
    ("old-short-alias", "after_deadline"),
    ("old-prose-alias", "late input"),
    ("prefix-only", "fi.trial.after_deadline.extra"),
)


def _pairs(values):
    return [
        pytest.param(route, value, id=f"{route.name}-{label}")
        for route in ROUTES
        for label, value in values
    ]


def _insert(client, table, row):
    columns = list(row)
    client.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES",
        [tuple(row[column] for column in columns)],
    )


@contextmanager
def _owned_store():
    with _ch_test_owned_database("test_add110_c5b_v2_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as native:
            native.execute(_to_single_node_engine(CDC_EVAL_LOGGER))
            for dimension in ("trace", "session"):
                table = f"add110_c5_{dimension}"
                native.execute(
                    f"CREATE TABLE {table} (id UUID, project_id UUID) ENGINE=Memory"
                )
                native.execute(
                    f"CREATE DICTIONARY {table}_dict (id UUID, project_id UUID) "
                    f"PRIMARY KEY id SOURCE(CLICKHOUSE(DB '{database}' "
                    f"TABLE '{table}')) LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0)"
                )
            http = _open_ch_test_http_client(database=database)
            try:
                native.execute("SYSTEM STOP MERGES spans")
                try:
                    yield native, http
                finally:
                    native.execute("SYSTEM START MERGES spans")
            finally:
                http.close()


@pytest.fixture(scope="module")
def v2_store():
    with _owned_store() as store:
        yield store


@pytest.fixture
def isolated_dimensions(monkeypatch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    original = EvalMetricsQueryBuilder._project_predicate

    def scoped_dimensions(self):
        return (
            original(self)
            .replace("'trace_session_dict'", "'add110_c5_session_dict'")
            .replace("'trace_dict'", "'add110_c5_trace_dict'")
        )

    monkeypatch.setattr(
        EvalMetricsQueryBuilder, "_project_predicate", scoped_dimensions
    )


class World:
    def __init__(self, store, route):
        self.native, self.http = store
        self.route = route
        self.config = uuid4()
        self.trace, self.other_trace = uuid4(), uuid4()
        self.session, self.other_session = uuid4(), uuid4()
        self.user = uuid4()
        for dimension, current, foreign in (
            ("trace", self.trace, self.other_trace),
            ("session", self.session, self.other_session),
        ):
            table = f"add110_c5_{dimension}"
            self.native.execute(
                f"INSERT INTO {table} VALUES",
                [(current, PROJECT), (foreign, OTHER_PROJECT)],
            )
            self.native.execute(f"SYSTEM RELOAD DICTIONARY {table}_dict")
        self.root = uuid4().hex[:16]
        self.child = uuid4().hex[:16]
        self.sibling = uuid4().hex[:16]
        self.span(self.root, ABSENT, root=True)

    def span(
        self,
        sid,
        value,
        *,
        version=1,
        root=False,
        carrier="span",
        foreign=False,
        start_hours=0,
    ):
        attributes = {} if value is ABSENT else {KEY: value}
        row = {
            "id": sid,
            "project_id": str(OTHER_PROJECT if foreign else PROJECT),
            "org_id": str(ORGANIZATION),
            "trace_id": str(self.other_trace if foreign else self.trace),
            "trace_session_id": str(self.other_session if foreign else self.session),
            "end_user_id": str(self.user),
            "parent_span_id": None if root else self.root,
            "name": "add110-root" if root else "add110-child",
            "observation_type": "llm",
            "status": "OK",
            "start_time": START + timedelta(hours=start_hours, minutes=5),
            "end_time": START + timedelta(hours=start_hours, minutes=6),
            "created_at": START + timedelta(seconds=version),
            "updated_at": START + timedelta(seconds=version),
            "span_attributes": attributes if carrier == "span" else {},
            "eval_attributes": attributes if carrier == "eval" else {},
            "resource_attributes": attributes if carrier == "resource" else {},
            "metadata": attributes if carrier == "metadata" else {},
            "input": json.dumps(attributes) if carrier == "input" else "",
            "output": json.dumps(attributes) if carrier == "output" else "",
            "span_events": (
                [{"name": "late", "attributes": attributes}]
                if carrier == "events"
                else []
            ),
        }
        if carrier == "nested-key":
            row["span_attributes"] = {"fi": {"trial": {"after_deadline": value}}}
        if version == 1:
            seed_ch_span(row, client=self.http)
        else:
            # Resolve revision from stored time, avoiding host/server clock skew.
            latest = self.native.execute(
                "SELECT max(_version) FROM spans WHERE project_id = %(project)s "
                "AND trace_id = %(trace)s AND id = %(span)s",
                {
                    "project": row["project_id"],
                    "trace": row["trace_id"],
                    "span": sid,
                },
            )[0][0]
            assert latest > 0
            row["created_at"] = datetime.utcfromtimestamp(
                latest / 1_000_000_000
            ) + timedelta(seconds=1)
            seed_ch_spans([row], client=self.http, version_from_created_at=True)

    def assert_stored_late(self, sid, expected):
        rows = self.native.execute(
            f"SELECT {LATE_SQL} FROM spans FINAL "
            "WHERE project_id = %(project)s AND trace_id = %(trace)s "
            "AND id = %(span)s",
            {
                **LATE_PARAMS,
                "project": PROJECT,
                "trace": str(self.trace),
                "span": sid,
            },
        )
        assert rows == [(int(expected),)], (self.route.name, sid, rows)

    def evaluation(
        self,
        sid,
        success,
        *,
        target="span",
        foreign=False,
        hour=0,
        status="completed",
        skipped_reason=None,
    ):
        scalar = self.route.kind == "CHOICES_SCALAR"
        _insert(
            self.native,
            "tracer_eval_logger",
            {
                "id": uuid4(),
                "trace_id": (
                    None
                    if target == "session"
                    else (self.other_trace if foreign else self.trace)
                ),
                "trace_session_id": self.other_session if foreign else self.session,
                "observation_span_id": sid if target == "span" else None,
                "target_type": target,
                "custom_eval_config_id": self.config,
                "output_float": float(success),
                "output_bool": int(success),
                "output_str": ("yes" if success else "no") if scalar else None,
                "output_str_list": (
                    "[]" if scalar else json.dumps(["yes" if success else "no"])
                ),
                "status": status,
                "skipped_reason": skipped_reason,
                "created_at": START + timedelta(minutes=10, hours=hour),
                "updated_at": START + timedelta(minutes=10, hours=hour),
                "_peerdb_synced_at": START,
                "_peerdb_version": 1,
                "_peerdb_is_deleted": 0,
                "deleted": 0,
            },
        )

    def builder(self):
        route = self.route
        cls = (
            EvalMetricsQueryBuilderV2
            if route.builder_version == "v2"
            else EvalMetricsQueryBuilder
        )
        kwargs = {}
        if route.membership in {"trace", "span"}:
            kwargs.update(observe_type=route.membership, filters=[_status_filter()])
        elif route.membership in {"session", "user"}:
            column = (
                "trace_session_id" if route.membership == "session" else "end_user_id"
            )
            member = self.session if route.membership == "session" else self.user
            # Exercise supplied-SQL membership using real scoped spans.
            kwargs[f"{route.membership}_trace_membership_sql"] = (
                "SELECT DISTINCT trace_id FROM spans FINAL "
                "WHERE project_id = toUUID(%(project_id)s) AND is_deleted = 0 "
                "AND start_time >= %(member_start)s AND start_time < %(member_end)s "
                f"AND {column} = toUUID(%(member_id)s)"
            )
            kwargs[f"{route.membership}_trace_membership_params"] = {
                "member_start": START,
                "member_end": END,
                "member_id": str(member),
            }
        builder = cls(
            str(self.config),
            str(PROJECT),
            START,
            END,
            interval="hour",
            eval_output_type=(
                "CHOICES" if route.kind.startswith("CHOICES") else route.kind
            ),
            choices=["yes"],
            valid_choices=["yes", "no"],
            use_preaggregated=True,
            **kwargs,
        )
        if route.kind == "FALLBACK":
            builder.eval_output_type = "UNKNOWN"
        return builder

    def run(self):
        builder = self.builder()
        query, params = getattr(builder, self.route.entry)()
        assert "eval_metrics_hourly" not in query
        rows, columns = self.native.execute(query, params, with_column_types=True)
        names = [name for name, _kind in columns]
        assert len(rows) == 1, (self.route.name, rows)
        raw = dict(zip(names, rows[0], strict=True))
        result = builder.format_result(rows, names)
        series = result if isinstance(result, list) else [result]
        assert len(series) == 1
        return raw, series[0]["data"]


def _status_filter():
    return {
        "column_id": "status",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "OK",
        },
    }


def _world(request, route):
    return World(request.getfixturevalue("v2_store"), route)


def _value(raw, route):
    return raw["choice_0" if route.kind.startswith("CHOICES") else "value"]


def _assert_no_not_assessed(raw, points):
    # Base lacks the field; positives must PASS without hiding future overcounts.
    assert raw.get("not_assessed_count", 0) == 0, "no late decision in this scope"
    assert points
    for point in points:
        assert point.get("not_assessed_count", 0) == 0, "no formatted late count"


def _assert_not_assessed(raw, points, count):
    assert raw.get("not_assessed_count") == count, "SQL lost not_assessed_count"
    assert points[0].get("not_assessed_count") == count, "formatter lost late count"
    assert points[1].get("not_assessed_count") == 0, "empty bucket needs explicit zero"


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(("route", "tag"), _pairs(LATE_VALUES))
def test_tagged_child_is_omitted_without_losing_healthy_sibling(request, route, tag):
    world = _world(request, route)
    world.span(world.child, tag)
    world.span(world.sibling, ABSENT)
    world.assert_stored_late(world.child, True)
    world.assert_stored_late(world.sibling, False)
    world.evaluation(world.child, False)
    world.evaluation(world.sibling, True)
    raw, points = world.run()
    assert _value(raw, route) == 100, "tagged result still contributes to quality"
    assert raw["scored_count"] == 1
    assert raw["failed_count"] == 0
    assert points[0]["value"] == 100
    _assert_not_assessed(raw, points, 1)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(("route", "tag"), _pairs(FLOW_VALUES))
def test_nonmatching_marker_still_flows(request, route, tag):
    world = _world(request, route)
    world.span(world.child, tag)
    world.span(world.sibling, ABSENT)
    world.assert_stored_late(world.child, False)
    world.evaluation(world.child, False)
    world.evaluation(world.sibling, True)
    raw, points = world.run()
    assert _value(raw, route) == 50
    assert raw["scored_count"] == 2
    assert raw["failed_count"] == (0 if route.kind.startswith("CHOICES") else 1)
    assert points[0]["value"] == 50
    assert points[1]["value"] is None
    _assert_no_not_assessed(raw, points)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(("route", "tag"), _pairs(LATE_VALUES))
def test_late_only_bucket_is_null_with_explicit_not_assessed_count(request, route, tag):
    world = _world(request, route)
    world.span(world.child, tag)
    world.assert_stored_late(world.child, True)
    world.evaluation(world.child, False)
    raw, points = world.run()
    assert _value(raw, route) is None, "late-only is not a measured zero"
    assert raw["scored_count"] == raw["failed_count"] == 0
    assert points[0]["value"] is None
    assert points[1]["value"] is None
    _assert_not_assessed(raw, points, 1)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize("route", ROUTES, ids=[route.name for route in ROUTES])
def test_mixed_rollup_exposes_not_assessed_in_sql_and_public_series(request, route):
    world = _world(request, route)
    world.span(world.child, True)
    world.span(world.sibling, ABSENT)
    world.assert_stored_late(world.child, True)
    world.evaluation(world.child, False)
    world.evaluation(world.sibling, True)
    raw, points = world.run()
    _assert_not_assessed(raw, points, 1)
    assert _value(raw, route) == points[0]["value"] == 100
    assert raw["scored_count"] == 1


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(("route", "tag"), _pairs(LATE_VALUES))
def test_reentry_rechecks_latest_span_version(request, route, tag):
    world = _world(request, route)
    world.span(world.child, False)
    world.span(world.sibling, ABSENT)
    world.evaluation(world.child, False)
    world.evaluation(world.sibling, True)
    before, before_points = world.run()
    assert _value(before, route) == 50
    _assert_no_not_assessed(before, before_points)
    # The eval rows are unchanged; a later export changes only span eligibility.
    world.span(world.child, tag, version=2)
    world.assert_stored_late(world.child, True)
    after, points = world.run()
    assert _value(after, route) == 100, "reentry reused stale span eligibility"
    assert after["scored_count"] == 1
    _assert_not_assessed(after, points, 1)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize("route", ROUTES, ids=[route.name for route in ROUTES])
def test_latest_false_reinstates_span_instead_of_excluding_historical_true(
    request, route
):
    world = _world(request, route)
    world.span(world.child, True)
    world.span(world.child, False, version=2)
    world.span(world.sibling, ABSENT)
    world.assert_stored_late(world.child, False)
    world.evaluation(world.child, False)
    world.evaluation(world.sibling, True)
    raw, points = world.run()
    assert _value(raw, route) == points[0]["value"] == 50
    assert raw["scored_count"] == 2
    _assert_no_not_assessed(raw, points)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(
    ("route", "tag"),
    [
        pytest.param(route, value, id=f"{route.name}-{label}")
        for route in CORE_ROUTES
        for label, value in EXTRA_CONTROLS
    ],
)
def test_exact_storage_controls_are_not_truthiness(request, route, tag):
    world = _world(request, route)
    world.span(world.child, tag)
    world.assert_stored_late(world.child, False)
    world.evaluation(world.child, False)
    raw, points = world.run()
    assert _value(raw, route) == 0
    assert raw["scored_count"] == 1
    assert points[0]["value"] == 0, "a real scored zero must survive"
    _assert_no_not_assessed(raw, points)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(
    ("route", "carrier"),
    [
        pytest.param(route, carrier, id=f"{route.name}-{carrier}")
        for route in CORE_ROUTES
        for carrier in (
            "resource",
            "metadata",
            "input",
            "output",
            "events",
            "nested-key",
            "eval",
        )
    ],
)
def test_non_span_carriers_do_not_exclude(request, route, carrier):
    world = _world(request, route)
    world.span(world.child, True, carrier=carrier)
    world.assert_stored_late(world.child, False)
    world.evaluation(world.child, False)
    raw, points = world.run()
    assert _value(raw, route) == points[0]["value"] == 0
    assert raw["scored_count"] == 1
    _assert_no_not_assessed(raw, points)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(
    "route", CORE_ROUTES, ids=[route.name for route in CORE_ROUTES]
)
def test_tagged_root_does_not_exclude_unmarked_child_or_entire_session(request, route):
    world = _world(request, route)
    world.span(world.root, True, version=2, root=True)
    world.span(world.child, ABSENT)
    world.assert_stored_late(world.root, True)
    world.assert_stored_late(world.child, False)
    world.evaluation(world.child, True)
    # Independent target results, not assertions about mapped-child provenance.
    world.evaluation(None, True, target="trace")
    world.evaluation(None, True, target="session")
    raw, points = world.run()
    assert _value(raw, route) == points[0]["value"] == 100
    assert raw["scored_count"] == 3
    _assert_no_not_assessed(raw, points)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(
    "route", CORE_ROUTES, ids=[route.name for route in CORE_ROUTES]
)
def test_tenant_and_eval_window_remain_scoped(request, route):
    world = _world(request, route)
    world.span(world.child, ABSENT)
    world.evaluation(world.child, True)
    foreign = uuid4().hex[:16]
    world.span(foreign, True, foreign=True)
    world.evaluation(foreign, False, foreign=True)
    world.evaluation(None, False, target="session", foreign=True)
    world.evaluation(world.child, False, hour=3)
    raw, points = world.run()
    assert _value(raw, route) == points[0]["value"] == 100
    assert raw["scored_count"] == 1
    _assert_no_not_assessed(raw, points)


@pytest.mark.unit
def test_superseded_base_filter_compiles_without_claiming_execution(settings):
    # Known UUID/String membership mismatch: never execute this superseded SQL.
    # This PASS is compiler coverage only, not evidence of a late-span guard.
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    builder = EvalMetricsQueryBuilder(
        str(uuid4()), str(PROJECT), START, END, filters=[_status_filter()]
    )
    query, params = builder.build()
    assert "SELECT DISTINCT trace_id FROM spans" in query
    assert params["project_id"] == str(PROJECT)
    assert params["start_date"] == START
    assert params["end_date"] == END


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(
    ("route", "target"),
    [
        pytest.param(route, target, id=f"{route.name}-{target}")
        for route in CORE_ROUTES
        for target in ("trace", "session")
    ],
)
def test_upstream_not_assessed_target_is_counted_without_sibling_substitution(
    request, route, target
):
    # C2/C3's canonical reason conveys the already-decided mapped-input outcome.
    # Child marker type is not an input to these target rows; no redundant matrix.
    world = _world(request, route)
    world.span(world.child, True)
    world.span(world.sibling, ABSENT)
    world.assert_stored_late(world.child, True)
    world.evaluation(
        None, False, target=target, status="skipped", skipped_reason=LATE_SKIP_REASON
    )
    world.evaluation(
        None, False, target=target, status="skipped", skipped_reason="missing input"
    )
    world.evaluation(world.sibling, True)
    raw, points = world.run()
    assert raw["value"] == points[0]["value"] == 100
    assert raw["scored_count"] == 1, "do not replace skipped input with sibling"
    assert raw["skipped_count"] == 2
    _assert_not_assessed(raw, points, 1)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(
    ("route", "target", "reason"),
    [
        pytest.param(route, target, reason, id=f"{route.name}-{target}-{label}")
        for route in CORE_ROUTES
        for target in ("span", "trace", "session")
        for label, reason in OTHER_SKIP_REASONS
    ],
)
def test_other_skip_reasons_are_not_late_decisions(request, route, target, reason):
    world = _world(request, route)
    world.span(world.child, ABSENT)
    world.span(world.sibling, ABSENT)
    world.assert_stored_late(world.child, False)
    world.evaluation(
        world.child, False, target=target, status="skipped", skipped_reason=reason
    )
    world.evaluation(world.sibling, True)
    raw, points = world.run()
    assert raw["value"] == points[0]["value"] == 100
    assert raw["scored_count"] == raw["skipped_count"] == 1
    _assert_no_not_assessed(raw, points)


@pytest.mark.unit
@pytest.mark.parametrize("generation", ["base", "v2"])
@pytest.mark.parametrize("kind", ["SCORE", "PASS_FAIL", "CHOICES"])
def test_direct_logger_remains_unavailable_without_lifecycle(
    settings, generation, kind
):
    from tracer.services.clickhouse.exact_graph_reads import EvalLifecycleUnavailable

    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    cls = EvalMetricsQueryBuilderV2 if generation == "v2" else EvalMetricsQueryBuilder
    builder = cls(
        str(uuid4()),
        str(PROJECT),
        START,
        END,
        eval_output_type=kind,
        choices=["yes"],
    )
    with pytest.raises(EvalLifecycleUnavailable, match="lifecycle columns"):
        builder.build()


@pytest.mark.unit
@pytest.mark.parametrize("generation", ["base", "v2"])
@pytest.mark.parametrize("kind", ["SCORE", "PASS_FAIL", "CHOICES"])
@pytest.mark.parametrize("representation", ["tuple", "dict"])
def test_formatter_preserves_not_assessed_for_rows_and_empty_buckets(
    generation, kind, representation
):
    cls = EvalMetricsQueryBuilderV2 if generation == "v2" else EvalMetricsQueryBuilder
    builder = cls(
        str(uuid4()),
        str(PROJECT),
        START,
        END,
        eval_output_type=kind,
        choices=["yes"],
    )
    data = {
        "time_bucket": START,
        "value": None,
        "choice_0": None,
        "count": 2,
        "primary_traffic": 2,
        "scored_count": 0,
        "not_assessed_count": 2,
    }
    columns = list(data)
    row = data if representation == "dict" else tuple(data.values())
    formatted = builder.format_result([row], columns)
    series = formatted[0] if isinstance(formatted, list) else formatted
    assert series["data"][0]["value"] is None
    assert series["data"][0].get("not_assessed_count") == 2, "missing row late count"
    assert series["data"][1]["value"] is None
    assert series["data"][1].get("not_assessed_count") == 0, "missing empty late count"


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize(
    "route", CORE_ROUTES, ids=[route.name for route in CORE_ROUTES]
)
@pytest.mark.parametrize("late", [False, True], ids=["flow", "late"])
def test_empty_choice_display_retains_raw_accounting(request, route, late):
    world = _world(request, route)
    world.span(world.child, late)
    world.assert_stored_late(world.child, late)
    world.evaluation(world.child, True)
    builder = world.builder()
    builder.eval_output_type = "CHOICES"
    builder.choices = []
    query, params = builder.build()
    rows, columns = world.native.execute(query, params, with_column_types=True)
    assert len(rows) == 1
    names = [name for name, _kind in columns]
    raw = dict(zip(names, rows[0], strict=True))
    assert raw["value"] is None
    assert raw["scored_count"] == (0 if late else 1)
    if late:
        assert raw.get("not_assessed_count") == 1, "missing raw late count"
    else:
        assert raw.get("not_assessed_count", 0) == 0, "no raw late decision"
    assert builder.format_result(rows, names) == []


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["trace", "span"])
def test_filtered_membership_keeps_full_snapshot_window(settings, mode):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    builder = EvalMetricsQueryBuilderV2(
        str(uuid4()),
        str(PROJECT),
        START,
        END,
        filters=[_status_filter()],
        observe_type=mode,
    )
    query, params = builder.build()
    assert "FROM spans FINAL" in query
    assert params["snapshot_start_date"] == START
    assert params["snapshot_end_date"] == END


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize("route", ROUTES, ids=[route.name for route in ROUTES])
def test_eval_in_the_window_of_a_span_outside_it_is_not_assessed(request, route):
    world = _world(request, route)
    # The span started before the request window; its eval row is inside it.
    world.span(world.child, True, start_hours=-3)
    world.evaluation(world.child, False)
    raw, points = world.run()
    assert raw["scored_count"] == 0
    _assert_not_assessed(raw, points, 1)


@pytest.mark.integration
@pytest.mark.usefixtures("isolated_dimensions")
@pytest.mark.parametrize("route", ROUTES, ids=[route.name for route in ROUTES])
def test_a_scored_late_row_never_reaches_scored_count(request, route):
    world = _world(request, route)
    world.span(world.child, True)
    world.evaluation(world.child, True)
    raw, _ = world.run()
    assert raw["scored_count"] == 0
    assert raw["not_assessed_count"] == 1
