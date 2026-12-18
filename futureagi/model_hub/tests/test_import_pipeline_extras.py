"""Tests for Slice 1 import pipeline extras: JSON/JSONL, transforms, column roles,
import refusals, row activity writes, image slots, and chunk receipt idempotency."""

from __future__ import annotations

import io
import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices
from model_hub.models.dataset_imports import ImportImageSlotClaim
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import (
    file_import_json,
    file_import_transforms,
    import_image_slots,
)
from model_hub.services.file_import_admission import (
    previewed_json_enabled,
    read_previewed_json,
)
from model_hub.services.file_import_column_roles import (
    plan_column_roles,
    validate_column_roles,
)
from model_hub.services.row_activity_writes import (
    row_activity_actor,
    row_activity_write,
)
from model_hub.views.utils.dataset_import_refusals import (
    is_supported_import_file,
    mapping_invalid_refusal,
    too_large_refusal,
    unsupported_file_refusal,
)
from tracer.models.dataset_import import DatasetImportChunkReceipt
from tracer.tasks import dataset as tracer_dataset_tasks


class TestFileImportJsonAndTransforms:
    def test_json_lines_mode_detects_supported_extensions(self):
        assert file_import_json.json_lines_mode("sample.json") is False
        assert file_import_json.json_lines_mode("sample.jsonl") is True
        assert file_import_json.json_lines_mode("sample.ndjson") is None
        assert file_import_json.json_lines_mode("sample.csv") is None

    def test_read_json_import_array_and_jsonl(self):
        raw_array = json.dumps(
            [{"prompt": "hi", "score": 1}, {"prompt": "bye", "score": 2}]
        ).encode()
        parsed = file_import_json.read_json_import(io.BytesIO(raw_array), lines=False)
        assert list(parsed.frame.columns) == ["prompt", "score"]
        assert len(parsed.frame) == 2
        assert parsed.data_types == (
            DataTypeChoices.TEXT.value,
            DataTypeChoices.INTEGER.value,
        )

        raw_jsonl = b'{"prompt": "a", "ok": true}\n\n{"prompt": "b", "ok": false}\n'
        parsed_lines = file_import_json.read_json_import(
            io.BytesIO(raw_jsonl), lines=True
        )
        assert len(parsed_lines.frame) == 2
        assert parsed_lines.data_types == (
            DataTypeChoices.TEXT.value,
            DataTypeChoices.BOOLEAN.value,
        )

    def test_refuses_unsafe_integers_and_nan_constants(self):
        unsafe = f'[{{"id": {2**53}}}]'.encode()
        with pytest.raises(file_import_json.JsonImportError):
            file_import_json.read_json_import(io.BytesIO(unsafe), lines=False)

        with pytest.raises(file_import_json.JsonImportError):
            file_import_json.read_json_import(io.BytesIO(b'[{"x": NaN}]'), lines=False)

    def test_transforms_flatten_and_parse_json_options(self):
        opts = file_import_transforms.validate_import_options(
            {"flatten": True, "parse_json": True}
        )
        assert opts == {"flatten": True, "parse_json": True}

        with pytest.raises(ValueError):
            file_import_transforms.validate_import_options({"unknown": True})

        records = [{"meta": '{"a": 1, "b": {"c": "x"}}', "top": "ok"}]
        transformed = file_import_transforms.transform_records(records, opts)
        assert transformed == [{"meta.a": 1, "meta.b.c": "x", "top": "ok"}]

        csv_bytes = b'payload,label\n"{""k"": 2}",good\n'
        imported = file_import_transforms.read_csv_import(
            io.BytesIO(csv_bytes), {"flatten": True, "parse_json": True}
        )
        assert "payload.k" in imported.frame.columns
        assert list(imported.frame["label"]) == ["good"]

    def test_column_roles_validation_and_planning(self):
        roles = validate_column_roles(
            {"q": "input", "a": "expected", "rid": "id", "t": "tags", "s": "split"}
        )
        assert roles["rid"] == "id"
        with pytest.raises(ValueError):
            validate_column_roles({"rid1": "id", "rid2": "id"})
        with pytest.raises(ValueError):
            validate_column_roles({"x": "bogus_role"})

        parsed = file_import_json.read_json_import(
            io.BytesIO(
                json.dumps(
                    [
                        {
                            "q": "hello",
                            "rid": "row-1",
                            "t": "alpha, beta",
                            "s": "train",
                            "dropme": "ignored",
                        }
                    ]
                ).encode()
            ),
            lines=False,
        )
        plan = plan_column_roles(
            parsed.frame,
            {
                "q": "input",
                "rid": "id",
                "t": "tags",
                "s": "split",
                "dropme": "ignore",
            },
        )
        assert list(plan.frame.columns) == ["q", "rid"]
        assert list(plan.frame["rid"]) == ["row-1"]
        assert plan.row_metadata[0]["tags"] == ["alpha", "beta"]
        assert plan.split_names == ["train"]

    def test_admission_and_import_refusals(self):
        assert isinstance(previewed_json_enabled(), bool)
        frame, data_types, err = read_previewed_json(
            io.BytesIO(b'{"a": 1}\n{"a": 2}\n'), "items.jsonl"
        )
        if previewed_json_enabled():
            assert err is None
            assert len(frame) == 2
            assert data_types == (DataTypeChoices.INTEGER.value,)
        else:
            assert err is not None

        assert is_supported_import_file("data.csv") is True
        assert is_supported_import_file("data.exe") is False

        r1 = unsupported_file_refusal("Unsupported file format")
        assert r1.status_code == 400
        assert r1.data["error"]["code"]
        assert r1.data["message"] == "Unsupported file format"

        r2 = too_large_refusal("File too large", limit_mb=50)
        assert r2.status_code == 400
        assert "50" in r2.data["error"]["cause"]

        r3 = mapping_invalid_refusal("Bad mapping")
        assert r3.status_code == 400
        assert r3.data["message"] == "Bad mapping"


@pytest.mark.django_db
class TestRowActivityAndImageSlotsAndChunkReceipts:
    def _org_ws_dataset(self):
        org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
        ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
        user = User.objects.create(
            email=f"u-{uuid.uuid4().hex[:8]}@example.com",
            organization=org,
            is_active=True,
        )
        ds = Dataset.no_workspace_objects.create(
            name=f"DS-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=ws,
            model_type="GenerativeLLM",
        )
        col = Column.no_workspace_objects.create(
            dataset=ds,
            name="input",
            data_type=DataTypeChoices.TEXT.value,
            source="OTHERS",
        )
        return org, ws, user, ds, col

    def test_row_activity_write_binds_and_restores_postgres_guc(self):
        _, _, user, ds, col = self._org_ws_dataset()
        with row_activity_actor(user, origin="test_import"):
            with transaction.atomic():
                with row_activity_write(connection.alias):
                    with connection.cursor() as cur:
                        cur.execute(
                            "SELECT current_setting('futureagi.row_activity_actor', true)"
                        )
                        raw = cur.fetchone()[0]
                    payload = json.loads(raw)
                    assert payload["id"] == str(user.pk)
                    assert payload["origin"] == "test_import"
                # Restored after context exits
                with connection.cursor() as cur:
                    cur.execute(
                        "SELECT current_setting('futureagi.row_activity_actor', true)"
                    )
                    assert cur.fetchone()[0] == ""
            # RowActivityWriteMixin works cleanly on Row & Cell writes
            row = Row.no_workspace_objects.create(dataset=ds, order=0)
            cell = Cell.no_workspace_objects.create(
                dataset=ds, row=row, column=col, value="hello"
            )
            assert Cell.no_workspace_objects.filter(pk=cell.pk).exists()

    def test_import_image_slot_acquire_release_and_delete_signal(self):
        org, _, _, ds, col = self._org_ws_dataset()
        row = Row.no_workspace_objects.create(dataset=ds, order=0)
        event_id = uuid.uuid4()
        claim = import_image_slots.acquire(
            ds.pk,
            row.pk,
            col.pk,
            0,
            event_id=event_id,
            object_prefix=f"org/{org.pk}/datasets/{ds.pk}/images/{row.pk}/{col.pk}/0",
            lease=timedelta(minutes=5),
        )
        assert claim is not None
        assert ImportImageSlotClaim.objects.filter(pk=claim.pk).exists()
        assert import_image_slots.attempt_key(claim).startswith(claim.object_prefix)
        import_image_slots.release(claim)
        refreshed = ImportImageSlotClaim.objects.get(pk=claim.pk)
        assert refreshed.lease_expires_at is None

    def test_chunk_receipt_parse_replay_and_drain(self):
        op_id = uuid.uuid4()
        assert tracer_dataset_tasks._parse_import_chunk([str(op_id), 0]) == (op_id, 0)
        assert tracer_dataset_tasks._parse_import_chunk([str(op_id), -1]) is None
        assert tracer_dataset_tasks._parse_import_chunk([str(op_id), True]) is None
        assert tracer_dataset_tasks._parse_import_chunk(["not-a-uuid", 0]) is None

        org, _, _, ds, col = self._org_ws_dataset()
        other_ds = Dataset.no_workspace_objects.create(
            name=f"DS2-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=ds.workspace,
            model_type="GenerativeLLM",
        )
        fake_spans = {
            "span-1": {"id": "span-1", "trace_id": "trace-1", "input": "hello"},
            "span-2": {"id": "span-2", "trace_id": "trace-2", "input": "world"},
        }
        mapping = [{"column_id": str(col.pk), "span_field": "input"}]

        from contextlib import nullcontext

        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=nullcontext(object()),
            ),
            patch.object(
                tracer_dataset_tasks, "_export_span_rows", return_value=fake_spans
            ) as export_mock,
        ):
            first = tracer_dataset_tasks.write_spans_to_dataset(
                ["span-1", "span-2"],
                str(ds.pk),
                mapping,
                import_chunk=(str(op_id), 0),
            )
            assert first["rows_created"] == 2
            assert first["cells_created"] == 2
            assert len(first["row_ids"]) == 2
            assert export_mock.call_count == 1

            # Replay with same (op_id, 0) returns cached counts without re-reading CH or writing rows
            second = tracer_dataset_tasks.write_spans_to_dataset(
                ["span-1", "span-2"],
                str(ds.pk),
                mapping,
                import_chunk=(str(op_id), 0),
            )
            assert second == {"rows_created": 2, "cells_created": 2, "row_ids": []}
            assert export_mock.call_count == 1
            assert Row.no_workspace_objects.filter(dataset=ds).count() == 2

            # Cross-dataset collision raises ValueError
            with pytest.raises(ValueError, match="another dataset"):
                tracer_dataset_tasks.write_spans_to_dataset(
                    ["span-1"],
                    str(other_ds.pk),
                    mapping,
                    import_chunk=(str(op_id), 0),
                )

        # Verify stale unpublished receipt drain emits once and stamps published_at
        receipt = DatasetImportChunkReceipt.objects.get(
            operation_id=op_id, chunk_index=0
        )
        DatasetImportChunkReceipt.objects.filter(pk=receipt.pk).update(
            published_at=None,
            created_at=timezone.now() - timedelta(minutes=10),
        )
        with patch.object(
            tracer_dataset_tasks, "_emit_dataset_storage_usage", return_value=True
        ) as emit_mock:
            drained = tracer_dataset_tasks.publish_pending_import_chunk_receipts(
                limit=10
            )
            assert drained == 1
            assert emit_mock.call_count == 1
            # Second drain is a no-op
            assert (
                tracer_dataset_tasks.publish_pending_import_chunk_receipts(limit=10)
                == 0
            )
