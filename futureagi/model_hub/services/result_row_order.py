"""The place a results row has in its dataset.

A dataset names its rows by their stored order ("Row 12" is ``Row.order`` 11), and
the create wizard does too. An example's id is made from the row's id, so its order
says nothing about the row.
"""

from model_hub.models.develop_dataset import Row
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeExperimentSnapshot,
)


def in_dataset_order(version_id, examples):
    """The examples of one dataset version as [(example, position)], in row order.

    ``position`` is 0-based and keeps its gaps: a run on rows 3 and 7 shows rows 3
    and 7. In turn it is the order the experiment's snapshot recorded, that of the
    dataset's row (a deleted one too), and that saved with the version. Uploaded
    examples that never were dataset rows follow, in the order they were saved
    (``example_order.EXAMPLE_ORDER``; an example id is random). When two rows share
    an order, which only old data has, all are counted from 1 instead, so that a
    number names one row.

    Needs ``example_id``, ``legacy_row_id``, ``metadata`` and ``created_at``. Reads
    at most three times, whatever the number of examples.
    """
    recorded = {}
    snapshot_id = (
        NativeExperimentSnapshot.objects.filter(dataset_version_id=version_id)
        .order_by("created_at", "id")
        .values_list("id", flat=True)
        .first()
    )
    if snapshot_id is not None:
        recorded = dict(
            NativeExampleBinding.objects.filter(snapshot_id=snapshot_id).values_list(
                "version_item_id", "row_order"
            )
        )
    legacy_ids = [
        example.legacy_row_id
        for example in examples
        if example.legacy_row_id and example.pk not in recorded
    ]
    rows = (
        dict(Row.all_objects.filter(pk__in=legacy_ids).values_list("id", "order"))
        if legacy_ids
        else {}
    )

    def order_of(example):
        order = recorded.get(example.pk, rows.get(example.legacy_row_id))
        saved = example.metadata if isinstance(example.metadata, dict) else {}
        if order is None and saved.get("row_id"):
            # A saved table version keeps {row_id, order, ...} of its rows.
            order = saved.get("order")
        return order if type(order) is int and order >= 0 else None

    def saved_place(example):
        return example.created_at, str(example.pk)

    orders = {example.pk: order_of(example) for example in examples}
    numbered = sorted(
        (example for example in examples if orders[example.pk] is not None),
        key=lambda example: (orders[example.pk], *saved_place(example)),
    )
    uploaded = sorted(
        (example for example in examples if orders[example.pk] is None),
        key=saved_place,
    )
    places = [orders[example.pk] for example in numbered]
    if len(set(places)) != len(places):
        places = list(range(len(places)))
    start = places[-1] + 1 if places else 0
    places += range(start, start + len(uploaded))
    return list(zip([*numbered, *uploaded], places, strict=True))
