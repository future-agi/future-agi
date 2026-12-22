"""Provider exec responses for bounded guest reads; other commands go to the caller."""

from __future__ import annotations

import base64
import json
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, NoReturn


@dataclass(frozen=True)
class Read:
    kind: str
    path: str
    count: int


class RefusedRead(BaseException):
    """A guest file read a test does not allow. Not an Exception, so no ``except
    Exception`` in the code under test can take it for a failed read and carry on."""


def refuse_read(path: str, *_args: Any, **_kwargs: Any) -> NoReturn:
    """A file system download, whole or streamed, that fails the test."""
    raise RefusedRead(f"a sandbox file was downloaded: {path}")


class Oversized:
    """A file of ``size`` bytes that is never built whole."""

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
    body_cmd = command
    if body_cmd.startswith("PATH="):
        _, _, body_cmd = body_cmd.partition("; ")
    if not body_cmd.startswith("test -f "):
        return None
    if 'base64 <"$t"' in body_cmd:
        words = shlex.split(body_cmd)
        head = words.index("head")
        kind, flag, limit, path = words[head : head + 4]
        assert flag == "-c" and path == words[2]
        count = int(limit)
    elif "; python -I -S -c " in body_cmd:
        words = shlex.split(body_cmd)
        path, tail, stage = words[-3:]
        assert path == words[2]
        kind, count = "events", int(tail)
        stage_limit = int(stage)
    else:
        return None
    if reads is not None:
        reads.append(Read(kind, path, count))
    if path not in files:
        return SimpleNamespace(exit_code=1, result="futureagi-path-absent\n")
    value = files[path]
    if isinstance(value, Exception):
        raise value
    if kind == "head":
        cut = (
            value.first(count) if isinstance(value, Oversized) else _body(value)[:count]
        )
        encoded = "" if len(cut) >= count else base64.encodebytes(cut).decode()
        result = f"{len(cut)}\n{encoded}"
    else:
        # A synthetic large file has no events. Real test logs are small enough to
        # slice directly, independently of the guest reader's streaming algorithm.
        data = value.first(count + 1) if isinstance(value, Oversized) else _body(value)
        last_stage = next(
            (
                line.rstrip(b"\n")
                for line in reversed(data.splitlines(keepends=True))
                if b"harness.stage.started" in line and len(line) <= stage_limit
            ),
            b"",
        )
        window = data if len(data) <= count else data[-count - 1 :].partition(b"\n")[2]
        result = base64.b64encode(last_stage + b"\n" + window).decode()
    return SimpleNamespace(exit_code=0, result=result)


def reading_exec(
    files: Mapping[str, Any],
    otherwise: Callable[..., Any] | None = None,
    *,
    reads: list[Read] | None = None,
) -> Callable[..., Any]:
    def run(command: str, **kwargs: Any) -> Any:
        answered = answer_read(files, command, reads)
        if answered is not None:
            return answered
        if otherwise is not None:
            return otherwise(command, **kwargs)
        return SimpleNamespace(exit_code=0, result="")

    return run
