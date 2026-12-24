"""Bounded reads of files the code inside a hosted sandbox can write.

That code decides how large such a file is, so it is never downloaded whole. The
sandbox's own shell reads at most a set number of bytes and hands them back
base64-encoded: an exec result is text, and a provider may rewrite its line breaks.
Every provider offers ``process.exec``, so this works the same on each.
"""

from __future__ import annotations

import base64
import posixpath
import re
import shlex
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import IO, Any

import structlog

from .base import SandboxFileNotFoundError, SandboxProviderError

logger = structlog.get_logger(__name__)

# How many (sandbox, path) pairs remember their oversized file was already logged.
_REPORTED_LIMIT = 1024
_reported: OrderedDict[tuple[str, str], None] = OrderedDict()
_reported_lock = threading.Lock()


class SandboxFileTooLargeError(SandboxProviderError):
    """A file over the size its reader allows. No more than that size plus one byte
    left the sandbox."""


class SandboxUnsafePathError(SandboxProviderError):
    """A sandbox path that traversed a symlink, special file, or escaped its root."""


PROBE_ABSENT = "futureagi-path-absent"
# System directories only so guest-writable PATH entries cannot alter read helpers.
_SYSTEM_PATH = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def file_probe(path: str) -> str:
    """A shell test that passes when ``path`` is a regular file, reading metadata only.

    Otherwise it prints the absence word and exits 1 only when nothing is at ``path``,
    the nearest directory above it that is there can be searched, and looking the path
    up fails with "No such file or directory" (ENOENT, in the C locale's words), so
    nothing can be at the path. Anything else at the path, a directory above it that
    cannot be searched, or a lookup that fails for another reason (an I/O error or a
    stale handle) exits 2: not known.
    """
    quoted = shlex.quote(path)
    parent = shlex.quote(posixpath.dirname(path) or ".")
    return (
        f"test -f {quoted} || {{ test -e {quoted} || test -L {quoted} || {{ "
        f"d={parent}; "
        'while ! test -e "$d" && ! test -L "$d"; do d=$(dirname "$d"); done; '
        'test -d "$d" && test -x "$d" && { '
        f"e=$(LC_ALL=C ls -d -- {quoted} 2>&1 >/dev/null); "
        "case \"$e\" in *': No such file or directory') "
        f"echo {PROBE_ABSENT}; exit 1;; esac; }}; "
        "}; exit 2; }"
    )


def _stdout(read: Any) -> str:
    stdout = getattr(read, "stdout", None)
    if stdout is None:
        stdout = getattr(read, "result", None)
    return str(stdout or "")


def probe_reports_absence(read: Any) -> bool:
    """Only the probe's own stdout marker means absent, not an exit code or stderr."""
    return read.exit_code == 1 and _stdout(read).strip() == PROBE_ABSENT


def capped_file_head(sandbox: Any, path: str, timeout: int, limit: int) -> bytes | None:
    """Read, count and encode the same cut. None means the file exceeds the cap.

    Raises ``SandboxProviderError`` when the read prints more text than a cut within
    the cap can be printed as, before any of that text is decoded.
    """
    if limit < 0:
        raise ValueError("negative file size limit")
    read = sandbox.process.exec(
        f"{_SYSTEM_PATH}; {file_probe(path)}; t=$(mktemp) || exit 2; "
        f'head -c {limit + 1} {shlex.quote(path)} >"$t" 2>/dev/null; s=$?; '
        'n=$(wc -c <"$t") || { rm -f "$t"; exit 2; }; '
        'printf "%s\n" "$n"; b=0; '
        f'if [ "$n" -le {limit} ]; then base64 <"$t"; b=$?; fi; '
        'rm -f "$t"; test "$s" -eq 0 && test "$b" -eq 0 || exit 2',
        timeout=timeout,
    )
    if probe_reports_absence(read):
        raise SandboxFileNotFoundError(path)
    if read.exit_code != 0:
        raise SandboxProviderError(f"reading {path} exited {read.exit_code}")
    output = _stdout(read)
    count, _newline, encoded = output.partition("\n")
    if not re.fullmatch(r"[0-9]+", count.strip()):
        raise SandboxProviderError(f"reading {path} printed no byte count")
    if int(count.strip()) > limit:
        return None
    # Twice the text base64 makes of the cap, room for any line breaks a provider
    # writes: longer text is not decoded, or even split.
    if len(encoded) > 8 * (limit // 3 + 1):
        raise SandboxProviderError(f"reading {path} printed too much text")
    try:
        body = base64.b64decode("".join(encoded.split()), validate=True)
    except ValueError as exc:
        raise SandboxProviderError(f"reading {path} printed no base64 cut") from exc
    if len(body) != int(count.strip()):
        raise SandboxProviderError(f"reading {path} printed a cut of another length")
    return body


# Authoring and bundle snapshots have a 512 MiB budget for their member bodies.
AUTHORING_ARCHIVE_MAX_BYTES = 512 * 1024 * 1024
# Keep small archives in memory and spill larger ones to disk.
ARCHIVE_SPOOL_MEMORY_BYTES = 4 * 1024 * 1024


@contextmanager
def read_archive_to_spool(
    sandbox: Any,
    path: str,
    limit: int = AUTHORING_ARCHIVE_MAX_BYTES,
    *,
    timeout: int,
    max_memory: int = ARCHIVE_SPOOL_MEMORY_BYTES,
) -> Iterator[IO[bytes]]:
    """Stream a binary archive into a disk-backed spool, stopping past the budget."""
    chunks = sandbox.fs.download_file_stream(path, timeout)
    written = 0
    with tempfile.SpooledTemporaryFile(max_size=max_memory, mode="w+b") as spool:
        try:
            for chunk in chunks:
                if len(chunk) > limit - written:
                    raise SandboxFileTooLargeError(f"{path} is over {limit} bytes")
                spool.write(chunk)
                written += len(chunk)
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        spool.seek(0)
        yield spool


def read_archive_bytes(
    sandbox: Any, path: str, limit: int = AUTHORING_ARCHIVE_MAX_BYTES, *, timeout: int
) -> bytes:
    """Stream binary archives, stopping before buffering a chunk past the budget."""
    with read_archive_to_spool(sandbox, path, limit=limit, timeout=timeout) as spool:
        return spool.read()


def read_file_head(sandbox: Any, path: str, max_bytes: int, *, timeout: int) -> bytes:
    """The whole file when it holds at most ``max_bytes`` bytes.

    Raises ``SandboxFileNotFoundError`` when it is absent, ``SandboxFileTooLargeError``
    when it is larger, and ``SandboxProviderError`` when it cannot be read.
    """
    body = capped_file_head(sandbox, path, timeout, max_bytes)
    if body is None:
        _report_oversized(sandbox, path, max_bytes)
        raise SandboxFileTooLargeError(f"{path} is over {max_bytes} bytes")
    return body


@cache
def _event_reader() -> str:
    # Send the installed reader, not a module resolved from the guest workspace.
    return shlex.quote(Path(__file__).with_name("event_window.py").read_text("utf-8"))


@cache
def _confined_reader() -> str:
    # Send the installed O_NOFOLLOW reader, not a module resolved from the guest workspace.
    return shlex.quote(
        Path(__file__).with_name("confined_file_read.py").read_text("utf-8")
    )


def read_confined_file_head(
    sandbox: Any, root: str, relative_path: str, max_bytes: int, *, timeout: int
) -> bytes:
    """Read a regular file strictly inside ``root`` without following any symlinks.

    Walks ``relative_path`` component-by-component inside the sandbox using
    ``O_NOFOLLOW`` + ``dir_fd`` and rejects symlinks, special files, and root escapes.
    """
    if max_bytes < 0:
        raise ValueError("negative file size limit")
    if (
        not root
        or "\x00" in root
        or not relative_path
        or relative_path.startswith("/")
        or "\\" in relative_path
        or "\x00" in relative_path
        or any(part in ("", ".", "..") for part in relative_path.split("/"))
    ):
        raise SandboxUnsafePathError(
            f"invalid confined sandbox path: root={root!r} rel={relative_path!r}"
        )
    full_path = posixpath.join(root, relative_path)
    read = sandbox.process.exec(
        f"{_SYSTEM_PATH}; python -I -S -c {_confined_reader()} "
        f"{shlex.quote(root)} {shlex.quote(relative_path)} {max_bytes}",
        timeout=timeout,
    )
    if probe_reports_absence(read):
        raise SandboxFileNotFoundError(full_path)
    if read.exit_code == 3:
        raise SandboxUnsafePathError(
            f"unsafe symlink or non-regular path in sandbox: {full_path}"
        )
    if read.exit_code != 0:
        raise SandboxProviderError(f"reading {full_path} exited {read.exit_code}")
    output = _stdout(read)
    count, _newline, encoded = output.partition("\n")
    if not re.fullmatch(r"[0-9]+", count.strip()):
        raise SandboxProviderError(f"reading {full_path} printed no byte count")
    if int(count.strip()) > max_bytes:
        _report_oversized(sandbox, full_path, max_bytes)
        raise SandboxFileTooLargeError(f"{full_path} is over {max_bytes} bytes")
    if len(encoded) > 8 * (max_bytes // 3 + 1):
        raise SandboxProviderError(f"reading {full_path} printed too much text")
    try:
        body = base64.b64decode("".join(encoded.split()), validate=True)
    except ValueError as exc:
        raise SandboxProviderError(
            f"reading {full_path} printed no base64 cut"
        ) from exc
    if len(body) != int(count.strip()):
        raise SandboxProviderError(f"reading {full_path} printed a cut of another length")
    return body


def read_event_window(
    sandbox: Any, path: str, tail_limit: int, stage_limit: int, *, timeout: int
) -> tuple[bytes, bytes]:
    """One guest scan returns the last stage and a byte-limited window of events."""
    if min(tail_limit, stage_limit) <= 0:
        raise ValueError("nonpositive event window limit")
    read = sandbox.process.exec(
        f"{_SYSTEM_PATH}; {file_probe(path)}; python -I -S -c {_event_reader()} "
        f"{shlex.quote(path)} {tail_limit} {stage_limit}",
        timeout=timeout,
    )
    if probe_reports_absence(read):
        raise SandboxFileNotFoundError(path)
    if read.exit_code != 0:
        raise SandboxProviderError(f"reading {path} exited {read.exit_code}")
    output = _stdout(read)
    try:
        body = base64.b64decode("".join(output.split()), validate=True)
    except ValueError as exc:
        raise SandboxProviderError(f"could not decode {path}") from exc
    stage, separator, tail = body.partition(b"\n")
    if not separator or len(stage) > stage_limit or len(tail) > tail_limit:
        raise SandboxProviderError(f"invalid event window from {path}")
    return stage, tail


def _report_oversized(sandbox: Any, path: str, max_bytes: int) -> None:
    """Log an oversized file once per sandbox and path, never with its contents: a run
    is polled again and again and would repeat the same line each time."""
    sandbox_id = getattr(sandbox, "id", None)
    if sandbox_id is not None:
        key = (str(sandbox_id), path)
        with _reported_lock:
            if key in _reported:
                return
            _reported[key] = None
            while len(_reported) > _REPORTED_LIMIT:
                _reported.popitem(last=False)
    logger.warning(
        "sandbox_file_over_limit",
        sandbox_id=sandbox_id,
        path=path,
        max_bytes=max_bytes,
    )
