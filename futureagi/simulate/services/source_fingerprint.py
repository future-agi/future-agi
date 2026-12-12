"""The fingerprint of an agent's source, as agent-learning-kit computes it."""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import zlib
from collections.abc import Iterator
from typing import IO

# In step with ``fi.alk.harness.provision.source_fingerprint``: a run's sandbox hashes
# the unpacked source with it, and the two only compare while they leave out the same.
_IGNORED = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "node_modules",
    }
)
_APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"


def path_order(relative: str) -> str:
    """The order the files are hashed in: by folder, then name."""
    return relative.replace("/", "\0")


class SourceFingerprint:
    """Takes each file of a source once, in ``path_order``."""

    def __init__(self) -> None:
        self._digest = hashlib.sha256()
        self._last: str | None = None
        self._readable = True

    def add(self, relative: str, data: bytes) -> None:
        if self._last is not None and relative.startswith(f"{self._last}/"):
            # A file and a folder of one name cannot both be unpacked: in this order,
            # what is in the folder comes right after the file.
            self._readable = False
        self._last = relative
        try:
            name = relative.encode()
        except UnicodeEncodeError:
            self._readable = False
        parts = relative.split("/")
        if not self._readable or not _IGNORED.isdisjoint(parts):
            return
        if parts[-1].startswith("._") and data.startswith(_APPLEDOUBLE_MAGIC):
            return
        self._digest.update(len(name).to_bytes(8, "big"))
        self._digest.update(name)
        self._digest.update(data)

    def add_symlink(self, relative: str, target: str) -> None:
        self.add(relative, b"\0symlink\0" + target.encode(errors="surrogateescape"))

    def hexdigest(self) -> str | None:
        """None when two of the names cannot be unpacked together, or one is not text."""
        return self._digest.hexdigest() if self._readable else None


_ROOT = "source/"
MAX_MEMBERS = 200_000  # As many as the platform reads of any archive.
_BLOCK = 512
_NAME_BYTES = 64 << 10  # Far longer than any name a file can be unpacked under.
NAMES_MAX = 32 << 20  # Of all names together: they are kept in memory.
# The mode, user, group, size, time and checksum of a header, then its device numbers.
_NUMBERS = re.compile(rb"([0-7]{7}\0){3}([0-7]{11}\0){2}[0-7]{6}\0 ")
_DEVICE = re.compile(rb"[0-7\0]{16}")


class NoFingerprint(Exception):
    """A stored archive that has none; it says why."""


def unpack(packed: IO[bytes], room: IO[bytes], limit: int) -> None:
    """Write the tar inside ``packed`` to ``room``, and never more than ``limit`` bytes
    of it, whatever its headers say."""
    with gzip.GzipFile(fileobj=packed) as source:
        while True:
            try:
                chunk = source.read(1 << 20)
            except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
                raise NoFingerprint("broken") from exc
            if not chunk:
                return
            if room.tell() + len(chunk) > limit:
                raise NoFingerprint("too large")
            room.write(chunk)


def archive_fingerprint(room: IO[bytes]) -> str:
    """The fingerprint of the uploaded files in an unpacked archive, read in place: none
    is written under its own name."""
    files: dict[str, tuple[int, int]] = {}
    names = 0
    for name, start, size in _files(room):
        names += len(name)
        if len(files) == MAX_MEMBERS or names > NAMES_MAX:
            raise NoFingerprint("too large")
        relative = _unpacked_name(name)
        if relative is None or relative in files:
            raise NoFingerprint("cannot be hashed")
        files[relative] = (start, size)
    digest = SourceFingerprint()
    for relative in sorted(files, key=path_order):
        start, size = files[relative]
        room.seek(start)
        digest.add(relative, room.read(size))
    if not files or (value := digest.hexdigest()) is None:
        raise NoFingerprint("cannot be hashed")
    return value


def _files(room: IO[bytes]) -> Iterator[tuple[bytes, int, int]]:
    """The name of each file in a tar, where its data starts and how long it is.

    Reads only what the platform packs: plain files, each behind a header of its own or
    of its own and one with its long name. Anything else has no fingerprint. Nothing is
    read past the end, whatever a header says."""
    end = room.seek(0, os.SEEK_END)
    at = 0
    long_name: bytes | None = None
    while (header := _header(room, at)) is not None:
        kind, name, size = header
        start = at + _BLOCK
        at = start + size + -size % _BLOCK
        if at > end:
            raise NoFingerprint("broken")
        if kind == b"x" and long_name is None and size <= _NAME_BYTES:
            long_name = _long_name(room.read(at - start), size)
        elif kind == b"0":
            yield name if long_name is None else long_name, start, size
            long_name = None
        else:
            raise NoFingerprint("cannot be hashed")
    if long_name is not None:
        raise NoFingerprint("broken")


def _header(room: IO[bytes], at: int) -> tuple[bytes, bytes, int] | None:
    """The kind, name and size in the header at ``at``; None at the end of the tar."""
    room.seek(at)
    block = room.read(_BLOCK)
    if block == bytes(_BLOCK) and room.read(_BLOCK) == bytes(_BLOCK):
        return None
    if len(block) < _BLOCK:
        raise NoFingerprint("broken")
    checksum = b"%06o\0 " % sum(block[:148] + b" " * 8 + block[156:])
    if block[148:156] != checksum or not _NUMBERS.fullmatch(block[100:156]):
        raise NoFingerprint("broken")
    if (
        block[257:265] != b"ustar\x0000"
        or not _DEVICE.fullmatch(block[329:345])
        or any(block[345:500])
    ):
        raise NoFingerprint("cannot be hashed")
    return block[156:157], block[:100].split(b"\0")[0], int(block[124:135], 8)


def _long_name(block: bytes, size: int) -> bytes:
    """The name in a header that holds that and nothing else."""
    length, _, path = block[:size].partition(b" ")
    if (
        length != b"%d" % size
        or not path.startswith(b"path=")
        or not path.endswith(b"\n")
        or any(block[size:])
    ):
        raise NoFingerprint("cannot be hashed")
    return path[len(b"path=") : -1]


def _unpacked_name(packed: bytes) -> str | None:
    """Where a file unpacks to under the source; None where it does not. An upload
    stored before 29 November 2026 can hold names with ``//`` and ``.``."""
    try:
        name = packed.decode()
    except UnicodeDecodeError:
        return None
    parts = name.removeprefix(_ROOT).split("/")
    if not name.startswith(_ROOT) or "\0" in name:
        return None
    if parts[-1] in ("", ".") or ".." in parts:
        return None
    return "/".join(part for part in parts if part not in ("", "."))
