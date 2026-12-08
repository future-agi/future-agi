"""Bounded reads of files the code inside a hosted sandbox can write.

That code decides how large such a file is, so it is never downloaded whole. The
sandbox's own shell reads at most a set number of bytes and hands them back
base64-encoded: an exec result is text, and a provider may rewrite its line breaks.
Every provider offers ``process.exec``, so this works the same on each.
"""

from __future__ import annotations

import base64
import shlex
import threading
from collections import OrderedDict
from typing import Any

import structlog

from .base import SandboxFileNotFoundError, SandboxProviderError

logger = structlog.get_logger(__name__)

# Exit codes the read command uses for a missing path and for one that is not a
# readable regular file (a directory, a device or a pipe).
_ABSENT_EXIT = 44
_NOT_A_FILE_EXIT = 45
# How many (sandbox, path) pairs remember their oversized file was already logged.
_REPORTED_LIMIT = 1024
_reported: OrderedDict[tuple[str, str], None] = OrderedDict()
_reported_lock = threading.Lock()


class SandboxFileTooLargeError(SandboxProviderError):
    """A file over the size its reader allows. No more than that size plus one byte
    left the sandbox."""


def read_file_head(sandbox: Any, path: str, max_bytes: int, *, timeout: int) -> bytes:
    """The whole file when it holds at most ``max_bytes`` bytes.

    Raises ``SandboxFileNotFoundError`` when it is absent, ``SandboxFileTooLargeError``
    when it is larger, and ``SandboxProviderError`` when it cannot be read.
    """
    reader = f"head -c {max_bytes + 1} {shlex.quote(path)}"
    body = _read(sandbox, path, reader, timeout)
    if len(body) > max_bytes:
        _report_oversized(sandbox, path, max_bytes)
        raise SandboxFileTooLargeError(f"{path} is over {max_bytes} bytes")
    return body


def read_file_tail(sandbox: Any, path: str, max_bytes: int, *, timeout: int) -> bytes:
    """The file's last ``max_bytes`` bytes, or all of it when it is smaller.

    When exactly ``max_bytes`` come back, the first line may be cut. Raises
    ``SandboxFileNotFoundError`` when the file is absent.
    """
    reader = f"tail -c {max_bytes} {shlex.quote(path)}"
    return _read(sandbox, path, reader, timeout)


def read_last_line_with(
    sandbox: Any, path: str, text: str, max_bytes: int, *, timeout: int
) -> bytes:
    """The file's last line containing ``text``, cut to ``max_bytes`` bytes; empty when
    no line does. Raises ``SandboxFileNotFoundError`` when the file is absent."""
    reader = (
        f"grep -F -e {shlex.quote(text)} {shlex.quote(path)} "
        f"| tail -n 1 | head -c {max_bytes}"
    )
    return _read(sandbox, path, reader, timeout)


def _read(sandbox: Any, path: str, reader: str, timeout: int) -> bytes:
    quoted = shlex.quote(path)
    result = sandbox.process.exec(
        f"test -e {quoted} || exit {_ABSENT_EXIT}; "
        f"test -f {quoted} && test -r {quoted} || exit {_NOT_A_FILE_EXIT}; "
        f"{{ {reader}; }} 2>/dev/null | base64",
        timeout=timeout,
    )
    code = result.exit_code
    if code == _ABSENT_EXIT:
        raise SandboxFileNotFoundError(f"{path} does not exist")
    if code:
        raise SandboxProviderError(f"could not read {path} (exit {code})")
    try:
        # Line breaks and any other character outside the alphabet are skipped.
        return base64.b64decode(str(result.result or ""))
    except ValueError as exc:  # binascii.Error is a ValueError
        raise SandboxProviderError(f"could not decode {path}") from exc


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
