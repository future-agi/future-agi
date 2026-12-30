"""CityHash64 (version 1.0.2) of many texts at once.

Stored picks depend on it: how far an Instant eval run has read
(``InstantEvalRun.hash_cursor``) and which share of a project's units Topics
sorts are both places in the order of this hash. TrajectDB's ``cityHash64``
gives other values, so the ids are hashed here.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray

HASH_MAX = (1 << 64) - 1

_K0 = np.uint64(0xC3A5C85C97CB3127)
_K1 = np.uint64(0xB492B66FBE98F273)
_K2 = np.uint64(0x9AE16A3B2F90404F)
_K3 = np.uint64(0xC949D7C7509E6557)
_MIX = np.uint64(0x9DDFEA08EB382D69)

Words = NDArray[np.uint64]


def _rotate(value: Words, by: int) -> Words:
    return (value >> np.uint64(by)) | (value << np.uint64(64 - by))


def _shift_mix(value: Words) -> Words:
    return value ^ (value >> np.uint64(47))


def _hash_16(low: Words, high: Words) -> Words:
    a = _shift_mix((low ^ high) * _MIX)
    return _shift_mix((high ^ a) * _MIX) * _MIX


class _Texts:
    """Texts of one length, as columns of their bytes."""

    def __init__(self, texts: Sequence[bytes], size: int) -> None:
        self._count, self.size = len(texts), size
        self._bytes = b"".join(texts)

    def read(self, offset: int, kind: str = "<u8") -> Words:
        """The number at ``offset`` of each text, little-endian."""
        column = np.ndarray(
            (self._count,), kind, self._bytes, offset, strides=(self.size,)
        )
        return column.astype(np.uint64)

    def weak(self, offset: int, a: Words, b: Words) -> tuple[Words, Words]:
        """A weak hash of the 32 bytes at ``offset`` with two seeds."""
        w, x, y, z = (self.read(offset + 8 * n) for n in range(4))
        a = a + w
        b = _rotate(b + a + z, 21)
        first = a
        a = a + x + y
        return a + z, b + _rotate(a, 44) + first


def _up_to_16(texts: _Texts) -> Words:
    size = np.uint64(texts.size)
    if texts.size > 8:
        a, b = texts.read(0), texts.read(texts.size - 8)
        return _hash_16(a, _rotate(b + size, texts.size)) ^ b
    if texts.size >= 4:
        a, b = texts.read(0, "<u4"), texts.read(texts.size - 4, "<u4")
        return _hash_16(size + (a << np.uint64(3)), b)
    a, b, c = (texts.read(at, "u1") for at in (0, texts.size >> 1, texts.size - 1))
    y = a + (b << np.uint64(8))
    z = size + (c << np.uint64(2))
    return _shift_mix(y * _K2 ^ z * _K3) * _K2


def _up_to_32(texts: _Texts) -> Words:
    end = texts.size
    a = texts.read(0) * _K1
    b = texts.read(8)
    c = texts.read(end - 8) * _K2
    d = texts.read(end - 16) * _K0
    return _hash_16(
        _rotate(a - b, 43) + _rotate(c, 30) + d,
        a + _rotate(b ^ _K3, 20) - c + np.uint64(end),
    )


def _up_to_64(texts: _Texts) -> Words:
    end = texts.size

    def half(a: Words, z: Words, second: Words, third: Words) -> tuple[Words, Words]:
        b, c = _rotate(a + z, 52), _rotate(a, 37)
        a = a + second
        c = c + _rotate(a, 7)
        a = a + third
        return a + z, b + _rotate(a, 31) + c

    v_first, v_second = half(
        texts.read(0) + (np.uint64(end) + texts.read(end - 16)) * _K0,
        texts.read(24),
        texts.read(8),
        texts.read(16),
    )
    w_first, w_second = half(
        texts.read(16) + texts.read(end - 32),
        texts.read(end - 8),
        texts.read(end - 24),
        texts.read(end - 16),
    )
    r = _shift_mix((v_first + w_second) * _K2 + (w_first + v_second) * _K0)
    return _shift_mix(r * _K0 + v_second) * _K2


def _longer(texts: _Texts) -> Words:
    end = texts.size
    size = np.uint64(end)
    x = texts.read(0)
    y = texts.read(end - 16) ^ _K1
    z = texts.read(end - 56) ^ _K0
    v = texts.weak(end - 64, np.full_like(x, size), y)
    w = texts.weak(end - 32, np.full_like(x, size) * _K1, np.full_like(x, _K0))
    z = z + _shift_mix(v[1]) * _K1
    x = _rotate(z + x, 39) * _K1
    y = _rotate(y, 33) * _K1
    for at in range(0, (end - 1) & ~63, 64):
        x = _rotate(x + y + v[0] + texts.read(at + 16), 37) * _K1
        y = _rotate(y + v[1] + texts.read(at + 48), 42) * _K1
        x, y = x ^ w[1], y ^ v[0]
        z = _rotate(z ^ w[0], 33)
        v = texts.weak(at, v[1] * _K1, x + w[0])
        w = texts.weak(at + 32, z + w[1], y)
        x, z = z, x
    return _hash_16(
        _hash_16(v[0], w[0]) + _shift_mix(y) * _K1 + z, _hash_16(v[1], w[1]) + x
    )


def cityhash64(texts: Sequence[str]) -> list[int]:
    """The hash of each text's UTF-8 bytes, in order."""
    by_size: dict[int, tuple[list[int], list[bytes]]] = {}
    for place, text in enumerate(texts):
        raw = text.encode("utf-8", "surrogatepass")
        places, group = by_size.setdefault(len(raw), ([], []))
        places.append(place)
        group.append(raw)
    out = np.full(len(texts), _K2, dtype=np.uint64)
    for size, (places, group) in by_size.items():
        if not size:
            continue
        hashed = (
            _up_to_16
            if size <= 16
            else _up_to_32
            if size <= 32
            else _up_to_64
            if size <= 64
            else _longer
        )
        out[places] = hashed(_Texts(group, size))
    return out.tolist()
