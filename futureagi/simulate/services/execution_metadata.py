"""Locked, merge-safe updates to ``TestExecution.execution_metadata``.

Concurrent writers (hosted-harness result-sink stamping, run-budget tracking,
eval progress stamps, column-order saves, tool-eval column discovery, and
re-grades) all store keys in ``TestExecution.execution_metadata``. Updating
through a stale in-memory instance drops sibling keys written after the row
was loaded. These helpers follow the lock-and-re-read pattern from
``simulate.views.run_test._save_column_order`` so every writer merges only its
own keys into the freshly locked row.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from django.db import transaction

from simulate.models import TestExecution


def _tool_column_name(col: Any) -> str | None:
    if not isinstance(col, dict):
        return None
    if col.get("type") != "tool_evaluation":
        return None
    name = col.get("column_name") or col.get("columnName")
    return name if isinstance(name, str) and name else None


def merge_execution_column_order(
    test_execution: TestExecution,
    build_column_order: Callable[[list[Any]], list[Any]],
) -> dict[str, Any]:
    """Lock ``test_execution``, re-read its stored ``execution_metadata``,
    replace only ``column_order`` using ``build_column_order(current_order)``,
    save, and copy the merged dict back onto ``test_execution``.

    Leaves every other metadata key (``result_sink``, ``run_budget``,
    ``grading_snapshot``, ``Provider``, etc.) intact.
    """
    with transaction.atomic():
        current = (
            TestExecution.all_objects.select_for_update()
            .only("execution_metadata")
            .get(pk=test_execution.pk)
        )
        stored = current.execution_metadata
        metadata: dict[str, Any] = dict(stored) if isinstance(stored, dict) else {}
        stored_order = metadata.get("column_order")
        current_order: list[Any] = (
            list(stored_order) if isinstance(stored_order, list) else []
        )
        metadata["column_order"] = build_column_order(current_order)
        current.execution_metadata = metadata
        current.save(update_fields=["execution_metadata"])
    test_execution.execution_metadata = metadata
    return metadata


def append_tool_columns_to_execution_metadata(
    test_execution: TestExecution,
    new_tool_columns: Sequence[Mapping[str, object]],
) -> dict[str, Any]:
    """Append newly discovered ``tool_evaluation`` columns onto the freshly
    locked ``TestExecution`` row without clobbering sibling metadata keys or
    columns added concurrently by another worker."""

    def _merge(current_order: list[Any]) -> list[Any]:
        existing_names = {
            name
            for col in current_order
            if (name := _tool_column_name(col)) is not None
        }
        merged = list(current_order)
        for col_def in new_tool_columns:
            col_name = _tool_column_name(col_def)
            if col_name is not None and col_name in existing_names:
                continue
            merged.append(dict(col_def))
            if col_name is not None:
                existing_names.add(col_name)
        return merged

    return merge_execution_column_order(test_execution, _merge)


def replace_tool_columns_in_execution_metadata(
    test_execution: TestExecution,
    consolidated_tool_columns: Sequence[Mapping[str, object]],
) -> dict[str, Any]:
    """Replace only ``tool_evaluation`` entries in ``column_order`` on the
    freshly locked ``TestExecution`` row, keeping non-tool columns and all
    other ``execution_metadata`` keys intact."""

    def _replace(current_order: list[Any]) -> list[Any]:
        non_tool_columns = [
            col
            for col in current_order
            if not (isinstance(col, dict) and col.get("type") == "tool_evaluation")
        ]
        return non_tool_columns + [dict(col) for col in consolidated_tool_columns]

    return merge_execution_column_order(test_execution, _replace)
