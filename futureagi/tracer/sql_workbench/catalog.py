"""Versioned SQL catalog. Physical names and scope predicates are server-owned."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

CATALOG_VERSION = 1
EVAL_CANDIDATES_CTE = "__sql_eval_candidates"
SOURCE_CTES = frozenset({EVAL_CANDIDATES_CTE})
IDENTITY_SEMANTICS = "Raw storage identifiers: merged session/user identities are not consolidated. Joins and distinct counts may differ from Observe after an identity merge."


class CatalogUnavailable(Exception):
    pass


MAX_WINDOW = timedelta(days=31)
MAX_CONFIGS = 1000
EVAL_CONFIG_LIMIT_MESSAGE = (
    "eval_results supports projects with at most 1,000 evaluation configurations, "
    "including deleted ones. This project has more, so eval_results is "
    "unavailable here rather than returning a partial result."
)


class EvalConfigLimitExceeded(ValueError):
    """A documented, user-visible limit; never a silently partial dataset."""


@dataclass(frozen=True)
class Scope:
    organization_id: UUID
    workspace_id: UUID
    project_id: UUID
    start: datetime
    end: datetime
    eval_config_ids: tuple[UUID, ...] = ()
    # ``tracer_eval_logger_v2`` is the TrajectDB custom table that carries
    # evaluation ownership and provenance.  ``scores`` remains the native
    # annotation table and is never used as an eval-log substitute.
    eval_table: str = "tracer_eval_logger_v2"
    database: str = "default"
    derived_metrics_enabled: bool = False
    # Project-owned configurations that were later soft-deleted. Their results
    # stay in eval_results (flagged config_deleted = 1); never dropped silently.
    deleted_eval_config_ids: tuple[UUID, ...] = ()

    def __post_init__(self):
        for value in (self.organization_id, self.workspace_id, self.project_id):
            if not isinstance(value, UUID) or value.int == 0:
                raise ValueError(
                    "A non-null organization, workspace and project are required."
                )
        if not self.start.tzinfo or not self.end.tzinfo:
            raise ValueError("Use timezone-aware timestamps.")
        if not timedelta(0) < self.end - self.start <= MAX_WINDOW:
            raise ValueError("Select a time window of at most 31 days.")
        if len(self.eval_config_ids) > MAX_CONFIGS:
            raise EvalConfigLimitExceeded(EVAL_CONFIG_LIMIT_MESSAGE)
        if any(
            not isinstance(value, UUID) or value.int == 0
            for value in self.eval_config_ids
        ) or not set(self.deleted_eval_config_ids) <= set(self.eval_config_ids):
            raise ValueError("Invalid evaluation configuration scope.")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", self.database):
            raise ValueError("Invalid SQL source database.")
        if self.eval_table != "tracer_eval_logger_v2":
            raise ValueError("Unsupported evaluation store.")


# The wire catalog is also the editor's completion source. Never expose physical
# tables, credentials, dictionary names, or dynamically discovered system metadata.
COLUMNS = {
    "spans": {
        "id": "String",
        "span_id": "String",
        "trace_id": "String",
        "session_id": "Nullable(UUID)",
        "raw_session_id": "Nullable(UUID)",
        "user_id": "Nullable(UUID)",
        "raw_user_id": "Nullable(UUID)",
        "name": "String",
        "start_time": "DateTime64",
        "end_time": "Nullable(DateTime64)",
        "latency_ms": "Int32",
        "status": "String",
        "model": "String",
        "provider": "String",
        "total_tokens": "Int32",
        "input_tokens": "Int32",
        "output_tokens": "Int32",
        "cost": "Float64",
        "cost_usd": "Float64",
        "duration_ms": "Int32",
        "kind": "String",
        "input_text": "Nullable(String)",
        "output_text": "Nullable(String)",
        "tags": "Array(String)",
        "attrs_string": "Map(String, String)",
        "attrs_number": "Map(String, Float64)",
    },
    "traces": {
        "id": "UUID",
        "session_id": "Nullable(UUID)",
        "raw_session_id": "Nullable(UUID)",
        "name": "Nullable(String)",
        "external_id": "Nullable(String)",
        "created_at": "DateTime64",
        "metadata": "String",
        "span_count": "UInt64",
        "duration_ms": "Float64",
        "input_tokens": "UInt64",
        "output_tokens": "UInt64",
        "total_tokens": "UInt64",
        "cost_usd": "Float64",
    },
    "sessions": {
        "id": "UUID",
        "raw_id": "UUID",
        "external_id": "String",
        "first_seen": "DateTime64",
        "locale": "String",
    },
    "users": {
        "id": "UUID",
        "raw_id": "UUID",
        "external_id": "String",
        "user_id_type": "Nullable(String)",
        "first_seen": "DateTime64",
        "metadata": "String",
    },
    "eval_results": {
        "id": "UUID",
        "trace_id": "Nullable(UUID)",
        "span_id": "Nullable(String)",
        "session_id": "Nullable(UUID)",
        "raw_session_id": "Nullable(UUID)",
        "config_id": "UUID",
        "target_type": "String",
        "score": "Nullable(Float64)",
        "passed": "Nullable(UInt8)",
        "label": "Nullable(String)",
        "error": "UInt8",
        "created_at": "DateTime64",
        "run_id": "Nullable(String)",
        "eval_task_id": "Nullable(String)",
        "policy_version": "Nullable(String)",
        "cohort_id": "Nullable(String)",
        "cohort_frozen_at": "Nullable(DateTime64)",
        "membership_mode": "Nullable(String)",
        "sampling_unit": "Nullable(String)",
        "sampling_unit_id": "Nullable(String)",
        "stratum": "Nullable(String)",
        "inclusion_probability": "Nullable(Float64)",
        "sampling_window_start": "Nullable(DateTime64)",
        "sampling_window_end": "Nullable(DateTime64)",
        "population_size": "Nullable(UInt64)",
        "config_deleted": "UInt8",
    },
    "annotations": {
        "id": "UUID",
        "trace_id": "Nullable(UUID)",
        "span_id": "Nullable(String)",
        "session_id": "Nullable(UUID)",
        "raw_session_id": "Nullable(UUID)",
        "label_id": "UUID",
        "value": "String",
        "notes": "Nullable(String)",
        "created_at": "DateTime64",
        "score_source": "String",
    },
}

COLUMNS["derived_metrics"] = {
    "org_id": "UUID",
    "workspace_id": "UUID",
    "project_id": "UUID",
    "metric_id": "UUID",
    "metric_version": "UInt32",
    "run_id": "UUID",
    "result_id": "UUID",
    "rollup": "String",
    "group_key": "String",
    "value": "Nullable(Float64)",
    "numerator": "Nullable(Float64)",
    "denominator": "Nullable(Float64)",
    "status": "String",
    "unit_count": "UInt64",
    "valid_count": "UInt64",
    "missing_count": "UInt64",
    "invalid_probability_count": "UInt64",
    "window_start": "DateTime64",
    "window_end": "DateTime64",
    "as_of": "DateTime64",
    "source_run_id": "String",
    "definition_hash": "String",
    "sampling_scope": "String",
    "std_error": "Nullable(Float64)",
    "ci_low": "Nullable(Float64)",
    "ci_high": "Nullable(Float64)",
    "effective_n": "Nullable(Float64)",
    "ci_df": "Nullable(UInt64)",
    "ci_method": "String",
    "ci_status": "String",
    "ci_reason": "String",
    "ci_interval": "String",
}

DESCRIPTIONS = {
    "spans": "One live span in the selected start-time window; no prompt or output payloads.",
    "traces": "One live trace created in the selected window.",
    "sessions": "Sessions first seen in the window; locale is the latest present span locale in that window.",
    "users": "Users first seen in the window (not active-user counts).",
    "eval_results": "Live scores created in the window with project-owned config and target; run_id is null until real execution provenance exists; eval_task_id is the task key. Sampling metadata is nullable for legacy results. Results of configurations deleted later are kept with config_deleted = 1 (Observe hides them); projects with more than 1,000 configurations cannot use this dataset. Target ownership may scan retained history, including old targets of recent backfills: shortening the eval window may not avoid the fixed 10M-row read ceiling. Over-budget queries fail; no partial aggregates are returned.",
    "derived_metrics": "Committed derived-metric attempts; windows fully contained in the selected window. std_error and the 95% interval ci_low..ci_high are set only when ci_status = 'ok'; otherwise ci_reason says why no interval exists. Requires the derived metrics schema and reader grants.",
    "annotations": "Unified scores with explicit organization, workspace and tracer-project ownership; legacy null ownership is excluded.",
}


# Datasets whose table no part of the application writes. Eval results and
# annotations reach TrajectDB only in the PostgreSQL mirror
# (``pg_tracer_eval_logger``, ``pg_model_hub_score``). Those tables have no
# ``project_id`` column, so a project token reads no row of them. Take a name out
# once its rows are written with their project: the sources above are tested.
NOT_FILLED = {
    "eval_results": "Evaluation results are not available in SQL Workbench yet.",
    "annotations": "Annotations are not available in SQL Workbench yet.",
}


def catalog(
    derived_metrics_available=False,
    unavailable_reason="Derived metrics schema is not enabled.",
    eval_results_unavailable_reason="",
):
    reasons = dict(NOT_FILLED)
    if eval_results_unavailable_reason:
        reasons["eval_results"] = eval_results_unavailable_reason
    if not derived_metrics_available:
        reasons["derived_metrics"] = unavailable_reason
    return [
        {
            "name": name,
            "description": DESCRIPTIONS[name],
            "available": not reasons.get(name),
            "unavailable_reason": reasons.get(name, ""),
            "columns": [
                {"name": column, "type": kind} for column, kind in columns.items()
            ],
        }
        for name, columns in COLUMNS.items()
    ]


def ownership_predicates(scope: Scope) -> dict[str, str]:
    """Intrinsic ownership only, never event-time filters or recursive policies.

    Eval rows carry a globally unique configuration FK, not a tenant key. Their
    DB policy restricts that project-owned config set; the published view also
    checks typed target ownership through bounded candidate lookups.
    """
    # TrajectDB's built-in and migrated tables store tenant ids as String.
    # Keep the literals String-typed so comparisons remain valid before and
    # after the optional custom-table schema is applied.
    project = f"'{scope.project_id}'"
    org = f"'{scope.organization_id}'"
    workspace = f"'{scope.workspace_id}'"
    configs = ", ".join(f"'{value}'" for value in scope.eval_config_ids)
    config_scope = f"custom_eval_config_id IN ({configs})" if configs else "0"
    live_eval = "is_deleted = 0"
    return {
        "spans": f"project_id = {project} AND org_id = {org}",
        "traces": f"project_id = {project}",
        "curated_trace_sessions": f"project_id = {project}",
        "curated_end_users": f"project_id = {project} AND org_id = {org}",
        scope.eval_table: f"{live_eval} AND {config_scope}",
        "scores": f"project_id = {project} AND org_id = {org}",
        "pg_model_hub_score": f"project_id = {project} AND org_id = {org}",
    }


# Every relation the provisioned service principal may be granted: the six
# sources and the optional derived-metrics view with its two tables.
DERIVED_METRIC_RELATIONS = (
    "derived_metrics",
    "derived_metric_results",
    "derived_metric_commits",
)


# Per physical relation: (catalog dataset it is reported as, the ownership
# columns a scope pins, the column that identifies one project). An index
# estimate counts whole granules. When the sort key starts with ownership
# columns down to the project column, the granules it selects are this
# project's own, plus at most two boundary granules per part whose key range
# brackets this project (whatever that part's row count); otherwise the
# granules hold other projects' rows and the numbers are withheld.
ESTIMATE_SOURCES = {
    "spans": ("spans", ("project_id", "org_id"), "project_id"),
    "traces": ("traces", ("project_id",), "project_id"),
    "curated_trace_sessions": ("sessions", ("project_id",), "project_id"),
    "curated_end_users": ("users", ("project_id", "org_id"), "project_id"),
    "tracer_eval_logger_v2": (
        "eval_results",
        ("custom_eval_config_id",),
        "custom_eval_config_id",
    ),
    "scores": ("annotations", ("project_id", "org_id"), "project_id"),
    "pg_model_hub_score": (
        "annotations",
        ("organization_id", "workspace_id", "tracer_project_id"),
        "tracer_project_id",
    ),
    **dict.fromkeys(
        DERIVED_METRIC_RELATIONS,
        ("derived_metrics", ("org_id", "workspace_id", "project_id"), "project_id"),
    ),
}


def sources(scope: Scope, *, session_locale: bool = True) -> dict[str, str]:
    """Only canonical UUIDs and datetimes enter these server-authored templates.

    Every relation here, also an inner one, gives its ``project_id``: TrajectDB
    1.14.2 applies a tenant token's row filter to each derived relation and hides
    the rows of one without that column. The compiler keeps it from the user.
    """
    project = f"'{scope.project_id}'"
    org = f"'{scope.organization_id}'"
    workspace = f"'{scope.workspace_id}'"
    start = scope.start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    end = scope.end.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")

    def window(column):
        return (
            f"{column} >= toDateTime64('{start}', 6, 'UTC') AND "
            f"{column} < toDateTime64('{end}', 6, 'UTC')"
        )

    ownership = ownership_predicates(scope)
    span_scope = f"{ownership['spans']} AND is_deleted = 0 AND {window('start_time')}"
    session_scope = f"{ownership['curated_trace_sessions']} AND is_deleted = 0 AND {window('first_seen')}"
    # Materialize no unbounded project-wide id set. Candidate ids come only from
    # live, config-owned evals CREATED in the selected window. Historical target
    # lookup has ownership + candidate predicates, NOT the eval's time predicate.
    # The migrated eval table has a deliberately small, stable shape.  Typed
    # score projections are materialized below as NULLs when the source did not
    # carry a value, which preserves the virtual catalog contract.
    candidate_columns = "id, trace_id, observation_span_id, trace_session_id, custom_eval_config_id, target_type, status, created_at, output_metadata, project_id"
    eligible_evals = f"SELECT {candidate_columns} FROM {scope.eval_table} WHERE {ownership[scope.eval_table]} AND {window('created_at')}"
    span_candidates = f"SELECT observation_span_id FROM {EVAL_CANDIDATES_CTE} WHERE target_type = 'span' AND observation_span_id IS NOT NULL"
    span_trace_candidates = f"SELECT toString(trace_id) FROM {EVAL_CANDIDATES_CTE} WHERE target_type = 'span' AND trace_id IS NOT NULL"
    trace_candidates = f"SELECT trace_id FROM {EVAL_CANDIDATES_CTE} WHERE target_type = 'trace' AND trace_id IS NOT NULL"
    session_candidates = f"SELECT trace_session_id FROM {EVAL_CANDIDATES_CTE} WHERE target_type = 'session' AND trace_session_id IS NOT NULL"
    targets = (
        f"((target_type = 'span' AND trace_id IS NOT NULL AND tuple(observation_span_id, toString(trace_id)) IN (SELECT id, trace_id FROM spans WHERE {ownership['spans']} AND id IN ({span_candidates}) AND trace_id IN ({span_trace_candidates}))) "
        f"OR (target_type = 'trace' AND trace_id IN (SELECT trace_id FROM spans WHERE {ownership['spans']} AND trace_id IN ({trace_candidates}))) "
        f"OR (target_type = 'session' AND trace_session_id IN (SELECT trace_session_id FROM curated_trace_sessions WHERE {ownership['curated_trace_sessions']} AND trace_session_id IN ({session_candidates}))))"
    )

    def sampling(key, data_type="String"):
        return f"JSONExtract(output_metadata, '_task_selection', 'sampling', '{key}', 'Nullable({data_type})')"

    probability = sampling("inclusion_probability", "Float64")
    population = sampling("population_size", "Int64")
    sampling_projection = ", ".join(
        [
            f"{sampling('policy_version')} AS policy_version",
            f"{sampling('cohort_id')} AS cohort_id",
            "parseDateTime64BestEffortOrNull(JSONExtractString(output_metadata, '_task_selection', 'sampling', 'cohort_frozen_at'), 6, 'UTC') AS cohort_frozen_at",
            f"{sampling('membership_mode')} AS membership_mode",
            f"{sampling('sampling_unit')} AS sampling_unit",
            f"{sampling('sampling_unit_id')} AS sampling_unit_id",
            f"{sampling('stratum')} AS stratum",
            f"if({probability} > 0 AND {probability} <= 1 AND isFinite({probability}), {probability}, NULL) AS inclusion_probability",
            "parseDateTime64BestEffortOrNull(JSONExtractString(output_metadata, '_task_selection', 'sampling', 'window', 'start'), 6, 'UTC') AS sampling_window_start",
            "parseDateTime64BestEffortOrNull(JSONExtractString(output_metadata, '_task_selection', 'sampling', 'window', 'end'), 6, 'UTC') AS sampling_window_end",
            f"if({population} >= 0, toUInt64({population}), NULL) AS population_size",
            (
            "toUInt8(custom_eval_config_id IN ({}))".format(
                    ", ".join(
                        f"'{value}'" for value in scope.deleted_eval_config_ids
                    )
                )
                if scope.deleted_eval_config_ids
                else "toUInt8(0)"
            )
            + " AS config_deleted",
        ]
    )
    result = {
        "spans": f"SELECT span_id AS id, span_id, trace_id, session_id, session_id AS raw_session_id, user_id, user_id AS raw_user_id, name, start_time, end_time, duration_ms AS latency_ms, duration_ms, status, kind, model, provider, total_tokens, input_tokens, output_tokens, cost_usd AS cost, cost_usd, ifNull(attributes['input'], '') AS input_text, ifNull(attributes['output'], '') AS output_text, tags, attributes AS attrs_string, map() AS attrs_number, project_id FROM spans WHERE {span_scope}",
        # TrajectDB's traces rollup has no project_id or event timestamp. Build
        # the virtual trace dataset from tenant-scoped spans instead so OIDC
        # RLS and the selected time window apply before aggregation.
        "traces": f"SELECT trace_id AS id, any(conversation_id) AS session_id, any(conversation_id) AS raw_session_id, any(agent_name) AS name, '' AS external_id, min(start_time) AS created_at, '' AS metadata, count() AS span_count, dateDiff('millisecond', min(start_time), max(end_time)) AS duration_ms, sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens, sum(total_tokens) AS total_tokens, sum(cost_usd) AS cost_usd, project_id FROM spans WHERE {span_scope} GROUP BY trace_id, project_id",
        "sessions": f"SELECT s.trace_session_id AS id, s.trace_session_id AS raw_id, s.external_session_id AS external_id, s.first_seen, coalesce(l.locale, '') AS locale, s.project_id AS project_id FROM (SELECT trace_session_id, external_session_id, first_seen, project_id FROM curated_trace_sessions WHERE {session_scope}) AS s LEFT JOIN (SELECT session_id AS trace_session_id, argMaxIf(attributes['locale'], tuple(start_time, span_id), mapContains(attributes, 'locale')) AS locale, project_id FROM spans WHERE {span_scope} AND session_id != '' GROUP BY session_id, project_id) AS l ON s.trace_session_id = l.trace_session_id",
        "users": f"SELECT end_user_id AS id, end_user_id AS raw_id, user_id AS external_id, user_id_type, first_seen, metadata, project_id FROM curated_end_users WHERE project_id = {project} AND org_id = {org} AND is_deleted = 0 AND {window('first_seen')}",
        "eval_results": f"WITH {EVAL_CANDIDATES_CTE} AS ({eligible_evals}) SELECT id, trace_id, observation_span_id AS span_id, trace_session_id AS session_id, trace_session_id AS raw_session_id, custom_eval_config_id AS config_id, target_type, CAST(NULL AS Nullable(Float64)) AS score, CAST(NULL AS Nullable(UInt8)) AS passed, CAST(NULL AS Nullable(String)) AS label, toUInt8(status = 'error') AS error, created_at, CAST(NULL AS Nullable(String)) AS run_id, CAST('' AS String) AS eval_task_id, {sampling_projection}, project_id FROM {EVAL_CANDIDATES_CTE} WHERE {targets}",
        "annotations": f"SELECT score_id AS id, trace_id, span_id, CAST(NULL AS Nullable(String)) AS session_id, CAST(NULL AS Nullable(String)) AS raw_session_id, CAST(NULL AS String) AS label_id, coalesce(value_cat, toString(value_num), toString(value_bool)) AS value, rationale AS notes, toDateTime64(created_ns / 1000000000, 6, 'UTC') AS created_at, source AS score_source, project_id FROM scores WHERE project_id = {project} AND org_id = {org} AND created_ns >= {int(scope.start.timestamp() * 1_000_000_000)} AND created_ns < {int(scope.end.timestamp() * 1_000_000_000)}",
    }

    if not session_locale:
        result["sessions"] = (
            f"SELECT trace_session_id AS id, trace_session_id AS raw_id, external_session_id AS external_id, first_seen, project_id FROM curated_trace_sessions WHERE {session_scope}"
        )

    if scope.derived_metrics_enabled:
        columns = ", ".join(COLUMNS["derived_metrics"])
        result["derived_metrics"] = (
            f"SELECT {columns} FROM derived_metrics WHERE org_id = {org} AND workspace_id = {workspace} AND project_id = {project} AND window_start >= toDateTime64('{start}', 6, 'UTC') AND window_end <= toDateTime64('{end}', 6, 'UTC')"
        )
    return result
