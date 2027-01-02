"""A stand-in for the Node engine: the same protocol, and every way to break it.

As a program it is the child, started by ``FakeProcess`` with ``python -S`` so that it
is ready quickly and needs no Node. It gets its orders on the command line, because a
child has no environment but ``PATH``. With ``--log`` it writes down what it saw.

Tests of other packages: ``with installed("run") as engine:`` puts it in the place of
the real engine for ``get_process("run")``; ``engine._generation.process`` is the child.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import struct
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# ── The child ──


def _log(options: argparse.Namespace, **event: Any) -> None:
    if options.log:
        line = (json.dumps(event) + "\n").encode()
        file = os.open(options.log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.write(file, line)
        os.close(file)


async def _read(reader: asyncio.StreamReader) -> dict[str, Any]:
    size = struct.unpack(">I", await reader.readexactly(4))[0]
    frame: dict[str, Any] = json.loads(await reader.readexactly(size))
    return frame


class _Connection:
    def __init__(self, options, number, reader, writer):
        self.options, self.number = options, number
        self.reader, self.writer = reader, writer
        self.sent = 0

    async def send(self, frame: Any) -> None:
        """``frame``: an object, or text that is sent as it is."""
        if self.sent == self.options.die_before_frame:
            print("crash", flush=True)
            os._exit(70)
        self.sent += 1
        text = frame if isinstance(frame, str) else json.dumps(frame)
        if text == "<deep>":
            text = "[" * 60_000
        elif text == "<long number>":
            text = '{"type":"model.call","purpose":"answer","call":' + "9" * 5_000 + "}"
        elif text == "<too large>":
            text = '"' + "x" * (2 * 1024 * 1024) + '"'
        body = text.encode("utf-8", "surrogateescape")
        self.writer.write(struct.pack(">I", len(body)) + body)
        await self.writer.drain()

    async def receive(self) -> dict[str, Any]:
        frame = await _read(self.reader)
        _log(self.options, connection=self.number, got=frame)
        return frame

    async def serve(self) -> None:
        options = self.options
        odd = not options.only_first or self.number == 1
        if odd and options.no_hello:
            await self.closing()
        times = self.number if options.later else 1
        await asyncio.sleep(options.hello_delay * times)
        hello = {
            "type": "hello",
            "protocol": 1,
            "engine": "1.0.0",
            "core": "1.17.2",
            "role": options.role,
        }
        await self.send({**hello, **json.loads(options.hello)})
        _log(options, connection=self.number, greeted=True)
        if odd and options.deaf:
            self.writer.transport.pause_reading()
            await asyncio.sleep(3600)
        start = await self.receive()
        if odd and options.block:
            _log(options, connection=self.number, blocked=True)
            while True:
                pass
        if odd and options.play is not None:
            for item in json.loads(options.play):
                if item == "<read>":
                    await self.receive()
                elif item == "<hang up>":
                    return
                else:
                    await self.send(item)
        elif options.role == "memory":
            await asyncio.sleep(options.rank_delay)
            ids = [record["id"] for record in reversed(start["records"])]
            await self.send({"type": "memory.ranked", "ids": ids[: start["limit"]]})
        else:
            await self.follow(start)
        await self.closing()

    async def closing(self) -> None:
        with contextlib.suppress(ConnectionError):
            await self.reader.read()
        raise asyncio.IncompleteReadError(b"", None)

    async def follow(self, start: dict[str, Any]) -> None:
        """The rules of the Python loop, and one check when it is asked for."""
        call = turns = 0
        purpose, checked = "answer", not start["second_look"]
        while True:
            call += 1
            turns += purpose == "answer"
            await self.send({"type": "model.call", "call": call, "purpose": purpose})
            reply = await self.receive()
            if purpose == "check":
                checked = True
                if not reply["refuted"]:
                    break
                purpose = "answer"
            elif purpose == "repair":
                break
            elif reply["tool_calls"]:
                await self.send({"type": "step.call", "call": call})
                over = (await self.receive())["finish"] or turns >= start["max_turns"]
                purpose = "final" if over else "answer"
            elif reply["empty"]:
                if purpose == "final":
                    break
                purpose = "final"
            elif reply.get("valid") is False:
                if not start["max_repairs"]:
                    break
                purpose = "repair"
            elif checked:
                break
            else:
                purpose = "check"
        await self.send({"type": "run.done", "stop": "answer", "model_calls": call})


async def _serve(options: argparse.Namespace) -> None:
    connections = 0

    async def accept(reader, writer) -> None:
        nonlocal connections
        connections += 1
        number = connections
        try:
            await _Connection(options, number, reader, writer).serve()
        except (ConnectionError, asyncio.IncompleteReadError):
            _log(options, connection=number, closed=True)
        finally:
            writer.close()

    server = await asyncio.start_unix_server(accept, options.socket, backlog=511)
    folder = os.path.dirname(options.socket)
    _log(
        options,
        environment=sorted(os.environ),
        folder_mode=oct(os.stat(folder).st_mode & 0o777),
        process_group=os.getpgid(0),
        pid=os.getpid(),
    )
    print("ready", flush=True)
    if options.complain:
        print(options.complain, file=sys.stderr, flush=True)
    for text in options.say:
        print(text, flush=True)
    for _ in range(options.flood_mb):
        sys.stdout.write("x" * 1024 * 1024)
    sys.stdout.flush()
    async with server:
        await asyncio.Event().wait()


def _watch_stdin(options: argparse.Namespace) -> None:
    sys.stdin.buffer.read()
    _log(options, stdin_closed=True)
    if not options.ignore_stdin:
        os._exit(0)


def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--log")
    parser.add_argument("--ready-delay", type=float, default=0)
    parser.add_argument("--exit-at-start", action="store_true")
    parser.add_argument("--hello", default="{}", help="fields to replace")
    parser.add_argument("--hello-delay", type=float, default=0)
    parser.add_argument("--later", action="store_true", help="hello after n delays")
    parser.add_argument("--no-hello", action="store_true")
    parser.add_argument("--deaf", action="store_true", help="stop reading after hello")
    parser.add_argument("--block", action="store_true", help="hang the whole child")
    parser.add_argument("--play", help='JSON list of frames, "<read>", "<hang up>"')
    parser.add_argument("--only-first", action="store_true", help="then follow")
    parser.add_argument("--die-before-frame", type=int, default=-1)
    parser.add_argument("--rank-delay", type=float, default=0)
    parser.add_argument("--say", action="append", default=[])
    parser.add_argument("--complain", help="one line on stderr")
    parser.add_argument("--flood-mb", type=int, default=0)
    parser.add_argument("--ignore-stdin", action="store_true")
    options = parser.parse_args()
    threading.Thread(target=_watch_stdin, args=(options,), daemon=True).start()
    time.sleep(options.ready_delay)
    if options.exit_at_start:
        print("crash", flush=True)
        os._exit(70)
    asyncio.run(_serve(options))


# ── For the tests ──


def fake_process(role: str = "run", *options: str) -> Any:
    """An ``OmegaProcess`` whose children are this program."""
    from ee.agent_runtime.process import OmegaProcess

    class FakeProcess(OmegaProcess):
        options: list[str] = []

        def _command(self, socket_path: str) -> list[str]:
            program = [sys.executable, "-S", "-E", __file__]
            return [
                *program,
                "--role",
                self.role,
                "--socket",
                socket_path,
                *self.options,
            ]

    process = FakeProcess(role)
    process.options = [str(option) for option in options]
    return process


def end(process: Any, seconds: float = 10.0) -> None:
    """End the children of a process and wait until they are gone."""
    for child in process.leave():
        assert child.ended.wait(seconds), "a child of the engine did not end"


def make_ready(process: Any, seconds: float = 30.0) -> Any:
    """Start a child and wait until it is ready, however slow this machine is."""
    child = process._take_place()
    process.give_back(child)
    deadline = time.monotonic() + seconds
    while not child.said_ready:
        assert child.accepting and time.monotonic() < deadline, "no child got ready"
        time.sleep(0.02)
    return child


@contextlib.contextmanager
def installed(role: str = "run", *options: str, ready: bool = True) -> Iterator[Any]:
    """The fake engine in the place of the real one, for the whole Python process."""
    from ee.agent_runtime import process as module

    fake = fake_process(role, *options)
    before = module._processes.get(role)
    module._processes[role] = fake
    try:
        if ready:
            make_ready(fake)
        yield fake
    finally:
        if before is None:
            module._processes.pop(role, None)
        else:
            module._processes[role] = before
        end(fake)


def seen(log: Path) -> list[dict[str, Any]]:
    """The events that a child has written to its ``--log``."""
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


if __name__ == "__main__":
    _main()
