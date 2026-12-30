"""Mergeable sketches as JSON values, for unique counts and percentiles.

TrajectDB has no storable aggregate state, so a bucket keeps its sketch inside
``aggregate_json`` and Python merges it. Both sketches are deterministic: the
same parts give the same JSON in any order, so a retried batch is byte-identical
and a receipt can compare digests.

``unique``
    64-bit BLAKE2b hashes of the values. Up to ``EXACT_HASHES`` distinct values
    they are kept, sorted, and the count is exact. Above that they become a
    HyperLogLog of 2^15 registers (standard error 0.57 %), read with Ertl's
    estimator, which needs no bias table at any cardinality.
``quantile``
    Up to ``EXACT_VALUES`` numbers are kept and percentiles are exact with
    linear interpolation, as TrajectDB's own ``quantile``. Above that they are
    centroids of a merging t-digest.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from hashlib import blake2b
from typing import Any

EXACT_HASHES = 2048
PRECISION = 15
REGISTERS = 1 << PRECISION
_RANKS = 64 - PRECISION
# One printable character per register; a rank is at most 50.
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_"
_RANK_OF = {char: rank for rank, char in enumerate(_ALPHABET)}

EXACT_VALUES = 1024
COMPRESSION = 400.0


# -- unique counts -----------------------------------------------------------


def hash_value(value: str) -> int:
    return int.from_bytes(
        blake2b(value.encode("utf-8", "surrogatepass"), digest_size=8).digest(), "big"
    )


def _registers(hashes: Iterable[int], registers: bytearray) -> bytearray:
    for item in hashes:
        rest = item & ((1 << _RANKS) - 1)
        rank = _RANKS - rest.bit_length() + 1
        index = item >> _RANKS
        if rank > registers[index]:
            registers[index] = rank
    return registers


def _unique_state(hashes: set[int], registers: bytearray | None) -> dict | None:
    if registers is None:
        if not hashes:
            return None
        if len(hashes) <= EXACT_HASHES:
            return {"h": [f"{item:016x}" for item in sorted(hashes)]}
        registers = bytearray(REGISTERS)
    _registers(hashes, registers)
    return {"r": "".join(_ALPHABET[rank] for rank in registers)}


def unique_state(values: Iterable[str]) -> dict | None:
    return _unique_state({hash_value(value) for value in values}, None)


def merge_unique(states: Iterable[dict | None]) -> dict | None:
    hashes: set[int] = set()
    registers: bytearray | None = None
    for state in states:
        if not state:
            continue
        if "h" in state:
            hashes.update(int(item, 16) for item in state["h"])
            continue
        other = _decode_registers(state)
        registers = (
            other
            if registers is None
            else bytearray(map(max, registers, other))
        )
    return _unique_state(hashes, registers)


def _decode_registers(state: dict) -> bytearray:
    text = state.get("r")
    if not isinstance(text, str) or len(text) != REGISTERS:
        raise ValueError("unsupported unique-count sketch")
    try:
        return bytearray(_RANK_OF[char] for char in text)
    except KeyError:
        raise ValueError("unsupported unique-count sketch") from None


def _sigma(x: float) -> float:
    if x == 1.0:
        return math.inf
    y, z = 1.0, x
    while True:
        x *= x
        previous = z
        z += x * y
        y += y
        if z == previous:
            return z


def _tau(x: float) -> float:
    if x in (0.0, 1.0):
        return 0.0
    y, z = 1.0, 1 - x
    while True:
        x = math.sqrt(x)
        previous = z
        y *= 0.5
        z -= (1 - x) ** 2 * y
        if z == previous:
            return z / 3


def unique_count(state: dict | None) -> int:
    if not state:
        return 0
    if "h" in state:
        return len(state["h"])
    counts = [0] * (_RANKS + 2)
    for rank in _decode_registers(state):
        counts[rank] += 1
    m = float(REGISTERS)
    z = m * _tau(1 - counts[_RANKS + 1] / m)
    for rank in range(_RANKS, 0, -1):
        z = 0.5 * (z + counts[rank])
    z += m * _sigma(counts[0] / m)
    return round(m * m / (2 * math.log(2) * z))


# -- percentiles -------------------------------------------------------------


def _scale(q: float) -> float:
    return COMPRESSION / (2 * math.pi) * math.asin(2 * min(max(q, 0.0), 1.0) - 1)


def _compress(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Merging t-digest: neighbours join while they span one unit of _scale."""
    total = math.fsum(weight for _, weight in points)
    merged: list[tuple[float, float]] = []
    mean, weight = points[0]
    before = 0.0
    for value, extra in points[1:]:
        joined = weight + extra
        if _scale((before + joined) / total) - _scale(before / total) <= 1:
            mean += (value - mean) * extra / joined
            weight = joined
        else:
            merged.append((mean, weight))
            before += weight
            mean, weight = value, extra
    merged.append((mean, weight))
    return merged


def _quantile_state(
    points: list[tuple[float, float]], low: float, high: float
) -> dict | None:
    if not points:
        return None
    points.sort()
    if len(points) <= EXACT_VALUES and all(weight == 1 for _, weight in points):
        return {"v": [value for value, _ in points]}
    points = _compress(points)
    return {
        "m": [value for value, _ in points],
        "w": [weight for _, weight in points],
        "lo": low,
        "hi": high,
    }


def quantile_state(values: Iterable[float]) -> dict | None:
    points = [(float(value), 1.0) for value in values]
    if any(not math.isfinite(value) for value, _ in points):
        raise ValueError("a percentile sketch needs finite numbers")
    if not points:
        return None
    return _quantile_state(points, min(points)[0], max(points)[0])


def _points(state: dict) -> tuple[list[tuple[float, float]], float, float]:
    if "v" in state:
        values = [float(value) for value in state["v"]]
        return [(value, 1.0) for value in values], values[0], values[-1]
    if not {"m", "w", "lo", "hi"} <= state.keys():
        raise ValueError("unsupported percentile sketch")
    points = [
        (float(value), float(weight))
        for value, weight in zip(state["m"], state["w"], strict=True)
    ]
    return points, float(state["lo"]), float(state["hi"])


def merge_quantile(states: Iterable[dict | None]) -> dict | None:
    present = [state for state in states if state]
    if len(present) == 1:
        return present[0]
    points: list[tuple[float, float]] = []
    low, high = math.inf, -math.inf
    for state in present:
        more, first, last = _points(state)
        points.extend(more)
        low, high = min(low, first), max(high, last)
    return _quantile_state(points, low, high)


def quantile(state: dict | None, level: float) -> float | None:
    """The value at ``level`` in [0, 1], or ``None`` without observations."""
    if not state:
        return None
    if not 0 <= level <= 1:
        raise ValueError("a percentile level must be between 0 and 1")
    if "v" in state:
        return interpolate(state["v"], level)
    points, low, high = _points(state)
    target = level * math.fsum(weight for _, weight in points)
    # Each centroid stands at the middle of its weight; the extremes are exact.
    position, value = 0.0, low
    before = 0.0
    for mean, weight in points:
        middle = before + weight / 2
        if target < middle:
            share = (target - position) / (middle - position)
            return value + (mean - value) * share
        position, value = middle, mean
        before += weight
    if before <= position:
        return high
    return value + (high - value) * min(1.0, (target - position) / (before - position))


def interpolate(ordered: Sequence[float], level: float) -> float:
    """Linear interpolation between the two nearest ranks of sorted values."""
    rank = level * (len(ordered) - 1)
    index = int(rank)
    if index + 1 >= len(ordered):
        return float(ordered[-1])
    low, high = float(ordered[index]), float(ordered[index + 1])
    return low + (high - low) * (rank - index)


def sketch_columns(kind: str | None, value_column: str, rows: Sequence[Any]) -> dict:
    """The two sketch columns of one bucket part.

    Only the sketch the metric reads is filled. ``rows`` are unit mappings; a
    unit counts when its status is ``ok``.
    """
    unique = quantiles = None
    if kind == "unique_count":
        unique = unique_state(
            text_form(row[value_column])
            for row in rows
            if row["status"] == "ok" and row[value_column] is not None
        )
    elif kind == "percentile":
        quantiles = quantile_state(
            row["value_number"]
            for row in rows
            if row["status"] == "ok" and row["value_number"] is not None
        )
    return {"uniq_state": unique, "quantile_state": quantiles}


def text_form(value: Any) -> str:
    """One text per distinct value, so 1 and 1.0 count once."""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return str(value)
