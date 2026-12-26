"""Dataset-bound expression inputs and the shared table/row predicate."""

from itertools import chain, groupby, islice
from operator import itemgetter
from typing import Any

from django.db import DatabaseError

from model_hub.models.develop_dataset import Cell
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadline,
    BoundedDatasetReadDeadlineExceeded,
    bounded_dataset_read,
    rows_with_ids,
    statement_timed_out,
    uuid_array,
)
from model_hub.services.dataset_row_state import user_metadata
from model_hub.services.dataset_splits import memberships
from model_hub.services.expression_language import Expression, ExpressionError

ROW_BATCH = 1000
CELL_BATCH = 500


def row_fields(dataset, batch, expression):
    if not expression.builtins:
        return {row.id: {} for row in batch}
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
        # The tags the grid shows: saved under the user's metadata.
        metadata = row.metadata if isinstance(row.metadata, dict) else {}
        tags = user_metadata(metadata).get("tags") or []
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


def filter_expression_rows(rows, config, columns_map, *, deadline=None):
    deadline = deadline or BoundedDatasetReadDeadline.start()
    try:
        # Live table GETs are autocommit. Keep SET LOCAL and every scan query
        # in this transaction, without wrapping the rest of the live read.
        with bounded_dataset_read():
            return _filter_expression_rows(rows, config, columns_map, deadline)
    except DatabaseError as exc:
        if statement_timed_out(exc):
            raise BoundedDatasetReadDeadlineExceeded(
                "The dataset read deadline was exceeded."
            ) from exc
        raise


def _batches(query, deadline, size):
    iterator = query.iterator(chunk_size=size)
    try:
        while True:
            # Refresh the remaining budget before each server-side cursor fetch.
            deadline.before_query()
            batch = list(islice(iterator, size))
            deadline.checkpoint()
            if not batch:
                return
            yield batch
    finally:
        iterator.close()


def _filter_expression_rows(rows, config, columns_map, deadline):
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

    def keep(row_id, values):
        if expression.evaluate(values, predicate=True, checkpoint=deadline.checkpoint):
            matching.append(row_id)

    kinds = {column.id: (str(column.id), column.data_type) for column in columns}
    # The row's own fields are read only for an expression that names one.
    needed = ("id", "order", "metadata") if expression.builtins else ("id",)
    fields = rows.order_by("order", "id").values_list(*needed, named=True)
    for batch in _batches(fields, deadline, ROW_BATCH):
        deadline.before_query()
        inputs = row_fields(dataset, batch, expression)
        # The rows and columns are the authorized ones already. Asking for their
        # cells through the caller's queryset would scope them again by every row
        # of the dataset, once a batch. A row's cells arrive together and are
        # dropped once it is answered.
        query = (
            Cell.no_workspace_objects.filter(
                row_id__in=uuid_array(row.id for row in batch),
                column_id__in=expression.reads,
                deleted=False,
            )
            .order_by("row_id", "created_at", "id")
            .values_list("row_id", "column_id", "value", "status")
        )
        read = chain.from_iterable(_batches(query, deadline, CELL_BATCH))
        for row_id, row_cells in groupby(read, key=itemgetter(0)):
            values, size = inputs.pop(row_id), 0
            for _row, column_id, value, status in row_cells:
                size += len((value or "").encode("utf-8"))
                if size > 16 * 1024 * 1024:
                    raise ExpressionError("An expression input row exceeds 16 MiB.")
                key, data_type = kinds[column_id]
                values[key] = decoded(value if status == "pass" else None, data_type)
            keep(row_id, values)
        # Rows with none of the cells the expression reads.
        for row_id, values in inputs.items():
            keep(row_id, values)
    return rows_with_ids(rows, matching)
