from __future__ import annotations

from collections.abc import Iterator, Sequence
from uuid import UUID

from django.db.models import QuerySet

from model_hub.models.develop_dataset import Cell, Dataset, Row


def lock_dataset_for_append(
    datasets: QuerySet[Dataset], dataset_id: UUID | str
) -> Dataset | None:
    return (
        datasets.select_for_update(of=("self",), no_key=True)
        .filter(id=dataset_id)
        .first()
    )


def live_rows_in_batches(
    row_ids: Sequence[UUID], batch_size: int = 1000
) -> Iterator[tuple[list[UUID], list[Cell]]]:
    """The rows still live, in the given order, each batch with its cells.

    Cells are read first: a row that is live after that had its cells then, so a
    row deleted meanwhile is left out instead of coming back without values.
    """
    for start in range(0, len(row_ids), batch_size):
        batch = row_ids[start : start + batch_size]
        cells = list(
            Cell.objects.filter(row_id__in=batch, deleted=False).select_related(
                "column"
            )
        )
        live = set(
            Row.objects.filter(id__in=batch, deleted=False).values_list("id", flat=True)
        )
        yield [row_id for row_id in batch if row_id in live], cells
