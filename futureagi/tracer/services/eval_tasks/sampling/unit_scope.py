"""Finite pages of canonical sampling units."""

from __future__ import annotations

from collections.abc import Iterable, Iterator

MAX_UNIT_PARAMETER_BYTES = 65_536


def unit_batches(units: Iterable[str]) -> Iterator[list[str]]:
    batch: list[str] = []
    seen: set[str] = set()
    size = 0
    for value in units:
        unit = str(value)
        if unit in seen:
            continue
        encoded = len(unit.encode("utf-8")) * 2 + 8
        if encoded > MAX_UNIT_PARAMETER_BYTES:
            raise ValueError("Sampling unit exceeds its parameter budget.")
        if batch and (len(batch) == 1000 or size + encoded > MAX_UNIT_PARAMETER_BYTES):
            yield batch
            batch, seen, size = [], set(), 0
        batch.append(unit)
        seen.add(unit)
        size += encoded
    if batch:
        yield batch
