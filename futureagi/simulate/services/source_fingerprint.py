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


def path_order(relative: str) -> list[str]:
    """The order the files are hashed in: by folder, then name."""
    return relative.split("/")


class SourceFingerprint:
    """Takes each file of a source once, in ``path_order``."""

    def __init__(self) -> None:
        self._digest = hashlib.sha256()
        self._paths: set[str] = set()
        self._readable = True

    def add(self, relative: str, data: bytes) -> None:
        parts = path_order(relative)
        self._paths.add(relative)
        if any("/".join(parts[:end]) in self._paths for end in range(1, len(parts))):
            # A file and a folder of one name cannot both be unpacked.
            self._readable = False
        try:
            name = relative.encode()
        except UnicodeEncodeError:
            self._readable = False
        if not self._readable or not _IGNORED.isdisjoint(parts):
            return
        if parts[-1].startswith("._") and data.startswith(_APPLEDOUBLE_MAGIC):
            return
        self._digest.update(len(name).to_bytes(8, "big"))
        self._digest.update(name)
        self._digest.update(data)

    def hexdigest(self) -> str | None:
        """None for a source the kit could not hash as these files."""
        return self._digest.hexdigest() if self._readable else None
