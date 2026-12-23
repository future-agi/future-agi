"""Which sessions a changed topic takes, asked of the fast model.

When a person adds, splits or removes a topic, the re-sort
(``tfc.temporal.topics.resort``) moves sessions towards what changed. By
vectors alone an added topic took almost nothing on varied traffic: its name
and description sit well under the similarity that shows a session belongs
to it. So the sessions' answers are put to the model against the topics,
as they were when they were read (``choose``):

- what a split or removed topic holds, all of it, against the topics that may
  take it;
- for an added topic, the other sessions, nearest first, STEP at a time,
  against every open topic: a session moves only when the model picks the
  added one. Nearness orders them well enough to stop at the first step that
  gives it less than MIN_YIELD of its sessions: measured on real answers with
  each of 41 topics added in turn, that found nine in ten of its sessions
  after asking about a fifth of them all.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import structlog

from ee.agenthub.insights.llm import InsightModelError, Spend
from ee.agenthub.topics import choose

logger = structlog.get_logger(__name__)

STEP = 200
MIN_YIELD = 0.05
MAX_ASKED = 5000


@dataclass(frozen=True)
class Session:
    """A session a change may move: its answer, the topics that may take it,
    how near the nearest of them is, and whether it may also stay with any
    other topic (it is held by none that was split or removed)."""

    unit_id: str
    statement: str
    takers: frozenset[str]
    nearness: float = 0.0
    may_stay: bool = True


def claims(
    question: str,
    choices: list[choose.Choice],
    parents: dict[str, str | None],
    sessions: list[Session],
    *,
    spend: Spend | None = None,
    going: Callable[[], bool] = lambda: True,
) -> dict[str, str | None]:
    """{unit id: the topic or subtopic that takes it, None when it stays}.
    ``parents`` maps each open topic to its parent. {} when the model can't
    be asked: the caller then goes by vectors. ``going`` False stops asking
    (the lens changed under it)."""
    decided: dict[str, str | None] = {}

    def settle(session: Session, key: str | None) -> bool:
        """Notes the model's pick for a session; whether a changed topic
        takes it."""
        fits = key is not None and (
            key in session.takers or parents.get(key) in session.takers
        )
        decided[session.unit_id] = key if fits else None
        return fits

    def ask(
        group: list[Session],
        offered: list[choose.Choice],
        said: dict[str, str | None],
    ) -> int:
        """Asks about the answers in the group that ``said`` has no pick for
        yet and adds their picks to it; returns how many of the group a
        changed topic takes."""
        texts = {session.statement for session in group} - said.keys()
        found = choose.choose([choose.Ask(question, offered, sorted(texts))], spend)[0]
        if len(found) * 2 < len(texts):
            raise InsightModelError("Most answers got no reply.", unavailable=True)
        said.update(found)
        return sum(settle(session, said.get(session.statement)) for session in group)

    try:
        bound: dict[frozenset, list[Session]] = {}
        for session in sessions:
            if not session.may_stay:
                bound.setdefault(session.takers, []).append(session)
        for takers, group in bound.items():
            ask(group, [c for c in choices if c.key in takers], {})
        free = [session for session in sessions if session.may_stay]
        free.sort(key=lambda session: (-session.nearness, session.unit_id))
        said: dict[str, str | None] = {}
        for start in range(0, min(len(free), MAX_ASKED), STEP):
            step = free[start : start + STEP]
            if not going() or ask(step, choices, said) < MIN_YIELD * len(step):
                break
        # Equal answers go one way, also those past the last step.
        for session in free:
            if session.unit_id not in decided and session.statement in said:
                settle(session, said[session.statement])
    except InsightModelError:
        logger.warning("topics_claim_model_unavailable", sessions=len(sessions))
        return {}
    # Further off than the last step that found any: they stay.
    return {session.unit_id: None for session in sessions} | decided
