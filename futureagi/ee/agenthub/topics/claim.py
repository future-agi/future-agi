"""Which sessions a changed topic takes, asked of the fast model.

When a person adds, splits or removes a topic, the re-sort
(``tfc.temporal.topics.resort``) moves sessions towards what changed. By
vectors alone an added topic took almost nothing on varied traffic: its name
and description sit well under the similarity that shows a session belongs
to it. So the sessions' answers are put to the model against the topics,
as they were when they were read (``choose``):

- what a split or removed topic holds against the topics that may take it;
- for an added topic, the other sessions against every open topic: a session
  moves only when the model picks the added one. Nearness orders them well
  enough to stop at the first step that gives it less than MIN_YIELD of its
  sessions: measured with Claude Haiku 5.5 on real answers, with each of 41
  topics added in turn, that found nine in ten of its sessions after asking
  about a fifth of them all.

Both are asked about nearest first, STEP sessions at a time and MAX_ASKED at
most, and equal answers go one way. What a split or removed topic holds beyond
that goes by its vectors; any other session stays where it is.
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
    ``parents`` maps each open topic to its parent. The caller goes by vectors
    for a session left out, and for all of them when the model can't be asked
    ({}). ``going`` False stops asking (the lens changed under it)."""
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
        group: list[Session], offered: list[choose.Choice], least: float = 0.0
    ) -> None:
        """Asks which of ``offered`` takes each of the group's sessions, a
        step at a time, until a step gives the changed topics less than
        ``least`` of its sessions."""
        said: dict[str, str | None] = {}
        group.sort(key=lambda session: (-session.nearness, session.unit_id))
        for start in range(0, min(len(group), MAX_ASKED), STEP):
            if not going():
                break
            step = group[start : start + STEP]
            texts = {session.statement for session in step} - said.keys()
            said.update(choose.answers(question, offered, texts, spend))
            took = [
                settle(session, said[session.statement])
                for session in step
                if session.statement in said
            ]
            if sum(took) < least * len(step):
                break
        # Equal answers go one way, also those past the last step.
        for session in group:
            if session.unit_id not in decided and session.statement in said:
                settle(session, said[session.statement])

    free = [session for session in sessions if session.may_stay]
    bound: dict[frozenset, list[Session]] = {}
    for session in sessions:
        if not session.may_stay:
            bound.setdefault(session.takers, []).append(session)
    try:
        for takers, group in bound.items():
            ask(group, [c for c in choices if c.key in takers])
        ask(free, choices, MIN_YIELD)
    except InsightModelError:
        logger.warning("topics_claim_model_unavailable", sessions=len(sessions))
        return {}
    # Further off than the last step that found any: they stay.
    return {session.unit_id: None for session in free} | decided
