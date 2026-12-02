"""A stand-in for the sandbox shell answering the bounded reads in
``simulate.services.hosted_sandbox.guest_files``.

Those reads go through ``process.exec``, not the provider's file download. A test
gives a fake sandbox ``reading_exec(files)`` as its ``exec``: each read is answered
from ``files`` as ``head``, ``tail`` and ``grep`` would answer it, and every other
command goes to the fake's own ``exec``."""

from __future__ import annotations

import base64
import json
import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

_READ = re.compile(
    r"^test -e (?P<path>\S+) \|\| exit 44; "
    r"test -f \S+ && test -r \S+ \|\| exit 45; "
    r"\{ (?P<reader>.+); \} 2>/dev/null \| base64$"
)


@dataclass(frozen=True)
class Read:
    """One bounded read: ``kind`` is head, tail or grep, ``count`` its byte limit."""

    kind: str
    path: str
    count: int


class Oversized:
    """A file of ``size`` bytes that is never built whole; a read gets what it asks."""

    def __init__(self, size: int, fill: bytes = b" ") -> None:
        self.size = size
        self.fill = fill

    def first(self, count: int) -> bytes:
        return self.fill * min(count, self.size)


def _body(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    return json.dumps(value).encode()


def answer_read(
    files: Mapping[str, Any], command: str, reads: list[Read] | None = None
) -> SimpleNamespace | None:
    """The shell's answer to ``command`` when it is a bounded read, else ``None``.

    A path missing from ``files`` is absent; an exception there is raised as the
    provider would raise it."""
    match = _READ.match(command)
    if match is None:
        return None
    path = shlex.split(match["path"])[0]
    words = shlex.split(match["reader"])
    kind = words[0]
    count = int(words[-1] if kind == "grep" else words[2])
    if reads is not None:
        reads.append(Read(kind, path, count))
    if path not in files:
        return SimpleNamespace(exit_code=44, result="")
    value = files[path]
    if isinstance(value, Exception):
        raise value
    if isinstance(value, Oversized):
        out = b"" if kind == "grep" else value.first(count)
    elif kind == "head":
        out = _body(value)[:count]
    elif kind == "tail":
        out = _body(value)[-count:]
    else:
        text = words[3].encode()
        found = [line for line in _body(value).split(b"\n") if text in line]
        out = (found[-1] + b"\n")[:count] if found else b""
    return SimpleNamespace(exit_code=0, result=base64.b64encode(out).decode())


def reading_exec(
    files: Mapping[str, Any],
    otherwise: Callable[..., Any] | None = None,
    *,
    reads: list[Read] | None = None,
) -> Callable[..., Any]:
    """An ``exec`` answering bounded reads from ``files`` and passing anything else to
    ``otherwise``, which by default succeeds with no output."""

    def run(command: str, **kwargs: Any) -> Any:
        answered = answer_read(files, command, reads)
        if answered is not None:
            return answered
        if otherwise is not None:
            return otherwise(command, **kwargs)
        return SimpleNamespace(exit_code=0, result="")

    return run
