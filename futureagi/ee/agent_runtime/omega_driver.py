"""The Python side of the engine protocol: one run, and one ranking of memories.

The engine is not trusted. In a run it may ask only for what the Python loop would
ask for at that point, or for the one second look. Everything else is a breach, and
like any other engine fault it hands the run to the Python loop.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

import structlog

from ee.agent_runtime.contracts import (
    EngineChoice,
    EngineFault,
    Purpose,
    RunState,
    TurnHost,
)
from ee.agent_runtime.process import (
    PROTOCOL,
    OmegaProcess,
    ProcessConnection,
    count,
    get_process,
)
from ee.agent_runtime.python_driver import PythonDriver
from ee.agent_runtime.wire import WireError, encode_frame

logger = structlog.get_logger(__name__)

# How long the engine may take for its next frame, and for one ranking with its
# wait for a place, the start of a child and the connection.
_FRAME_SECONDS = 10.0
_RANK_SECONDS = 3.0

_PURPOSES = ("answer", "final", "repair", "check")
_STOPS = ("answer", "empty", "turn_limit")
_ENGINE_ERRORS = ("bad_frame", "unsupported_protocol", "internal")

_MAX_RECORDS = 1_000
_MAX_RANK_BODY = 512 * 1024
_MAX_QUERY = 4_000


class _AskedForError(Exception):
    """What ``PythonDriver`` asked for: a purpose, or ``step``."""


class _OnlyListens:
    """A host that does nothing: it tells what a driver would ask for next."""

    run_id = ""

    def __init__(self, state: RunState):
        self.state = state

    async def call_model(self, purpose: Purpose) -> Any:
        raise _AskedForError(purpose)

    async def run_step(self, call: int) -> bool:
        raise _AskedForError("step")


async def _python_would(state: RunState) -> tuple[str | None, Literal["done", "empty"]]:
    """The next request of the Python loop, or None and how the run has ended.

    Asked of the loop itself, so that there is no second copy of its rules.
    """
    try:
        return None, await PythonDriver().drive(_OnlyListens(state))
    except _AskedForError as asked:
        return asked.args[0], "done"


class OmegaDriver:
    """Lets the engine say what comes next. Errors of the host pass unchanged."""

    def __init__(self, process: OmegaProcess | None = None) -> None:
        self.process = process or get_process("run")
        self.version: str | None = None  # known after hello
        self.wait_seconds = 0.0  # spent on the engine, not on the host
        # A check has refuted the verdict, and no new answer was asked for yet.
        self.owes_answer = False
        # The host raised an ``EngineFault`` in the middle of its own work.
        self.host_failed = False
        self.last_frame: str | None = None
        self._checked = False

    async def drive(self, host: TurnHost) -> Literal["done", "empty"]:
        state = host.state
        with self._on_the_engine():
            connection = await self.process.connect()
        try:
            self.version = connection.engine_version
            frame: dict[str, Any] = {
                "type": "run.start",
                "protocol": PROTOCOL,
                "run_id": str(host.run_id),
                "max_turns": int(state.max_turns),
                "max_repairs": int(state.max_repairs),
                "second_look": bool(state.second_look),
            }
            while True:
                request, ending = await self._next(connection, frame, state)
                if request is None:
                    return ending
                if request == "step":
                    assert state.last is not None
                    call = state.last.call
                    finish = await self._host_work(host, host.run_step, call)
                    frame = {
                        "type": "step.result",
                        "call": call,
                        "finish": bool(finish),
                    }
                else:
                    frame = await self._call_model(host, request)
        finally:
            connection.close()

    async def _next(
        self, connection: ProcessConnection, frame: dict[str, Any], state: RunState
    ) -> tuple[str | None, Literal["done", "empty"]]:
        """Answer the engine and return its next request, checked."""
        with self._on_the_engine():
            answer = await connection.ask(frame, _FRAME_SECONDS)
            checked = await self._check(answer, state)
        return checked

    @contextmanager
    def _on_the_engine(self) -> Iterator[None]:
        """Count the time. No host code runs in here, so any error is one of ours, and
        it must not cost the run."""
        started = time.monotonic()
        try:
            yield
        except EngineFault:
            raise
        except Exception as exc:  # noqa: BLE001
            raise EngineFault("internal") from exc
        finally:
            self.wait_seconds += time.monotonic() - started

    async def _check(
        self, frame: dict[str, Any], state: RunState
    ) -> tuple[str | None, Literal["done", "empty"]]:
        # Every value is compared with ``in`` a tuple or by its exact type: a list
        # is no error there, and True is no 1.
        kind = frame.get("type")
        number = frame.get("model_calls" if kind == "run.done" else "call")
        self.last_frame = kind if isinstance(kind, str) else None
        if kind == "run.error":
            code = frame.get("code")
            raise EngineFault(code if code in _ENGINE_ERRORS else "internal")
        if (
            kind not in ("model.call", "step.call", "run.done")
            or type(number) is not int
            or (kind == "model.call" and frame.get("purpose") not in _PURPOSES)
            or (kind == "run.done" and frame.get("stop") not in _STOPS)
        ):
            self.last_frame = None
            raise EngineFault("bad_frame")

        expected, ending = await _python_would(state)
        last = state.last
        if self.owes_answer:
            expected = "answer"
        may_check = (
            state.second_look
            and not self._checked
            and expected is None
            and last is not None
            and not last.empty
            and last.valid is not False
            and not state.repairs
        )
        if kind == "model.call":
            request = frame["purpose"]
            in_order = number == state.calls + 1 and (
                request == expected or (request == "check" and may_check)
            )
        elif kind == "step.call":
            request = "step"
            in_order = expected == "step" and last is not None and number == last.call
        else:
            # Its ``stop`` is not needed: the host knows how its last reply was.
            request = None
            in_order = expected is None and number == state.calls
        if not in_order:
            raise EngineFault("breach")
        return request, ending

    async def _call_model(self, host: TurnHost, purpose: Any) -> dict[str, Any]:
        if purpose == "check":
            self._checked = True
        self.owes_answer = False
        reply = await self._host_work(host, host.call_model, purpose)
        frame: dict[str, Any] = {
            "type": "model.result",
            "call": int(reply.call),
            "tool_calls": int(reply.tool_calls),
            "empty": bool(reply.empty),
        }
        if purpose == "check":
            self.owes_answer = frame["refuted"] = bool(reply.refuted)
        elif reply.valid is not None:
            frame["valid"] = bool(reply.valid)
        return frame

    async def _host_work(self, host: TurnHost, work: Any, argument: Any) -> Any:
        """The host's own work. It is never repeated, whatever it raises.

        ``EngineFault`` is also how a host refuses a request before it begins. Only
        then may the Python loop go on.
        """
        state = host.state
        before = state.calls, state.stepped
        try:
            return await work(argument)
        except EngineFault:
            self.host_failed = (state.calls, state.stepped) != before
            raise


async def drive_with_takeover(
    host: TurnHost, choice: EngineChoice, record: dict[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    """Run the chosen loop to its end. When the engine is lost, the Python loop goes on.

    Returns the result and the driver record. A caller who passes ``record`` also has
    it when the run raises: it is filled before the Python loop goes on.
    """
    record = {} if record is None else record
    record.update(
        engine=choice.name, version=None, takeover=None, engine_wait_seconds=0.0
    )
    if choice.name != "omega":
        return await PythonDriver().drive(host), record

    driver = OmegaDriver()
    try:
        return await driver.drive(host), record
    except EngineFault as fault:
        if driver.host_failed:
            raise
        record["takeover"] = {"code": fault.code, "at_call": host.state.calls}
        if fault.code == "breach":
            logger.warning(
                "omega_engine_breach",
                role="run",
                run_id=str(host.run_id),
                at_call=host.state.calls,
                frame=driver.last_frame,
            )
    finally:
        record["version"] = driver.version
        record["engine_wait_seconds"] = driver.wait_seconds
    # Outside of the except block: an error of the host must not name ours as its cause.
    if driver.owes_answer:
        # The judge has just refuted its verdict. The run's state does not say so, and
        # the Python loop alone would return that verdict.
        await host.call_model("answer")
    return await PythonDriver().drive(host), record


async def rank_memories(
    query: str, records: list[dict[str, Any]], limit: int
) -> list[str]:
    """The IDs of the records that fit the query, best first, at most ``limit``.

    Takes 3 s at most, and raises ``EngineFault`` when there is no ranking.
    """
    deadline = time.monotonic() + _RANK_SECONDS
    try:
        opening = _rank_frame(query, records, limit)
        connection = await get_process("memory").connect(deadline)
        try:
            answer = await connection.ask(opening, deadline - time.monotonic())
        finally:
            connection.close()
        return _ranked_ids(answer, opening)
    except EngineFault as fault:
        # Recall goes on without a word, so this line is all there is to see.
        if fault.code == "breach":
            logger.warning("omega_engine_breach", role="memory", frame="memory.ranked")
            count("agent_runtime.breaches", surface="memory", engine="omega")
        else:
            logger.info("omega_memory_not_ranked", code=fault.code)
        raise


def _rank_frame(
    query: str, records: list[dict[str, Any]], limit: int
) -> dict[str, Any]:
    if (
        not isinstance(query, str)
        or not isinstance(records, list)
        or len(records) > _MAX_RECORDS
        or type(limit) is not int
        or limit < 0
    ):
        raise EngineFault("bad_request")
    sent = []
    for record in records:
        if not all(
            isinstance(record.get(key), str) for key in ("id", "text", "updated_at")
        ):
            raise EngineFault("bad_request")
        # These three and nothing else of the row.
        sent.append({key: record[key] for key in ("id", "text", "updated_at")})
    if len({record["id"] for record in sent}) != len(sent):
        raise EngineFault("bad_request")
    opening = {
        "type": "memory.rank",
        "protocol": PROTOCOL,
        "query": query[:_MAX_QUERY],  # a long message is ranked by its beginning
        "limit": limit,
        "records": sent,
    }
    try:
        if len(encode_frame(opening, role="memory")) - 4 > _MAX_RANK_BODY:
            raise EngineFault("bad_request")
    except WireError as exc:
        raise EngineFault("bad_request") from exc
    return opening


def _ranked_ids(answer: dict[str, Any], opening: dict[str, Any]) -> list[str]:
    if answer.get("type") == "run.error":
        code = answer.get("code")
        raise EngineFault(code if code in _ENGINE_ERRORS else "internal")
    ids = answer.get("ids")
    if answer.get("type") != "memory.ranked" or not isinstance(ids, list):
        raise EngineFault("bad_frame")
    known = {record["id"] for record in opening["records"]}
    if (
        not all(isinstance(item, str) and item in known for item in ids)
        or len(set(ids)) != len(ids)
        or len(ids) > opening["limit"]
    ):
        raise EngineFault("breach")
    return ids
