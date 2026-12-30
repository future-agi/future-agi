"""The size refusal shared by every skill evidence read.

TrajectDB has no ``throwIf``, so no statement refuses itself. A read asks for
one row more than it may return, and Python refuses the result that has it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, TypeVar

SKILL_REPLAY_OVERFLOW_MESSAGE = "Skill load replay key budget exceeded"
# Every list's answer when a SKILL filter needs more skill loads than one exact
# read admits; the graph and the Skills hub refuse the same overflow.
SKILL_LIST_TOO_LARGE_MESSAGE = (
    "Too many skill matches. Narrow the time range or filters."
)

Rows = TypeVar("Rows", bound=Sequence[Any])


class SkillReplayBudgetExceeded(RuntimeError):
    """An exact skill read exceeded its row budget; no prefix is usable."""


def refuse_overflow(rows: Rows, cap: int) -> Rows:
    """``rows``, or ``SkillReplayBudgetExceeded`` when there are more than
    ``cap``: then they are a prefix, and a prefix is never an answer."""
    if len(rows) > cap:
        raise SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE)
    return rows


def is_skill_replay_overflow(exc: BaseException) -> bool:
    """Whether ``exc`` is the typed size refusal. A server's own error never is:
    a read that ran out of memory or time is a read budget error
    (``errors.is_read_budget_error``)."""
    return isinstance(exc, SkillReplayBudgetExceeded)


__all__ = [
    "SKILL_LIST_TOO_LARGE_MESSAGE",
    "SKILL_REPLAY_OVERFLOW_MESSAGE",
    "SkillReplayBudgetExceeded",
    "is_skill_replay_overflow",
    "refuse_overflow",
]
