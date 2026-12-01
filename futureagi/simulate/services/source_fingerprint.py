"""The fingerprint of an agent's source, as agent-learning-kit computes it."""

from __future__ import annotations

import gzip
import hashlib
import tarfile
import zlib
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

    def hexdigest(self) -> str | None:
        """None when two of the names cannot be unpacked together, or one is not text."""
        return self._digest.hexdigest() if self._readable else None


_ROOT = "source/"
MAX_MEMBERS = 200_000  # As many as the platform reads of any archive.
# What ends a tar. tarfile also stops, without a word, at a header it can't read.
_END = bytes(2 * tarfile.BLOCKSIZE)
_UNREADABLE = (tarfile.TarError, ValueError, OverflowError, RecursionError, MemoryError)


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
    room.seek(0)
    digest = SourceFingerprint()
    files: dict[str, tarfile.TarInfo] = {}
    try:
        with tarfile.open(fileobj=room, mode="r:") as tar:
            for member in tar:
                if len(files) == MAX_MEMBERS:
                    raise NoFingerprint("too large")
                relative = _unpacked_name(member)
                if relative is None or relative in files or tar.pax_headers:
                    raise NoFingerprint("cannot be hashed")
                files[relative] = member
            room.seek(tar.offset)
            if room.read(len(_END)) != _END:
                raise NoFingerprint("broken")
            for relative in sorted(files, key=path_order):
                held = tar.extractfile(files[relative])
                digest.add(relative, held.read() if held is not None else b"")
    except _UNREADABLE as exc:
        raise NoFingerprint("broken") from exc
    if (value := digest.hexdigest()) is None:
        raise NoFingerprint("cannot be hashed")
    return value


def _unpacked_name(member: tarfile.TarInfo) -> str | None:
    """Where a file unpacks to under the source; None for anything else. An upload
    stored before 29 November 2026 can hold names with ``//`` and ``.``."""
    # A long or accented name is kept apart, and loses a last slash when it is read.
    name = str(member.pax_headers.get("path", member.name))
    parts = name.removeprefix(_ROOT).split("/")
    if not member.isreg() or member.issparse() or not name.startswith(_ROOT):
        return None
    if parts[-1] in ("", ".") or ".." in parts or "\0" in name:
        return None
    return "/".join(part for part in parts if part not in ("", "."))
