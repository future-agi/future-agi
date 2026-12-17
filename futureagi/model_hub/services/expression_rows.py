"""Row-bound expression inputs: the row's number, id, tags and splits."""

from typing import Any

from model_hub.models.dataset_splits import DatasetSplitMembership


def memberships(dataset):
    return DatasetSplitMembership.objects.filter(
        split__dataset=dataset, row__dataset=dataset, row__deleted=False
    )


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
