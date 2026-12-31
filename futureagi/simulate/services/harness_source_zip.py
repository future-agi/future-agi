"""Read a source ZIP through the same packer as a selected directory."""

import copy
import stat
import struct
from contextlib import ExitStack, contextmanager
from pathlib import PurePosixPath
from typing import IO, cast
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo
from zlib import error as CompressionError

from django.core.files import File

from simulate.services.hosted_harness import HostedHarnessError

_READ_CHUNK_BYTES = 64 * 1024
_EXCLUDED = {
    ".git",
    ".mypy_cache",
    ".next",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "node_modules",
    "venv",
    "__MACOSX",
}
_TOP_LEVEL_EXCLUDED = {"build", "dist"}
_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}


def _zip_limit_error(path: str | None = None) -> HostedHarnessError:
    message = (
        f"We couldn't read {path}. The unpacked ZIP exceeds the source upload size or file-count limit."
        if path
        else "The unpacked ZIP exceeds the source upload size or file-count limit."
    )
    return HostedHarnessError("source_zip_invalid", message, status_code=400)


def _zip_read_error(path: str | None = None) -> HostedHarnessError:
    message = (
        f"We couldn't read {path}. Choose a complete, unencrypted ZIP."
        if path
        else "The ZIP could not be read. Choose a complete, unencrypted ZIP."
    )
    return HostedHarnessError("source_zip_invalid", message, status_code=400)


class _ReadBudget:
    def __init__(self, remaining: int) -> None:
        self.remaining = remaining


class _BoundedZipMember:
    """Read a ZIP member in fixed chunks up to its stated size and remaining total."""

    def __init__(
        self,
        stream: IO[bytes],
        stated_size: int,
        budget: _ReadBudget,
        *,
        path: str | None = None,
    ) -> None:
        self._stream = stream
        self._stated_size = stated_size
        self._budget = budget
        self._path = path
        self._read_bytes = 0
        self._eof = False

    def read(self, size: int | None = -1) -> bytes:
        if self._eof or size == 0:
            return b""
        target = None if size is None or size < 0 else size
        chunks: list[bytes] = []
        collected = 0
        while target is None or collected < target:
            allowed = min(self._stated_size - self._read_bytes, self._budget.remaining)
            if allowed < 0:
                raise _zip_limit_error(self._path)
            if target is None:
                step = min(_READ_CHUNK_BYTES, allowed + 1)
            else:
                need = target - collected
                step = min(_READ_CHUNK_BYTES, need, allowed + 1) if allowed > 0 else 1
            chunk = self._stream.read(step)
            if not chunk:
                self._eof = True
                if self._read_bytes != self._stated_size:
                    raise _zip_read_error(self._path)
                break
            if len(chunk) > allowed:
                raise _zip_limit_error(self._path)
            self._read_bytes += len(chunk)
            self._budget.remaining -= len(chunk)
            chunks.append(chunk)
            collected += len(chunk)
        return b"".join(chunks)

    def readable(self) -> bool:
        return True

    @property
    def closed(self) -> bool:
        return self._stream.closed

    def close(self) -> None:
        self._stream.close()

    def __enter__(self) -> "_BoundedZipMember":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _open_bounded_member(
    archive: ZipFile, entry: ZipInfo, budget: _ReadBudget, *, path: str | None = None
) -> _BoundedZipMember:
    # Open with a higher internal cap so ZipExtFile does not silently truncate
    # a stream that expands past the stated size before our check runs.
    probe = copy.copy(entry)
    probe.file_size = entry.file_size + _READ_CHUNK_BYTES + 1
    return _BoundedZipMember(archive.open(probe), entry.file_size, budget, path=path)


def _check_directory_size(upload, max_files):
    # ZipFile builds an in-memory index before exposing the first member.
    # Bound that index before opening the archive, including ignored entries.
    trailer = struct.Struct("<4s4H2IH")
    upload.seek(max(0, upload.size - 65535 - trailer.size - 20))
    tail = upload.read()
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < trailer.size:
        raise BadZipFile("missing ZIP directory")
    _, disk, start_disk, _, count, size, _, comment = trailer.unpack_from(tail, offset)
    zip64 = offset >= 20 and tail[offset - 20 : offset - 16] == b"PK\x06\x07"
    if (
        disk
        or start_disk
        or zip64
        or count > max(4096, max_files * 4)
        or size > 4 * 1024 * 1024
        or offset + trailer.size + comment != len(tail)
    ):
        raise BadZipFile("unsupported ZIP directory")


@contextmanager
def unpack_source_zip(upload, max_bytes, max_files):

    def invalid(message):
        return HostedHarnessError("source_zip_invalid", message, status_code=400)

    if not upload.name.lower().endswith(".zip") or not 0 < upload.size <= max_bytes:
        raise invalid("Choose a ZIP within the source upload size limit.")
    try:
        _check_directory_size(upload, max_files)
        with ZipFile(upload) as archive, ExitStack() as stack:
            candidates: list[tuple[ZipInfo, str]] = []
            for entry in archive.infolist():
                path = entry.orig_filename.rstrip("/")
                parts = path.split("/")
                if (
                    any(part in {"", ".", ".."} for part in parts)
                    or "\\" in path
                    or ":" in parts[0]
                    or "\x00" in path
                ):
                    raise invalid("The ZIP contains an invalid repository path.")
                leaf = parts[-1].lower()
                if (
                    entry.is_dir()
                    or _EXCLUDED.intersection(parts)
                    or leaf == ".ds_store"
                    or (
                        (leaf == ".env" or leaf.startswith(".env."))
                        and leaf not in _ENV_TEMPLATES
                    )
                ):
                    continue
                candidates.append((entry, path))
            if not candidates:
                raise invalid("The ZIP contains no uploadable source files.")
            name = PurePosixPath(upload.name).stem
            candidate_paths = [path for _, path in candidates]
            non_excluded_roots = {
                path.split("/", 1)[0]
                for path in candidate_paths
                if path.split("/", 1)[0] not in _TOP_LEVEL_EXCLUDED
            }
            if len(non_excluded_roots) == 1:
                root = next(iter(non_excluded_roots)) + "/"
                if root + "__init__.py" not in candidate_paths and all(
                    path.startswith(root)
                    or path.split("/", 1)[0] in _TOP_LEVEL_EXCLUDED
                    for path in candidate_paths
                ):
                    candidates = [
                        (entry, path[len(root) :] if path.startswith(root) else path)
                        for entry, path in candidates
                        if path.startswith(root)
                    ]
            entries: list[ZipInfo] = []
            paths: list[str] = []
            total = 0
            for entry, path in candidates:
                if path.split("/", 1)[0] in _TOP_LEVEL_EXCLUDED:
                    continue
                if (
                    stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                    or entry.flag_bits & 1
                    or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                ):
                    raise invalid("Use regular, unencrypted source files in the ZIP.")
                if (
                    entry.compress_type == ZIP_STORED
                    and entry.compress_size != entry.file_size
                ):
                    raise _zip_read_error(path)
                total += entry.file_size
                if len(entries) >= max_files or total > max_bytes:
                    raise _zip_limit_error(path)
                entries.append(entry)
                paths.append(path)
            if not entries:
                raise invalid("The ZIP contains no uploadable source files.")
            members = set(paths)
            if len(members) != len(paths) or any(
                str(parent) in members
                for path in paths
                for parent in PurePosixPath(path).parents
            ):
                raise invalid("The ZIP contains conflicting source paths.")
            budget = _ReadBudget(max_bytes)
            files = [
                File(
                    cast(
                        IO[bytes],
                        stack.enter_context(
                            _open_bounded_member(archive, entry, budget, path=path)
                        ),
                    ),
                    name=path,
                )
                for entry, path in zip(entries, paths, strict=True)
            ]
            yield files, paths, name
    except (BadZipFile, EOFError, NotImplementedError, CompressionError) as exc:
        raise _zip_read_error() from exc
