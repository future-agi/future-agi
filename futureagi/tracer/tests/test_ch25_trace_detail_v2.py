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
from datetime import UTC, datetime
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import Q

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.trajectdb.trace_detail_reads import (
    TraceDetailNotFound,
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
    """Return explicit per-query rows so the span-anchor phases stay visible."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.query_calls = []

    def execute_ch_query(self, query, params=None, timeout_ms=None, **kwargs):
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
            "tracer.services.trajectdb.trace_detail_reads.eval_logger_source",
            lambda *args, **kwargs: ("tracer_eval_logger_v2", "is_deleted = 0"),
        )
    )
    return config_mgr


# --------------------------------------------------------------------------- #
# 1) Trace-detail dispatch uses the direct-write CH25 client
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 2) ClickHouse tenant gate
# --------------------------------------------------------------------------- #
class TestV2TenantGate:
    """The v2 handler denies cross-tenant / unknown traces by raising
    ``Trace.DoesNotExist`` (fail-closed) — before reading any span data."""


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
        assert "LIMIT 1001" in analytics.queries[0]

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


# --------------------------------------------------------------------------- #
# 2a) input/output parsing: JSON parses to objects; plaintext is preserved
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 2b) span_attributes = typed maps ∪ attributes_extra
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 2c) An llm span with no usage keys has an unknown total, not a measured 0
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 3) v1 (PG) <-> v2 (CH) response-envelope parity
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 4) Eval score mapping
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 5) Enrichment fault logging (loud on genuine faults, silent on dropped table)
# --------------------------------------------------------------------------- #
