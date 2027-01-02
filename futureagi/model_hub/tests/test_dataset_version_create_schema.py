"""Snapshot alternatives retain the enriched operation and nullability contracts."""

import json
from pathlib import Path

import pytest
from drf_yasg import openapi
from rest_framework.views import APIView

from model_hub.serializers.dataset_versions import DatasetVersionCreateSerializer
from tfc.utils.api_contracts import ManagementAPIAutoSchema


def test_snapshot_schema_declares_three_closed_request_modes():
    shapes = DatasetVersionCreateSerializer.Meta.swagger_schema_fields["x-oneOf"]
    assert [shape["required"] for shape in shapes] == [
        ["items"],
        ["base_version_id", "operations"],
        ["base_version_id", "restore_from"],
    ]
    assert [shape["additionalProperties"] for shape in shapes] == [False] * 3
    assert [set(shape["properties"]) for shape in shapes] == [
        {"items", "parent_version_id", "description", "metadata", "source_revision"},
        {"base_version_id", "description", "tag", "operations"},
        {"base_version_id", "description", "tag", "restore_from"},
    ]
    snapshot, operations, restore = [shape["properties"] for shape in shapes]
    assert snapshot["items"]["maxItems"] == 10_000
    assert operations["operations"] == {
        "type": "array",
        "maxItems": 10_000,
        "items": {"$ref": "#/definitions/DatasetVersionOperation"},
    }
    assert snapshot["parent_version_id"]["x-nullable"] is True
    for row_change in (operations, restore):
        assert row_change["base_version_id"]["x-nullable"] is True
    assert restore["restore_from"] == {"x-json-value": True, "x-nullable": False}
    assert snapshot["metadata"]["additionalProperties"] == {
        "x-json-value": True,
        "x-nullable": True,
    }


def test_snapshot_schema_registers_the_shared_enriched_operation_definition():
    inspector = ManagementAPIAutoSchema(
        view=APIView(),
        path="/versions/",
        method="POST",
        components=openapi.ReferenceResolver(
            openapi.SCHEMA_DEFINITIONS, force_init=True
        ),
        request=None,
        overrides={},
    )
    reference = inspector.serializer_to_schema(DatasetVersionCreateSerializer())
    body = openapi.resolve_ref(reference, inspector.components)
    operation_ref = {"$ref": "#/definitions/DatasetVersionOperation"}
    assert body["properties"]["operations"]["items"] == operation_ref
    assert body["x-oneOf"][1]["properties"]["operations"]["items"] == operation_ref
    operation = inspector.components.with_scope(openapi.SCHEMA_DEFINITIONS).get(
        "DatasetVersionOperation"
    )
    fixture = (
        Path(__file__).resolve().parents[3]
        / "frontend/src/api/contracts/__tests__/fixtures"
        / "dataset-version-operation-schema.json"
    )
    assert dict(operation) == json.loads(fixture.read_text())
    assert operation["required"] == ["op"]
    assert operation["additionalProperties"] is False
    assert operation["properties"]["op"]["enum"] == [
        "add_row",
        "update_cell",
        "delete_rows",
        "restore_rows",
        "set_row_metadata",
        "set_splits",
        "set_tags",
        "set_status",
        "set_environment",
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"items": [{"input": {"nested": [None, False, 42]}}]},
        {"base_version_id": None, "operations": []},
        {
            "base_version_id": None,
            "operations": [
                {
                    "op": "add_row",
                    "cells": {"input": [None, False, 42]},
                    "metadata": {"nested": None},
                    "expected_source": {"kind": "import", "context": [None]},
                    "description_hint": "Example",
                },
            ],
        },
        {"base_version_id": None, "restore_from": {"version": 1, "nested": None}},
    ],
)
def test_snapshot_serializer_preserves_each_declared_mode(payload):
    serializer = DatasetVersionCreateSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data == payload
    if "operations" in payload:
        child = serializer.fields["operations"].child
        assert [child.to_representation(op) for op in payload["operations"]] == (
            payload["operations"]
        )


def test_snapshot_serializer_rejects_null_restore_reference():
    serializer = DatasetVersionCreateSerializer(
        data={"base_version_id": None, "restore_from": None}
    )
    assert serializer.is_valid() is False
    assert set(serializer.errors) == {"restore_from"}
    assert [error.code for error in serializer.errors["restore_from"]] == ["null"]


def test_version_create_result_is_one_of_two_disjoint_shapes():
    from model_hub.serializers.dataset_versions import (
        DatasetVersionCreateResponseSerializer,
    )

    inspector = ManagementAPIAutoSchema(
        view=APIView(),
        path="/shape/",
        method="GET",
        components=openapi.ReferenceResolver(
            openapi.SCHEMA_DEFINITIONS, force_init=True
        ),
        request=None,
        overrides={},
    )
    inspector.serializer_to_schema(DatasetVersionCreateResponseSerializer())
    definitions = inspector.components.with_scope(openapi.SCHEMA_DEFINITIONS)
    row_save, snapshot = definitions["DatasetVersionCreateResult"]["x-oneOf"]
    assert row_save["required"] == ["version", "row_id_map"]
    assert not set(row_save["required"]) & set(snapshot["required"])
    assert {"id", "dataset", "created_at"} <= set(snapshot["required"])
    assert snapshot["properties"]["created_by"]["format"] == "uuid"
    assert snapshot["properties"]["created_by"]["x-nullable"] is True
