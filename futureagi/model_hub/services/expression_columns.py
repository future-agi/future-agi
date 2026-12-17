"""Atomic expression-column materialization over live, scoped dataset cells."""

import hashlib
import json
from itertools import islice
from typing import Any

from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.expression_language import Expression, ExpressionError, text
from model_hub.services.expression_rows import row_fields
from model_hub.views.develop_dataset import _request_dataset_queryset
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)
from tfc.permissions.utils import get_effective_workspace_level


def scoped_dataset(request, dataset_id, *, write=False, lock=False):
    """The caller's dataset in the active organization and workspace, or 404."""
    organization = getattr(request, "organization", None) or get_current_organization()
    workspace = getattr(request, "workspace", None) or get_current_workspace()
    if (
        not organization
        or not workspace
        or workspace.organization_id != organization.id
    ):
        raise PermissionDenied("An active organization and workspace are required.")
    level = get_effective_workspace_level(
        request.user, workspace.id, organization=organization
    )
    if level is None or (write and level < Level.MEMBER):
        raise PermissionDenied(
            "Workspace write access required."
            if write
            else "Workspace access required."
        )
    # The same datasets the grid lists for this request: this workspace, and
    # in the default workspace the organization's datasets without one.
    datasets = _request_dataset_queryset(request)
    if lock:
        datasets = datasets.select_for_update(of=("self",))
    dataset = get_object_or_404(datasets, id=dataset_id)
    if (
        write
        and dataset.workspace_id is None
        and not request.user.can_write_to_workspace(workspace)
    ):
        raise PermissionDenied("Workspace write access required.")
    return dataset


def live_rows(dataset):
    return Row.no_workspace_objects.filter(dataset=dataset, deleted=False)


def decoded(value, data_type):
    if value is None or data_type == "text":
        return value
    if data_type == "boolean" and isinstance(value, str):
        if value.lower() in ("true", "passed", "pass"):
            return True
        if value.lower() in ("false", "failed", "fail"):
            return False
    if data_type in ("integer", "float", "boolean", "json", "array"):
        try:
            return json.loads(value, parse_constant=lambda _: None)
        except (ValueError, TypeError, RecursionError):
            return None
    return value


def value_type(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "integer" if value.is_integer() else "float"
    return "json" if isinstance(value, (dict, list)) else "text"


@transaction.atomic
def materialize(request, dataset_id, data):
    preview = data["dry_run"]
    dataset = scoped_dataset(request, dataset_id, write=not preview, lock=not preview)
    if (
        not preview
        and dataset.workspace_id
        and not request.user.can_write_to_workspace(dataset.workspace)
    ):
        raise PermissionDenied("Workspace write access required.")
    columns = list(Column.no_workspace_objects.filter(dataset=dataset, deleted=False))
    editing = None
    if data.get("column_id"):
        editing = next((c for c in columns if c.id == data["column_id"]), None)
        if editing is None or (editing.metadata or {}).get("kind") != "expression":
            raise Http404("Expression column not found")
    others = [c for c in columns if c != editing]
    expression = Expression(
        data["expr"], others, roles=dataset.column_config, order=dataset.column_order
    )
    name = data.get("name", data.get("new_column_name", "")).strip()
    if not preview:
        if not name:
            raise ExpressionError("Column name is required")
        if any(c.name == name for c in others):
            raise ExpressionError(f"A column named “{name}” already exists.")
    column = editing
    if not preview and column is None:
        column = Column.no_workspace_objects.create(
            dataset=dataset, name=name, data_type="text", source="OTHERS"
        )
    metadata = {
        "kind": "expression",
        "new_column_name": name,
        "expr": data["expr"],
        "reads": sorted(expression.reads),
    }
    types: set[str | None] = set()
    previews: list[dict[str, Any]] = []
    count = 0
    source_types = {str(c.id): c.data_type for c in others}
    rows = live_rows(dataset).order_by("order", "id")
    if not preview:
        rows = rows.select_for_update(of=("self",))
    iterator = rows.iterator(chunk_size=100)
    while batch := list(islice(iterator, 100)):
        row_ids = [row.id for row in batch]
        builtins = row_fields(dataset, batch, expression)
        selected = list(expression.reads) + ([str(editing.id)] if editing else [])
        query = Cell.no_workspace_objects.filter(
            dataset=dataset,
            row_id__in=row_ids,
            row__dataset=dataset,
            column_id__in=selected,
            column__dataset=dataset,
            deleted=False,
        )
        if not preview:
            query = query.select_for_update(of=("self",))
        values: dict[Any, dict[str, Any]] = {}
        existing: dict[Any, Cell] = {}
        size = 0
        for cell in query.iterator(chunk_size=100):
            size += len((cell.value or "").encode("utf-8"))
            if size > 16 * 1024 * 1024:
                raise ExpressionError("Expression input batch exceeds 16 MiB.")
            if editing and cell.column_id == editing.id:
                existing[cell.row_id] = cell
            else:
                key = str(cell.column_id)
                values.setdefault(cell.row_id, {})[key] = decoded(
                    cell.value if cell.status == "pass" else None, source_types[key]
                )
        creates: list[Cell] = []
        updates: list[Cell] = []
        for row in batch:
            inputs = {key: values.get(row.id, {}).get(key) for key in expression.reads}
            inputs.update(builtins[row.id])
            fingerprint = hashlib.sha256(
                json.dumps(
                    [data["expr"], inputs], sort_keys=True, ensure_ascii=True
                ).encode()
            ).hexdigest()
            previous = existing.get(row.id)
            changed = (
                previous is None
                or (previous.column_metadata or {}).get("expression_input")
                != fingerprint
            )
            scope = data["scope"]
            run = (
                preview
                or not editing
                or scope == "all"
                or (scope == "changed" and changed)
                or (
                    scope == "failed"
                    and previous is not None
                    and previous.status == "error"
                )
            )
            value = (
                expression.evaluate(inputs)
                if run
                else decoded(previous.value, editing.data_type if editing else "text")
                if previous
                else None
            )
            types.add(value_type(value))
            output = text(value)
            if len(output.encode("utf-8")) > 1024 * 1024:
                raise ExpressionError("Expression output exceeds 1 MiB.")
            if preview:
                if len(previews) < data["first_n_rows"]:
                    previews.append(
                        {
                            "row_id": str(row.id),
                            "row_number": row.order + 1,
                            "output": output,
                            "status": "pass",
                            "error": None,
                        }
                    )
                continue
            if not run:
                continue
            count += 1
            cell = previous or Cell(dataset=dataset, column=column, row=row)
            cell.value = None if value is None else output
            cell.status = "pass"
            cell.column_metadata = {
                **(cell.column_metadata or {}),
                "expression_input": fingerprint,
            }
            cell.updated_at = timezone.now()
            (updates if previous else creates).append(cell)
        if creates:
            Cell.no_workspace_objects.bulk_create(creates, batch_size=100)
        if updates:
            Cell.no_workspace_objects.bulk_update(
                updates,
                ["value", "status", "column_metadata", "updated_at"],
                batch_size=100,
            )
    kinds = {kind for kind in types if kind is not None}
    data_type = (
        next(iter(kinds))
        if len(kinds) == 1
        else ("float" if kinds and kinds <= {"integer", "float"} else "text")
    )
    if preview:
        return {"preview_results": previews, "data_type": data_type}
    # Not a preview: the column was created above or is the one being edited.
    assert column is not None
    column.name, column.data_type, column.metadata = name, data_type, metadata
    column.save(update_fields=["name", "data_type", "metadata", "updated_at"])
    order = list(dataset.column_order or [])
    config = dict(dataset.column_config or {})
    if not editing:
        order.append(str(column.id))
        config[str(column.id)] = {"is_visible": True, "is_frozen": None}
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        column_order=order, column_config=config, updated_at=timezone.now()
    )
    result = {
        "message": "Column added successfully",
        "column_id": str(column.id),
        "cells": count,
        "data_type": data_type,
    }
    if editing:
        result.update(
            {
                "name": name,
                "scope": data["scope"],
                "rows": count,
                "message": (
                    f"Re-running {count} row{'s' if count != 1 else ''}"
                    if count
                    else "No rows match that scope"
                ),
            }
        )
    return result
