"""Executable SQL fixtures on a guarded sidecar or an explicitly opted-in chDB.

DERIVED_METRIC_TEST_CHDB=1 runs the same plans in embedded ClickHouse (no Docker).
The default native path uses the repository's test-sidecar mutation guard.
"""

import atexit
import json
import logging
import os
import re
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.derived_metrics.formula import compile_formula
from tracer.services.derived_metrics.queries import (
    QUERY_SETTINGS,
    Scope,
    aggregate_select,
    snapshot_select,
)

SCHEMA = Path(__file__).parents[1] / "services" / "clickhouse" / "v2" / "schema"
logger = logging.getLogger(__name__)


class EmbeddedClient:
    server_enforced_readonly = False

    def __init__(self, session):
        self.session = session

    def execute(self, query, params=None, with_column_types=False, settings=None):
        from clickhouse_driver.util.escape import escape_params

        context = SimpleNamespace(
            server_info=SimpleNamespace(get_timezone=lambda: "UTC")
        )
        if params:
            query = query % escape_params(params, context)
        for name, value in (settings or {}).items():
            self.session.query(f"SET {name} = '{value}'")
        result = str(self.session.query(query, "JSON"))
        if not result.strip():
            return ([], []) if with_column_types else []
        parsed = json.loads(result)
        columns = [(column["name"], column["type"]) for column in parsed["meta"]]

        def native_value(value, kind):
            base = kind.removeprefix("Nullable(").removesuffix(")")
            return (
                int(value)
                if value is not None and base.startswith(("UInt", "Int"))
                else value
            )

        rows = [
            tuple(native_value(row[name], kind) for name, kind in columns)
            for row in parsed["data"]
        ]
        return (rows, columns) if with_column_types else rows


_VIEW_ENGINES = frozenset({"View", "MaterializedView", "LiveView", "WindowView"})


class _WorkerMetricCHPool:
    """Reuse one owned ClickHouse database per xdist worker with strict reset.

    Each test gets a fresh native client connection (no leaked session settings).
    At teardown, the pool checks ``system.tables`` and ``system.mutations``:
    - Unchanged schema & no pending mutations: re-enables merges and runs
      ``TRUNCATE TABLE ... SYNC`` on tables with active parts (~5 ms vs ~2 s
      per CREATE/DROP DATABASE + DDL replay).
    - Any DDL change, extra/dropped table or view, pending mutation, or reset
      error marks the database dirty so the next test recreates it cleanly.
    """

    def __init__(self, *, client_factory=None):
        self._client_factory = client_factory
        self._database: str | None = None
        self._env_sig: tuple[str, ...] | None = None
        self._baseline_schema: tuple[tuple[str, str, str], ...] = ()
        self._truncatable_tables: tuple[str, ...] = ()
        self._dirty = False
        self._atexit_registered = False

    def _open_client(self, **kwargs):
        if self._client_factory is not None:
            return self._client_factory(**kwargs)
        from conftest import _ch_test_native_client

        return _ch_test_native_client(**kwargs)

    @staticmethod
    def _current_env_sig() -> tuple[str, ...]:
        return (
            os.environ.get("CH25_HOST", ""),
            os.environ.get("FI_CH_TEST_SIDECAR_NATIVE_PORT", ""),
            os.environ.get("CH25_USER", ""),
            os.environ.get("CH_USERNAME", ""),
        )

    @staticmethod
    def _read_schema(client) -> tuple[tuple[str, str, str], ...]:
        rows = client.execute(
            "SELECT name, engine, create_table_query FROM system.tables "
            "WHERE database = currentDatabase() ORDER BY name"
        )
        return tuple((str(name), str(engine), str(ddl)) for name, engine, ddl in rows)

    def _drop_current(self) -> None:
        if self._database is None:
            return
        database = self._database
        self._database = None
        self._baseline_schema = ()
        self._truncatable_tables = ()
        self._dirty = False
        try:
            with self._open_client(owned_database=database) as admin:
                admin.execute(f"DROP DATABASE IF EXISTS {database} SYNC")
        except Exception as exc:
            logger.warning("Failed to drop reusable metric_ch DB %s: %s", database, exc)

    def _ensure_ready(self) -> str:
        env_sig = self._current_env_sig()
        if self._database is not None and (self._dirty or self._env_sig != env_sig):
            self._drop_current()
        if self._database is None:
            database = f"test_urgent_metrics_{uuid4().hex}"
            with self._open_client(owned_database=database) as admin:
                admin.execute(f"CREATE DATABASE {database}")
            try:
                with self._open_client(database=database) as init_client:
                    _apply_metric_schema(init_client)
                    schema = self._read_schema(init_client)
            except BaseException:
                try:
                    with self._open_client(owned_database=database) as admin:
                        admin.execute(f"DROP DATABASE IF EXISTS {database} SYNC")
                except Exception as exc:
                    logger.warning(
                        "Failed to clean up half-initialized metric_ch DB %s: %s",
                        database,
                        exc,
                    )
                raise
            self._database = database
            self._env_sig = env_sig
            self._baseline_schema = schema
            self._truncatable_tables = tuple(
                name for name, engine, _ in schema if engine not in _VIEW_ENGINES
            )
            self._dirty = False
            if not self._atexit_registered and self._client_factory is None:
                atexit.register(self.close)
                self._atexit_registered = True
        return self._database

    def _reset_or_mark_dirty(self) -> None:
        if self._database is None or self._dirty:
            return
        try:
            with self._open_client(database=self._database) as admin:
                if self._read_schema(admin) != self._baseline_schema:
                    self._dirty = True
                    return
                pending = admin.execute(
                    "SELECT count() FROM system.mutations "
                    "WHERE database = currentDatabase() AND is_done = 0"
                )
                if pending and int(pending[0][0]) > 0:
                    self._dirty = True
                    return
                active_tables = [
                    str(row[0])
                    for row in admin.execute(
                        "SELECT DISTINCT table FROM system.parts "
                        "WHERE database = currentDatabase() AND active"
                    )
                ]
                allowed = set(self._truncatable_tables)
                if any(table not in allowed for table in active_tables):
                    self._dirty = True
                    return
                for table in self._truncatable_tables:
                    admin.execute(f"SYSTEM START MERGES `{table}`")
                for table in active_tables:
                    admin.execute(f"TRUNCATE TABLE `{table}` SYNC")
        except Exception as exc:
            logger.debug(
                "Marking reusable metric_ch DB %s dirty after reset error: %s",
                self._database,
                exc,
            )
            self._dirty = True

    @contextmanager
    def acquire(self):
        database = self._ensure_ready()
        try:
            with self._open_client(database=database) as client:
                client.server_enforced_readonly = False
                yield client
        finally:
            self._reset_or_mark_dirty()

    def close(self) -> None:
        self._drop_current()


_WORKER_CH_POOL = _WorkerMetricCHPool()


@pytest.fixture
def metric_ch(tmp_path, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    if os.getenv("DERIVED_METRIC_TEST_CHDB") == "1":
        # Explicit opt-in: a missing package is an error, not a skipped proof.
        from chdb.session import Session

        session = Session(str(tmp_path / "clickhouse"))
        client = EmbeddedClient(session)
        try:
            yield from _schema_client(client)
        finally:
            session.close()
    else:
        with _WORKER_CH_POOL.acquire() as client:
            yield client


def _apply_metric_schema(client):
    # Minimal physical source fixture: column types mirror spans and eval logger
    # v2. Deployment schema application is covered separately, not implied here.
    client.execute("""CREATE TABLE spans (
        id String, project_id UUID, org_id Nullable(UUID), trace_id String DEFAULT '',
        trace_session_id Nullable(UUID), end_user_id Nullable(UUID),
        start_time DateTime64(6,'UTC'), end_time Nullable(DateTime64(6,'UTC')),
        created_at DateTime64(6,'UTC'), updated_at DateTime64(6,'UTC'),
        _version UInt64 DEFAULT 1, is_deleted UInt8 DEFAULT 0,
        model String DEFAULT '', provider String DEFAULT '', status String DEFAULT '',
        name String DEFAULT '', service_name String DEFAULT '',
        latency_ms Int32 DEFAULT 0, cost Float64 DEFAULT 0,
        total_tokens Int32 DEFAULT 0, prompt_tokens Int32 DEFAULT 0, completion_tokens Int32 DEFAULT 0,
        attrs_number Map(String,Float64), attrs_bool Map(String,UInt8), attrs_string Map(String,String)
    ) ENGINE=ReplacingMergeTree(_version) ORDER BY (project_id,start_time,trace_id,id)""")
    client.execute("""CREATE TABLE tracer_eval_logger_v2 (
        id UUID, custom_eval_config_id UUID, config_hash Nullable(String),
        trace_id Nullable(UUID), observation_span_id Nullable(String), trace_session_id Nullable(UUID), target_type String,
        created_at DateTime64(6,'UTC'), updated_at DateTime64(6,'UTC'), _version UInt64,
        is_deleted UInt8 DEFAULT 0, error UInt8 DEFAULT 0, status String DEFAULT 'completed',
        output_float Nullable(Float64), output_bool Nullable(UInt8), output_str Nullable(String),
        output_metadata String DEFAULT '{}', eval_task_id Nullable(String)
    ) ENGINE=ReplacingMergeTree(_version,is_deleted) ORDER BY (custom_eval_config_id,created_at,id)""")
    for filename in [
        "019_id_remap.sql",
        "028_derived_metrics.sql",
        "029_derived_metric_uncertainty.sql",
    ]:
        for statement in split_statements((SCHEMA / filename).read_text()):
            client.execute(statement)


def _schema_client(client):
    _apply_metric_schema(client)
    yield client


def seed_span(
    client,
    scope,
    span_id,
    session_id,
    user_id,
    when,
    resolved=1,
    escalated=0,
    cohort="west",
    trace_id=None,
):
    client.execute(
        """INSERT INTO spans (id, project_id, org_id, trace_id, trace_session_id, end_user_id,
        start_time, created_at, updated_at, attrs_number, attrs_string)
        VALUES (%(span)s, %(project)s, %(org)s, %(trace)s, %(session)s, %(user)s, %(at)s, %(at)s, %(at)s,
        map('resolved', %(resolved)s, 'escalated', %(escalated)s), if(%(cohort_present)s, map('region', %(cohort)s), map()))""",
        {
            "span": span_id,
            "project": str(scope.project),
            "org": str(scope.organization),
            "trace": str(trace_id or uuid4()),
            "session": str(session_id),
            "user": str(user_id),
            "at": when.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "cohort_present": cohort is not None,
            "cohort": cohort if cohort is not None else "",
            "resolved": resolved,
            "escalated": escalated,
        },
    )


def seed_eval(
    client,
    config_id,
    target,
    when,
    score,
    probability,
    *,
    span_id=None,
    row_id=None,
    version=1,
    deleted=0,
    config_hash="a" * 64,
    sampling_unit_id=None,
    cohort_id="11111111-1111-1111-1111-111111111111",
    status="completed",
    error=0,
    selection_overrides=None,
    trace_id=None,
):
    day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    sampling = {
        "inclusion_probability": probability,
        "sampling_unit": "session",
        "sampling_unit_id": "session:" + str(sampling_unit_id or target),
        "cohort_id": cohort_id,
        "policy_version": "c" * 64,
        "stratum": "region-west",
        "membership_mode": "live",
        "cohort_frozen_at": None,
        "population_size": None,
        "window": {
            "start": (day - timedelta(days=2)).isoformat(),
            "end": (day + timedelta(days=1)).isoformat(),
        },
        **(selection_overrides or {}),
    }
    client.execute(
        """INSERT INTO tracer_eval_logger_v2 (id, custom_eval_config_id, config_hash,
        trace_id, observation_span_id, trace_session_id, target_type, created_at, updated_at, _version,
        is_deleted, output_float, output_metadata, status, error)
        VALUES (%(id)s, %(config)s, %(hash)s, %(trace)s, %(span)s, %(session)s, %(target_type)s,
        %(at)s, %(at)s, %(version)s, %(deleted)s, %(score)s, %(metadata)s, %(status)s, %(error)s)""",
        {
            "id": str(row_id or uuid4()),
            "config": str(config_id),
            "hash": config_hash,
            "trace": str(trace_id) if trace_id else None,
            "span": span_id,
            "session": str(target) if span_id is None else None,
            "target_type": "session" if span_id is None else "span",
            "at": when.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "version": version,
            "deleted": deleted,
            "score": score,
            "status": status,
            "error": error,
            "metadata": json.dumps({"_task_selection": {"sampling": sampling}}),
        },
    )


def recipe(configs=None, weighting="none"):
    inputs = [
        {
            "alias": alias,
            "source": "eval",
            "config_id": str(configs[index]),
            "config_hash": "a" * 64,
            "reducer": "latest",
        }
        if configs
        else {
            "alias": alias,
            "source": "span",
            "field": "attribute_number",
            "attribute_key": alias,
            "reducer": "latest",
        }
        for index, alias in enumerate(["resolved", "escalated"])
    ]
    return SimpleNamespace(
        formula="ratio(resolved == 1 and escalated == 0, resolved >= 0)",
        inputs=inputs,
        selection_unit="session",
        weighting=weighting,
        cohort_key="region",
        filters=[],
    )


def execute_formula(
    client,
    definition,
    scope,
    now,
    rollup="overall",
    *,
    window_start=None,
    window_end=None,
):
    query, params = snapshot_select(
        definition,
        scope,
        window_start or now - timedelta(days=1),
        window_end or now,
        now,
        [],
        "",
    )
    formula = compile_formula(
        definition.formula, [item["alias"] for item in definition.inputs]
    )
    rows, columns = client.execute(
        aggregate_select(query, formula, rollup=rollup),
        {**params, **formula.parameters},
        with_column_types=True,
        settings=QUERY_SETTINGS,
    )
    return [
        dict(zip([column[0] for column in columns], row, strict=True)) for row in rows
    ]


def test_session_evals_do_not_fan_out_and_weights_apply_once(metric_ch):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    sessions, user, configs = [uuid4(), uuid4()], uuid4(), [uuid4(), uuid4()]
    for index in range(4):
        seed_span(
            metric_ch,
            scope,
            f"first-{index}",
            sessions[0],
            user,
            now - timedelta(hours=1),
        )
    seed_span(metric_ch, scope, "second", sessions[1], user, now - timedelta(hours=1))
    # Session A: resolved, weight 2. Session B: escalated, weight 4.
    for session, probability, escalated in [
        (sessions[0], 0.5, 0),
        (sessions[1], 0.25, 1),
    ]:
        seed_eval(
            metric_ch, configs[0], session, now - timedelta(minutes=10), 1, probability
        )
        seed_eval(
            metric_ch,
            configs[1],
            session,
            now - timedelta(minutes=10),
            escalated,
            probability,
        )
    rows = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )
    assert rows[0]["status"] == "ok"
    assert float(rows[0]["value"]) == pytest.approx(1 / 3)
    assert float(rows[0]["numerator"]) == 2
    assert float(rows[0]["denominator"]) == 6
    assert int(rows[0]["unit_count"]) == int(rows[0]["valid_count"]) == 2
    user_rows = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now, "user"
    )
    assert len(user_rows) == 1 and float(user_rows[0]["value"]) == pytest.approx(1 / 3)


@pytest.mark.parametrize("probability", [0, -1, 2, None, "not-a-number"])
def test_invalid_probability_is_not_a_zero_or_unweighted_fallback(
    metric_ch, probability
):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    configs = [uuid4(), uuid4()]
    seed_span(metric_ch, scope, "one", session, uuid4(), now - timedelta(hours=1))
    for index, config in enumerate(configs):
        seed_eval(
            metric_ch,
            config,
            session,
            now - timedelta(minutes=10),
            1 - index,
            probability,
        )
    row = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )[0]
    assert row["status"] == "invalid_probability"
    assert row["value"] is None
    assert int(row["invalid_probability_count"]) == 1


def test_empty_missing_zero_and_zero_denominator_are_distinct(metric_ch):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    definition = recipe()
    empty = execute_formula(metric_ch, definition, scope, now)[0]
    assert empty["status"] == "no_data" and empty["value"] is None
    seed_span(
        metric_ch, scope, "one", uuid4(), uuid4(), now - timedelta(hours=1), escalated=1
    )
    zero = execute_formula(metric_ch, definition, scope, now)[0]
    assert zero["status"] == "ok" and float(zero["value"]) == 0
    definition.formula = "ratio(resolved, escalated == 0)"
    denominator = execute_formula(metric_ch, definition, scope, now)[0]
    assert denominator["status"] == "zero_denominator" and denominator["value"] is None
    definition.inputs[0]["attribute_key"] = "absent"
    missing = execute_formula(metric_ch, definition, scope, now)[0]
    assert missing["status"] == "missing_inputs" and missing["value"] is None


def test_scope_and_canonical_session_remaps(metric_ch):
    scope, other, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    old, new, user = uuid4(), uuid4(), uuid4()
    metric_ch.execute(
        "INSERT INTO trace_session_id_remap (old_id,new_id) VALUES (%(old)s,%(new)s)",
        {"old": str(old), "new": str(new)},
    )
    seed_span(metric_ch, scope, "old", old, user, now - timedelta(hours=2))
    seed_span(metric_ch, scope, "new", new, user, now - timedelta(hours=1))
    seed_span(
        metric_ch,
        other,
        "foreign",
        uuid4(),
        user,
        now - timedelta(hours=1),
        escalated=1,
    )
    rows = execute_formula(metric_ch, recipe(), scope, now, "session")
    assert len(rows) == 1
    assert rows[0]["group_key"] == str(old)
    assert int(rows[0]["unit_count"]) == 1
    assert float(rows[0]["value"]) == 1


def test_latest_tombstone_and_wrong_evaluator_version_cannot_resurrect(metric_ch):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    configs, row_id = [uuid4(), uuid4()], uuid4()
    seed_span(metric_ch, scope, "one", session, uuid4(), now - timedelta(hours=1))
    when = now - timedelta(minutes=10)
    seed_eval(metric_ch, configs[0], session, when, 1, 1, row_id=row_id)
    seed_eval(
        metric_ch, configs[0], session, when, 1, 1, row_id=row_id, version=2, deleted=1
    )
    seed_eval(metric_ch, configs[0], session, when, 1, 1, config_hash="b" * 64)
    seed_eval(metric_ch, configs[1], session, when, 0, 1)
    row = execute_formula(metric_ch, recipe(configs), scope, now)[0]
    assert row["status"] == "missing_inputs" and row["value"] is None


def test_session_eval_crosses_old_new_identity_without_fanout(metric_ch):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    old, new, user = uuid4(), uuid4(), uuid4()
    configs = [uuid4(), uuid4()]
    metric_ch.execute(
        "INSERT INTO trace_session_id_remap (old_id,new_id) VALUES (%(old)s,%(new)s)",
        {"old": str(old), "new": str(new)},
    )
    for i in range(3):
        seed_span(metric_ch, scope, f"old-{i}", old, user, now - timedelta(hours=1))
    seed_eval(
        metric_ch,
        configs[0],
        new,
        now - timedelta(minutes=10),
        1,
        0.25,
        sampling_unit_id=old,
    )
    seed_eval(
        metric_ch,
        configs[1],
        new,
        now - timedelta(minutes=10),
        0,
        0.25,
        sampling_unit_id=old,
    )
    row = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )[0]
    assert row["status"] == "ok" and float(row["value"]) == 1
    assert float(row["numerator"]) == 4 and float(row["denominator"]) == 4
    assert int(row["unit_count"]) == 1


def test_session_eval_under_any_consolidated_alias_reaches_its_one_unit(metric_ch):
    """Spans carry one old id and the new id; the evaluation carries ANOTHER old id."""
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    old_a, old_b, new, user = uuid4(), uuid4(), uuid4(), uuid4()
    configs = [uuid4(), uuid4()]
    for old in (old_a, old_b):
        metric_ch.execute(
            "INSERT INTO trace_session_id_remap (old_id,new_id) VALUES (%(old)s,%(new)s)",
            {"old": str(old), "new": str(new)},
        )
    survivor = min(old_a, old_b, key=str)
    seed_span(metric_ch, scope, "pre-flip", old_a, user, now - timedelta(hours=2))
    seed_span(metric_ch, scope, "post-flip", new, user, now - timedelta(hours=1))
    for config, score in zip(configs, [1, 0], strict=True):
        seed_eval(
            metric_ch,
            config,
            old_b,
            now - timedelta(minutes=10),
            score,
            0.25,
            sampling_unit_id=survivor,
        )
    rows = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now, "session"
    )
    assert [row["group_key"] for row in rows] == [str(survivor)]
    assert rows[0]["status"] == "ok" and float(rows[0]["value"]) == 1
    # One unit, weighted once (1 / 0.25), although three ids name the session.
    assert float(rows[0]["numerator"]) == 4 and float(rows[0]["denominator"]) == 4
    assert int(rows[0]["unit_count"]) == int(rows[0]["valid_count"]) == 1


def _plan_reads(client, definition, scope, now):
    """Physical table reads in the plan of one overall rollup over a snapshot."""
    query, params = snapshot_select(
        definition, scope, now - timedelta(days=1), now, now, [], ""
    )
    formula = compile_formula(
        definition.formula, [item["alias"] for item in definition.inputs]
    )
    plan = client.execute(
        "EXPLAIN PLAN " + aggregate_select(query, formula, rollup="overall"),
        {**params, **formula.parameters},
        # The plan text has one row per step; only the result row cap is lifted.
        settings={**QUERY_SETTINGS, "max_result_rows": 0},
    )
    reads = Counter()
    for (line,) in plan:
        match = re.search(r"ReadFromMergeTree \(([^)]*)\)", line)
        if match:
            reads[match.group(1).rsplit(".", 1)[-1]] += 1
    return reads


@pytest.mark.parametrize("selection_unit", ["session", "span"])
def test_snapshot_plan_reads_the_evaluation_log_once(metric_ch, selection_unit):
    """ClickHouse inlines a WITH clause at every reference, so each extra
    reference re-reads its sources. All references share one per-query read and
    time budget: re-reading the span window or the evaluation log shrinks the
    largest window a run can compute and multiplies planning work."""
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    session, user, configs = uuid4(), uuid4(), [uuid4(), uuid4()]
    # Every source holds a row so each read is planned as a MergeTree read.
    for table in ("trace_session_id_remap", "end_user_id_remap"):
        metric_ch.execute(
            f"INSERT INTO {table} (old_id,new_id) VALUES (%(old)s,%(new)s)",
            {"old": str(uuid4()), "new": str(uuid4())},
        )
    seed_span(metric_ch, scope, "one", session, user, now - timedelta(hours=1))
    for config in configs:
        seed_eval(metric_ch, config, session, now - timedelta(minutes=10), 1, 0.5)
    definition = recipe(configs, "inverse_probability")
    definition.selection_unit = selection_unit
    reads = _plan_reads(metric_ch, definition, scope, now)
    assert reads["tracer_eval_logger_v2"] == 1
    # Units, the evaluation-target map and the three evaluation prefilter keys.
    assert reads["spans"] <= 5
    assert reads["trace_session_id_remap"] <= 10
    assert reads["end_user_id_remap"] <= 4


@pytest.mark.parametrize(
    "formula,expected",
    [
        ("mean(resolved + escalated)", 5 / 3),
        ("sum(resolved + escalated)", 10),
        ("count_if(resolved == 1 and escalated == 0)", 2),
    ],
)
def test_weighted_means_sums_and_conditional_counts(metric_ch, formula, expected):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    configs = [uuid4(), uuid4()]
    for index, probability in enumerate([0.5, 0.25]):
        session = uuid4()
        seed_span(
            metric_ch, scope, str(index), session, uuid4(), now - timedelta(hours=1)
        )
        seed_eval(
            metric_ch, configs[0], session, now - timedelta(minutes=10), 1, probability
        )
        seed_eval(
            metric_ch,
            configs[1],
            session,
            now - timedelta(minutes=10),
            index,
            probability,
        )
    definition = recipe(configs, "inverse_probability")
    definition.formula = formula
    row = execute_formula(metric_ch, definition, scope, now)[0]
    assert row["status"] == "ok" and float(row["value"]) == pytest.approx(expected)
    if not formula.startswith("mean"):
        assert row["denominator"] is None


@pytest.mark.parametrize("different_units", [False, True])
def test_equal_probabilities_from_independent_cohorts_are_rejected(
    metric_ch, different_units
):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    configs = [uuid4(), uuid4()]
    for index in range(2 if different_units else 1):
        session = uuid4()
        seed_span(
            metric_ch,
            scope,
            f"unit-{index}",
            session,
            uuid4(),
            now - timedelta(hours=1),
        )
        for config_index, config in enumerate(configs):
            cohort = (
                "first"
                if (index if different_units else config_index) == 0
                else "independent"
            )
            seed_eval(
                metric_ch,
                config,
                session,
                now - timedelta(minutes=10),
                1 - config_index,
                0.5,
                cohort_id=cohort,
            )
    row = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )[0]
    assert row["status"] == "invalid_probability"
    assert row["value"] is None and row["numerator"] is None
    assert int(row["invalid_probability_count"]) == (2 if different_units else 1)


def test_sampling_stratum_is_default_cohort_and_wrong_canonical_id_fails(metric_ch):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    configs = [uuid4(), uuid4()]
    seed_span(metric_ch, scope, "one", session, uuid4(), now - timedelta(hours=1))
    for index, config in enumerate(configs):
        seed_eval(
            metric_ch, config, session, now - timedelta(minutes=10), 1 - index, 0.5
        )
    definition = recipe(configs, "inverse_probability")
    definition.cohort_key = ""
    row = execute_formula(metric_ch, definition, scope, now, "cohort")[0]
    assert row["group_key"] == "region-west" and row["status"] == "ok"
    seed_eval(
        metric_ch,
        configs[0],
        session,
        now - timedelta(minutes=1),
        1,
        0.5,
        sampling_unit_id=uuid4(),
    )
    row = execute_formula(metric_ch, definition, scope, now)[0]
    assert row["status"] == "invalid_probability" and row["value"] is None


def test_persisting_thousand_unit_rollups_is_not_limited_to_interactive_page_size(
    metric_ch,
):
    from tracer.services.derived_metrics.queries import rollup_insert

    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    when = now - timedelta(hours=1)
    metric_ch.execute(
        """INSERT INTO spans (id,project_id,org_id,trace_session_id,end_user_id,start_time,created_at,updated_at,attrs_number)
        SELECT concat('unit-', toString(number)), %(project)s, %(org)s, generateUUIDv4(), %(user)s,
        %(at)s, %(at)s, %(at)s, map('resolved', toFloat64(1), 'escalated', toFloat64(number % 2))
        FROM numbers(1000)""".replace("number % 2", "number %% 2"),
        {
            "project": str(scope.project),
            "org": str(scope.organization),
            "user": str(uuid4()),
            "at": when,
        },
    )
    definition = recipe()
    definition.metric = SimpleNamespace(
        id=uuid4(),
        organization_id=scope.organization,
        workspace_id=scope.workspace,
        project_id=scope.project,
    )
    definition.version, definition.definition_hash = 1, "d" * 64
    run = SimpleNamespace(
        id=uuid4(),
        snapshot_id=uuid4(),
        window_start=now - timedelta(days=1),
        window_end=now,
        as_of=now,
        source_run_id="",
        source_manifest={"sampling_scope": ""},
    )
    query, params = snapshot_select(
        definition, scope, run.window_start, now, now, [], ""
    )
    params["snapshot_id"] = str(run.snapshot_id)
    metric_ch.execute(
        f"INSERT INTO derived_metric_inputs SELECT %(org_id)s, %(workspace_id)s, %(project_id)s, %(snapshot_id)s, frozen.* FROM ({query}) frozen",
        params,
        settings=QUERY_SETTINGS,
    )
    count = metric_ch.execute(
        "SELECT count() FROM derived_metric_inputs WHERE snapshot_id = %(snapshot_id)s",
        params,
    )[0][0]
    assert int(count) == 1000
    result_id = uuid4()
    for rollup in ["overall", "session"]:
        query, params = rollup_insert(definition, run, result_id, rollup)
        metric_ch.execute(query, params, settings=QUERY_SETTINGS)
    rows = metric_ch.execute(
        "SELECT value, numerator, denominator, unit_count FROM derived_metric_results WHERE result_id = %(result_id)s AND rollup = 'overall'",
        {"result_id": str(result_id)},
    )
    assert rows[0][:3] == (0.5, 500, 1000)
    assert int(rows[0][3]) == 1000
    assert (
        int(
            metric_ch.execute(
                "SELECT count() FROM derived_metric_results WHERE result_id = %(result_id)s",
                {"result_id": str(result_id)},
            )[0][0]
        )
        == 1001
    )


def test_newest_failed_evaluation_does_not_fall_back_to_an_older_score(metric_ch):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    configs = [uuid4(), uuid4()]
    seed_span(metric_ch, scope, "one", session, uuid4(), now - timedelta(hours=1))
    for index, config in enumerate(configs):
        seed_eval(
            metric_ch, config, session, now - timedelta(minutes=10), 1 - index, 0.5
        )
    seed_eval(
        metric_ch,
        configs[0],
        session,
        now - timedelta(minutes=1),
        None,
        0.5,
        status="errored",
        error=1,
    )
    row = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )[0]
    assert row["status"] == "missing_inputs" and row["value"] is None
    assert int(row["missing_count"]) == 1


def test_half_open_window_preserves_microseconds(metric_ch):
    scope = Scope(uuid4(), uuid4(), uuid4())
    end = datetime.now(UTC).replace(microsecond=500000)
    start = end - timedelta(days=1)
    seed_span(
        metric_ch,
        scope,
        "before",
        uuid4(),
        uuid4(),
        start - timedelta(microseconds=1),
        escalated=1,
    )
    seed_span(metric_ch, scope, "first", uuid4(), uuid4(), start, escalated=0)
    seed_span(
        metric_ch,
        scope,
        "last",
        uuid4(),
        uuid4(),
        end - timedelta(microseconds=1),
        escalated=0,
    )
    seed_span(metric_ch, scope, "after", uuid4(), uuid4(), end, escalated=1)
    row = execute_formula(metric_ch, recipe(), scope, end)[0]
    assert int(row["unit_count"]) == 2
    assert row["value"] == 1


def test_latest_span_revision_moved_out_of_window_is_excluded(metric_ch):
    scope = Scope(uuid4(), uuid4(), uuid4())
    end = datetime.now(UTC).replace(microsecond=0)
    start = end - timedelta(days=1)
    session_id, user_id, trace_id = uuid4(), uuid4(), "moving-trace"
    created = end - timedelta(hours=2)
    moved = end + timedelta(minutes=1)
    metric_ch.execute(
        """INSERT INTO spans (id, project_id, org_id, trace_id, trace_session_id,
        end_user_id, start_time, created_at, updated_at, _version, is_deleted,
        attrs_number, attrs_string)
        VALUES ('moving-span', %(project)s, %(org)s, %(trace)s, %(session)s, %(user)s,
            %(old_start)s, %(created)s, %(created)s, 1, 0,
            map('resolved', 1.0, 'escalated', 0.0), map()),
            ('moving-span', %(project)s, %(org)s, %(trace)s, %(session)s, %(user)s,
            %(new_start)s, %(created)s, %(created)s, 2, 0,
            map('resolved', 1.0, 'escalated', 0.0), map())""",
        {
            "project": str(scope.project),
            "org": str(scope.organization),
            "trace": trace_id,
            "session": str(session_id),
            "user": str(user_id),
            "old_start": (end - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S.%f"),
            "new_start": moved.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "created": created.strftime("%Y-%m-%d %H:%M:%S.%f"),
        },
    )

    row = execute_formula(
        metric_ch,
        recipe(),
        scope,
        end,
        window_start=start,
        window_end=end,
    )[0]

    assert int(row["unit_count"]) == 0
    assert row["status"] == "no_data"
    assert row["value"] is None


def test_weight_overflow_has_finite_or_null_diagnostics(metric_ch):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    configs = [uuid4(), uuid4()]
    seed_span(metric_ch, scope, "one", session, uuid4(), now - timedelta(hours=1))
    for index, config in enumerate(configs):
        seed_eval(
            metric_ch, config, session, now - timedelta(minutes=10), 1 - index, 1e-320
        )
    row = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )[0]
    assert row["status"] == "non_finite"
    assert (
        row["value"] is None and row["numerator"] is None and row["denominator"] is None
    )


def test_cohort_values_do_not_collide_with_missing_or_mixed_groups(metric_ch):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    mixed = uuid4()
    for index, (session, cohort) in enumerate(
        [
            (mixed, "west"),
            (mixed, "east"),
            (uuid4(), "[mixed]"),
            (uuid4(), ""),
            (uuid4(), None),
        ]
    ):
        seed_span(
            metric_ch,
            scope,
            f"cohort-{index}",
            session,
            uuid4(),
            now - timedelta(hours=1),
            cohort=cohort,
        )
    rows = execute_formula(metric_ch, recipe(), scope, now, "cohort")
    assert {row["group_key"] for row in rows} == {
        '["mixed"]',
        '["value","[mixed]"]',
        '["value",""]',
        '["missing"]',
    }
    assert all(int(row["unit_count"]) == 1 for row in rows)


@pytest.mark.parametrize(
    "fault",
    [
        "window_mismatch",
        "outside_frame",
        "missing_mode",
        "missing_freeze",
        "future_freeze",
    ],
)
def test_weighted_lineage_requires_compatible_window_and_membership(metric_ch, fault):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    configs = [uuid4(), uuid4()]
    seed_span(metric_ch, scope, "one", session, uuid4(), now - timedelta(hours=1))
    for index, config in enumerate(configs):
        override = {}
        if fault == "window_mismatch" and index == 1:
            override["window"] = {
                "start": (now - timedelta(days=2)).isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
            }
        elif fault == "outside_frame":
            override["window"] = {
                "start": (now - timedelta(hours=2)).isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
            }
        elif fault == "missing_mode":
            override["membership_mode"] = None
        elif fault == "missing_freeze":
            override["membership_mode"] = "closed"
        elif fault == "future_freeze":
            override = {
                "membership_mode": "closed",
                "population_size": 2,
                "cohort_frozen_at": (now + timedelta(minutes=1)).isoformat(),
                "window": {
                    "start": (now - timedelta(days=1)).isoformat(),
                    "end": now.isoformat(),
                },
            }
        seed_eval(
            metric_ch,
            config,
            session,
            now - timedelta(minutes=10 - index),
            1 - index,
            0.5,
            selection_overrides=override,
        )
    row = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )[0]
    assert row["status"] == "invalid_probability" and row["value"] is None


def test_closed_cohort_has_real_freeze_and_population_provenance(metric_ch):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    end = now - timedelta(minutes=30)
    start = end - timedelta(days=1)
    configs = [uuid4(), uuid4()]
    seed_span(metric_ch, scope, "one", session, uuid4(), end - timedelta(hours=1))
    selection = {
        "membership_mode": "closed",
        "population_size": 2,
        "cohort_frozen_at": (end + timedelta(minutes=1)).isoformat(),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
    }
    for index, config in enumerate(configs):
        seed_eval(
            metric_ch,
            config,
            session,
            end + timedelta(minutes=2),
            1 - index,
            0.5,
            selection_overrides=selection,
        )
    row = execute_formula(
        metric_ch,
        recipe(configs, "inverse_probability"),
        scope,
        now,
        window_start=start,
        window_end=end,
    )[0]
    assert row["status"] == "ok" and row["value"] == 1
    assert row["numerator"] == row["denominator"] == 2


def test_span_ids_are_scoped_by_trace_and_span_target_evals_follow_their_trace(
    metric_ch,
):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    sessions, traces, configs = (
        [uuid4(), uuid4()],
        [uuid4(), uuid4()],
        [uuid4(), uuid4()],
    )
    for index in range(2):
        seed_span(
            metric_ch,
            scope,
            "same-span-id",
            sessions[index],
            uuid4(),
            now - timedelta(hours=1),
            trace_id=traces[index],
        )
        seed_eval(
            metric_ch,
            configs[0],
            sessions[index],
            now - timedelta(minutes=10),
            1 - index,
            1,
            span_id="same-span-id",
            trace_id=traces[index],
        )
        seed_eval(
            metric_ch,
            configs[1],
            sessions[index],
            now - timedelta(minutes=10),
            index,
            1,
            span_id="same-span-id",
            trace_id=traces[index],
        )
    definition = recipe(configs, "none")
    rows = execute_formula(metric_ch, definition, scope, now)
    assert rows[0]["status"] == "ok" and rows[0]["value"] == 0.5
    assert int(rows[0]["unit_count"]) == 2


@pytest.mark.parametrize("selection_unit", ["session", "user", "span"])
def test_distinct_trace_span_pairs_do_not_collapse_source_units(
    metric_ch, selection_unit
):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    for escalated in [0, 1]:
        seed_span(
            metric_ch,
            scope,
            "duplicate-id",
            uuid4(),
            uuid4(),
            now - timedelta(hours=1),
            escalated=escalated,
            trace_id=uuid4(),
        )
    assert metric_ch.execute("SELECT count() FROM spans FINAL")[0][0] == 2
    definition = recipe()
    definition.selection_unit = selection_unit
    row = execute_formula(metric_ch, definition, scope, now)[0]
    assert (row["unit_count"], row["valid_count"], row["value"]) == (2, 2, 0.5)


def test_span_evaluation_never_attaches_to_same_id_in_another_trace(metric_ch):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    traces, sessions, configs = (
        [uuid4(), uuid4()],
        [uuid4(), uuid4()],
        [uuid4(), uuid4()],
    )
    for index in range(2):
        seed_span(
            metric_ch,
            scope,
            "reused-id",
            sessions[index],
            uuid4(),
            now - timedelta(hours=1),
            trace_id=traces[index],
        )
    for index, config in enumerate(configs):
        seed_eval(
            metric_ch,
            config,
            sessions[0],
            now - timedelta(minutes=10),
            1 - index,
            1,
            span_id="reused-id",
            trace_id=traces[0],
        )
    rows = {
        row["group_key"]: row
        for row in execute_formula(metric_ch, recipe(configs), scope, now, "session")
    }
    assert rows[str(sessions[0])]["value"] == 1
    assert rows[str(sessions[1])]["status"] == "missing_inputs"
    assert rows[str(sessions[1])]["value"] is None


@pytest.mark.parametrize("collision", [False, True])
def test_span_weighting_requires_unambiguous_sampler_identity(metric_ch, collision):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    configs = [uuid4(), uuid4()]
    for _ in range(2 if collision else 1):
        trace, session = uuid4(), uuid4()
        seed_span(
            metric_ch,
            scope,
            "sampled-id",
            session,
            uuid4(),
            now - timedelta(hours=1),
            trace_id=trace,
        )
        for number, config in enumerate(configs):
            seed_eval(
                metric_ch,
                config,
                session,
                now - timedelta(minutes=10),
                1 - number,
                0.5,
                span_id="sampled-id",
                trace_id=trace,
                selection_overrides={
                    "sampling_unit": "span",
                    "sampling_unit_id": "span:sampled-id",
                },
            )
    definition = recipe(configs, "inverse_probability")
    definition.selection_unit = "span"
    row = execute_formula(metric_ch, definition, scope, now)[0]
    assert row["status"] == ("invalid_probability" if collision else "ok")
    assert row["value"] == (None if collision else 1)


@pytest.mark.parametrize(
    "window_end,valid", [(None, True), ("", False), ("invalid", False)]
)
def test_live_sampling_window_can_be_explicitly_open_ended(
    metric_ch, window_end, valid
):
    scope, now, session = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
        uuid4(),
    )
    configs = [uuid4(), uuid4()]
    seed_span(metric_ch, scope, "one", session, uuid4(), now - timedelta(hours=1))
    for index, config in enumerate(configs):
        seed_eval(
            metric_ch,
            config,
            session,
            now - timedelta(minutes=10),
            1 - index,
            0.5,
            selection_overrides={
                "window": {
                    "start": (now - timedelta(days=2)).isoformat(),
                    "end": window_end,
                }
            },
        )
    row = execute_formula(
        metric_ch, recipe(configs, "inverse_probability"), scope, now
    )[0]
    assert row["status"] == ("ok" if valid else "invalid_probability")
    assert row["value"] == (1 if valid else None)


def seed_measured_span(client, scope, span_id, when, *, attrs_number=None, **columns):
    """One span per session; unsupplied measure columns keep the store's DEFAULT 0."""
    stamp = when.strftime("%Y-%m-%d %H:%M:%S.%f")
    values = {
        "id": span_id,
        "project_id": str(scope.project),
        "org_id": str(scope.organization),
        "trace_id": str(uuid4()),
        "trace_session_id": str(uuid4()),
        "end_user_id": str(uuid4()),
        "start_time": stamp,
        "created_at": stamp,
        "updated_at": stamp,
        **columns,
    }
    names = ", ".join([*values, "attrs_number"])
    placeholders = ", ".join(
        [*(f"%({name})s" for name in values), "mapFromArrays(%(keys)s, %(numbers)s)"]
    )
    client.execute(
        f"INSERT INTO spans ({names}) VALUES ({placeholders})",
        {
            **values,
            "keys": list(attrs_number or {}),
            "numbers": [float(value) for value in (attrs_number or {}).values()],
        },
    )


def measure_recipe(field, formula, **overrides):
    return SimpleNamespace(
        formula=formula,
        inputs=[
            {
                "alias": "value",
                "source": "span",
                "field": field,
                "attribute_key": overrides.pop("attribute_key", ""),
                "reducer": overrides.pop("reducer", "latest"),
            }
        ],
        selection_unit="session",
        weighting="none",
        cohort_key="",
        filters=[],
        **overrides,
    )


def test_latency_is_missing_when_the_span_never_ended(metric_ch):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    at = now - timedelta(hours=1)
    ended = at + timedelta(milliseconds=100)
    seed_measured_span(
        metric_ch,
        scope,
        "ended",
        at,
        end_time=ended.strftime("%Y-%m-%d %H:%M:%S.%f"),
        latency_ms=100,
    )
    # A span that ended instantly measured a real zero.
    seed_measured_span(
        metric_ch,
        scope,
        "instant",
        at,
        end_time=at.strftime("%Y-%m-%d %H:%M:%S.%f"),
        latency_ms=0,
    )
    # A span that never ended has no end_time; its latency_ms is the column default 0.
    seed_measured_span(metric_ch, scope, "open", at)
    rows = execute_formula(
        metric_ch, measure_recipe("latency_ms", "mean(value)"), scope, now
    )
    assert rows[0]["status"] == "ok"
    assert float(rows[0]["value"]) == pytest.approx(50)  # (100 + 0) / 2, not / 3
    assert int(rows[0]["unit_count"]) == 3
    assert int(rows[0]["valid_count"]) == 2
    assert int(rows[0]["missing_count"]) == 1
    query, params = snapshot_select(
        measure_recipe("latency_ms", "mean(value)"),
        scope,
        now - timedelta(days=1),
        now,
        now,
        [],
        "",
    )
    frozen = metric_ch.execute(query, params, settings=QUERY_SETTINGS)
    # The frozen snapshot keeps an unmeasured latency as NULL, never as a stored 0.
    values = sorted((row[5]["value"] is None, row[5]["value"]) for row in frozen)
    assert values == [(False, 0.0), (False, 100.0), (True, None)]


def test_a_latency_reported_without_an_end_time_is_still_a_measurement(metric_ch):
    """Provider imports can store a latency for a call that has no end timestamp."""
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    at = now - timedelta(hours=1)
    seed_measured_span(metric_ch, scope, "reported", at, latency_ms=300)
    seed_measured_span(
        metric_ch,
        scope,
        "ended",
        at,
        end_time=(at + timedelta(milliseconds=100)).strftime("%Y-%m-%d %H:%M:%S.%f"),
        latency_ms=100,
    )
    # Neither ended nor reported: the stored 0 is the column DEFAULT.
    seed_measured_span(metric_ch, scope, "open", at)
    row = execute_formula(
        metric_ch, measure_recipe("latency_ms", "mean(value)"), scope, now
    )[0]
    assert row["status"] == "ok"
    assert float(row["value"]) == pytest.approx(200)  # (300 + 100) / 2
    assert int(row["valid_count"]) == 2 and int(row["missing_count"]) == 1


def test_only_an_open_span_population_has_no_latency_value(metric_ch):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    for index in range(2):
        seed_measured_span(metric_ch, scope, f"open-{index}", now - timedelta(hours=1))
    row = execute_formula(
        metric_ch, measure_recipe("latency_ms", "mean(value)"), scope, now
    )[0]
    assert row["status"] == "missing_inputs"
    assert row["value"] is None and row["numerator"] is None
    assert int(row["missing_count"]) == 2 and int(row["valid_count"]) == 0


@pytest.mark.parametrize(
    "field", ["cost", "total_tokens", "prompt_tokens", "completion_tokens"]
)
def test_unreported_cost_and_tokens_are_missing_not_zero(metric_ch, field):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    at = now - timedelta(hours=1)
    seed_measured_span(metric_ch, scope, "small", at, **{field: 2})
    seed_measured_span(metric_ch, scope, "large", at, **{field: 6})
    # Nothing was reported: the store holds its DEFAULT 0, which is not a measurement.
    seed_measured_span(metric_ch, scope, "unreported", at)
    mean = execute_formula(metric_ch, measure_recipe(field, "mean(value)"), scope, now)[
        0
    ]
    assert mean["status"] == "ok"
    assert float(mean["value"]) == pytest.approx(4)  # (2 + 6) / 2, not / 3
    assert int(mean["valid_count"]) == 2 and int(mean["missing_count"]) == 1
    total = execute_formula(metric_ch, measure_recipe(field, "sum(value)"), scope, now)[
        0
    ]
    assert float(total["value"]) == pytest.approx(8)
    only_unreported = Scope(uuid4(), uuid4(), uuid4())
    seed_measured_span(metric_ch, only_unreported, "none", at)
    empty = execute_formula(
        metric_ch, measure_recipe(field, "mean(value)"), only_unreported, now
    )[0]
    assert empty["status"] == "missing_inputs" and empty["value"] is None


def test_an_explicit_zero_attribute_is_a_measurement_unlike_a_default_column(
    metric_ch,
):
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    at = now - timedelta(hours=1)
    seed_measured_span(
        metric_ch, scope, "free", at, attrs_number={"gen_ai.cost.total": 0.0}
    )
    seed_measured_span(
        metric_ch, scope, "paid", at, attrs_number={"gen_ai.cost.total": 3.0}
    )
    seed_measured_span(metric_ch, scope, "silent", at)
    row = execute_formula(
        metric_ch,
        measure_recipe(
            "attribute_number", "mean(value)", attribute_key="gen_ai.cost.total"
        ),
        scope,
        now,
    )[0]
    assert float(row["value"]) == pytest.approx(
        1.5
    )  # a present 0 counts; absent does not
    assert int(row["valid_count"]) == 2 and int(row["missing_count"]) == 1


def test_session_measures_skip_spans_that_reported_nothing(metric_ch):
    """A session mixes LLM spans (cost, tokens) with tool/chain spans (none)."""
    scope, now = (
        Scope(uuid4(), uuid4(), uuid4()),
        datetime.now(UTC).replace(microsecond=0),
    )
    at = now - timedelta(hours=1)
    mixed, priced = str(uuid4()), str(uuid4())
    seed_measured_span(metric_ch, scope, "llm", at, trace_session_id=mixed, cost=4)
    # The tool span runs last and carries the store's DEFAULT 0 for cost.
    seed_measured_span(
        metric_ch,
        scope,
        "tool",
        at,
        trace_session_id=mixed,
        updated_at=(at + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S.%f"),
    )
    seed_measured_span(metric_ch, scope, "other", at, trace_session_id=priced, cost=2)
    mean = execute_formula(
        metric_ch, measure_recipe("cost", "mean(value)", reducer="mean"), scope, now
    )[0]
    # Per-session mean over spans that reported a cost: (4 + 2) / 2. Reading the
    # tool span's stored 0 as a measurement would give ((4 + 0) / 2 + 2) / 2 = 2.
    assert mean["status"] == "ok"
    assert float(mean["value"]) == pytest.approx(3)
    assert int(mean["unit_count"]) == 2 and int(mean["missing_count"]) == 0
    # "latest" is the latest span's own value and does not fall back to an
    # earlier span: here the latest span reported nothing, so that unit is missing.
    latest = execute_formula(
        metric_ch, measure_recipe("cost", "mean(value)"), scope, now
    )[0]
    assert float(latest["value"]) == pytest.approx(2)
    assert int(latest["valid_count"]) == 1 and int(latest["missing_count"]) == 1


def test_query_settings_legacy_analyzer_matches_new_analyzer(metric_ch):
    """QUERY_SETTINGS runs with enable_analyzer=0 and JIT off, matching enable_analyzer=1."""
    assert QUERY_SETTINGS["enable_analyzer"] == 0
    assert QUERY_SETTINGS["compile_expressions"] == 0
    assert QUERY_SETTINGS["compile_aggregate_expressions"] == 0
    assert QUERY_SETTINGS["compile_sort_description"] == 0

    scope = Scope(uuid4(), uuid4(), uuid4())
    now = datetime.now(UTC).replace(microsecond=0)
    at = now - timedelta(hours=1)
    configs = [uuid4(), uuid4()]
    sessions = [uuid4(), uuid4(), uuid4()]
    user = uuid4()
    for idx, (session_id, cohort, resolved, escalated, prob) in enumerate(
        [
            (sessions[0], "west", 1.0, 0.0, 0.5),
            (sessions[1], "west", 0.0, 1.0, 0.25),
            (sessions[2], "east", 1.0, 0.0, 1.0),
        ]
    ):
        seed_span(
            metric_ch,
            scope,
            f"parity-{idx}",
            session_id,
            user,
            at,
            resolved=int(resolved),
            escalated=int(escalated),
            cohort=cohort,
        )
        seed_eval(metric_ch, configs[0], session_id, at, resolved, prob)
        seed_eval(metric_ch, configs[1], session_id, at, escalated, prob)

    cases = [
        (recipe(), "overall"),
        (recipe(), "by_cohort"),
        (recipe(configs=configs, weighting="inverse_probability"), "overall"),
        (recipe(configs=configs, weighting="inverse_probability"), "by_cohort"),
    ]
    for definition, rollup in cases:
        query, params = snapshot_select(
            definition, scope, now - timedelta(days=1), now, now, [], ""
        )
        formula = compile_formula(
            definition.formula, [item["alias"] for item in definition.inputs]
        )
        sql = aggregate_select(query, formula, rollup=rollup)
        bound = {**params, **formula.parameters}
        legacy_rows, legacy_cols = metric_ch.execute(
            sql, bound, with_column_types=True, settings=QUERY_SETTINGS
        )
        new_rows, new_cols = metric_ch.execute(
            sql,
            bound,
            with_column_types=True,
            settings={**QUERY_SETTINGS, "enable_analyzer": 1},
        )
        assert legacy_cols == new_cols
        col_names = [col[0] for col in legacy_cols]
        legacy_dicts = sorted(
            (dict(zip(col_names, row, strict=True)) for row in legacy_rows),
            key=lambda item: (
                str(item.get("cohort_key", "")),
                str(item.get("cohort_value", "")),
            ),
        )
        new_dicts = sorted(
            (dict(zip(col_names, row, strict=True)) for row in new_rows),
            key=lambda item: (
                str(item.get("cohort_key", "")),
                str(item.get("cohort_value", "")),
            ),
        )
        assert legacy_dicts and len(legacy_dicts) == len(new_dicts)
        for left, right in zip(legacy_dicts, new_dicts, strict=True):
            for col in col_names:
                lval, rval = left[col], right[col]
                if isinstance(lval, float) and isinstance(rval, float):
                    assert lval == pytest.approx(rval, nan_ok=True)
                else:
                    assert lval == rval


def test_worker_metric_ch_pool_resets_clean_tables_and_rebuilds_on_ddl_drift():
    """Unit check: clean tests reuse the worker DB; DDL changes force a fresh DB."""
    baseline = [
        ("derived_metric_inputs", "MergeTree", "CREATE TABLE derived_metric_inputs"),
        ("derived_metrics", "View", "CREATE VIEW derived_metrics"),
        ("spans", "ReplacingMergeTree", "CREATE TABLE spans"),
    ]
    state = {
        "creates": [],
        "drops": [],
        "truncates": [],
        "starts": [],
        "schema": list(baseline),
        "active_parts": [("spans",)],
        "pending_mutations": [(0,)],
    }

    class FakeClient:
        server_enforced_readonly = True

        def execute(self, sql):
            if sql.startswith("CREATE DATABASE "):
                state["creates"].append(sql.split()[-1])
                return []
            if sql.startswith("DROP DATABASE IF EXISTS "):
                state["drops"].append(sql.split()[4])
                return []
            if "FROM system.tables" in sql:
                return list(state["schema"])
            if "FROM system.mutations" in sql:
                return list(state["pending_mutations"])
            if "FROM system.parts" in sql:
                return list(state["active_parts"])
            if sql.startswith("SYSTEM START MERGES "):
                state["starts"].append(sql)
                return []
            if sql.startswith("TRUNCATE TABLE "):
                state["truncates"].append(sql)
                return []
            return []

    @contextmanager
    def factory(**_kwargs):
        yield FakeClient()

    pool = _WorkerMetricCHPool(client_factory=factory)
    try:
        # Test 1: clean run -> creates 1 DB, truncates only active table 'spans'.
        with pool.acquire() as client:
            assert client.server_enforced_readonly is False
        assert len(state["creates"]) == 1
        assert state["drops"] == []
        assert state["truncates"] == ["TRUNCATE TABLE `spans` SYNC"]
        assert len(state["starts"]) == 2

        # Test 2: reuses the SAME DB, then mutates DDL (drops a view).
        state["truncates"].clear()
        with pool.acquire():
            state["schema"] = [row for row in baseline if row[0] != "derived_metrics"]
        assert len(state["creates"]) == 1
        assert state["truncates"] == []
        assert pool._dirty is True

        # Test 3: dirty flag forces drop + fresh CREATE DATABASE cleanly.
        state["schema"] = list(baseline)
        with pool.acquire():
            pass
        assert len(state["drops"]) == 1
        assert len(state["creates"]) == 2
        assert state["drops"][0] == state["creates"][0]
    finally:
        pool.close()
    assert len(state["drops"]) == 2
