"""Unit tests for write-time node position validation in node serializers."""

from __future__ import annotations

import uuid

import pytest

from agent_playground.models.choices import NodeType
from agent_playground.serializers.node import (
    CreateNodeSerializer,
    NodeWriteSerializer,
    UpdateNodeSerializer,
)

pytestmark = pytest.mark.unit


def _payload(serializer_cls, position):
    if serializer_cls is UpdateNodeSerializer:
        return {"position": position}
    return {
        "id": str(uuid.uuid4()),
        "type": NodeType.ATOMIC,
        "name": "Sample Node",
        "node_template_id": str(uuid.uuid4()),
        "position": position,
    }


@pytest.mark.parametrize(
    "serializer_cls",
    [NodeWriteSerializer, CreateNodeSerializer, UpdateNodeSerializer],
    ids=["write", "create", "update-or-move"],
)
@pytest.mark.parametrize(
    "position",
    [
        {},
        {"x": 0, "y": 0},
        {"x": 12.5, "y": -3.25},
        {"x": 500, "y": 300, "z": 10},
    ],
    ids=["empty", "ints", "floats", "extra-keys"],
)
def test_node_serializers_accept_valid_positions(serializer_cls, position) -> None:
    serializer = serializer_cls(data=_payload(serializer_cls, position))

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["position"] == position


@pytest.mark.parametrize(
    "serializer_cls",
    [NodeWriteSerializer, CreateNodeSerializer, UpdateNodeSerializer],
    ids=["write", "create", "update-or-move"],
)
@pytest.mark.parametrize(
    ("position", "expected_fragment"),
    [
        ([1, 2], "must be an object"),
        ([], "must be an object"),
        ("100,200", "must be an object"),
        ("", "must be an object"),
        (0, "must be an object"),
        (False, "must be an object"),
        ({"x": 1}, "missing required key: y"),
        ({"y": 1}, "missing required key: x"),
        ({"z": 5}, "missing required keys: x, y"),
        ({"x": True, "y": 0}, "must be a number"),
        ({"x": "100", "y": 0}, "must be a number"),
        ({"x": float("nan"), "y": 0}, "Value must be valid JSON"),
        ({"x": float("inf"), "y": 0}, "Value must be valid JSON"),
        ({"x": 10**400, "y": 0}, "must be finite"),
    ],
    ids=[
        "list",
        "empty-list",
        "string",
        "empty-string",
        "zero",
        "false",
        "missing-y",
        "missing-x",
        "missing-both",
        "bool-x",
        "string-x",
        "nan-x",
        "inf-x",
        "overflow-x",
    ],
)
def test_node_serializers_reject_malformed_positions(
    serializer_cls, position, expected_fragment
) -> None:
    serializer = serializer_cls(data=_payload(serializer_cls, position))

    assert not serializer.is_valid()
    assert "position" in serializer.errors
    assert expected_fragment in str(serializer.errors["position"])
