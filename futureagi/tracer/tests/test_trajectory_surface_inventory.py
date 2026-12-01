"""Every SQL reader of ``attributes_extra`` is registered with its READY-mode
handling.

On an items_v1 span the collector removes the promoted content attribute
from ``attributes_extra`` and writes four sentinel keys. Any SQL that reads
``attributes_extra`` (or its legacy name ``span_attributes_raw``) by key can
therefore miss a value or expose a sentinel once the trajectory store is
readable. The scan finds every non-test module whose string literals (f-string
text included) name the column next to SQL; each must appear below with how
it behaves while READY. A new reader fails this test until someone decides.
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
_SKIPPED_DIRS = {"node_modules", "__pycache__", "venv", "site-packages"}

HYDRATED = "full rows; Python hydration restores or hides sentinels (RD-4/RD-13)"
LEGACY = (
    "base class of the v2 builder of the same name, whose entry is the READY "
    "handling; not reviewed separately"
)

READY_HANDLING: dict[str, str] = {
    "ee/agenthub/insights/evidence.py": (
        "identity chars read the envelope il; extra_rest drops the four "
        "sentinels on items_v1 rows; content is hydrated in Python"
    ),
    "model_hub/services/skills_hub/v12/trace_source.py": (
        "skill capture reads one span's input, output and attributes_extra "
        "without hydration (gap: on an items_v1 span these are previews and "
        "sentinels; it must hydrate or refuse before the read state is READY)"
    ),
    "tracer/benchmarks/skills_cohort_summary_benchmark.py": (
        "test-VM benchmark seed: its INSERT ... SELECT FROM numbers() writes "
        "synthetic attributes_extra into an owned test database that is "
        "dropped on exit; it never reads attributes_extra from a live store "
        "(the cohort SQL it times is trace_skills, registered below)"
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
        "projects attributes_extra for the normalized voice value expressions; "
        "not reviewed beyond that (gap)"
    ),
    "tracer/services/clickhouse/query_builders/filters.py": (
        "base class of the v2 builder of the same name; its own SQL reads only "
        "the fixed fi.skills.version_ids key, never a promoted key"
    ),
    "tracer/services/clickhouse/query_builders/latest_filter_predicates.py": (
        "JSON array/map filters on a promoted key or sentinel refuse (503); "
        "scalar plans read typed maps, which are never compacted"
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
        "simulator lookup reads the fixed fi.simulator.call_execution_id key; "
        "the rest of the module is not reviewed (gap)"
    ),
    "tracer/services/clickhouse/v2/physical_span_detail_reads.py": HYDRATED,
    "tracer/services/clickhouse/v2/query_builders/filters.py": (
        "content and length filters read the logical text and il "
        "(trajectory_sql); JSON attribute shapes go through "
        "latest_filter_predicates"
    ),
    "tracer/services/clickhouse/v2/query_builders/session_list.py": (
        "message filters and sorts refuse (503); the page hydration selects "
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
        "marked content_unavailable"
    ),
    "tracer/services/clickhouse/v2/trace_detail_reads.py": HYDRATED,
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


def _sql_readers() -> set[str]:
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
            if any(
                _TOKEN.search(text) and _SQL.search(text) for text in _literals(tree)
            ):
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


# Modules the plan named as attribute-filter compilers that the scan above does
# not match (they hold no attributes_extra SQL literal of their own). Each one's
# READY-mode handling is recorded here; the test pins that they still exist.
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
}


def test_plan_named_attribute_compilers_have_a_recorded_disposition():
    missing = sorted(p for p in PLAN_NAMED_HANDLING if not (FUTUREAGI / p).is_file())
    assert not missing, "named modules moved or were removed:\n" + "\n".join(missing)
    assert not set(PLAN_NAMED_HANDLING) & set(READY_HANDLING)
