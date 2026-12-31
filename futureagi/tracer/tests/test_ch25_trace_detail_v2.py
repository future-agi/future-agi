"""V2 (ClickHouse) trace-detail handler — unit tests for the CH-only-trace fix.

These cover the behaviour added when routing ``GET /tracer/trace/{id}/`` through
the v1/v2 dispatch (``TRACE_DETAIL``): the ClickHouse tenant gate, the metadata
synthesis for collector-ingested traces that have no Postgres ``Trace`` row, and
the v1/v2 response-envelope parity that keeps the two paths interchangeable for
the frontend.

They are pure unit tests — the ClickHouse ``analytics`` client is faked and the
Postgres managers are patched — so they need no database or CH test stack.
"""

import re
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from clickhouse_driver.errors import ServerException
from django.db.models import Q
from django.test import override_settings

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.why import NOT_A_RESCORE_COPY
from tracer.services import simulation_recordings
from tracer.services.clickhouse.query_builders.trace_detail import TraceDetailHandler
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    TraceDetailHandlerV2,
    retrieve_trace_detail_ch,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    MAX_TRACE_DETAIL_EVAL_CONFIGS,
    PhysicalSpanIdentity,
    TraceDetailNotFound,
    TraceDetailRead,
    TraceDetailReadBuilder,
    TraceDetailReadUnavailable,
    read_span_detail,
    read_trace_detail,
)

try:
    from model_hub.models.score import Score as ScoreModel
except Exception:  # pragma: no cover - import shape guard
    ScoreModel = None


# --------------------------------------------------------------------------- #
# Fakes / helpers
# --------------------------------------------------------------------------- #
class _FakeResult:
    def __init__(self, data):
        self.data = data


@pytest.mark.unit
def test_trace_detail_content_does_not_double_encode_attributes_extra():
    builder = TraceDetailReadBuilder(project_ids=["P1"], trace_id="T1")

    query, _params = builder.build_content_query(
        [
            PhysicalSpanIdentity(
                project_id="P1",
                trace_id="T1",
                span_id="S1",
                start_time=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ]
    )

    assert "latest_attributes_extra AS span_attributes" in query
    assert "toJSONString(latest_attributes_extra)" not in query
    assert "toJSONString(latest_metadata) AS metadata_json" in query


@pytest.mark.unit
@override_settings(CH25_EVAL_LOGGER_TABLE="tracer_eval_logger")
def test_trace_detail_eval_query_uses_authoritative_legacy_named_table():
    builder = TraceDetailReadBuilder(project_ids=["P1"], trace_id="T1")

    query, _params = builder.build_eval_query(
        project_id="P1",
        span_ids=["S1"],
        eval_config_ids=["11111111-1111-4111-8111-111111111111"],
    )

    assert "FROM tracer_eval_logger" in query
    assert "FROM tracer_eval_logger_v2" not in query
    assert "argMax(status, _peerdb_version)" in query
    assert "argMax(tuple(skipped_reason), _peerdb_version)" in query
    assert "argMax(_peerdb_is_deleted, _peerdb_version)" in query


_DRIVER_CONTEXT = SimpleNamespace(
    server_info=SimpleNamespace(get_timezone=lambda: "UTC")
)
_EVAL_TABLES = pytest.mark.parametrize(
    "table", ["tracer_eval_logger", "tracer_eval_logger_v2"]
)
# ClickHouse's default max_query_size, and the size the rendered eval statement
# must stay under: a 32 KiB reserve for longer span ids.
_MAX_QUERY_SIZE = 262_144
_RENDERED_SIZE_BUDGET = _MAX_QUERY_SIZE - 32_768
_WITH_BINDING = re.compile(r"%\((\w+)\)s\s+AS\s+(\w+)")
_SQL_ALIAS = re.compile(r"\bAS\s+(\w+)")


def _uuid_strings(count, *, offset=0):
    return [str(uuid.UUID(int=offset + index)) for index in range(1, count + 1)]


def _render(query, params):
    """The statement text the native driver sends: parameters inlined."""

    from clickhouse_driver.util.escape import escape_params

    return query % escape_params(params, _DRIVER_CONTEXT)


def _split_with_clause(query):
    """``(WITH clause, statement from its first SELECT on)``."""

    head, select, body = query.partition("SELECT")
    assert head.strip().startswith("WITH"), head
    return head, select + body


def _inline_with_bindings(query):
    """``query`` with every ``WITH %(param)s AS alias`` binding undone.

    Each ``IN alias`` names its parameter again, so the rendered text carries
    one copy of the list per use, as it did before the lists were bound.
    """

    head, body = _split_with_clause(query)
    bindings = _WITH_BINDING.findall(head)
    assert bindings, head
    for param, alias in bindings:
        body = re.sub(rf"\bIN\s+{alias}\b", f"IN %({param})s", body)
        assert alias not in body, alias
    return body


def _eval_query(table, *, configs=MAX_TRACE_DETAIL_EVAL_CONFIGS, spans=1000):
    builder = TraceDetailReadBuilder(project_ids=["P1"], trace_id=str(uuid.UUID(int=0)))
    with override_settings(CH25_EVAL_LOGGER_TABLE=table):
        return builder.build_eval_query(
            project_id="P1",
            span_ids=_uuid_strings(spans, offset=10_000),
            eval_config_ids=_uuid_strings(configs),
        )


@pytest.mark.unit
@_EVAL_TABLES
def test_trace_detail_eval_query_writes_each_list_into_the_sql_once(table):
    query, params = _eval_query(table)
    config_literal = _render("%(c)s", {"c": params["detail_eval_config_ids"]})
    span_literal = _render("%(s)s", {"s": params["detail_eval_span_ids"]})

    rendered = _render(query, params)

    assert rendered.count(config_literal) == 1
    assert rendered.count(span_literal) == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("table", "with_clause", "alias_uses", "inlined_copies"),
    [
        (
            "tracer_eval_logger",
            "WITH %(detail_eval_config_ids)s AS detail_eval_config_set",
            {"detail_eval_config_set": 3},
            {"detail_eval_config_ids": 2, "detail_eval_span_ids": 1},
        ),
        (
            "tracer_eval_logger_v2",
            "WITH %(detail_eval_config_ids)s AS detail_eval_config_set",
            {"detail_eval_config_set": 3},
            {"detail_eval_config_ids": 2, "detail_eval_span_ids": 1},
        ),
    ],
)
def test_trace_detail_eval_query_binds_each_list_once(
    table, with_clause, alias_uses, inlined_copies
):
    query, params = _eval_query(table, configs=3, spans=2)

    assert " ".join(query.split()).startswith(f"{with_clause} SELECT")
    for alias, uses in alias_uses.items():
        assert query.count(alias) == uses, alias
    for param in inlined_copies:
        assert query.count(f"%({param})s") == 1, param
    # Undoing the bindings gives the statement with one copy of each list per
    # use; the bound statement carries each list once.
    inlined = _render(_inline_with_bindings(query), params)
    rendered = _render(query, params)
    assert "%(" not in inlined
    for param, copies in inlined_copies.items():
        literal = _render("%(p)s", {"p": params[param]})
        assert inlined.count(literal) == copies, param
        assert rendered.count(literal) == 1, param


@pytest.mark.unit
@_EVAL_TABLES
def test_trace_detail_eval_query_fits_max_query_size_at_the_ceiling(table):
    # 4,096 UUID configs x 1,000 UUID spans rendered 370,383 bytes when the
    # config tuple was written twice, over the 262,144-byte default.
    query, params = _eval_query(table)

    rendered = _render(query, params).encode()
    inlined = _render(_inline_with_bindings(query), params).encode()

    assert len(rendered) <= _RENDERED_SIZE_BUDGET, len(rendered)
    assert len(inlined) > _MAX_QUERY_SIZE, len(inlined)


@pytest.mark.unit
@_EVAL_TABLES
def test_trace_detail_eval_query_passes_the_read_only_statement_guard(table):
    from tracer.services.clickhouse.server_readonly import (
        ensure_read_statement,
        without_query_settings,
    )

    query, _params = _eval_query(table, configs=2, spans=2)

    ensure_read_statement(query)
    assert without_query_settings(query) == query


def _create_table_statement(ddl, table):
    """The ``CREATE TABLE`` statement of ``table``, without ``--`` comments."""

    code = "\n".join(line.split("--", 1)[0] for line in ddl.splitlines())
    start = code.index(f"CREATE TABLE IF NOT EXISTS {table}")
    return code[start:].split(";", 1)[0]


def _ddl_column_types(statement):
    """``{column: type}`` of one ``CREATE TABLE`` statement."""

    body = statement[statement.index("(") + 1 :]
    types = {}
    for line in body.splitlines():
        code = line.strip().rstrip(",")
        if not code:
            continue
        if code.startswith(")"):
            break
        name, _, rest = code.partition(" ")
        if name.upper() in {"INDEX", "PROJECTION", "CONSTRAINT"}:
            continue
        types[name] = rest.split(" DEFAULT ", 1)[0].strip()
    return types


def _eval_table_ddl():
    from pathlib import Path

    from tracer.services.clickhouse.schema import CDC_EVAL_LOGGER

    v2_ddl = (
        Path(__file__).resolve().parents[1]
        / "services/clickhouse/v2/schema/011_eval_logger_v2.sql"
    ).read_text(encoding="utf-8")
    return {
        "tracer_eval_logger": _create_table_statement(
            CDC_EVAL_LOGGER, "tracer_eval_logger"
        ),
        "tracer_eval_logger_v2": _create_table_statement(
            v2_ddl, "tracer_eval_logger_v2"
        ),
    }


@pytest.mark.unit
def test_trace_detail_eval_aliases_are_not_columns_or_select_aliases():
    from tracer.models.observation_span import EvalLogger

    aliases = (TraceDetailReadBuilder._EVAL_CONFIG_SET,)
    ddl = _eval_table_ddl()
    # The legacy table is a CDC mirror of the Postgres model.
    model_columns = {
        name
        for field in EvalLogger._meta.get_fields()
        for name in (field.name, getattr(field, "column", None))
        if name
    }
    for table, statement in ddl.items():
        columns = set(_ddl_column_types(statement))
        assert {"id", "observation_span_id", "custom_eval_config_id"} <= columns
        query, _params = _eval_query(table, configs=2, spans=2)
        _head, body = _split_with_clause(query)
        select_aliases = set(_SQL_ALIAS.findall(body))
        assert "latest_span_id" in select_aliases
        for alias in aliases:
            assert alias not in columns, (table, alias)
            assert alias not in statement, (table, alias)
            assert alias not in model_columns, alias
            assert alias not in select_aliases, (table, alias)


# The eval read on tracer_eval_logger: one trace-scoped scan, each record's
# latest version picked before its span is tested against the live spans.
# This statement was measured on production-shaped tables; whitespace is not
# significant.
_V1_EVAL_SQL = """
WITH %(detail_eval_config_ids)s AS detail_eval_config_set
SELECT
    latest_span_id AS span_id,
    toString(latest_eval_config_id) AS eval_config_id,
    latest_output_float AS output_float,
    latest_output_bool AS output_bool,
    latest_output_str AS output_str,
    latest_output_str_list AS output_str_list,
    latest_eval_explanation AS eval_explanation,
    latest_error AS error,
    latest_error_message AS error_message,
    latest_status AS status,
    latest_skipped_reason AS skipped_reason,
    latest_created_at AS created_at,
    latest_target_type AS target_type,
    toString(grouped_eval_id) AS log_id
FROM (
    SELECT
        id AS grouped_eval_id,
        argMax(tuple(observation_span_id), _peerdb_version).1 AS latest_span_id,
        argMax(custom_eval_config_id, _peerdb_version) AS latest_eval_config_id,
        argMax(tuple(output_float), _peerdb_version).1 AS latest_output_float,
        argMax(tuple(output_bool), _peerdb_version).1 AS latest_output_bool,
        argMax(tuple(output_str), _peerdb_version).1 AS latest_output_str,
        argMax(tuple(output_str_list), _peerdb_version).1 AS latest_output_str_list,
        argMax(tuple(eval_explanation), _peerdb_version).1
            AS latest_eval_explanation,
        argMax(error, _peerdb_version) AS latest_error,
        argMax(tuple(error_message), _peerdb_version).1 AS latest_error_message,
        argMax(status, _peerdb_version) AS latest_status,
        argMax(tuple(skipped_reason), _peerdb_version).1 AS latest_skipped_reason,
        argMax(created_at, _peerdb_version) AS latest_created_at,
        argMax(target_type, _peerdb_version) AS latest_target_type,
        greatest(argMax(_peerdb_is_deleted, _peerdb_version),
                 coalesce(argMax(deleted, _peerdb_version), 0)) AS latest_is_deleted
    FROM tracer_eval_logger
    PREWHERE trace_id = %(detail_eval_trace_id)s
      AND toString(custom_eval_config_id) IN detail_eval_config_set
    GROUP BY id
) AS latest_trace_evals
WHERE latest_is_deleted = 0
  AND latest_span_id IN %(detail_eval_span_ids)s
  AND toString(latest_eval_config_id) IN detail_eval_config_set
ORDER BY span_id ASC, eval_config_id ASC
LIMIT 5001
"""
# The eval read on tracer_eval_logger_v2: still scoped to the trace/span
# candidates in PREWHERE, with the config list bound once.
_V2_CANDIDATE_EVAL_SQL = """
WITH %(detail_eval_config_ids)s AS detail_eval_config_set
SELECT
    latest_span_id AS span_id,
    toString(latest_eval_config_id) AS eval_config_id,
    latest_output_float AS output_float,
    latest_output_bool AS output_bool,
    latest_output_str AS output_str,
    latest_output_str_list AS output_str_list,
    latest_eval_explanation AS eval_explanation,
    latest_error AS error,
    latest_error_message AS error_message,
    latest_status AS status,
    latest_skipped_reason AS skipped_reason,
    latest_created_at AS created_at,
    latest_target_type AS target_type,
    toString(grouped_eval_id) AS log_id
FROM (
    SELECT
        id AS grouped_eval_id,
        argMax(observation_span_id, _version) AS latest_span_id,
        argMax(custom_eval_config_id, _version) AS latest_eval_config_id,
        argMax(tuple(output_float), _version).1 AS latest_output_float,
        argMax(tuple(output_bool), _version).1 AS latest_output_bool,
        argMax(tuple(output_str), _version).1 AS latest_output_str,
        argMax(tuple(output_str_list), _version).1 AS latest_output_str_list,
        argMax(tuple(eval_explanation), _version).1 AS latest_eval_explanation,
        argMax(error, _version) AS latest_error,
        argMax(tuple(error_message), _version).1 AS latest_error_message,
        'completed' AS latest_status,
        CAST(NULL AS Nullable(String)) AS latest_skipped_reason,
        argMax(created_at, _version) AS latest_created_at,
        argMax(target_type, _version) AS latest_target_type,
        argMax(is_deleted, _version) AS latest_is_deleted
    FROM tracer_eval_logger_v2
    PREWHERE trace_id = %(detail_eval_trace_id)s
      AND observation_span_id IN %(detail_eval_span_ids)s
      AND toString(custom_eval_config_id) IN detail_eval_config_set
    GROUP BY id
) AS latest_trace_evals
WHERE latest_is_deleted = 0
  AND toString(latest_eval_config_id) IN detail_eval_config_set
ORDER BY span_id ASC, eval_config_id ASC
LIMIT 5001
"""


@pytest.mark.unit
def test_trace_detail_v1_eval_query_is_the_latest_first_statement():
    query, _params = _eval_query("tracer_eval_logger", configs=2, spans=2)

    assert " ".join(query.split()) == " ".join(_V1_EVAL_SQL.split())


@pytest.mark.unit
def test_trace_detail_v2_eval_query_keeps_the_candidate_scoped_statement():
    query, _params = _eval_query("tracer_eval_logger_v2", configs=2, spans=2)

    assert " ".join(query.split()) == " ".join(_V2_CANDIDATE_EVAL_SQL.split())


@pytest.mark.unit
@pytest.mark.parametrize("table", ["tracer_eval_logger"])
def test_trace_detail_eval_plain_argmax_columns_are_not_nullable(table):
    # argMax skips NULL, so a plain argMax over a Nullable column could take its
    # value from an older version than the rest of the row. Nullable columns
    # are read with argMax(tuple(column), version).1; the coalesce()-guarded
    # legacy ``deleted`` flag is the one exception.
    query, _params = _eval_query(table, configs=2, spans=2)
    types = _ddl_column_types(_eval_table_ddl()[table])

    guarded = set(re.findall(r"coalesce\(argMax\((\w+),", query))
    plain = set(re.findall(r"\bargMax\((\w+),", query)) - guarded

    assert {"custom_eval_config_id", "created_at"} <= plain
    for column in plain:
        assert not types[column].startswith("Nullable("), (column, types[column])


@pytest.mark.unit
@_EVAL_TABLES
def test_trace_detail_eval_query_params_are_unchanged(table):
    builder = TraceDetailReadBuilder(project_ids=["P1"], trace_id="T1")

    with override_settings(CH25_EVAL_LOGGER_TABLE=table):
        query, params = builder.build_eval_query(
            project_id="P1",
            span_ids=["S1", "S2", "S1"],
            eval_config_ids=["C1", "C1", "C2"],
        )

    assert params == {
        "detail_eval_trace_id": "T1",
        "detail_eval_span_ids": ("S1", "S2"),
        "detail_eval_config_ids": ("C1", "C2"),
        "detail_project_id": "P1",
    }
    # The handler fakes route the eval read by this subquery alias.
    assert "latest_trace_evals" in query


class _FakeAnalytics:
    """Stands in for AnalyticsQueryService; routes by the SQL it is handed."""

    def __init__(self, *, project_rows, span_rows=None, eval_rows=None):
        self.project_rows = project_rows
        self.span_rows = span_rows or []
        self.eval_rows = eval_rows or []
        self.queries = []
        self.query_calls = []

    def execute_ch_query(self, query, params=None, timeout_ms=None, **_):
        self.queries.append(query)
        self.query_calls.append((query, params or {}))
        if "latest_trace_evals" in query:
            allowed = {
                str(value) for value in (params or {}).get("detail_eval_config_ids", ())
            }
            return _FakeResult(
                [
                    row
                    for row in self.eval_rows
                    if str(row.get("eval_config_id") or "") in allowed
                ]
            )
        if "AS latest_is_deleted" in query and "AS span_id" in query:
            return _FakeResult(
                [
                    {
                        "project_id": self.project_rows[0]["project_id"],
                        "trace_id": row["trace_id"],
                        "span_id": row["id"],
                        "start_time": row["start_time"],
                        "latest_is_deleted": 0,
                    }
                    for row in self.span_rows
                ]
                if self.project_rows
                else []
            )
        if "latest_physical_spans" in query:
            return _FakeResult(list(self.span_rows))
        return _FakeResult([])


class _SequenceAnalytics:
    """Return explicit per-query rows so the span-anchor phases stay visible.

    The header's read of the tags on the trace's own row is no such phase: it
    is counted apart and finds no row, as for a trace nobody tagged."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.query_calls = []
        self.tag_reads = []

    def execute_ch_query(self, query, params=None, timeout_ms=None, **kwargs):
        if "tag_trace_id" in (params or {}):
            self.tag_reads.append(params)
            return _FakeResult([])
        self.query_calls.append((query, params or {}, timeout_ms, kwargs))
        if not self.responses:
            raise AssertionError("unexpected ClickHouse query")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return _FakeResult(list(response))


def _root_span_row(**overrides):
    row = {
        "id": "S1",
        "trace_id": "T1",
        "parent_span_id": None,
        "name": "root-span",
        "observation_type": "CHAIN",
        "start_time": datetime(2026, 1, 1, tzinfo=UTC),
        "end_time": datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
        "input": '{"q": "hi"}',
        "output": '{"a": "yo"}',
        "model": "gpt-4",
        "latency_ms": 1200,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.001,
        "status": "OK",
        "status_message": None,
        "tags": "[]",
        "span_events": "[]",
        "provider": "openai",
        # non-empty so the per-span PG attribute fallback is skipped
        "span_attributes": '{"k": "v"}',
        "project_version_id": None,
        "custom_eval_config_id": None,
        "trace_session_id": "SESS1",
        "metadata_json": '{"foo": "bar"}',
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
    }
    row.update(overrides)
    return row


@pytest.mark.unit
def test_trace_detail_reads_selected_resources_beside_their_spans():
    resource = '{"fi":{"simulation":{"origin":"simulation","label":"child"}}}'
    analytics = _FakeAnalytics(
        project_rows=[{"project_id": "P1"}],
        span_rows=[
            _root_span_row(id="root", recording_resource_json="{}"),
            _root_span_row(
                id="child",
                parent_span_id="root",
                recording_resource_json=resource,
                has_superseded_rows=1,
            ),
            _root_span_row(
                id="sibling",
                parent_span_id="root",
                recording_resource_json='{"fi.simulation.label":"sibling"}',
            ),
        ],
    )
    detail = read_trace_detail(
        analytics=analytics,
        project_ids=["P1"],
        trace_id="T1",
        include_annotations=False,
    )

    identity_query, content_query = analytics.queries
    assert "count() > 1 AS has_superseded_rows" in identity_query
    assert "count() > 1 AS has_superseded_rows" in content_query
    assert "argMax(if(arrayExists(" in content_query
    assert (
        "JSONAllPaths(resource_attrs)), toJSONString(resource_attrs), '{}'), _version)"
        in " ".join(content_query.split())
    )
    assert detail.resource_json_by_span == {
        "child": '{"fi":{"simulation":{"origin":"simulation"}}}'
    }
    # The content read saw another version of one span after the identity read.
    assert detail.has_unserved_span_rows
    for row in detail.spans:
        assert "recording_resource_json" not in row
        assert "has_superseded_rows" not in row


def _patch_v2_pg(
    stack,
    *,
    project_accessible,
    pg_trace=None,
    eval_configs=(),
    eval_config_error=None,
):
    """Patch the Postgres surfaces the v2 handler touches and return nothing.

    - Project tenant gate -> ``project_accessible``
    - ``Trace.objects.filter().first()`` -> ``pg_trace`` (None == CH-only trace)
    - scope-Q builder, eval-logger source, and the best-effort enrichment
      managers (Score / ObservationSpan) -> empty, so no DB is touched.
    """
    proj_mgr = MagicMock()
    project_qs = proj_mgr.filter.return_value
    project_qs.values_list.return_value.__getitem__.return_value = (
        ["P1"] if project_accessible else []
    )
    stack.enter_context(patch.object(Project, "no_workspace_objects", proj_mgr))

    trace_mgr = MagicMock()
    trace_mgr.filter.return_value.first.return_value = pg_trace
    stack.enter_context(patch.object(Trace, "objects", trace_mgr))

    config_mgr = MagicMock()
    if eval_config_error is not None:
        config_mgr.filter.side_effect = eval_config_error
    else:
        config_qs = config_mgr.filter.return_value.select_related.return_value
        config_qs.__getitem__.return_value = list(eval_configs)
    stack.enter_context(patch.object(CustomEvalConfig, "objects", config_mgr))

    obs_mgr = MagicMock()
    obs_mgr.filter.return_value.exclude.return_value.values_list.return_value = []
    stack.enter_context(patch.object(ObservationSpan, "objects", obs_mgr))

    if ScoreModel is not None:
        score_mgr = MagicMock()
        score_mgr.filter.return_value.select_related.return_value.values.return_value = []
        stack.enter_context(patch.object(ScoreModel, "objects", score_mgr))

    stack.enter_context(
        patch(
            "tracer.views.trace._project_workspace_scope_q",
            lambda request, project_prefix="": Q(),
        )
    )
    stack.enter_context(
        patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.eval_logger_source",
            lambda *args, **kwargs: ("tracer_eval_logger_v2", "is_deleted = 0"),
        )
    )
    return config_mgr


# --------------------------------------------------------------------------- #
# 1) Trace-detail dispatch uses the direct-write CH25 client
# --------------------------------------------------------------------------- #
@override_settings(
    CLICKHOUSE={
        "CH_HOST": "legacy-clickhouse.invalid",
        "CH_PORT": 9000,
        "CH_USERNAME": "default",
        "CH_PASSWORD": "",
        "CH_DATABASE": "legacy",
    },
    CLICKHOUSE_V2={
        "CH25_HOST": "direct-write-clickhouse.invalid",
        "CH25_TCP_PORT": 19000,
        "CH25_USER": "default",
        "CH25_PASSWORD": "",
        "CH25_DATABASE": "direct_write",
        "QUERY_TYPES_V2_ONLY": "TRACE_DETAIL",
    },
)
def test_trace_view_retrieve_routes_v2_detail_to_split_ch25_host():
    from tracer.services.clickhouse.v2.query_service import (
        V2AnalyticsQueryService,
        reset_v2_query_client,
    )
    from tracer.views.trace import TraceView

    captured = {}

    def _fetch(handler):
        captured["analytics"] = handler.analytics
        return {"trace": {"id": "T1"}}

    reset_v2_query_client()
    try:
        with patch.object(TraceDetailHandlerV2, "fetch", _fetch):
            response = unwrap(TraceView.retrieve)(
                TraceView(), SimpleNamespace(), pk="T1"
            )
        analytics = captured["analytics"]
        assert response.status_code == 200
        assert isinstance(analytics, V2AnalyticsQueryService)
        assert analytics.ch_client.host == "direct-write-clickhouse.invalid"
        assert analytics.ch_client.database == "direct_write"
        assert analytics.ch_client.host != "legacy-clickhouse.invalid"
    finally:
        reset_v2_query_client()


# --------------------------------------------------------------------------- #
# 2) ClickHouse tenant gate
# --------------------------------------------------------------------------- #
class TestV2TenantGate:
    """The v2 handler denies cross-tenant / unknown traces by raising
    ``Trace.DoesNotExist`` (fail-closed) — before reading any span data."""

    def test_denies_when_project_not_accessible(self):
        analytics = _FakeAnalytics(project_rows=[{"project_id": "P1"}])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=False)
            with pytest.raises(Trace.DoesNotExist) as raised:
                retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        # gate fails closed before the spans query runs
        assert not any("ORDER BY start_time" in q for q in analytics.queries)
        assert raised.value.args == ("scope_empty",)

    def test_denies_when_trace_has_no_spans_in_ch(self):
        analytics = _FakeAnalytics(project_rows=[])  # no project resolved
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            with pytest.raises(Trace.DoesNotExist) as raised:
                retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        assert raised.value.args == ("scope_searched",)

    def test_span_sentinel_fails_closed_before_content_hydration(self):
        started = datetime(2026, 1, 1, tzinfo=UTC)
        span_rows = [
            _root_span_row(id=f"S{index}", start_time=started) for index in range(1001)
        ]
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}], span_rows=span_rows
        )

        with pytest.raises(TraceDetailReadUnavailable, match="span_limit_exceeded"):
            read_trace_detail(
                analytics=analytics,
                project_ids=["P1"],
                trace_id="T1",
                deadline_ms=1000,
            )

        assert len(analytics.queries) == 1
        assert "LIMIT 10001" in analytics.queries[0]

    @pytest.mark.parametrize("allow_truncated", [False, True])
    def test_span_bound_counts_only_the_live_spans_of_the_project_served(
        self, allow_truncated
    ):
        started = datetime(2026, 1, 1, tzinfo=UTC)

        def identity(span_id, project_id="P2", deleted=0, version=20):
            return {
                "project_id": project_id,
                "trace_id": "T1",
                "span_id": span_id,
                "start_time": started,
                "latest_is_deleted": deleted,
                "latest_version": version,
                "has_superseded_rows": 0,
            }

        analytics = _SequenceAnalytics(
            [
                [
                    *(identity(f"gone-{index}", deleted=1) for index in range(1000)),
                    *(
                        identity(f"copy-{index}", project_id="P1", version=10)
                        for index in range(1000)
                    ),
                    identity("S1"),
                ],
                [_root_span_row(project_id="P2", start_time=started)],
                [],
            ]
        )

        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P1", "P2"],
            trace_id="T1",
            deadline_ms=1000,
            allow_truncated=allow_truncated,
        )

        assert detail.project_id == "P2"
        assert [span["id"] for span in detail.spans] == ["S1"]
        assert detail.truncated_span_count is None
        # The deleted spans are not served, yet the recording gate knows of them.
        assert detail.has_unserved_span_rows

    @staticmethod
    def _large_trace(live_spans, *, returned=1000, project_id="P2"):
        """The answers of a trace over the limit: its identities, its count,
        its first spans and their content in batches of 200."""
        started = datetime(2026, 1, 1, tzinfo=UTC)
        spans = [
            _root_span_row(
                id=f"S{index:04}",
                parent_span_id="S0000" if index else None,
                project_id=project_id,
                start_time=started + timedelta(seconds=index),
                input='{"note":"https://example.test/audio"}',
            )
            for index in range(returned)
        ]
        identities = [
            {
                "project_id": project_id,
                "trace_id": "T1",
                "span_id": span["id"],
                "start_time": span["start_time"],
                "latest_is_deleted": 0,
                "latest_version": 1,
            }
            for span in spans
        ]
        count = {
            "project_id": project_id,
            "live_spans": live_spans,
            "root_span_id": "S0000",
        }
        return [
            [{**identities[0], "span_id": f"any-{n}"} for n in range(1001)],
            [count],
            # The root first, as the statement orders them.
            identities,
            *(spans[offset : offset + 200] for offset in range(0, returned, 200)),
        ]

    def test_large_trace_reads_its_first_spans_where_the_caller_allows_it(self):
        analytics = _SequenceAnalytics(self._large_trace(1503))

        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P1", "P2"],
            trace_id="T1",
            include_annotations=False,
            deadline_ms=5000,
            allow_truncated=True,
        )

        assert detail.project_id == "P2"
        assert [span["id"] for span in detail.spans] == [
            f"S{index:04}" for index in range(1000)
        ]
        assert detail.truncated_span_count == 1503
        # The spans left out may name a call, so the gate reads every row.
        assert detail.has_unserved_span_rows
        first_params = analytics.query_calls[2][1]
        assert first_params["detail_project_ids"] == ("P2",)
        assert first_params["detail_root_span_id"] == "S0000"

    def test_trace_of_few_live_spans_among_many_rows_is_whole(self):
        analytics = _SequenceAnalytics(self._large_trace(3, returned=3))

        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P2"],
            trace_id="T1",
            include_annotations=False,
            deadline_ms=5000,
            allow_truncated=True,
        )

        assert [span["id"] for span in detail.spans] == ["S0000", "S0001", "S0002"]
        assert detail.truncated_span_count is None
        assert detail.has_unserved_span_rows

    @pytest.mark.parametrize("withheld", [True, False])
    def test_large_trace_opens_in_part_and_says_so(self, withheld):
        analytics = _SequenceAnalytics([*self._large_trace(1503, project_id="P1"), []])
        rows = simulation_recordings.EVIDENCE_MAX_ROWS + 1 if withheld else 1503
        key = {"ev_project_id": "P1", "ev_trace_id": "T1"}
        names_no_call = {**key, "evidence_rows": 0, "evidence": []}
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            stack.enter_context(
                patch(
                    "simulate.utils.recording_visibility.organization_has_calls",
                    return_value=True,
                )
            )
            execute = stack.enter_context(
                patch.object(
                    simulation_recordings,
                    "evidence_execute",
                    side_effect=[[{**key, "ev_rows": rows}], [names_no_call]],
                )
            )
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        assert result["spans_truncated"] is True
        assert result["trace_span_count"] == 1503
        (root,) = result["observation_spans"]
        assert len(root["children"]) == 999
        assert result["summary"]["total_spans"] == 1000
        # The recording verdict rests on every stored row, not on those served.
        execute.assert_called()
        assert ("://" in str(result["observation_spans"])) is not withheld

    def test_complete_trace_says_nothing_about_missing_spans(self):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}], span_rows=[_root_span_row()]
        )
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        assert not {"spans_truncated", "trace_span_count"} & set(result)

    def test_cross_project_trace_collision_serves_newest_copy(self):
        started = datetime(2026, 1, 1, tzinfo=UTC)
        identity_rows = [
            {
                "project_id": project_id,
                "trace_id": "T1",
                "span_id": "S1",
                "start_time": started,
                "latest_is_deleted": 0,
                "latest_version": version,
                # Only the copy in the project that is not served has one.
                "has_superseded_rows": project_id == "P1",
            }
            for project_id, version in (("P2", 20), ("P1", 10))
        ]
        analytics = _SequenceAnalytics(
            [
                identity_rows,
                [_root_span_row(project_id="P2", start_time=started)],
                [],
            ]
        )
        resolved_projects = []

        def resolve_project_configs(project_id):
            resolved_projects.append(project_id)
            return []

        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P1", "P2"],
            trace_id="T1",
            eval_config_ids_resolver=resolve_project_configs,
            deadline_ms=1000,
        )

        assert "max(_version) AS latest_version" in analytics.query_calls[0][0]
        assert detail.project_id == "P2"
        assert not detail.has_unserved_span_rows
        assert resolved_projects == ["P2"]
        content_params = analytics.query_calls[1][1]
        assert content_params["detail_project_ids"] == ("P2",)
        assert [
            identity[0] for identity in content_params["detail_span_identities"]
        ] == ["P2"]
        annotation_params = analytics.query_calls[2][1]
        assert annotation_params["detail_annotation_project_id"] == "P2"

    def test_trace_latest_tombstone_is_not_resurrected(self):
        analytics = _SequenceAnalytics(
            [
                [
                    {
                        "project_id": "P1",
                        "trace_id": "T1",
                        "span_id": "S1",
                        "start_time": datetime(2026, 1, 1, tzinfo=UTC),
                        "latest_is_deleted": 1,
                    }
                ]
            ]
        )

        with pytest.raises(TraceDetailNotFound):
            read_trace_detail(
                analytics=analytics,
                project_ids=["P1"],
                trace_id="T1",
                deadline_ms=1000,
            )

        assert len(analytics.query_calls) == 1
        assert "argMax(is_deleted, _version)" in analytics.query_calls[0][0]

    @pytest.mark.parametrize(
        "identity_extra",
        [{"has_superseded_rows": 1}, {"has_superseded_rows": 0}],
        ids=["superseded", "single_version"],
    )
    def test_detail_read_reports_unserved_span_rows(self, identity_extra):
        span = _root_span_row()
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": span["id"],
            "start_time": span["start_time"],
            "latest_is_deleted": 0,
            **identity_extra,
        }
        analytics = _SequenceAnalytics([[identity], [span], []])

        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P1"],
            trace_id="T1",
            include_annotations=False,
            deadline_ms=1000,
        )

        assert detail.has_unserved_span_rows is bool(
            identity_extra["has_superseded_rows"]
        )

    def test_detail_read_reports_a_deleted_sibling(self):
        span = _root_span_row()
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": span["id"],
            "start_time": span["start_time"],
            "latest_is_deleted": 0,
        }
        deleted = {**identity, "span_id": "deleted", "latest_is_deleted": 1}
        analytics = _SequenceAnalytics([[identity, deleted], [span], []])

        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P1"],
            trace_id="T1",
            include_annotations=False,
            deadline_ms=1000,
        )

        assert detail.has_unserved_span_rows

    def test_trace_without_superseded_rows_runs_no_evidence_statement(self):
        span = _root_span_row()
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": span["id"],
            "start_time": span["start_time"],
            "latest_is_deleted": 0,
            "has_superseded_rows": 0,
        }
        analytics = _SequenceAnalytics([[identity], [span], []])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            execute = stack.enter_context(
                patch.object(simulation_recordings, "evidence_execute")
            )
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        (entry,) = result["observation_spans"]
        assert entry["observation_span"]["id"] == span["id"]
        execute.assert_not_called()

    @pytest.mark.parametrize("over_bound", [True, False], ids=["strict", "missing"])
    def test_deleted_sibling_requires_a_recording_verdict(self, over_bound):
        span = _root_span_row(input='{"note":"https://example.test/audio"}')
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": span["id"],
            "start_time": span["start_time"],
            "latest_is_deleted": 0,
        }
        deleted = {**identity, "span_id": "deleted", "latest_is_deleted": 1}
        analytics = _SequenceAnalytics([[identity, deleted], [span], []])
        probe = {
            "ev_project_id": "P1",
            "ev_trace_id": "T1",
            "ev_rows": simulation_recordings.EVIDENCE_MAX_ROWS + 1,
        }
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            # The organization has a run, so a stored row can link a call and
            # the evidence read runs.
            stack.enter_context(
                patch(
                    "simulate.utils.recording_visibility.organization_has_calls",
                    return_value=True,
                )
            )
            execute = stack.enter_context(
                patch.object(
                    simulation_recordings,
                    "evidence_execute",
                    return_value=[probe] if over_bound else [],
                )
            )
            if over_bound:
                result = retrieve_trace_detail_ch(
                    MagicMock(), MagicMock(), "T1", analytics
                )
                (entry,) = result["observation_spans"]
                assert entry["observation_span"]["id"] == span["id"]
                assert "://" not in str(result)
            else:
                with pytest.raises(TraceDetailReadUnavailable) as exc:
                    retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
                assert exc.value.code == "recording_evidence_unavailable"
        execute.assert_called_once()
        assert execute.call_args.args[1]["ev_pairs"] == (("P1", "T1"), ("", ""))

    def test_deleted_sibling_reads_no_evidence_where_no_stored_row_is_a_candidate(self):
        span = _root_span_row(input='{"note":"https://example.test/audio"}')
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": span["id"],
            "start_time": span["start_time"],
            "latest_is_deleted": 0,
        }
        deleted = {**identity, "span_id": "deleted", "latest_is_deleted": 1}
        # The candidate probe, sent through the detail's analytics after its
        # identity, content and annotation reads, finds no stored row of the
        # trace that is a candidate of the evidence read, and counts its two
        # stored rows, within the read's bounds, under the server's defaults:
        # each overflow mode ``throw``, so it read every row, and ``final``
        # off with no table filter, so no row was hidden from it.
        probe = {
            "ev_project_id": "P1",
            "ev_trace_id": "T1",
            "ev_candidate": 0,
            "ev_rows": 2,
            "ev_read_overflow": "throw",
            "ev_leaf_overflow": "throw",
            "ev_timeout_overflow": "throw",
            "ev_timeout_leaf_overflow": "throw",
            "ev_set_overflow": "throw",
            "ev_group_by_overflow": "throw",
            "ev_result_overflow": "throw",
            "ev_distinct_overflow": "throw",
            "ev_final": 0,
            "ev_table_filters": "{}",
            "ev_limit": 0,
            "ev_offset": 0,
            "ev_result_filter": "",
        }
        analytics = _SequenceAnalytics([[identity, deleted], [span], [], [probe]])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            has_calls = stack.enter_context(
                patch(
                    "simulate.utils.recording_visibility.organization_has_calls",
                    return_value=False,
                )
            )
            execute = stack.enter_context(
                patch.object(simulation_recordings, "evidence_execute")
            )
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        (entry,) = result["observation_spans"]
        assert entry["observation_span"]["id"] == span["id"]
        # Served as it is: no stored row is a candidate. Only the probe ran,
        # through the detail's analytics, and no evidence statement.
        assert "https://example.test/audio" in str(result)
        has_calls.assert_called_once()
        execute.assert_not_called()
        assert len(analytics.query_calls) == 4
        probe_call = analytics.query_calls[3]
        probe_sql, probe_params, probe_timeout_ms, probe_kwargs = probe_call
        assert probe_sql == (
            simulation_recordings.capped_candidate_probe_statement(provider_ids=False)
        )
        assert probe_params["ev_pairs"] == (("P1", "T1"), ("", ""))
        assert probe_kwargs["settings"]["max_result_rows"] == 2
        # The server is asked to stop the probe at what is left of the wall.
        assert 0 < probe_kwargs["server_execution_cap_ms"] == probe_timeout_ms

    def test_deleted_sibling_is_unavailable_where_the_candidate_probe_finds_no_row(
        self,
    ):
        span = _root_span_row()
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": span["id"],
            "start_time": span["start_time"],
            "latest_is_deleted": 0,
        }
        deleted = {**identity, "span_id": "deleted", "latest_is_deleted": 1}
        # The probe returns no row of a trace that has stored rows.
        analytics = _SequenceAnalytics([[identity, deleted], [span], [], []])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            stack.enter_context(
                patch(
                    "simulate.utils.recording_visibility.organization_has_calls",
                    return_value=False,
                )
            )
            execute = stack.enter_context(
                patch.object(simulation_recordings, "evidence_execute")
            )
            with pytest.raises(TraceDetailReadUnavailable) as exc:
                retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        assert exc.value.code == "recording_evidence_unavailable"
        execute.assert_not_called()
        assert len(analytics.query_calls) == 4

    def test_deleted_sibling_is_unavailable_where_the_run_lookup_fails(self):
        span = _root_span_row()
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": span["id"],
            "start_time": span["start_time"],
            "latest_is_deleted": 0,
        }
        deleted = {**identity, "span_id": "deleted", "latest_is_deleted": 1}
        analytics = _SequenceAnalytics([[identity, deleted], [span], []])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            stack.enter_context(
                patch(
                    "simulate.utils.recording_visibility.organization_has_calls",
                    side_effect=simulation_recordings.RecordingLookupUnavailable(
                        "recording lookup unavailable"
                    ),
                )
            )
            execute = stack.enter_context(
                patch.object(simulation_recordings, "evidence_execute")
            )
            with pytest.raises(simulation_recordings.RecordingLookupUnavailable):
                retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        execute.assert_not_called()

    def test_all_trace_detail_queries_share_one_wall_deadline(self):
        started = datetime(2026, 1, 1, tzinfo=UTC)
        identity = {
            "project_id": "P1",
            "trace_id": "T1",
            "span_id": "S1",
            "start_time": started,
            "latest_is_deleted": 0,
        }
        analytics = _SequenceAnalytics(
            [
                [identity],
                [_root_span_row(project_id="P1", start_time=started)],
                [],
            ]
        )
        ticks = iter((0.0, 0.1, 0.5, 0.9, 1.0))

        with patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.monotonic",
            side_effect=lambda: next(ticks),
        ):
            detail = read_trace_detail(
                analytics=analytics,
                project_ids=["P1"],
                trace_id="T1",
                eval_config_ids_resolver=lambda _project_id: [],
                deadline_ms=1000,
            )

        timeouts = [call[2] for call in analytics.query_calls]
        assert detail.query_count == 3
        assert timeouts == sorted(timeouts, reverse=True)
        assert 890 <= timeouts[0] <= 900
        assert 490 <= timeouts[1] <= 500
        assert 90 <= timeouts[2] <= 100


@pytest.mark.unit
class TestTraceDetailAnnotationFailure:
    @staticmethod
    def _analytics(*enrichment_responses):
        span = _root_span_row()
        identity = {
            "project_id": "P1",
            "trace_id": span["trace_id"],
            "span_id": span["id"],
            "start_time": span["start_time"],
        }
        return _SequenceAnalytics([[identity], [span], *enrichment_responses])

    @pytest.mark.parametrize("eval_fails", [False, True])
    @override_settings(CH25_EVAL_LOGGER_TABLE="tracer_eval_logger")
    def test_annotation_failure_preserves_spans(self, eval_fails):
        analytics = self._analytics(
            EOFError() if eval_fails else [],
            ServerException("unknown identifier tracer_project_id", code=47),
        )
        with patch("tracer.services.clickhouse.v2.trace_detail_reads.logger") as logger:
            detail = read_trace_detail(
                analytics=analytics,
                project_ids=["P1"],
                trace_id="T1",
                eval_config_ids_resolver=lambda _: ["C1"],
            )

        assert detail.spans == (_root_span_row(),)
        assert detail.eval_unavailable is eval_fails
        assert detail.annotation_unavailable is True
        assert detail.annotations == ()
        logger.warning.assert_called_once_with(
            "trace_detail_annotations_unavailable",
            trace_id="T1",
            error_code="clickhouse_query_failed",
        )

    def test_annotation_deadline_propagates(self):
        analytics = self._analytics()
        with (
            patch(
                "tracer.services.clickhouse.v2.trace_detail_reads.monotonic",
                side_effect=[0, 0.1, 0.2, 1],
            ),
            pytest.raises(TraceDetailReadUnavailable, match="deadline_exceeded"),
        ):
            read_trace_detail(
                analytics=analytics, project_ids=["P1"], trace_id="T1", deadline_ms=1000
            )
        assert len(analytics.query_calls) == 2

    @pytest.mark.parametrize(
        ("response", "code"),
        [
            (
                ServerException("memory limit exceeded", code=241),
                "read_budget_exceeded",
            ),
            ([{}, {}], "annotation_limit_exceeded"),
        ],
    )
    def test_annotation_bounds_propagate(self, response, code):
        with (
            patch(
                "tracer.services.clickhouse.v2.trace_detail_reads._MAX_ANNOTATION_ROWS",
                1,
            ),
            pytest.raises(TraceDetailReadUnavailable, match=code),
        ):
            read_trace_detail(
                analytics=self._analytics(response), project_ids=["P1"], trace_id="T1"
            )

    @pytest.mark.parametrize("unavailable", [False, True])
    def test_rendered_spans_distinguish_unavailable_from_empty(self, unavailable):
        analytics = self._analytics(EOFError() if unavailable else [])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True)
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        span = result["observation_spans"][0]
        assert span["annotations"] == []
        if unavailable:
            assert span["annotation_unavailable"] is True
        else:
            assert "annotation_unavailable" not in span


class TestDirectSpanDetailAnchor:
    @staticmethod
    def _anchor_row(*, project_id="P1", deleted=0):
        return {
            "project_id": project_id,
            "trace_id": f"T-{project_id}",
            "span_id": "S1",
            "start_time": datetime(2026, 1, 1, tzinfo=UTC),
            "latest_is_deleted": deleted,
        }

    def test_latest_tombstone_is_not_resurrected(self):
        analytics = _SequenceAnalytics([[self._anchor_row(deleted=1)]])

        with pytest.raises(TraceDetailNotFound):
            read_span_detail(
                analytics=analytics,
                project_ids=["P1"],
                span_id="S1",
                deadline_ms=1000,
            )

        assert len(analytics.query_calls) == 1
        query, params, *_ = analytics.query_calls[0]
        assert "argMax(is_deleted, _version)" in query
        assert params["detail_project_ids"] == ("P1",)

    def test_cross_project_live_collision_resolves_to_newest_copy_in_sql(self):
        anchor = self._anchor_row(project_id="P2")
        analytics = _SequenceAnalytics(
            [
                [anchor],
                [dict(anchor)],
                [_root_span_row(project_id="P2", trace_id="T-P2")],
                [],
            ]
        )

        detail = read_span_detail(
            analytics=analytics,
            project_ids=["P1", "P2"],
            span_id="S1",
            deadline_ms=1000,
        )

        query, params, _timeout, kwargs = analytics.query_calls[0]
        assert params["detail_project_ids"] == ("P1", "P2")
        assert "HAVING latest_is_deleted = 0" in query
        assert "ORDER BY latest_version DESC" in query
        assert "LIMIT 1" in query
        assert kwargs["settings"]["max_result_rows"] == 1
        assert detail.project_id == "P2"
        assert analytics.query_calls[1][1]["detail_project_ids"] == ("P2",)

    def test_one_live_anchor_replays_only_its_project_and_trace(self):
        anchor = self._anchor_row(project_id="P1")
        identity = dict(anchor)
        content = _root_span_row(project_id="P1", trace_id="T-P1")
        analytics = _SequenceAnalytics(
            [
                [anchor, self._anchor_row(project_id="P2", deleted=1)],
                [identity],
                [content],
                [],
            ]
        )

        detail = read_span_detail(
            analytics=analytics,
            project_ids=["P1", "P2"],
            span_id="S1",
            deadline_ms=1000,
        )

        assert detail.project_id == "P1"
        assert [row["id"] for row in detail.spans] == ["S1"]
        identity_params = analytics.query_calls[1][1]
        assert identity_params["detail_project_ids"] == ("P1",)
        assert identity_params["detail_trace_id"] == "T-P1"

    def test_annotation_read_can_be_omitted_for_span_only_response(self):
        anchor = self._anchor_row(project_id="P1")
        identity = dict(anchor)
        content = _root_span_row(project_id="P1", trace_id="T-P1")
        analytics = _SequenceAnalytics([[anchor], [identity], [content]])

        detail = read_span_detail(
            analytics=analytics,
            project_ids=["P1"],
            span_id="S1",
            include_annotations=False,
            deadline_ms=1000,
        )

        assert detail.annotations == ()
        assert detail.query_count == 2
        assert len(analytics.query_calls) == 3  # anchor + identity + content
        assert all("model_hub_score" not in call[0] for call in analytics.query_calls)


@pytest.mark.unit
def test_span_retrieve_does_not_require_a_postgres_span_row():
    from tracer.views.observation_span import ObservationSpanView

    row = _root_span_row(project_id="P1")
    detail = TraceDetailRead(
        project_id="P1",
        spans=(row,),
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=3,
        elapsed_ms=0.0,
    )
    project_manager = MagicMock()
    project_manager.filter.return_value.values_list.return_value.__getitem__.return_value = [
        "P1"
    ]
    request = SimpleNamespace(
        organization=SimpleNamespace(id="ORG1"),
        workspace=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="ORG1")),
    )

    with (
        patch.object(Project, "no_workspace_objects", project_manager),
        patch("tracer.views.observation_span.V2AnalyticsQueryService"),
        patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.read_span_detail",
            return_value=detail,
        ) as selector,
        patch.object(
            ObservationSpan.objects,
            "get",
            side_effect=AssertionError("Postgres span lookup is forbidden"),
        ),
    ):
        response = unwrap(ObservationSpanView.retrieve)(
            ObservationSpanView(), request, pk="S1"
        )

    assert response.status_code == 200
    assert response.data["result"]["observation_span"]["id"] == "S1"
    assert selector.call_args.kwargs["project_ids"] == ["P1"]


@pytest.mark.unit
def test_span_retrieve_unions_typed_maps_with_nonempty_structured_extra():
    from tracer.views.observation_span import ObservationSpanView

    row = _root_span_row(project_id="P1")
    row.update(
        span_attributes='{"dupe":"from-extra","structured":{"attempt":2}}',
        attrs_string={"final_status": "Rechazado", "dupe": "from-map"},
        attrs_number={"score": 12.0},
        attrs_bool={"approved": 1},
    )
    detail = TraceDetailRead(
        project_id="P1",
        spans=(row,),
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=3,
        elapsed_ms=0.0,
    )
    project_manager = MagicMock()
    project_manager.filter.return_value.values_list.return_value.__getitem__.return_value = [
        "P1"
    ]
    request = SimpleNamespace(
        organization=SimpleNamespace(id="ORG1"),
        workspace=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="ORG1")),
    )

    with (
        patch.object(Project, "no_workspace_objects", project_manager),
        patch("tracer.views.observation_span.V2AnalyticsQueryService"),
        patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.read_span_detail",
            return_value=detail,
        ),
    ):
        response = unwrap(ObservationSpanView.retrieve)(
            ObservationSpanView(), request, pk="S1"
        )

    attrs = response.data["result"]["observation_span"]["span_attributes"]
    assert attrs["structured"] == {"attempt": 2}
    assert attrs["final_status"] == "Rechazado"
    assert attrs["score"] == 12.0
    assert attrs["approved"] is True
    assert attrs["dupe"] == "from-extra"


@pytest.mark.unit
def test_eval_detail_keeps_organization_gate_without_workspace_context():
    from tracer.views.observation_span import ObservationSpanView

    organization = SimpleNamespace(id="ORG1")
    request = SimpleNamespace(
        query_params={
            "observation_span_id": "S1",
            "custom_eval_config_id": "C1",
        },
        organization=organization,
        workspace=None,
        user=SimpleNamespace(organization=organization),
    )
    config_manager = MagicMock()
    # The view reads the config on the primary: .using("default").filter(...)
    config_manager.using.return_value = config_manager
    config_manager.filter.return_value.values.return_value.first.return_value = None
    view = ObservationSpanView()
    view.request = request

    with patch(
        "tracer.views.observation_span.CustomEvalConfig.no_workspace_objects",
        config_manager,
    ):
        response = unwrap(ObservationSpanView.get_evaluation_details)(view, request)

    assert response.status_code == 400
    config_manager.using.assert_called_once_with("default")
    _, filter_kwargs = config_manager.filter.call_args
    assert filter_kwargs["project__organization"] is organization


# --------------------------------------------------------------------------- #
# 2) Metadata synthesis for a CH-only trace (no PG Trace row)
# --------------------------------------------------------------------------- #
class TestV2SynthesisFromRootSpan:
    """When there is no Postgres ``Trace`` row (collector ingest), the handler
    synthesizes the trace envelope from the root span instead of 404-ing."""

    def test_synthesizes_trace_envelope_from_root_span(self):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row()],
        )
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        trace = result["trace"]
        assert trace["id"] == "T1"
        assert trace["project"] == "P1"
        assert trace["name"] == "root-span"  # taken from the root span
        assert trace["session"] == "SESS1"  # from trace_session_id
        assert trace["metadata"] == {"foo": "bar"}
        assert trace["error"] is False  # status OK -> no error
        # spans + computed rollups still present
        assert len(result["observation_spans"]) == 1
        assert result["summary"]["total_spans"] == 1
        assert result["summary"]["total_tokens"] == 15

    @staticmethod
    def _synthesized_session(span_rows):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=span_rows,
        )
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        return result["trace"]["session"]

    def test_session_comes_from_root_when_earliest_span_has_none(self):
        child = _root_span_row(id="S0", parent_span_id="S1", trace_session_id=None)
        root = _root_span_row(id="S1", trace_session_id="SESS1")
        assert self._synthesized_session([child, root]) == "SESS1"

    def test_session_prefers_root_over_other_spans(self):
        child = _root_span_row(id="S0", parent_span_id="S1", trace_session_id="SESS2")
        root = _root_span_row(id="S1", trace_session_id="SESS1")
        assert self._synthesized_session([child, root]) == "SESS1"

    def test_session_falls_back_to_any_span_when_root_has_none(self):
        root = _root_span_row(id="S1", trace_session_id=None)
        child = _root_span_row(id="S2", parent_span_id="S1", trace_session_id="SESS1")
        assert self._synthesized_session([root, child]) == "SESS1"

    def test_nil_uuid_root_session_falls_to_child_session(self):
        nil = "00000000-0000-0000-0000-000000000000"
        root = _root_span_row(id="S1", trace_session_id=nil)
        child = _root_span_row(id="S2", parent_span_id="S1", trace_session_id="SESS1")
        assert self._synthesized_session([root, child]) == "SESS1"

    def test_all_nil_uuid_sessions_give_no_session(self):
        nil = "00000000-0000-0000-0000-000000000000"
        root = _root_span_row(id="S1", trace_session_id=nil)
        child = _root_span_row(id="S2", parent_span_id="S1", trace_session_id=nil)
        assert self._synthesized_session([root, child]) is None

    def test_serializer_used_when_pg_trace_present(self):
        """With a PG row, the trace metadata comes from the serializer, not
        synthesis — proving synthesis is the no-row fallback, not the default."""
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row()],
        )
        view = MagicMock()
        view.get_serializer.return_value.data = {"id": "T1", "name": "from-serializer"}
        with ExitStack() as stack:
            _patch_v2_pg(
                stack, project_accessible=True, pg_trace=SimpleNamespace(id="T1")
            )
            result = retrieve_trace_detail_ch(view, MagicMock(), "T1", analytics)

        assert result["trace"]["name"] == "from-serializer"
        view.get_serializer.assert_called_once()


# --------------------------------------------------------------------------- #
# 2a) input/output parsing: JSON parses to objects; plaintext is preserved
# --------------------------------------------------------------------------- #
class TestV2InputOutputParsing:
    """Regression: bare plaintext input/output (e.g. voice transcripts) used to
    be dropped to {} by json.loads; it must be preserved as the raw string."""

    def _span(self, **row_overrides):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row(**row_overrides)],
        )
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        return result

    def test_json_input_output_parsed_to_objects(self):
        result = self._span(input='{"q": "hi"}', output='{"a": "yo"}')
        span = result["observation_spans"][0]["observation_span"]
        assert span["input"] == {"q": "hi"}
        assert span["output"] == {"a": "yo"}

    def test_plaintext_input_output_preserved(self):
        text_in = "What's on my calendar this afternoon?"
        text_out = "You have a 3pm meeting."
        result = self._span(input=text_in, output=text_out)
        span = result["observation_spans"][0]["observation_span"]
        assert span["input"] == text_in  # not {}
        assert span["output"] == text_out
        # synthesized trace envelope inherits the same raw text
        assert result["trace"]["input"] == text_in
        assert result["trace"]["output"] == text_out


# --------------------------------------------------------------------------- #
# 2b) span_attributes = typed maps ∪ attributes_extra
# --------------------------------------------------------------------------- #
class TestV2SpanAttributesMerge:
    """span_attributes = typed maps ∪ attributes_extra. Regression: a non-empty
    attributes_extra used to suppress the maps entirely."""

    def _span_attrs(self, **overrides):
        row = _root_span_row(
            # aliased to `span_attributes` in the SQL — this is attributes_extra
            span_attributes='{"input.value": "hi", "output.value": "yo"}',
            attrs_string={"test_string": "beta", "user.id": "dave"},
            attrs_number={"test_number": 100},
            attrs_bool={"streaming": 1},
        )
        row.update(overrides)
        analytics = _FakeAnalytics(project_rows=[{"project_id": "P1"}], span_rows=[row])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        return result["observation_spans"][0]["observation_span"]["span_attributes"]

    def test_merges_all_four_sources(self):
        attrs = self._span_attrs()
        # attributes_extra overflow
        assert attrs["input.value"] == "hi"
        assert attrs["output.value"] == "yo"
        # typed maps — previously dropped when attributes_extra was non-empty
        assert attrs["test_string"] == "beta"
        assert attrs["user.id"] == "dave"
        assert attrs["test_number"] == 100

    def test_bool_map_coerced_to_bool(self):
        assert self._span_attrs()["streaming"] is True

    def test_attributes_extra_overrides_maps_on_collision(self):
        attrs = self._span_attrs(
            attrs_string={"dupe": "from_map"},
            span_attributes='{"dupe": "from_extra"}',
        )
        assert attrs["dupe"] == "from_extra"


# --------------------------------------------------------------------------- #
# 2c) An llm span with no usage keys has an unknown total, not a measured 0
# --------------------------------------------------------------------------- #
class TestV2UnreportedTokenUsage:
    """The total_tokens column defaults to 0, so an llm span sent without usage
    must read back as None while an explicitly reported 0 stays 0."""

    def _result(self, **overrides):
        row = _root_span_row(
            observation_type="llm",
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            attrs_string={"gen_ai.operation.name": "chat"},
        )
        row.update(overrides)
        analytics = _FakeAnalytics(project_rows=[{"project_id": "P1"}], span_rows=[row])
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            return retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

    def _total(self, **overrides):
        result = self._result(**overrides)
        return result["observation_spans"][0]["observation_span"]["total_tokens"]

    def test_absent_usage_is_unknown(self):
        result = self._result()
        span = result["observation_spans"][0]["observation_span"]
        assert span["total_tokens"] is None
        assert result["summary"]["total_tokens"] == 0

    @pytest.mark.parametrize(
        "attrs_number",
        [
            {"gen_ai.usage.total_tokens": 0.0},
            {"llm.token_count.total": 0.0},
            {"gen_ai.usage.input_tokens": 0.0, "gen_ai.usage.output_tokens": 0.0},
            {"gen_ai.usage.prompt_tokens": 0.0},
        ],
    )
    def test_reported_zero_stays_zero(self, attrs_number):
        assert self._total(attrs_number=attrs_number) == 0

    def test_reported_zero_as_numeric_string_stays_zero(self):
        attrs = {"gen_ai.operation.name": "chat", "gen_ai.usage.total_tokens": " 0 "}
        assert self._total(attrs_string=attrs) == 0

    @pytest.mark.parametrize("value", ["n/a", "nan", ""])
    def test_unparseable_usage_is_unknown(self, value):
        attrs = {"gen_ai.operation.name": "chat", "gen_ai.usage.total_tokens": value}
        assert self._total(attrs_string=attrs) is None

    def test_uppercase_llm_type_is_checked(self):
        assert self._total(observation_type="LLM") is None

    @pytest.mark.parametrize("observation_type", ["chain", "tool", "unknown"])
    def test_non_llm_span_keeps_stored_zero(self, observation_type):
        assert self._total(observation_type=observation_type) == 0

    def test_non_additive_span_keeps_stored_zero(self):
        attrs = {"gen_ai.operation.name": "chat", "fi.usage.contribution": "none"}
        assert self._total(attrs_string=attrs) == 0

    def test_nonzero_total_is_returned(self):
        assert self._total(total_tokens=42) == 42


# --------------------------------------------------------------------------- #
# 3) v1 (PG) <-> v2 (CH) response-envelope parity
# --------------------------------------------------------------------------- #
class TestV1V2EnvelopeParity:
    """Both handlers must return the identical response envelope so the FE can
    consume either path interchangeably as the routing mode flips."""

    _ENVELOPE = {"trace", "observation_spans", "summary", "graph"}

    def _v1_result(self):
        view = MagicMock()
        fake_trace = SimpleNamespace(id="T1", project_id="P1", project_version_id=None)
        view.get_queryset.return_value.filter.return_value.first.return_value = (
            fake_trace
        )
        view.get_serializer.return_value.data = {"id": "T1", "name": "root"}

        span_tree = [
            {
                "observation_span": {
                    "id": "S1",
                    "name": "root",
                    "observation_type": "CHAIN",
                    "latency_ms": 1200,
                    "total_tokens": 15,
                    "status": "OK",
                },
                "children": [],
            }
        ]
        with patch(
            "tracer.views.observation_span.get_observation_spans",
            return_value=span_tree,
        ):
            return TraceDetailHandler(view=view, request=MagicMock(), pk="T1").fetch()

    def _v2_result(self):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row()],
        )
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            return retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

    def test_top_level_keys_match(self):
        v1, v2 = self._v1_result(), self._v2_result()
        assert set(v1) == set(v2) == self._ENVELOPE

    def test_summary_and_graph_shape_match(self):
        v1, v2 = self._v1_result(), self._v2_result()
        assert set(v1["summary"]) == set(v2["summary"])
        assert set(v1["graph"]) == set(v2["graph"]) == {"nodes", "edges"}

    # ----- value parity over a richer trace ----------------------------------
    # One logical multi-span trace (two roots, a parent->child edge, a span with
    # cost=None, a root with latency_ms=None, and one ERROR span) fed through BOTH
    # handlers. Both call the same `compute_trace_summary_and_graph`, so the
    # summary VALUES — not just the keys — must be identical; this is the drift
    # the duplicated compute used to risk.
    def _v1_rich(self):
        view = MagicMock()
        fake_trace = SimpleNamespace(id="T1", project_id="P1", project_version_id=None)
        view.get_queryset.return_value.filter.return_value.first.return_value = (
            fake_trace
        )
        view.get_serializer.return_value.data = {"id": "T1", "name": "root"}

        def _obs(sid, otype, tt, pt, ct, cost, status, latency):
            return {
                "id": sid,
                "name": sid.lower(),
                "observation_type": otype,
                "total_tokens": tt,
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "cost": cost,
                "status": status,
                "latency_ms": latency,
            }

        span_tree = [
            {
                "observation_span": _obs("R1", "LLM", 10, 6, 4, 0.005, "OK", 1000),
                "children": [
                    {
                        "observation_span": _obs(
                            "C1", "TOOL", 5, 2, 3, None, "ERROR", 250
                        ),
                        "children": [],
                    }
                ],
            },
            {
                "observation_span": _obs("R2", "CHAIN", 0, 0, 0, 0, "OK", None),
                "children": [],
            },
        ]
        with patch(
            "tracer.views.observation_span.get_observation_spans",
            return_value=span_tree,
        ):
            return TraceDetailHandler(view=view, request=MagicMock(), pk="T1").fetch()

    def _v2_rich(self):
        rows = [
            _root_span_row(
                id="R1",
                parent_span_id=None,
                observation_type="LLM",
                total_tokens=10,
                prompt_tokens=6,
                completion_tokens=4,
                cost=0.005,
                status="OK",
                latency_ms=1000,
            ),
            _root_span_row(
                id="C1",
                parent_span_id="R1",
                observation_type="TOOL",
                total_tokens=5,
                prompt_tokens=2,
                completion_tokens=3,
                cost=None,
                status="ERROR",
                latency_ms=250,
            ),
            _root_span_row(
                id="R2",
                parent_span_id=None,
                observation_type="CHAIN",
                total_tokens=0,
                prompt_tokens=0,
                completion_tokens=0,
                cost=0,
                status="OK",
                latency_ms=None,
            ),
        ]
        analytics = _FakeAnalytics(project_rows=[{"project_id": "P1"}], span_rows=rows)
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            return retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

    def test_summary_values_match_for_rich_trace(self):
        v1, v2 = self._v1_rich(), self._v2_rich()
        assert v1["summary"] == v2["summary"]
        # spot-check the values the FE renders + the edge cases
        assert v1["summary"]["total_spans"] == 3
        assert v1["summary"]["total_tokens"] == 15
        assert v1["summary"]["total_cost"] == 0.005  # cost=None counts as 0
        assert v1["summary"]["total_duration_ms"] == 1000  # latency=None -> 0
        assert v1["summary"]["error_count"] == 1

    def test_graph_values_match_for_rich_trace(self):
        v1, v2 = self._v1_rich(), self._v2_rich()
        assert (
            {n["id"] for n in v1["graph"]["nodes"]}
            == {n["id"] for n in v2["graph"]["nodes"]}
            == {"R1", "C1", "R2"}
        )
        v1_edges = {(e["from"], e["to"]) for e in v1["graph"]["edges"]}
        v2_edges = {(e["from"], e["to"]) for e in v2["graph"]["edges"]}
        assert v1_edges == v2_edges == {("R1", "C1")}


# --------------------------------------------------------------------------- #
# 4) Eval score mapping
# --------------------------------------------------------------------------- #
class TestV2EvalScoreRendering:
    """Nullable output_float/output_bool -> numeric score; a real 0.0 (0%) float
    score must survive (`is not None`, not truthiness)."""

    @staticmethod
    def _eval_row(**overrides):
        row = {
            "span_id": "S1",
            "eval_config_id": "C1",
            "output_float": None,
            "output_bool": None,
            "output_str": None,
            "eval_explanation": "",
        }
        row.update(overrides)
        return row

    def _scores_for(self, eval_row):
        return self._span_for([eval_row])["eval_scores"]

    def _span_for(self, eval_rows):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row()],
            eval_rows=eval_rows,
        )
        config = SimpleNamespace(id="C1", name="quality", eval_template=None)
        with ExitStack() as stack:
            _patch_v2_pg(
                stack,
                project_accessible=True,
                pg_trace=None,
                eval_configs=[config],
            )
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        return result["observation_spans"][0]

    def test_rerun_eval_lists_once_with_the_result_the_rollup_shows(self):
        span = self._span_for(
            [
                self._eval_row(
                    log_id="L1",
                    created_at="2026-10-03T10:00:00Z",
                    status="completed",
                    output_float=0.1,
                    eval_explanation="older task",
                ),
                self._eval_row(
                    log_id="L2",
                    created_at="2026-10-03T11:00:00Z",
                    status="completed",
                    output_float=0.9,
                    eval_explanation="newer task",
                ),
            ]
        )
        assert len(span["eval_scores"]) == 1
        assert span["eval_scores"][0]["score"] == 90.0
        assert span["eval_scores"][0]["explanation"] == "newer task"
        rollup_spans = span["eval_rollup"]["evals"][0]["spans"]
        assert [row["explanation"] for row in rollup_spans] == ["newer task"]

    def test_older_error_wins_over_newer_pending_as_in_the_rollup(self):
        span = self._span_for(
            [
                self._eval_row(
                    log_id="L1",
                    created_at="2026-10-03T10:00:00Z",
                    status="errored",
                    error=True,
                    eval_explanation="boom",
                ),
                self._eval_row(
                    log_id="L2",
                    created_at="2026-10-03T11:00:00Z",
                    status="pending",
                ),
            ]
        )
        assert len(span["eval_scores"]) == 1
        assert span["eval_scores"][0]["error"] is True
        rollup_spans = span["eval_rollup"]["evals"][0]["spans"]
        assert [row["error"] for row in rollup_spans] == [True]

    @pytest.mark.parametrize("newer_first", [False, True])
    def test_older_skipped_wins_over_newer_pending_as_in_the_rollup(self, newer_first):
        rows = [
            self._eval_row(
                log_id="L1",
                created_at="2026-10-03T10:00:00Z",
                status="skipped",
                eval_explanation="older skip",
            ),
            self._eval_row(
                log_id="L2",
                created_at="2026-10-03T11:00:00Z",
                status="pending",
                eval_explanation="newer pending",
            ),
        ]
        span = self._span_for(rows[::-1] if newer_first else rows)
        assert [
            (score["status"], score["explanation"]) for score in span["eval_scores"]
        ] == [("skipped", "older skip")]
        rollup_spans = span["eval_rollup"]["evals"][0]["spans"]
        assert [(row["status"], row["explanation"]) for row in rollup_spans] == [
            ("skipped", "older skip")
        ]

    def test_span_and_trace_target_rows_of_one_config_stay_separate(self):
        span = self._span_for(
            [
                self._eval_row(log_id="L1", target_type="span", output_float=0.2),
                self._eval_row(log_id="L2", target_type="trace", output_float=0.8),
            ]
        )
        assert sorted(
            (score["target_type"], score["score"]) for score in span["eval_scores"]
        ) == [("span", 20.0), ("trace", 80.0)]

    def test_zero_float_score_is_kept(self):
        # regression: truthiness check previously dropped this to None
        scores = self._scores_for(self._eval_row(output_float=0.0))
        assert len(scores) == 1 and scores[0]["score"] == 0.0

    def test_nonzero_float_score(self):
        assert self._scores_for(self._eval_row(output_float=0.75))[0]["score"] == 75.0

    def test_bool_false_score(self):
        assert self._scores_for(self._eval_row(output_bool=False))[0]["score"] == 0

    def test_no_score_when_both_null(self):
        assert self._scores_for(self._eval_row())[0]["score"] is None

    def test_project_scopes_configs_and_omits_foreign_collision(self):
        own_config = SimpleNamespace(
            id="C1",
            name="own-quality",
            eval_template=None,
        )
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row(custom_eval_config_id="C2")],
            eval_rows=[
                self._eval_row(eval_config_id="C1", output_float=0.8),
                self._eval_row(eval_config_id="C2", output_float=0.1),
            ],
        )
        with ExitStack() as stack:
            config_mgr = _patch_v2_pg(
                stack,
                project_accessible=True,
                pg_trace=None,
                eval_configs=[own_config],
            )
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        span = result["observation_spans"][0]
        assert [score["eval_config_id"] for score in span["eval_scores"]] == ["C1"]
        assert span["observation_span"]["custom_eval_config"] is None
        config_mgr.filter.assert_called_once_with(
            NOT_A_RESCORE_COPY, project_id="P1", deleted=False
        )
        eval_query, eval_call = next(
            (query, params)
            for query, params in analytics.query_calls
            if "latest_trace_evals" in query
        )
        assert eval_call["detail_eval_config_ids"] == ("C1",)
        assert "toString(custom_eval_config_id)" in eval_query.split("GROUP BY id")[0]

    def test_no_project_configs_skips_eval_query_and_returns_empty(self):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row(custom_eval_config_id="C2")],
            eval_rows=[self._eval_row(eval_config_id="C2", output_float=0.1)],
        )
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

        span = result["observation_spans"][0]
        assert span["eval_scores"] == []
        assert span["observation_span"]["custom_eval_config"] is None
        assert not any("latest_trace_evals" in query for query in analytics.queries)

    def _scores_for_type(self, output_type, eval_row, config=None):
        """Config resolves to an eval of ``output_type`` (via derive_output_type).
        Pass ``config`` (e.g. {"output": "Pass/Fail"}) with output_type=None to
        exercise the config["output"] fallback when output_type_normalized is unset."""
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row()],
            eval_rows=[eval_row],
        )
        cfg = SimpleNamespace(
            id="C1",
            name="e",
            eval_template=SimpleNamespace(
                output_type_normalized=output_type,
                name="e",
                template_type="single",
                config=config or {},
            ),
        )
        with ExitStack() as stack:
            _patch_v2_pg(
                stack,
                project_accessible=True,
                pg_trace=None,
                eval_configs=[cfg],
            )
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        return result["observation_spans"][0]["eval_scores"]

    def test_pass_fail_pass_with_coerced_zero_float(self):
        # Verdict in output_bool, output_float coerced to 0 → 100 (Pass), not 0.
        row = self._eval_row(eval_config_id="C1", output_bool=True, output_float=0.0)
        assert self._scores_for_type("pass_fail", row)[0]["score"] == 100

    def test_pass_fail_fail_with_coerced_zero_float(self):
        row = self._eval_row(eval_config_id="C1", output_bool=False, output_float=0.0)
        assert self._scores_for_type("pass_fail", row)[0]["score"] == 0

    def test_percentage_uses_float_not_coerced_bool(self):
        # percentage → output_float; the coerced output_bool must be ignored.
        row = self._eval_row(eval_config_id="C1", output_float=0.6, output_bool=True)
        assert self._scores_for_type("percentage", row)[0]["score"] == 60.0

    def test_choices_single_surfaces_label_not_zero(self):
        # Choices: value in output_str_list; float/bool coerced to 0. Must show
        # the option as score_label with score None (not 0% / a fake Fail).
        row = self._eval_row(
            output_str_list='["neutral"]', output_bool=False, output_float=0.0
        )
        e = self._scores_for(row)[0]
        assert e["score"] is None
        assert e["score_items"] == ["neutral"]
        assert e["score_label"] == "neutral"

    def test_choices_multiselect_lists_each_option(self):
        row = self._eval_row(
            output_str_list='["neutral","formal"]', output_bool=False, output_float=0.0
        )
        e = self._scores_for(row)[0]
        assert e["score"] is None
        assert e["score_items"] == ["neutral", "formal"]
        assert e["score_label"] == "neutral, formal"

    def test_pass_fail_with_real_float_uses_bool_not_float(self):
        # Deterministic evaluator writes a bool verdict AND a float; Pass/Fail
        # must score from the bool (100), not the float (85).
        row = self._eval_row(eval_config_id="C1", output_bool=True, output_float=0.85)
        assert self._scores_for_type("pass_fail", row)[0]["score"] == 100

    def test_pass_fail_routed_via_config_output_when_normalized_null(self):
        # output_type_normalized unset → derive_output_type falls back to
        # config["output"], so a passing Pass/Fail still scores 100, not 0.
        row = self._eval_row(eval_config_id="C1", output_bool=True, output_float=0.0)
        e = self._scores_for_type(None, row, config={"output": "Pass/Fail"})[0]
        assert e["score"] == 100

    def test_errored_row_nulls_all_derived_fields(self):
        row = self._eval_row(
            output_str_list='["neutral"]', output_bool=True, error=True
        )
        e = self._scores_for(row)[0]
        assert e["score"] is None
        assert e["score_items"] is None
        assert e["score_label"] is None
        assert e["result"] is None

    def test_skipped_row_nulls_all_derived_fields(self):
        row = self._eval_row(
            output_str_list='["neutral"]', output_bool=True, status="skipped"
        )
        e = self._scores_for(row)[0]
        assert e["score"] is None
        assert e["score_items"] is None
        assert e["result"] is None


# --------------------------------------------------------------------------- #
# 5) Enrichment fault logging (loud on genuine faults, silent on dropped table)
# --------------------------------------------------------------------------- #
class TestV2EnrichmentFaultLogging:
    """Only the documented dropped-table transition may synthesize metadata."""

    def _run_with_trace_objects(self, trace_objects, logger_mock=None):
        import tracer.services.clickhouse.v2.query_builders.trace_detail as td

        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row()],
        )
        logger_mock = logger_mock or MagicMock()
        with ExitStack() as stack:
            _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
            stack.enter_context(patch.object(Trace, "objects", trace_objects))
            stack.enter_context(patch.object(td, "logger", logger_mock))
            result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)
        return result, logger_mock

    def test_genuine_fault_is_logged_and_propagates(self):
        objs = MagicMock()
        objs.filter.side_effect = RuntimeError("boom")
        logger_mock = MagicMock()
        with pytest.raises(RuntimeError, match="boom"):
            self._run_with_trace_objects(objs, logger_mock)
        assert logger_mock.exception.called

    def test_eval_config_lookup_fault_propagates(self):
        analytics = _FakeAnalytics(
            project_rows=[{"project_id": "P1"}],
            span_rows=[_root_span_row()],
        )
        with ExitStack() as stack:
            _patch_v2_pg(
                stack,
                project_accessible=True,
                pg_trace=None,
                eval_config_error=RuntimeError("eval config lookup failed"),
            )
            with pytest.raises(RuntimeError, match="eval config lookup failed"):
                retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

    def test_dropped_table_is_silent(self):
        from django.db.utils import ProgrammingError

        objs = MagicMock()
        objs.filter.side_effect = ProgrammingError("relation does not exist")
        result, logger_mock = self._run_with_trace_objects(objs)
        assert result["trace"]["id"] == "T1"
        assert not logger_mock.exception.called
