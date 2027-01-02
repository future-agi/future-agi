"""Frames of the engine protocol: a 4-byte big-endian length, then one JSON object.

The limits belong to the role of the child and count the encoded body, as the
engine does (``omega-engine/src/frame.mjs``).
"""

from __future__ import annotations

import asyncio
import json
import struct
from typing import Any

MAX_BODY = {"run": 64 * 1024, "memory": 1024 * 1024}


class WireError(ValueError):
    """``closed``: the other end is gone. Any other code: the frame is unusable."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def encode_frame(frame: dict[str, Any], *, role: str = "run") -> bytes:
    """One frame as it is written. There is never more than one on the way, so nobody
    has to wait for the other end to read it."""
    if not isinstance(frame, dict):
        raise WireError("frame_not_object")
    try:
        body = json.dumps(
            frame, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise WireError("bad_json") from exc
    if len(body) > MAX_BODY[role]:
        raise WireError("frame_too_large")
    return struct.pack(">I", len(body)) + body


async def read_frame(
    reader: asyncio.StreamReader, *, role: str = "run"
) -> dict[str, Any]:
    """Read one frame. Whatever the other end sends, only ``WireError`` comes out."""
    try:
        size = struct.unpack(">I", await reader.readexactly(4))[0]
        if size > MAX_BODY[role]:
            raise WireError("frame_too_large")
        body = await reader.readexactly(size)
    except (asyncio.IncompleteReadError, ConnectionError) as exc:
        raise WireError("closed") from exc
    try:
        # ValueError: not UTF-8, not JSON, or a number of thousands of digits.
        # RecursionError: thousands of nested brackets.
        frame = json.loads(body.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise WireError("bad_json") from exc
    if not isinstance(frame, dict):
        raise WireError("frame_not_object")
    return frame
