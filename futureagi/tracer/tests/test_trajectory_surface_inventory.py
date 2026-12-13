"""Every SQL reader of span content is registered with its READY-mode
handling.

On an items_v1 span the collector stores a short preview in ``input`` and
``output``, keeps the content in ``trajectory_items``, removes the promoted
content attribute from ``attributes_extra`` and writes four sentinel keys.

- Any SQL that reads ``attributes_extra`` (or its legacy name
  ``span_attributes_raw``) by key can miss a value or expose a sentinel.
- Any SQL that selects ``input``, ``output`` or ``payload_envelope`` from
  ``spans`` reads the preview unless it hydrates, reads the logical text, or
  refuses.

The scans find every non-test module whose string literals (f-string text
included) match either shape; each must appear in its registry with how it
behaves while READY. A new reader fails these tests until someone decides.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

FUTUREAGI = Path(__file__).resolve().parents[2]
_TOKEN = re.compile(r"\b(attributes_extra|span_attributes_raw)\b")
_SQL = re.compile(
    r"\b(SELECT|FROM|WHERE|PREWHERE|JSONExtract\w*|JSONHas|JSONType|argMax|"
    r"mapKeys|JSONExtractKeys\w*)\b"
)
# One literal that SELECTs from ``spans`` (any database prefix) and names a
# content column, alias-qualified or not (``input``, ``s.output``). A column
# list or FROM clause built in another literal is not seen: readers with a
# runtime projection are pinned by hand in CONTENT_NAMED_HANDLING below.
_CONTENT_SELECT = re.compile(r"\bSELECT\b", re.I)
_CONTENT_FROM_SPANS = re.compile(
    r"\bFROM\s+(?:\{\}\.|[\w`\"]+\.)?`?spans`?(?!\w)", re.I
)
_CONTENT_COLUMN = re.compile(
    r"(?<![\w'\"$])(input|output|payload_envelope)(?![\w'\"(])"
)
_SKIPPED_DIRS = {"node_modules", "__pycache__", "venv", "site-packages"}

HYDRATED = "full rows; Python hydration restores or hides sentinels (RD-4/RD-13)"
LEGACY = (
    "base class of the v2 builder of the same name, whose entry in this file "
    "is the READY handling; not reviewed separately"
)

READY_HANDLING: dict[str, str] = {
    "ee/agenthub/insights/evidence.py": (
        "identity chars read the envelope il; extra_rest drops the four "
        "sentinels on items_v1 rows; content is hydrated in Python"
    ),
    "model_hub/services/skills_hub/v12/trace_source.py": (
        "skill capture hydrates the one span it reads (hydrate_span_dicts, "
        "attr_key span_attributes): the sentinels are removed and the promoted "
        "attribute is restored from the rebuilt side; a side that cannot be "
        "rebuilt refuses the capture (503 capture_unavailable)"
    ),
    "tracer/benchmarks/skills_cohort_summary_benchmark.py": (
        "test-VM benchmark seed: its INSERT ... SELECT FROM numbers() writes "
        "synthetic attributes_extra into an owned test database that is "
        "dropped on exit; it never reads attributes_extra from a live store "
        "(the cohort SQL it times is trace_skills, registered below)"
    ),
    "tracer/management/commands/eval_sampling_overflow_audit.py": (
        "operator-only overflow audit: preflight reads system.columns "
        "metadata only; residency_statement reads "
        "JSONExtractRaw(toString(attributes_extra), key) for policy keys and "
        "emits aggregate counts; a promoted key or sentinel is not counted in "
        "a scope that can hold compacted rows while readable "
        "(refuse_promoted_attribute_sql): its subjects report the "
        "CONTENT_UNREADABLE verdict, as does a comparison whose statements "
        "refuse, and the audit is incomplete"
    ),
    "tracer/services/clickhouse/attribute_reads.py": (
        "value reads of a promoted key or sentinel refuse (503); key browse "
        "and exact-key discovery read payload_encoding and the sentinels: on "
        "items_v1 rows the four sentinels are not listed and the key each "
        "names is, typed from its JSON sentinel and template"
    ),
    "tracer/services/clickhouse/exact_attribute_detail.py": (
        "a promoted key or sentinel refuses (503)"
    ),
    "tracer/services/clickhouse/filter_value_reads.py": (
        "the voice value CTE projects attributes_extra only for the normalized "
        "voice expressions, which read the fixed raw_log and metadata keys, "
        "never a promoted key or sentinel; the other system values read fixed "
        "non-content columns"
    ),
    "tracer/services/clickhouse/query_builders/filters.py": (
        "base class of the v2 builder of the same name; its own SQL reads only "
        "the fixed fi.skills.version_ids key, never a promoted key; a comparison "
        "filter on the attributes_extra column itself refuses (503) under "
        "either compiler in a scope that can hold compacted rows; the "
        "SYSTEM_METRIC input/output comparison over the stored column refuses "
        "(503 logical_v1_content_filter_unsupported) in such a scope under "
        "this compiler, and emptiness checks keep the stored column"
    ),
    "tracer/services/clickhouse/query_builders/latest_filter_predicates.py": (
        "JSON array/map filters on a promoted key or sentinel refuse (503) in "
        "a scope that can hold compacted rows (the caller passes its project "
        "scope; no scope counts as compacted); scalar plans read typed maps, "
        "which are never compacted"
    ),
    "tracer/services/clickhouse/query_builders/session_list.py": LEGACY,
    "tracer/services/clickhouse/query_builders/span_list.py": LEGACY,
    "tracer/services/clickhouse/query_builders/trace_list.py": LEGACY,
    "tracer/services/clickhouse/query_builders/voice_call_list.py": LEGACY,
    "tracer/services/clickhouse/query_builders/voice_filter_expressions.py": (
        "reads the fixed raw_log / metadata voice keys, never a promoted key"
    ),
    "tracer/services/clickhouse/schema.py": "legacy schema DDL text, no reader",
    "tracer/services/clickhouse/span_attribute_lookups.py": (
        "the simulator lookup reads only the fixed fi.simulator.call_execution_id "
        "key of attributes_extra, never a promoted key or a sentinel; the module's "
        "other SQL reads only the typed attribute maps, which are never "
        "compacted; scoped_trace_ids takes its filter SQL from the filter "
        "builder, which has its own entry, and answers None (never the "
        "unfiltered set) when that builder refuses a content filter"
    ),
    "tracer/services/clickhouse/v2/physical_span_detail_reads.py": HYDRATED,
    "tracer/services/clickhouse/v2/query_builders/filters.py": (
        "content and length filters read the logical text and il "
        "(trajectory_sql); JSON attribute shapes go through "
        "latest_filter_predicates; the SYSTEM_METRIC input/output comparison "
        "reads the stored column with no logical rewrite, so it refuses (503 "
        "logical_system_metric_content_unsupported) while readable in a scope "
        "that can hold compacted rows (the kill switch refuses there too) and "
        "in trace mode, whose membership subquery need not carry the pointer "
        "columns; in span mode in a scope the item gate found without items it "
        "carries inline_scope_guard_sql; emptiness checks keep the stored "
        "column; NOT_READY keeps the dev SQL"
    ),
    "tracer/services/clickhouse/v2/query_builders/session_list.py": (
        "message filters and sorts refuse (503) in a scope that can hold "
        "compacted rows; in a scope the item gate found without items they "
        "aggregate the stored input under inline_scope_guard_text_sql, so a "
        "compacted root fails the statement; the page hydration selects "
        "content refs, so first/last messages are hydrated and a compacted "
        "root's sentinels are replaced by its promoted attribute "
        "(hydrate_session_page_rows); the current-fact source is skipped in a "
        "compacted scope"
    ),
    "tracer/services/clickhouse/v2/query_builders/trace_list.py": (
        "custom attribute columns refuse a promoted key or sentinel (503); "
        "content rows are hydrated in Python"
    ),
    "tracer/services/clickhouse/v2/query_builders/trace_skills.py": (
        "reads the fixed fi.skills.version_ids key and parses attributes_extra "
        "only for fi.context.linked_skill_version_ids, never a promoted key"
    ),
    "tracer/services/clickhouse/v2/query_builders/voice_call_list.py": (
        "the four sentinels are dropped on items_v1 rows; the promoted "
        "attribute is rebuilt in Python from the hydrated side, or the row is "
        "marked content_unavailable; the child-spans query it inherits refuses "
        "while the pointers are projected"
    ),
    "tracer/services/clickhouse/v2/trace_detail_reads.py": HYDRATED,
    "tracer/services/clickhouse/v2/trace_root_reads.py": (
        "the chosen root's attributes_extra is served as span_attributes with "
        "no hydration, so read_trace_roots refuses before any statement "
        "(TraceDetailReadUnavailable trajectory_content_unsupported) while "
        "readable in a scope that can hold compacted rows; the kill switch "
        "refuses there too; NOT_READY keeps both statements unchanged"
    ),
    "tracer/services/clickhouse/v2/trace_run_reads.py": (
        "root attributes_extra is served as span_attributes with no hydration, "
        "so read_project_root_spans refuses before the statement "
        "(TraceDetailReadUnavailable trajectory_content_unsupported) while "
        "readable in a project that can hold compacted rows; the kill switch "
        "refuses there too; NOT_READY keeps the statement unchanged"
    ),
    "tracer/services/clickhouse/v2/trajectory_sql.py": (
        "the logical-content helpers themselves"
    ),
    "tracer/services/derived_metrics/base_list_current_clickhouse.py": (
        "copies latest rows, input and attributes_extra included, into the "
        "derived current-list relation; the session list never reads that "
        "relation for a project that can hold compacted rows "
        "(SessionListQueryBuilderV2._current_facts_available), and the user "
        "list reads only its token and cost columns"
    ),
    "tracer/services/eval_tasks/sampling/query.py": (
        "a promoted key or sentinel refuses (503) in span attribute filters"
    ),
    "tracer/services/users_list_manager.py": (
        "a promoted key or sentinel refuses (503) in attribute columns"
    ),
}


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if (
            isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            )
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
        ):
            ids.add(id(node.body[0].value))
    return ids


def _literals(tree: ast.AST):
    docstrings = _docstring_ids(tree)
    inside: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                inside.add(id(value))
                parts.append(value.value if isinstance(value, ast.Constant) else "{}")
            yield "".join(parts)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and id(node) not in inside
        ):
            yield node.value


def _is_attributes_extra_sql(text: str) -> bool:
    return bool(_TOKEN.search(text) and _SQL.search(text))


def _is_raw_content_sql(text: str) -> bool:
    return bool(
        _CONTENT_SELECT.search(text)
        and _CONTENT_FROM_SPANS.search(text)
        and _CONTENT_COLUMN.search(text)
    )


def _sql_readers(matches=_is_attributes_extra_sql) -> set[str]:
    found = set()
    for directory, subdirectories, names in os.walk(FUTUREAGI):
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if name not in _SKIPPED_DIRS and not name.startswith(".")
        )
        relative_dir = Path(directory).relative_to(FUTUREAGI)
        # The private cloud checkout is optional in CI; it is not scanned.
        if {"tests", "migrations"} & set(relative_dir.parts) or relative_dir.parts[
            :2
        ] == ("ee", "cloud"):
            continue
        for name in names:
            if (
                not name.endswith(".py")
                or name.startswith("test_")
                or name == "conftest.py"
            ):
                continue
            path = Path(directory) / name
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            if any(matches(text) for text in _literals(tree)):
                found.add(path.relative_to(FUTUREAGI).as_posix())
    return found


def test_every_attributes_extra_sql_reader_is_registered():
    readers = _sql_readers()
    assert "tracer/services/clickhouse/v2/trajectory_sql.py" in readers, (
        "the scan did not reach the code it is meant to cover"
    )
    unregistered = sorted(readers - set(READY_HANDLING))
    stale = sorted(set(READY_HANDLING) - readers)
    assert not unregistered, (
        "these modules read attributes_extra in SQL and nobody said how they "
        "behave once the trajectory store is readable; add each to "
        "READY_HANDLING:\n" + "\n".join(unregistered)
    )
    assert not stale, "these entries no longer read attributes_extra:\n" + "\n".join(
        stale
    )


# Modules the plan named as attribute-filter compilers, and attributes_extra
# readers whose SQL is assembled from several literals, that the scan above does
# not match (no single literal of theirs holds both attributes_extra and an SQL
# keyword). Each one's READY-mode handling is recorded here; the test pins that
# they still exist.
PLAN_NAMED_HANDLING: dict[str, str] = {
    "tracer/services/clickhouse/v2/query_builders/dashboard.py": (
        "exact replay never packs input/output, so content filters are not "
        "compiled there; JSON attribute filters go through "
        "compile_span_attribute_row_predicate, which refuses a promoted key or "
        "sentinel (503 via _dashboard_api_read_unavailable)"
    ),
    "tracer/services/clickhouse/query_builders/dashboard.py": (
        "base of DashboardQueryBuilderV2; its JSON attribute filters use "
        "compile_span_attribute_row_predicate too, which refuses a promoted key "
        "or sentinel"
    ),
    "tracer/services/clickhouse/v2/query_builders/columns.py": (
        "column-name constants and the typed JSON path helper; no reader"
    ),
    "tracer/services/clickhouse/v2/query_builders/__init__.py": (
        "package docs and exports; no reader"
    ),
    "model_hub/services/bulk_selection.py": (
        "bulk selection reuses the list builders and ClickHouseFilterBuilderV2, "
        "so it inherits the logical content filters and the refusals"
    ),
    "tracer/services/eval_tasks/sampling/overflow.py": (
        "overflow-v1 span attribute expressions read attributes_extra by key; "
        "SpanAttributes.resolve is reached only through SamplingQuery.attribute "
        "(sampling/query.py), which first refuses a promoted key or sentinel "
        "(503) in a scope that can hold compacted rows; any other key stays in "
        "attributes_extra on items_v1 rows, so its value is exact"
    ),
}


def test_plan_named_attribute_compilers_have_a_recorded_disposition():
    missing = sorted(p for p in PLAN_NAMED_HANDLING if not (FUTUREAGI / p).is_file())
    assert not missing, "named modules moved or were removed:\n" + "\n".join(missing)
    assert not set(PLAN_NAMED_HANDLING) & set(READY_HANDLING)


HYDRATES_OR_REFUSES = (
    "items_v1 rows are hydrated in Python (hydrate_span_dicts / hydrate_chspans); "
    "a side whose content is gone is marked or refused by the caller"
)

# Every module with a literal that SELECTs input/output/payload_envelope FROM
# spans, and what an items_v1 row gives it while READY. "gap" means the
# preview can still reach a consumer; it is recorded, not handled.
CONTENT_READY_HANDLING: dict[str, str] = {
    "model_hub/services/skills_hub/v12/trace_source.py": (
        "projects the pointer columns once readable and rebuilds the span with "
        "hydrate_span_dicts; content_unavailable_sides or "
        "TrajectoryHydrationUnavailable refuse the capture (503 "
        "capture_unavailable); the NOT_READY statement is unchanged"
    ),
    "tracer/services/clickhouse/cluster_rca_spans.py": (
        "trace and session root I/O project the pointers in one argMin tuple and "
        "_hydrate_rca_rows hydrates and raises on a missing side; the text "
        "search uses the logical predicates and fails closed (503); in a scope "
        "the item gate found without items its dev input/output predicates "
        "carry inline_scope_guard_sql, so a compacted row fails the statement "
        "instead of matching its preview; single-span reads go through "
        "CHSpanReader with raise_if_content_unavailable; the unguarded raw "
        "statements run only while NOT_READY"
    ),
    "tracer/services/clickhouse/filter_value_reads.py": (
        "session first/last message values read the logical text "
        "(trajectory_sql.logical_text_join_sql) in a scope that can hold "
        "compacted rows (the kill switch refuses there) and fail the read "
        "(503) when a compacted message does not rebuild; in a scope the item "
        "gate found without items while the pointers exist the chosen "
        "message's stored input carries inline_scope_guard_text_sql, so a "
        "compacted one fails the read; the unguarded stored-input statement "
        "runs only while NOT_READY"
    ),
    "tracer/services/clickhouse/v2/physical_span_detail_reads.py": HYDRATES_OR_REFUSES,
    "tracer/services/clickhouse/v2/span_reader.py": (
        "full rows are hydrated (hydrate_chspans / hydrate_span_dicts); the "
        "activity heads are cut from content refs (hydrate_ref_prefixes) and a "
        "missing side or the kill switch raises TrajectoryContentUnavailable"
    ),
    "tracer/services/clickhouse/v2/trace_run_reads.py": (
        "root input and output are served with no pointer columns and no "
        "hydration, so read_project_root_spans refuses before the statement "
        "(TraceDetailReadUnavailable trajectory_content_unsupported) while "
        "readable in a project that can hold compacted rows; the kill switch "
        "refuses there too; NOT_READY keeps the statement unchanged"
    ),
    "tracer/services/clickhouse/v2/trajectory_canary.py": (
        "the operator canary report reads items_v1 rows' previews and "
        "envelopes only to hydrate them (hydrate_span_dicts, state READY) and "
        "check their references, and emits counts; it serves no content"
    ),
    "tracer/services/clickhouse/v2/trajectory_lifecycle.py": (
        "the report-only audit reads item hashes and the envelope's sh refs to "
        "check references; it serves no content"
    ),
    "tracer/services/instant_eval_rows.py": (
        "the row excerpt source is a content ref while pointers are projected "
        "and is cut from the rebuilt input (hydrate_ref_prefixes) under the "
        "read state the facet SQL was built with; a side whose content is gone "
        "stores an empty excerpt flagged excerpt_unavailable, which the summary "
        "search skips, the export prefixes and the rows mark content_unavailable"
    ),
}


def test_every_raw_content_sql_reader_is_registered():
    readers = _sql_readers(_is_raw_content_sql)
    assert "model_hub/services/skills_hub/v12/trace_source.py" in readers, (
        "the content scan did not reach the code it is meant to cover"
    )
    unregistered = sorted(readers - set(CONTENT_READY_HANDLING))
    stale = sorted(set(CONTENT_READY_HANDLING) - readers)
    assert not unregistered, (
        "these modules SELECT input/output/payload_envelope FROM spans and "
        "nobody said what an items_v1 row gives them; add each to "
        "CONTENT_READY_HANDLING:\n" + "\n".join(unregistered)
    )
    assert not stale, (
        "these entries no longer SELECT span content in one literal:\n"
        + "\n".join(stale)
    )


def test_content_scan_sees_raw_content_selects_and_ignores_others():
    for sql in (
        "SELECT input, output FROM spans FINAL WHERE id = %(id)s",
        "select s.output from default.spans AS s",
        "SELECT payload_envelope FROM {}.spans",
        "SELECT argMin(input, start_time) AS input FROM spans",
    ):
        assert _is_raw_content_sql(sql), sql
    for text in (
        "SELECT count() FROM spans WHERE project_id = %(pid)s",
        "SELECT input FROM traces",
        "SELECT input_length FROM spans",
        "SELECT attrs_string['input.value'] FROM spans",
        "input and output are read from spans",
    ):
        assert not _is_raw_content_sql(text), text


# Readers whose content projection is built at runtime, so no single literal
# matches the scan above. Each one's READY-mode handling is recorded here; the
# test pins that they still exist.
CONTENT_NAMED_HANDLING: dict[str, str] = {
    "tracer/services/clickhouse/exact_graph_reads.py": (
        "the session graph aggregates argMin/argMax of the root input only for "
        "a first/last-message filter; a text comparison on a message refuses "
        "(TrajectoryHydrationUnavailable) while readable in a scope that can "
        "hold compacted rows, and in a scope the item gate found without items "
        "while the pointers exist the aggregated input carries "
        "inline_scope_guard_text_sql, so a compacted root fails the statement; "
        "emptiness checks read the stored input, which a preview answers "
        "exactly; NOT_READY keeps the dev SQL"
    ),
    "tracer/services/clickhouse/v2/query_builders/session_analytics.py": (
        "session navigation selects the root input from a runtime table name; "
        "when a filter or sort reads a message it is a content ref once readable, "
        "and tracer/utils/session.py builds the SQL and hydrates the refs "
        "under one read state (hydrate_refs); a message that cannot be "
        "rebuilt is None, listed as unavailable and never matched by a "
        "message filter; too many items queries or a failed read give no "
        "arrows; with no message filter or sort the stored input is selected "
        "and never read"
    ),
    "tracer/services/clickhouse/v2/query_builders/session_detail.py": (
        "each trace's message pair (its root, or its first LLM span with "
        "content) is packed with the pointer columns once readable; the session "
        "detail view (tracer/views/trace_session.py) builds the SQL under one "
        "read_state_snapshot and hydrates with hydrate_span_dicts, and a side "
        "that cannot be rebuilt is marked content_unavailable; the only content "
        "predicates are emptiness tests, which a preview answers exactly"
    ),
    "tracer/services/clickhouse/v2/query_builders/span_list.py": (
        "build_content_query selects input, output and attributes_extra from a "
        "runtime latest-state source and, with include_trajectory, the pointer "
        "columns once readable; both span list reads in "
        "tracer/views/observation_span.py pass include_trajectory and hydrate "
        "with hydrate_span_dicts (attr_key attributes_extra) under one "
        "read_state_snapshot, so a side that cannot be rebuilt is marked "
        "content_unavailable (the CSV prefixes its preview); content filters "
        "and sorts compile through ClickHouseFilterBuilderV2, which reads the "
        "logical text or refuses (503)"
    ),
    "tracer/services/clickhouse/v2/validate.py": (
        "Layer B selects CH_INSERT_COLUMNS (input, output, attributes_extra) "
        "plus the pointer columns once readable; items_v1 rows are compared by "
        "their rebuilt content (hydrate_span_dicts) and a row whose content "
        "cannot be rebuilt fails as content_unavailable"
    ),
    "tracer/services/public_query/builder.py": (
        "build_public_content selects input and output from a runtime "
        "latest-state source with no pointer columns; the public runs and "
        "traces reads (tracer/services/public_query/service.py _content_map) "
        "refuse before that statement when inputs or outputs are selected "
        "while readable in a project that can hold compacted rows (the kill "
        "switch refuses there too), raising ReadDeadlineExceeded, which the "
        "public views answer 503; an attributes-only select reads the typed "
        "maps, which are never compacted; NOT_READY keeps the statement "
        "unchanged"
    ),
}


def test_named_content_readers_have_a_recorded_disposition():
    missing = sorted(p for p in CONTENT_NAMED_HANDLING if not (FUTUREAGI / p).is_file())
    assert not missing, "named modules moved or were removed:\n" + "\n".join(missing)
    assert not set(CONTENT_NAMED_HANDLING) & set(CONTENT_READY_HANDLING)
