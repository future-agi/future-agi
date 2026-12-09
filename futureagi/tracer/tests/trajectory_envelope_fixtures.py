"""Builders for exact-byte v2 trajectory envelopes in read-path tests."""

import json
from typing import Any

from tracer.services.clickhouse.v2.trajectory_hydration import payload_checksum


def side(
    gaps: list[str], slots: str, contents: list[str], **extra: Any
) -> tuple[dict[str, Any], str]:
    """Build a v2 side template and the original text it rebuilds to."""
    assert len(gaps) == len(slots) + 1 == len(contents) + 1
    original = gaps[0] + "".join(c + g for c, g in zip(contents, gaps[1:], strict=True))
    shape = {
        "g": gaps,
        "r": slots,
        **extra,
        "il": len(original),
        "x": payload_checksum(original),
    }
    return shape, original


def envelope(**sides: dict[str, Any]) -> str:
    return json.dumps({"v": 2, **sides})


def single_message_envelope(content: str) -> str:
    """Wrap the exact stored message text in a one-element input array."""
    shape, _ = side(["[", "]"], "m", [content])
    return envelope(**{"in": shape})
