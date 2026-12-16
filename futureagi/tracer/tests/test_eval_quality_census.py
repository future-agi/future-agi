"""ADD110 class fix: one eval-quality projection and a census that keeps it.

Spans tagged ``fi.trial.after_deadline`` are not assessed. Every module under
tracer/ and model_hub/ that reads raw eval rows must go through
``tracer.services.eval_quality`` (which applies that rule once), directly or
through a ROUTED_HELPERS name whose own definition is checked to use it, or be
listed in ALLOWLIST with a one-line reason (it does not compute quality).
PENDING_ROUTING is empty and stays empty: test_every_quality_reader_is_routed
gates CI.

A module "reads raw eval rows" when it names ``EvalLogger`` (including a
string model lookup such as ``apps.get_model("tracer", "EvalLogger")``), the
eval logger table resolvers (``get_eval_logger_table``, ``eval_logger_table``,
``eval_logger_source``), or a raw eval table or rollup in a string.

Routing is checked per function too: in a routed module, every top-level
function or method that reads raw eval rows must use the projection (or a
module-local name that does), or be listed in FUNCTION_EXEMPT with a reason.

The eval rollups (eval_metrics_hourly and the 009 eval_per_config MV) are in
ALLOWLIST explicitly, and test_eval_rollup_readers_are_routed_or_allowlisted
lists every module that names them.

Standalone: stdlib only, no Django or database. Run it with
``python -m unittest tracer.tests.test_eval_quality_census`` from futureagi/.
"""

import ast
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PROJECTION = "tracer.services.eval_quality"
PROJECTION_PATH = "tracer/services/eval_quality.py"
SCOPE = ("tracer", "model_hub")
RAW_NAME = re.compile(
    r"raw_eval_logger|tracer_eval_logger|\beval_logger\b|eval_logger_source"
    r"|eval_logger_table|eval_metrics_hourly|eval_per_config"
)
# Identifiers that resolve or name the raw eval table without a string literal.
RAW_IDENTIFIERS = {
    "EvalLogger",
    "get_eval_logger_table",
    "eval_logger_table",
    "eval_logger_source",
}
# The eval rollups: write-time aggregates over the raw eval rows.
ROLLUP_NAME = re.compile(r"eval_metrics_hourly|eval_per_config")
ROLLUP_SCHEMA = "tracer/services/clickhouse/v2/schema/009_per_eval_rollup.sql"
# Names defined outside the projection that apply it. A module that imports
# one is routed; the definition itself is checked (test_routed_helpers_...).
ROUTED_HELPERS = {
    ("model_hub.utils.SQL_queries", "late_span_sql"),
    ("tracer.services.clickhouse.query_builders.span_list", "late_not_assessed_layer"),
}

# Modules that touch raw eval rows but do not compute eval quality.
ALLOWLIST = {
    "tracer/services/clickhouse/schema.py": "DDL only: creates the raw eval table and the eval_metrics_hourly rollup; it reads no rows (rollup readers are pinned by test_eval_rollup_readers_are_routed_or_allowlisted)",
    ROLLUP_SCHEMA: "Write-time eval_per_config rollup DDL (009). No module in tracer/ or model_hub/ reads it; test_eval_rollup_readers_are_routed_or_allowlisted fails if one starts to",
    "tracer/management/commands/recreate_clickhouse_mv.py": "Ops command that drops/recreates materialized views (eval_metrics_hourly_mv among them) and backfills them; it computes no quality",
    "tracer/selectors/eval_tasks/continuous_candidates.py": "Finds the rows whose eval or annotation changed in a window so a continuous task re-runs them (selection by arrival time); no score",
    "tracer/services/clickhouse/v2/query_service.py": "Thin V2 wrappers that pass the configured eval table to the AnalyticsQueryService readers, which apply the projection",
    "tracer/services/instant_eval_summary.py": "Not routed (left for a ruling): the Ask-page charts read tracer_instant_eval_answer, whose labels instant_eval_answers materializes at sync time with this module's LABEL. Projecting LABEL would change stored answers (write side); projecting only the row reads would make rows and charts disagree. A late-input skip already reads as skipped",
    "tracer/views/instant_eval.py": "Not routed (left for a ruling): _legacy_tally counts legacy runs with instant_eval_summary.LABEL, kept identical to the label the answer sync stores (see instant_eval_summary.py)",
    "tracer/views/eval_task.py": "Usage reads only COMPLETED, non-error eval-task rows: the task row resolver never selects a late span for span or voice-call tasks (exclude_late_spans), the runner persists a late span as a skipped row (SKIP_REASON), and trace/session targets carry no span tag, so no not-assessed eval reaches usage. Usage stays off the span table by design (test_eval_task_usage_bounds); the rest is task progress, logs and deletes",
    "tracer/views/project.py": "Its EVAL graph delegates to graph_dispatch.fetch_eval_graph_ch, which applies the projection; it reads no eval rows itself",
    "tracer/sql_workbench/service.py": "user-authored raw SQL over raw data, by design",
    "tracer/services/clickhouse/v2/query_builders/eval_metrics.py": "inherits the v1 builder, which projects through eval_quality; it only rewrites the SQL for v2 tables",
    "model_hub/serializers/dataset_optimization.py": "Serializer shape for optimization trial table eval_scores; no EvalLogger read, not span-based.",
    "model_hub/services/bulk_selection.py": "Resolves selected span/trace/session IDs for bulk actions; eval-metric filters only gate membership via delegated span and call list filters; it computes no scores.",
    "model_hub/services/eval_group.py": "CustomEvalConfig get/bulk_create and serializer for eval groups; config CRUD only.",
    "model_hub/tasks/user_evaluation.py": "Runs evals and localizer tasks, and updates EvalLogger rows. It reads rows by id for ownership checks and compare-and-set rechecks before localizer work; it computes no quality.",
    "model_hub/utils/annotation_queue_helpers.py": "eval_output_value only resolves a scalar from an EvalLogger-like row or call_execution eval_outputs (5205); no aggregate score or rate is computed.",
    "model_hub/utils/dataset_optimization.py": "Averages DatasetOptimizationItemEvaluation.score per trial; a different model, not EvalLogger or span evals. Makes no raw eval read, so the late-span rule does not apply.",
    "model_hub/views/ai_filter.py": "Only looks up CustomEvalConfig/template output type to build filter choices; no scores computed.",
    "model_hub/views/dataset_optimization.py": "Averages DatasetOptimizationItemEvaluation.score per trial; not EvalLogger or spans, so no fi.trial.after_deadline tag applies.",
    "model_hub/views/eval_runner.py": "Runs dataset evals and writes result cells; the only EvalLogger mention is a comment at 3513, with no span-scoped eval row read and no quality computed.",
    "model_hub/views/separate_evals.py": "EvalLogger only used in soft_delete_eval_results on template delete; CustomEvalConfig reads at 6266/6285 just scope usage to projects that hold a config; no scores.",
    "tracer/db_routing.py": "DB alias routing constants. CustomEvalConfig appears only in a comment.",
    "tracer/management/commands/backfill_blank_eval_status.py": "Management command that stamps 'completed' on legacy blank-status EvalLogger rows. It is a pure writer.",
    "tracer/management/commands/backfill_eval_logger_dual_format.py": "Reads EvalLogger rows only to re-populate output_float/output_str_list via bulk_update; computes no quality.",
    "tracer/management/commands/ch25_doctor.py": "Lists EvalLogger only in a CASCADE table list for span dual-write parity checks. No eval quality is computed.",
    "tracer/management/commands/scan_eval_mapping_paths.py": "Management scan of CustomEvalConfig mapping paths; no eval rows or quality.",
    "tracer/models/custom_eval_config.py": "CustomEvalConfig model definition only; no quality computation.",
    "tracer/models/eval_task.py": "EvalTask model definition with M2M to CustomEvalConfig; no reads of eval rows.",
    "tracer/models/instant_eval.py": "Model that joins to EvalLogger; the docstring says answers stay in EvalLogger. It computes no quality.",
    "tracer/models/observation_span.py": "EvalLogger model definition, constraints and indexes; no reads.",
    "tracer/models/trace_error_analysis.py": "Model definitions. The cluster membership has an FK to EvalLogger and the module computes no quality.",
    "tracer/selectors/eval_tasks/progress.py": "Counts EvalLogger rows by status for task progress (dispatched/completed/skipped). This is operational progress, not eval quality; no score is read.",
    "tracer/selectors/eval_tasks/row_resolver.py": "Resolves which rows an eval task should run on (selection, not scoring); only 'late arrivals' comments and exclude_late_spans (:885) concern late spans; it computes no scores.",
    "tracer/selectors/eval_tasks/stranded.py": "Finds stranded eval tasks by undrained status and max(updated_at); lifecycle sweep, no scores.",
    "tracer/serializers/bulk_export.py": "Only lists CustomEvalConfig to build export column catalog; no eval result values are read here (actual export rows are read by the export job, not this serializer).",
    "tracer/serializers/custom_eval_config.py": "CustomEvalConfig serializers for CRUD and list query; no eval rows read.",
    "tracer/serializers/eval_task.py": "CustomEvalConfig querysets for serializer field validation; no quality computed.",
    "tracer/serializers/monitor.py": "Looks up CustomEvalConfig by id to get a metric name, and serializes the config. It reads no eval rows or scores.",
    "tracer/serializers/trace.py": "TraceDetailSpanSerializer only documents an eval_scores ListField, as help text for the raw eval rows. It computes no quality.",
    "tracer/services/clickhouse/client.py": "Replication-lag ops probe. It reads only the sync timestamp and computes no quality.",
    "tracer/services/clickhouse/consistency.py": "Ops-only PG vs CH row-count consistency and CDC lag check; no eval scores read.",
    "tracer/services/clickhouse/eval_logger_table.py": "Resolves v1/v2 eval logger table and supplies predicate fragments; computes no quality itself. Callers must add the late-span rule through the eval-quality projection.",
    "tracer/services/clickhouse/oss_cdc_bootstrap.py": "OSS CDC mirror DDL provisioning and schema validation; reads no eval quality.",
    "tracer/services/clickhouse/v2/eval_loader.py": "Loads span input for the eval runner from CH or PG. It is a span loader that reads no eval results.",
    "tracer/services/clickhouse/v2/property_catalog/source_adapters.py": "Property catalog: lists CustomEvalConfig names as fields; avg_* entries are static metadata labels, no quality is computed.",
    "tracer/services/clickhouse/v2/query_builders/_rewrite.py": "SQL query-rewrite mixin; it only mentions tracer_eval_logger in a comment, does not read eval rows and computes no quality.",
    "tracer/services/clickhouse/v2/query_builders/filters.py": "Only SQL rewriting and column aliasing (raw_eval_logger legacy CDC columns) over the v1 builder; has no eval logic of its own and computes no quality.",
    "tracer/services/clickhouse/v2/span_reader.py": "Span reader for the eval runner and eval-task filters, and it carries the eval_status column. It reads spans, not eval results, and computes no quality.",
    "tracer/services/dashboard_metrics_catalog.py": "Lists CustomEvalConfig names as available metrics for the catalog; no eval rows or scores read.",
    "tracer/services/eval_tasks/backfill.py": "Stamps config_hash and corrects status on legacy EvalLogger rows; no scoring.",
    "tracer/services/eval_tasks/config_hash.py": "Hashes a resolved config; no eval rows are read.",
    "tracer/services/eval_tasks/entries.py": "Creates, claims, updates and soft-deletes pending EvalLogger entries (bulk_create :326, persist_eval_result :189, claim_pending_batch :439); lifecycle writes, no quality.",
    "tracer/services/eval_tasks/failure_alert.py": "Counts stranded and last-24h EvalLogger entries for an ops Slack alert; this is operational throughput, not quality.",
    "tracer/services/eval_tasks/reaper.py": "Requeues or errors stale RUNNING EvalLogger rows by status update. It computes no quality.",
    "tracer/services/eval_tasks/recalculate.py": "Recalculate lifecycle: retires the previous EvalLogger result, inserts a RUNNING replacement, keeps it or puts the previous result back, and the sweep recovers dead requests and re-checks put-backs; reads by pk, status, slot and parent existence, no score or quality.",
    "tracer/services/eval_tasks/reconciler.py": "Reconciles eval-task entries by requeuing, soft-deleting and advancing cursors. The EvalLogger reads at :121, :210 and :250 are status, count and id lookups, not quality.",
    "tracer/services/eval_tasks/run_entry.py": "Executes a work-item EvalLogger entry and writes result via _write_eval_logger; status and requeue handling only; it computes no aggregate quality.",
    "tracer/services/eval_tasks/sampling/pending.py": "Revalidates PENDING EvalLogger entries and bulk_updates their status (dropping them). It reads no quality.",
    "tracer/services/eval_tasks/sampling/service.py": "Reconciles/materializes/soft-deletes pending EvalLogger rows for sampling; no quality read.",
    "tracer/services/eval_tasks/transitions.py": "Pauses and resumes an eval task for the app and the public API; its one EvalLogger read (:54) counts PENDING/RUNNING entries for a log line. Lifecycle status, no quality.",
    "tracer/services/instant_eval_answers.py": "Write side of the instant-eval answers: syncs settled eval logger entries onto tracer_instant_eval_answer rows with instant_eval_summary.LABEL, and does ops counts. Changing that label would change stored answers, so it is left for a ruling",
    "tracer/services/instant_eval_run.py": "Counts in-flight running entries and failure reasons for run progress; no scores or pass/fail quality.",
    "tracer/services/project_deletion.py": "Soft-deletes EvalLogger rows and CustomEvalConfig on project deletion.",
    "tracer/services/trace_delete.py": "Trace delete cascade: _retire_ch_only_dependents soft-deletes the eval results of deleted ClickHouse-only traces (scoped to the project's eval tasks) through soft_delete_eval_results; a writer that reads no score.",
    "tracer/sql_workbench/catalog.py": "Catalog and relation-scoping metadata for the SQL workbench. It computes no scores itself. User SQL over the tables reads raw data by design, as in service.py.",
    "tracer/sql_workbench/provision.py": "Generates CREATE USER and GRANT SELECT DDL for the SQL workbench principals; provisioning only, no eval rows are read.",
    "tracer/types/eval_cluster_types.py": "Dataclass for failing eval results used in clustering. It is a type definition only, with no reads.",
    "tracer/types/feed_types.py": "Dataclass type definitions (eval_score, ScoreTrend fields) only; the computation lives in feed queries, not here.",
    "tracer/urls.py": "Route registration for CustomEvalConfigView only.",
    "tracer/utils/eval.py": "Evaluation runner that persists EvalLogger rows; already uses is_late at :953 and :1878 to skip late spans and records them as skipped with SKIP_REASON (also :3318); it aggregates no quality.",
    "tracer/utils/eval_helpers.py": "Resolves a config name or template name to an id; no eval rows read.",
    "tracer/utils/eval_tasks.py": "Counts EvalLogger rows for drain/stall progress of eval tasks, not eval quality; counts would change only if late-span skips stopped landing as rows; the runner persists them as skipped.",
    "tracer/utils/helper.py": "Builds column config from CustomEvalConfig and resolves configs. It has no EvalLogger reads and no score computation.",
    "tracer/utils/inline_evals.py": "bulk_creates EvalLogger rows and get_or_creates CustomEvalConfig; no reads of quality.",
    "tracer/utils/langfuse_upsert.py": "update_or_create of EvalLogger rows from Langfuse scores; the eval_id lookup at line 734 is an existence check that refuses a score id another project holds; no quality is computed.",
    "tracer/utils/monitor.py": "Monitor orchestration: resolves CustomEvalConfig and eval output type, then delegates to the MONITOR_METRICS builder, which applies the projection.",
    "tracer/utils/otel.py": "Creates CustomEvalConfig via get_or_create from OTel eval tags; no quality computed.",
    "tracer/utils/shared_trace_projection.py": "Redaction/projection of eval_scores and eval_rollup already present in a trace tree payload; computes nothing, it only keeps or redacts what the payload already carries.",
    "tracer/utils/span.py": "Task that dispatches eval runs for spans with eval_status NOT_STARTED. EvalLogger is only in a TODO comment.",
    "tracer/views/custom_eval_config.py": "CustomEvalConfig CRUD. The only EvalLogger use is a soft-delete of old rows when a config is changed or reset.",
    "tracer/views/dashboard.py": "Only CustomEvalConfig / UserEvalMetric lookups for filter values and metric listings (eval_metrics are config and template names, not scores); no eval rows read.",
    "tracer/views/eval_sampling.py": "EvalLogger.exists() guard on sampling policy edits. Config CRUD, no quality.",
    "tracer/views/instant_eval_scale.py": "Reads EvalLogger for the distinct row ids to seed rows, the failure reasons, and the retry of errored or skipped rows; it computes no quality.",
    "tracer/views/monitor.py": "Lists CustomEvalConfig as monitor metric options and handles threshold config CRUD and duplication; no eval scores read.",
    "tracer/views/replay_session.py": "Lists CustomEvalConfig rows and their available models for a replay session. It reads config only and computes no quality.",
}

# Quality readers not routed through the projection yet. Empty: every reader
# is routed, and test_every_quality_reader_is_routed gates CI.
PENDING_ROUTING: dict[str, str] = {}

# Functions in routed modules that read raw eval rows without computing quality.
FUNCTION_EXEMPT = {
    "model_hub/utils/SQL_queries.py::create_float_eval_cte": "Unused CTE template: no caller in the tree; prompt metrics build their CTEs in _prompt_eval_cte through late_span_sql",
    "model_hub/utils/SQL_queries.py::create_boolean_eval_cte": "Unused CTE template: no caller in the tree; prompt metrics build their CTEs in _prompt_eval_cte through late_span_sql",
    "model_hub/utils/SQL_queries.py::create_list_eval_cte": "Unused CTE template: no caller in the tree; prompt metrics build their CTEs in _prompt_eval_cte through late_span_sql",
    "tracer/queries/eval_clustering.py::_eval_result_score": "Scores one row its caller already selected; EvalLogger is only the type annotation",
    "tracer/queries/eval_clustering.py::_eval_score_threshold": "Reads a config threshold; EvalLogger is only the type annotation",
    "tracer/queries/eval_clustering.py::is_clusterable_eval_failure": "Classifies one row its caller already selected; EvalLogger is only the type annotation",
    "tracer/queries/eval_clustering.py::get_unclustered_eval_results": "Selects failing evals to cluster (membership, not a score) and stays off the PG span tables by design; cluster impact is scored through pg_scored_q in _compute_cluster_impact",
    "tracer/queries/eval_clustering.py::lock_live_eval": "Row lock for an existence check; no score",
    "tracer/services/clickhouse/query_builders/eval_metrics.py::EvalMetricsQueryBuilder._project_predicate": "Project predicate fragment; _build_raw_query applies the projection",
    "tracer/services/clickhouse/query_builders/filters.py::ClickHouseFilterBuilder._eval_logger_source": "Table resolver; the eval filters that call it apply _eval_not_assessed_sql",
    "tracer/services/clickhouse/query_service.py::AnalyticsQueryService._eval_config_ids_query": "Config discovery: which configs have eval rows; no score",
    "tracer/services/clickhouse/query_service.py::AnalyticsQueryService.get_eval_config_ids_with_data_ch": "Config discovery: which configs have eval rows; no score",
    "tracer/services/clickhouse/query_service.py::AnalyticsQueryService.get_eval_config_ids_for_candidates_ch": "Config discovery: which configs have eval rows; no score",
    "tracer/services/clickhouse/query_service.py::AnalyticsQueryService.get_eval_config_ids_for_traces_ch": "Config discovery: which configs have eval rows; no score",
    "tracer/services/clickhouse/v2/trace_detail_reads.py::TraceDetailReadBuilder.build_eval_query": "SQL builder; read_trace_detail flags every row it returns with is_not_assessed",
    "tracer/utils/graphs.py::GraphEngine.get_eval_data": "Dispatches each config to _process_eval_config, which filters with pg_scored_q / pg_not_assessed_q",
    "tracer/socket.py::GraphDataConsumer.get_primary_data": "Counts eval log rows per interval as traffic volume, not quality",
    "tracer/views/observation_span.py::ObservationSpanView.submit_feedback": "Existence check before storing feedback; no score",
    "tracer/views/observation_span.py::ObservationSpanView.submit_feedback_action_type": "Loads one eval row to re-run or edit it on feedback; no score",
    "tracer/views/observation_span.py::ObservationSpanView._recalculate": "Loads the span's one live eval row to retire and re-run it on a Recalculate (moved here from submit_feedback_action_type); no score",
    "tracer/views/trace.py::_soft_delete_trace_tree": "Soft-deletes eval rows with the trace tree (writer)",
    "tracer/views/trace_session.py::_soft_delete_trace_session_tree": "Soft-deletes eval rows with the session tree (writer)",
}

# Already excluding late spans through the late_span helpers; they must now do
# it through the projection (checked by test_c4_c5_use_the_projection).
THROUGH_PROJECTION = (
    "tracer/services/eval_tiles.py",
    "tracer/services/clickhouse/query_builders/eval_metrics.py",
    "tracer/services/clickhouse/v2/trace_detail_reads.py",
)


def _modules():
    for scope in SCOPE:
        for path in sorted((ROOT / scope).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or "/migrations/" in rel or rel.endswith("conftest.py"):
                continue
            yield rel, path


def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _docstring_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _raw_eval_nodes(tree, *, include_docstrings=True):
    """Every node that names a raw eval row source."""

    skip = set() if include_docstrings else _docstring_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in RAW_IDENTIFIERS:
            yield node
        elif isinstance(node, ast.Attribute) and node.attr in RAW_IDENTIFIERS:
            yield node
        elif isinstance(node, ast.alias) and node.name in RAW_IDENTIFIERS:
            yield node
        elif isinstance(node, ast.Call):
            # apps.get_model("tracer", "EvalLogger") / get_model("tracer.EvalLogger")
            for arg in node.args:
                if (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value.split(".")[-1] == "EvalLogger"
                ):
                    yield node
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skip
            and RAW_NAME.search(node.value)
        ):
            yield node


def _touches_raw_eval_rows(tree):
    return next(_raw_eval_nodes(tree), None) is not None


def _helper_names_imported(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (node.module, alias.name) in ROUTED_HELPERS:
                    names.add(alias.asname or alias.name)
    return names


def _projection_names(tree):
    """Names bound to the projection in this module: imported names, the
    module alias, and imported ROUTED_HELPERS."""

    names = set(_helper_names_imported(tree))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == PROJECTION:
                names |= {a.asname or a.name for a in node.names}
            elif node.module == "tracer.services":
                names |= {
                    a.asname or a.name for a in node.names if a.name == "eval_quality"
                }
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == PROJECTION:
                    names.add(alias.asname or alias.name.split(".")[0])
    return names


def _imports_projection(tree):
    return bool(_projection_names(tree))


def _top_level_definitions(tree):
    """``(qualified name, short name, node)`` for module and class members."""

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node.name, node
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    yield target.id, target.id, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield f"{node.name}.{sub.name}", sub.name, sub
                elif isinstance(sub, ast.Assign):
                    for target in sub.targets:
                        if isinstance(target, ast.Name):
                            yield f"{node.name}.{target.id}", target.id, sub


def _references(node, names):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in names:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in names:
            return True
        if isinstance(sub, ast.ImportFrom) and sub.module == PROJECTION:
            return True
    return False


def _routed_names(tree):
    """Projection names plus every module-local definition that uses one
    (transitively), so a helper or constant built from it counts."""

    routed = _projection_names(tree)
    definitions = list(_top_level_definitions(tree))
    changed = True
    while changed:
        changed = False
        for _, short, node in definitions:
            if short not in routed and _references(node, routed):
                routed.add(short)
                changed = True
    return routed


def _unrouted_functions(tree):
    routed = _routed_names(tree)
    for qualified, _, node in _top_level_definitions(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if next(_raw_eval_nodes(node, include_docstrings=False), None) is None:
            continue
        if not _references(node, routed):
            yield qualified


def _scan():
    touching, routed = set(), set()
    for rel, path in _modules():
        if rel == PROJECTION_PATH:
            continue
        tree = _tree(path)
        if _imports_projection(tree):
            routed.add(rel)
        if _touches_raw_eval_rows(tree):
            touching.add(rel)
    return touching, routed


class CensusTest(unittest.TestCase):
    def test_every_module_that_reads_raw_eval_rows_is_classified(self):
        touching, routed = _scan()
        unclassified = sorted(touching - routed - set(ALLOWLIST) - set(PENDING_ROUTING))
        self.assertEqual(
            unclassified,
            [],
            "route these through tracer.services.eval_quality, or add them to "
            "ALLOWLIST with a one-line reason",
        )

    def test_the_pending_list_names_only_unrouted_modules_that_exist(self):
        touching, routed = _scan()
        known = {rel for rel, _ in _modules()}
        self.assertEqual(sorted(set(PENDING_ROUTING) - known), [])
        self.assertEqual(sorted(set(PENDING_ROUTING) & routed), [])
        self.assertEqual(sorted(set(PENDING_ROUTING) & set(ALLOWLIST)), [])

    def test_allowlist_entries_carry_a_reason(self):
        for rel, reason in ALLOWLIST.items():
            self.assertTrue(reason.strip(), rel)

    def test_allowlist_entries_exist(self):
        missing = [rel for rel in ALLOWLIST if not (ROOT / rel).is_file()]
        self.assertEqual(missing, [])

    def test_c4_c5_use_the_projection(self):
        _, routed = _scan()
        self.assertEqual(sorted(set(THROUGH_PROJECTION) - routed), [])

    def test_every_quality_reader_is_routed(self):
        self.assertEqual(sorted(PENDING_ROUTING), [])

    def test_routed_helpers_apply_the_projection(self):
        for module, name in sorted(ROUTED_HELPERS):
            path = ROOT / (module.replace(".", "/") + ".py")
            tree = _tree(path)
            self.assertIn(name, _routed_names(tree), f"{module}.{name}")

    def test_every_function_that_reads_raw_eval_rows_uses_the_projection(self):
        _, routed = _scan()
        unrouted = []
        for rel in sorted(routed - set(ALLOWLIST)):
            for qualified in _unrouted_functions(_tree(ROOT / rel)):
                key = f"{rel}::{qualified}"
                if key not in FUNCTION_EXEMPT:
                    unrouted.append(key)
        self.assertEqual(
            unrouted,
            [],
            "use tracer.services.eval_quality in these functions, or add them to "
            "FUNCTION_EXEMPT with a one-line reason",
        )

    def test_function_exemptions_name_real_functions_with_reasons(self):
        for key, reason in FUNCTION_EXEMPT.items():
            rel, qualified = key.split("::")
            self.assertTrue(reason.strip(), key)
            names = {q for q, _, _ in _top_level_definitions(_tree(ROOT / rel))}
            self.assertIn(qualified, names, key)

    def test_eval_rollup_readers_are_routed_or_allowlisted(self):
        self.assertIn(ROLLUP_SCHEMA, ALLOWLIST)
        self.assertTrue(ROLLUP_NAME.search((ROOT / ROLLUP_SCHEMA).read_text()))
        _, routed = _scan()
        readers = set()
        for rel, path in _modules():
            tree = _tree(path)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and ROLLUP_NAME.search(node.value)
                ):
                    readers.add(rel)
                    break
        self.assertEqual(
            sorted(readers - routed - set(ALLOWLIST)),
            [],
            "a module that reads an eval rollup must route through the "
            "projection or be allowlisted with a reason",
        )
        for rel in sorted(readers & set(ALLOWLIST)):
            self.assertTrue(ALLOWLIST[rel].strip(), rel)


class CensusDetectionTest(unittest.TestCase):
    """The census sees every way a module can reach the raw eval rows."""

    def _touches(self, source):
        return _touches_raw_eval_rows(ast.parse(source))

    def test_table_resolver_calls_and_imports_count(self):
        self.assertTrue(
            self._touches(
                "from tracer.services.clickhouse.eval_logger_table import "
                "get_eval_logger_table\nt = get_eval_logger_table()\n"
            )
        )
        self.assertTrue(
            self._touches("def f(eval_logger_table):\n    return eval_logger_table\n")
        )
        self.assertTrue(self._touches("x = mod.eval_logger_source('a')\n"))

    def test_string_model_lookups_count(self):
        self.assertTrue(self._touches("M = apps.get_model('tracer', 'EvalLogger')\n"))
        self.assertTrue(self._touches("M = get_model('tracer.EvalLogger')\n"))

    def test_rollup_tables_count(self):
        self.assertTrue(self._touches("q = 'SELECT 1 FROM eval_metrics_hourly'\n"))
        self.assertTrue(self._touches("q = 'SELECT 1 FROM eval_per_config FINAL'\n"))

    def test_one_routed_function_does_not_route_its_neighbours(self):
        tree = ast.parse(
            "from tracer.services.eval_quality import pg_scored_q\n"
            "def routed():\n"
            "    return EvalLogger.objects.filter(pg_scored_q('observation_span__'))\n"
            "def raw():\n"
            "    return EvalLogger.objects.filter(trace_id=1)\n"
        )
        self.assertEqual(list(_unrouted_functions(tree)), ["raw"])

    def test_a_local_helper_built_on_the_projection_routes_its_callers(self):
        tree = ast.parse(
            "from tracer.services.eval_quality import pg_scored_q\n"
            "SCORED = pg_scored_q('observation_span__')\n"
            "def raw():\n"
            "    return EvalLogger.objects.filter(SCORED)\n"
        )
        self.assertEqual(list(_unrouted_functions(tree)), [])

    def test_docstring_mentions_do_not_count_per_function(self):
        tree = ast.parse(
            "from tracer.services.eval_quality import pg_scored_q\n"
            "def f():\n"
            '    """Reads tracer_eval_logger."""\n'
            "    return 1\n"
        )
        self.assertEqual(list(_unrouted_functions(tree)), [])


def _eval_quality():
    import importlib

    return importlib.import_module(PROJECTION)


def _row(attrs=None, **extra):
    row = {"span_id": "s1", "eval_config_id": "c1", "status": "completed"}
    if attrs is not None:
        row["span_attributes"] = attrs
    row.update(extra)
    return row


class ProjectionTest(unittest.TestCase):
    def test_a_late_span_is_not_assessed_and_counted(self):
        eq = _eval_quality()
        late = _row({"fi.trial.after_deadline": True})
        scored, omitted, count = eq.split_rows([late])
        self.assertEqual((scored, omitted, count), ([], [late], 1))

    def test_the_string_true_is_late_too(self):
        eq = _eval_quality()
        self.assertTrue(eq.is_not_assessed(_row({"fi.trial.after_deadline": "true"})))

    def test_a_span_that_is_not_late_is_scored(self):
        eq = _eval_quality()
        row = _row({"fi.trial.after_deadline": False})
        scored, omitted, count = eq.split_rows([row])
        self.assertEqual((scored, omitted, count), ([row], [], 0))

    def test_a_null_or_missing_attribute_is_not_late(self):
        eq = _eval_quality()
        for attrs in (None, {}, {"other": True}):
            self.assertFalse(eq.is_not_assessed(_row(attrs)), attrs)
        self.assertFalse(eq.is_not_assessed({"span_id": "s1"}))
        self.assertFalse(eq.is_not_assessed(_row({"fi.trial.after_deadline": 1})))

    def test_a_persisted_late_input_skip_is_not_assessed(self):
        eq = _eval_quality()
        row = _row(status="skipped", skipped_reason=eq.SKIP_REASON)
        self.assertTrue(eq.is_not_assessed(row))
        self.assertFalse(eq.is_not_assessed(_row(status="skipped", skipped_reason="x")))

    def test_the_count_is_distinct_targets_per_config_not_retry_rows(self):
        eq = _eval_quality()
        late = {"fi.trial.after_deadline": True}
        rows = [
            _row(late, id="a"),
            _row(late, id="b"),
            _row(late, span_id="s2"),
            _row(late, eval_config_id="c2"),
        ]
        self.assertEqual(eq.not_assessed_count(rows), 3)

    def test_the_marker_never_reads_as_a_zero_score(self):
        eq = _eval_quality()
        marker = eq.not_assessed_marker(2)
        self.assertEqual(marker["status"], "skipped")
        self.assertEqual(marker["not_assessed_count"], 2)
        self.assertNotIn("score", marker)

    def test_the_sql_surfaces_reuse_the_late_span_predicates(self):
        eq = _eval_quality()
        sql, params = eq.ch_scored_predicate("s")
        late_sql, late_params = eq.ch_not_assessed_predicate("s")
        self.assertTrue(sql.startswith("(NOT "))
        self.assertIn(late_sql, sql)
        self.assertEqual(params, late_params)
        self.assertEqual(params["late_key"], "fi.trial.after_deadline")


if __name__ == "__main__":
    unittest.main()
