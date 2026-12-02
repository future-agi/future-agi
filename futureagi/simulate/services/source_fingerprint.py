"""The fingerprint of an agent's source, as agent-learning-kit computes it."""

from __future__ import annotations

import hashlib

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
