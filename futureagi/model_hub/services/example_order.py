"""The order of a dataset version's examples: the dataset's own row order.

An example id is a random UUID, so sorting by it shuffles the rows. Every read
that lists or numbers a version's examples uses this one order, so "Row 1" is
the dataset's first row in all of them, and is the row that the row number 1
names in an upload (``experiment_run_writes.build_example_lookup``). The results
views number the rows with ``result_row_order.in_dataset_order``, which also reads
the order an experiment's snapshot recorded.
"""

from __future__ import annotations

from uuid import UUID

from django.db.models import F, OuterRef, QuerySet, Subquery

from model_hub.models.dataset_versions import DatasetVersionItem

# An example without a dataset row comes last, in the order it was saved.
EXAMPLE_ORDER = ("legacy_row__order", "created_at", "id")


def run_items_in_dataset_order(
    items: QuerySet, dataset_version_id: UUID | None
) -> QuerySet:
    """Sort run items by their example's place in the version, then by trial.

    A run item names its example by id only (there is no foreign key), so the
    order is looked up. An item whose example is no longer in the version comes
    last. The order is total, so offset pages neither repeat nor skip an item.
    """
    example = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version_id=dataset_version_id,
        example_id=OuterRef("example_id"),
        deleted=False,
    )
    places = {
        f"_example_place_{n}": Subquery(example.values(field)[:1])
        for n, field in enumerate(EXAMPLE_ORDER)
    }
    ordered: QuerySet = items.annotate(**places).order_by(
        *(F(place).asc(nulls_last=True) for place in places),
        "example_id",
        "trial_number",
        "id",
    )
    return ordered
