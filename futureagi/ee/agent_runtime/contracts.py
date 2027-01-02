"""Fixed interfaces between the agent loop host, its drivers and the v2 services."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

EngineName = Literal["python", "python_v2", "omega"]
Surface = Literal["chat", "eval"]
Purpose = Literal["answer", "final", "repair", "check"]
Effect = Literal["read", "write", "delete", "access", "spend"]

# ("eval_task" | "eval_column", id) while a stored group of evals runs, else None.
ENGINE_GROUP: ContextVar[tuple[str, str] | None] = ContextVar(
    "agent_engine_group", default=None
)


@dataclass(frozen=True)
class EngineChoice:
    name: EngineName = "python"
    # default | setting | group | engine_not_installed
    reason: str = "default"
    second_look: bool = False

    @property
    def v2(self) -> bool:
        return self.name != "python"

    @property
    def profile(self) -> str:
        """What can change a verdict. The driver cannot, so it is not named here."""
        if not self.v2:
            return "legacy"
        return "v2+look" if self.second_look else "v2"


@dataclass(frozen=True)
class ReplyFlags:
    """All a driver ever learns about a model reply."""

    call: int
    tool_calls: int = 0
    empty: bool = False
    valid: bool | None = None  # None: nothing to check, or the reply calls tools
    refuted: bool | None = None  # only for purpose "check"


@dataclass
class RunState:
    """Where the run stands. The host writes it, drivers only read it."""

    max_turns: int
    max_repairs: int = 1
    second_look: bool = False
    calls: int = 0  # model calls made
    turns: int = 0  # of them, calls that could use tools
    last: ReplyFlags | None = None  # newest reply that is not a check
    stepped: int = 0  # newest reply whose tool calls have run
    must_finish: bool = False  # sticky: the next model call is the final one
    final_done: bool = False
    repairs: int = 0


class TurnEnded(Exception):
    """The host has ended the turn. Drivers must let this pass."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class EngineFault(RuntimeError):
    """The engine cannot go on. Nothing is lost: PythonDriver continues the run."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class TurnHost(Protocol):
    run_id: str
    state: RunState

    async def call_model(self, purpose: Purpose) -> ReplyFlags: ...

    async def run_step(self, call: int) -> bool:
        """Run every tool call of reply ``call``; returns ``state.must_finish``."""
        ...


class Driver(Protocol):
    async def drive(self, host: TurnHost) -> Literal["done", "empty"]: ...


@dataclass(frozen=True)
class AnswerCheck:
    ok: bool  # usable as it is
    accepted: bool  # usable under the legacy rules, e.g. after clamping a score
    message: str = ""  # shown to the model when it is asked to repair


@dataclass(frozen=True)
class StoredResult:
    handle: str  # "r1", "r2" ...
    view: str  # whole records, true totals, how to read on
    receipt: str  # what the model reads after trimming; names the handle
    facts: dict[str, Any] = field(default_factory=dict)  # ids, names, counts


class ResultStore(Protocol):
    read_tool: Any  # BaseTool "read_result"

    def add(
        self,
        *,
        tool: Any,
        args: dict[str, Any],
        content: str,
        data: Any,
        is_error: bool,
        max_chars: int,
    ) -> StoredResult: ...

    def inputs_not_read(self) -> str: ...


class Toolkit(Protocol):
    @property
    def results(self) -> ResultStore: ...

    all_tools: list[Any]  # everything this run may call
    offered: list[Any]  # schemas sent with the next model call; only grows
    page_tool_names: frozenset[str]  # what today's mode would have allowed

    def index_text(self) -> str: ...

    def offer(self, tool: Any) -> None: ...


@dataclass(frozen=True)
class Recall:
    """The memories of one turn, each {"id", "key", "value"}."""

    entries: list[dict[str, str]]  # what the old loop shows, in its order
    ranked_by: Literal["all", "words", "engine", "recency"]
    # On top of it: what a person asked to save, and what fits the message.
    asked: list[dict[str, str]] = field(default_factory=list)
    matched: list[dict[str, str]] = field(default_factory=list)
    # The names of all of these that a person asked to save.
    asked_for: list[str] = field(default_factory=list)

    def more(self) -> list[dict[str, str]]:
        return [*self.asked, *self.matched]

    def record(self) -> dict[str, Any]:
        """For ``run_info``: which memories the turn has used, and why these."""
        used = [entry["id"] for entry in (*self.entries, *self.more())]
        # The IDs come with a second read. Without it there are none.
        record: dict[str, Any] = {
            "used": list(filter(None, used)),
            "ranked_by": self.ranked_by,
        }
        if self.ranked_by != "all":
            record["newest"] = len(self.entries)
            record["asked"] = len(self.asked)
            record["matched"] = len(self.matched)
        return record
