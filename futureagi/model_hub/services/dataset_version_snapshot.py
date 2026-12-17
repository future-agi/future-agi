"""Bounded frozen-row decoding shared by historical table and row readers."""

from django.db import connection
from django.db.models import BigIntegerField, Count, F, Func, Max, Sum, TextField
from django.db.models.functions import Cast, Coalesce

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Column, Row
from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadLimitExceeded,
    assert_bounded_projection,
    bounded_dataset_read,
)
from model_hub.services.dataset_read_limits import DATASET_READ_LIMITS as LIMITS


@bounded_dataset_read()
def version_history(target, deadline):
    """Only identities, never all history's JSON; numbers include hidden versions."""
    deadline.before_query()
    versions = list(
        DatasetVersion.all_objects.filter(
            dataset_id=target.dataset_id,
            organization_id=target.organization_id,
            workspace_id=target.workspace_id,
        )
        .only("id", "dataset_id", "organization_id", "workspace_id", "deleted")
        .order_by("created_at", "id")[: LIMITS.interactive_max_offset_rows + 1]
    )
    if len(versions) > LIMITS.interactive_max_offset_rows:
        raise BoundedDatasetReadLimitExceeded("Dataset version history is too large.")
    deadline.checkpoint()
    return versions


class SnapshotReader:
    def __init__(self, deadline):
        self.deadline = deadline
        self.work = self.bytes = 0
        self.cache = {}

    def preflight(self, queryset, fields, *, schema=False):
        """Measure JSON in SQL before the driver or ORM materializes it."""
        length = "OCTET_LENGTH" if connection.vendor == "postgresql" else "LENGTH"
        sizes = [
            Coalesce(
                Func(
                    Cast(F(field), TextField()),
                    function=length,
                    output_field=BigIntegerField(),
                ),
                0,
            )
            for field in fields
        ]
        self.deadline.before_query()
        stats = (
            queryset.order_by()
            .annotate(_bytes=sum(sizes))
            .aggregate(
                count=Count("pk"),
                size=Sum("_bytes"),
                largest=Max("_bytes"),
            )
        )
        if schema:
            assert_bounded_projection(column_count=stats["count"], page_row_count=1)
        self.work += stats["count"]
        self.bytes += stats["size"] or 0
        ceiling = (
            LIMITS.exact_max_schema_bytes
            if schema
            else (LIMITS.exact_max_cell_variable_bytes)
        )
        if (
            self.work > LIMITS.exact_max_cells
            or self.bytes > LIMITS.exact_max_cell_variable_bytes
            or (stats["largest"] or 0) > ceiling
        ):
            raise BoundedDatasetReadLimitExceeded(
                "Historical snapshot exceeds the bounded projection limit."
            )
        self.deadline.checkpoint()
        return stats["count"]

    def read(self, version):
        if version is None:
            return {}, []
        if version.id in self.cache:
            return self.cache[version.id]
        with bounded_dataset_read():
            return self._read(version)

    def _read(self, version):
        self.deadline.checkpoint()
        versions = DatasetVersion.all_objects.filter(pk=version.id)
        self.preflight(versions, ("metadata",), schema=True)
        self.deadline.before_query()
        meta = versions.values_list("metadata", flat=True).get() or {}
        canonical = meta.get("snapshot_format") == "dataset-rows-v1"
        items = version.items.filter(deleted=False)
        count = self.preflight(items, ("input", "expected", "metadata"))
        natives = NativeExperimentSnapshot.objects.filter(
            dataset_version=version,
            experiment__dataset_id=version.dataset_id,
        )
        self.preflight(natives, ("column_map",), schema=True)
        self.deadline.before_query()
        native = natives.order_by("created_at", "id").first()
        columns = meta.get("columns", []) if canonical else []
        bindings = {}
        if native:
            self.deadline.before_query()
            bindings = {
                link.version_item_id: link
                for link in native.examples.order_by("id")[: count + 1]
            }
            if len(bindings) > count:
                raise BoundedDatasetReadLimitExceeded("Ambiguous native snapshot.")
            if not canonical:
                copied = Column.all_objects.filter(
                    dataset_id=native.snapshot_dataset_id,
                    id__in=native.column_map.values(),
                )
                self.preflight(copied, ("name", "metadata"), schema=True)
                self.deadline.before_query()
                reverse = {v: k for k, v in native.column_map.items()}
                columns = [
                    {**col, "id": reverse[str(col["id"])]}
                    for col in copied.values(
                        "id", "name", "data_type", "source", "metadata"
                    )
                ]
        assert_bounded_projection(
            column_count=max(1, len(columns)), page_row_count=count
        )
        self.deadline.before_query()
        items = list(items.order_by("created_at", "id"))
        legacy_ids = [
            item.legacy_row_id
            for item in items
            if item.legacy_row_id
            and item.id not in bindings
            and type((item.metadata or {}).get("order")) is not int
        ]
        legacy = {}
        if legacy_ids:
            self.deadline.before_query()
            legacy = dict(
                Row.all_objects.filter(
                    dataset_id=version.dataset_id,
                    id__in=legacy_ids,
                ).values_list("id", "order")
            )
        result = {}
        for item in items:
            self.deadline.checkpoint()
            binding = bindings.get(item.id)
            # Raw explicit items have no reserved payload keys. Native Row.metadata
            # is already the state, even when it contains a nested 'metadata' key.
            envelope = canonical or binding is not None
            values = item.input
            if envelope and isinstance(values, dict):
                values = values.get("values", values)
            values = values if isinstance(values, dict) else {"input": values}
            saved = item.metadata or {}
            state = saved.get("metadata", {}) if canonical else saved
            state = state if isinstance(state, dict) else {}
            if canonical:
                state = {
                    **state,
                    **{
                        key: saved[key]
                        for key in ("created_at", "updated_at")
                        if key in saved
                    },
                }
            row_id = saved.get("row_id") if canonical else None
            row_id = row_id or (
                binding.source_row_id
                if binding
                else item.legacy_row_id or item.example_id
            )
            order = (
                binding.row_order
                if binding and not canonical
                else (saved.get("order", legacy.get(item.legacy_row_id)))
            )
            splits = (
                saved.get("split_ids", [])
                if canonical
                else (state.get("split_ids", []))
            )
            assert_bounded_projection(column_count=len(values), page_row_count=count)
            self.work += len(values)
            if self.work > LIMITS.exact_max_cells:
                raise BoundedDatasetReadLimitExceeded("Historical work limit exceeded.")
            result[item.example_id] = {
                "values": values,
                "expected": item.expected,
                "order": order if type(order) is int else None,
                "row_id": str(row_id),
                "metadata": state,
                "splits": sorted(set(map(str, splits)))
                if isinstance(splits, list)
                else [],
                "status": state.get("status", "approved"),
            }
        # Explicit inputs without a captured schema use their own keys, not live
        # Column definitions that could rename/retype history after capture.
        if not canonical and not native:
            keys = sorted({key for row in result.values() for key in row["values"]})
            columns = [
                {"id": key, "name": key, "data_type": "text", "source": "others"}
                for key in keys
            ]
        self.deadline.checkpoint()
        self.cache[version.id] = result, columns
        return result, columns
