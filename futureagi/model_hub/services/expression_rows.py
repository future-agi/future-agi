"""Dataset-bound expression inputs and the shared table/row predicate."""

from itertools import chain, islice
from typing import Any

from django.db import DatabaseError

from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadline,
    BoundedDatasetReadDeadlineExceeded,
    bounded_dataset_read,
)
from model_hub.services.dataset_splits import memberships
from model_hub.services.expression_language import Expression, ExpressionError


def row_fields(dataset, batch, expression):
    splits: dict[Any, list[str]] = {}
    if "system:split" in expression.builtins:
        for row_id, name in (
            memberships(dataset)
            .filter(row_id__in=[row.id for row in batch])
            .order_by("split_id")
            .values_list("row_id", "split__name")
        ):
            splits.setdefault(row_id, []).append(name)
    values = {}
    for row in batch:
        metadata = row.metadata if isinstance(row.metadata, dict) else {}
        tags = metadata.get("tags") or []
        if isinstance(tags, str):
            tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
        elif not isinstance(tags, list):
            tags = [tags]
        fields = {
            "system:row": row.order + 1,
            "system:id": str(row.id),
            "system:tags": tags,
            "system:split": splits.get(row.id, []),
        }
        values[row.id] = {key: fields[key] for key in expression.builtins}
    return values


def validate_expression_filter(config):
    value = config.get("filter_value")
    if (
        config.get("filter_type") != "text"
        or config.get("filter_op") != "equals"
        or not isinstance(value, str)
    ):
        raise ExpressionError("Invalid expression filter.")
    return value


def filter_expression_rows(cells, rows, config, columns_map, *, deadline=None):
    deadline = deadline or BoundedDatasetReadDeadline.start()
    try:
        # Live table GETs are autocommit. Keep SET LOCAL and every scan query
        # in this transaction, without wrapping the rest of the live read.
        with bounded_dataset_read():
            return _filter_expression_rows(cells, rows, config, columns_map, deadline)
    except DatabaseError as exc:
        cause = exc.__cause__ or exc
        code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
        if code == "57014":
            raise BoundedDatasetReadDeadlineExceeded(
                "The dataset read deadline was exceeded."
            ) from exc
        raise


def _batches(query, deadline):
    iterator = query.iterator(chunk_size=100)
    try:
        while True:
            # Refresh the remaining budget before each server-side cursor fetch.
            deadline.before_query()
            batch = list(islice(iterator, 100))
            deadline.checkpoint()
            if not batch:
                return
            yield batch
    finally:
        iterator.close()


def _filter_expression_rows(cells, rows, config, columns_map, deadline):
    # Import here: materialization also uses row_fields without a service cycle.
    from model_hub.services.expression_columns import decoded

    deadline.before_query()
    columns = list(columns_map.values())
    first = None if columns else rows.select_related("dataset").first()
    dataset = columns[0].dataset if columns else first.dataset if first else None
    expression = Expression(
        validate_expression_filter(config),
        columns,
        roles=dataset.column_config if dataset else {},
        column_errors=False,
        order=dataset.column_order if dataset else (),
    )
    matching = []
    for batch in _batches(rows.order_by("order", "id"), deadline):
        deadline.before_query()
        inputs = row_fields(dataset, batch, expression)
        query = cells.filter(
            row_id__in=[row.id for row in batch],
            column_id__in=expression.reads,
            dataset=dataset,
            row__dataset=dataset,
            column__dataset=dataset,
            deleted=False,
            row__deleted=False,
            column__deleted=False,
        )
        size = 0
        for cell in chain.from_iterable(_batches(query, deadline)):
            deadline.checkpoint()
            size += len((cell.value or "").encode("utf-8"))
            if size > 16 * 1024 * 1024:
                raise ExpressionError("Expression input batch exceeds 16 MiB.")
            key = str(cell.column_id)
            inputs[cell.row_id][key] = decoded(
                cell.value if cell.status == "pass" else None,
                columns_map[key].data_type,
            )
        for row in batch:
            deadline.checkpoint()
            if expression.evaluate(
                inputs[row.id], predicate=True, checkpoint=deadline.checkpoint
            ):
                matching.append(row.id)
    return rows.filter(id__in=matching)
