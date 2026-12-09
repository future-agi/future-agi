from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, JSONObject

from model_hub.models.dataset_versions import DatasetVersionItem


def version_count_annotations():
    items = DatasetVersionItem.objects.filter(deleted=False)
    parent = items.filter(
        dataset_version_id=OuterRef(OuterRef("parent_version_id")),
        example_id=OuterRef("example_id"),
    )
    after = items.filter(dataset_version_id=OuterRef("pk")).annotate(
        payload=JSONObject(input="input", expected="expected"),
        in_parent=Exists(parent),
        same=Exists(
            parent.annotate(
                payload=JSONObject(input="input", expected="expected"),
            ).filter(payload=OuterRef("payload"))
        ),
        same_splits=Exists(
            parent.filter(
                metadata__split_ids=OuterRef("metadata__split_ids"),
            )
        ),
    )
    before = items.filter(dataset_version_id=OuterRef("parent_version_id"))
    present = items.filter(
        dataset_version_id=OuterRef(OuterRef("pk")),
        example_id=OuterRef("example_id"),
    )
    queries = {
        "added": after.filter(in_parent=False),
        "modified": after.filter(in_parent=True, same=False),
        "deleted": before.annotate(present=Exists(present)).filter(present=False),
        "split_changes": after.filter(
            Q(
                in_parent=True,
                same_splits=False,
                dataset_version__parent_version__metadata__snapshot_format="dataset-rows-v1",
            )
            | Q(
                in_parent=False,
                metadata__split_ids__0__isnull=False,
                metadata__restored_from__isnull=True,
            ),
            dataset_version__parent_version_id__isnull=False,
            dataset_version__metadata__snapshot_format="dataset-rows-v1",
        ),
    }
    return {
        "count_" + key: Coalesce(
            Subquery(
                query.order_by()
                .values("dataset_version_id")
                .annotate(total=Count("id"))
                .values("total")[:1]
            ),
            0,
        )
        for key, query in queries.items()
    }
