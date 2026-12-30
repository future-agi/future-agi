"""The two groups of a report that compares a split: the units that ran a
prompt version against those that ran another version of its template, or
the units that ran a model against those that ran another one.

A unit is on side "a" when one of its LLM spans ran the candidate, and on
side "b" when none did but one ran a peer (another version of the
candidate's template) or, for a model, any other model: the rule the change
explanations compare by (``why_behaviour``). A unit that ran neither is in
no group. The report's sample is drawn over the scope as usual, then each
picked unit is put in its group by one bounded read, and each group gets
half the sample (a group with fewer gives the rest to the other), in the
pick's own uniform order.
"""

from __future__ import annotations

import hashlib
import uuid

from tracer.services.trajectdb.query_builders import insights_split
from tracer.services.trajectdb.query_builders.why_events import complete
from tracer.services.trajectdb.query_builders.why_events import bare_models

PROMPT = "prompt"
MODEL = "model"
LANES = (PROMPT, MODEL)
GROUP_A = "a"
GROUP_B = "b"
GROUPS = (GROUP_A, GROUP_B)
# The units a split report picks over its scope before they are put in their
# groups: as many as the largest sample, so the smaller group still finds
# its half when it holds one in six of the scope or more.
MAX_PICK = 1000
# The units a split can tell apart: a trace's spans, or a session's.
SPLIT_UNITS = frozenset(insights_split.UNIT_COLUMNS)


class SplitUnavailable(Exception):
    """The units' spans could not be read, so no unit can be put in a group."""


def candidate(project, split: dict) -> dict | None:
    """The split's candidate as the change explanations compare it:
    ``{kind, value, peers, label}``. None for a prompt version the project
    can't see."""
    from tracer.services.why import behaviour

    if split["lane"] == PROMPT:
        try:
            version_id = uuid.UUID(str(split["value"]))
        except ValueError:
            return None
        return behaviour.prompt_candidate(project, version_id)
    return behaviour.model_candidate(split["value"])


def side(found: dict, prompts, models, shared=()) -> str | None:
    """The group of a unit that ran ``prompts`` and ``models``: "a" when it
    ran the candidate, "b" when it ran a peer instead (any other model for a
    model), None when neither. ``shared`` are the models two providers serve:
    of a span that names only such a model nobody can say whose it was."""
    if found["kind"] == PROMPT:
        ran = {str(value) for value in prompts or ()}
        if found["value"] in ran:
            return GROUP_A
        if ran & set(found.get("peers") or ()):
            return GROUP_B
        return None
    ran = {str(value) for value in models or ()}
    # A span may name the model without its provider.
    bare = set(bare_models([found["value"]])) - set(shared or ())
    if ran & {found["value"], *bare}:
        return GROUP_A
    return GROUP_B if ran else None


def classify(project_id, unit, unit_ids, found, start, end, run=None) -> dict:
    """Each of ``unit_ids`` that is in a group, with its group. ``run`` reads
    a statement (the change explanations' bounded reader by default); raises
    SplitUnavailable when it can't."""
    ids = [str(unit_id) for unit_id in unit_ids]
    if not ids:
        return {}
    from tracer.services.trajectdb.errors import is_read_unavailable_error
    from tracer.services.why import events

    read = run or events.connected_rows
    # A session's id reads back as its UUID does, dashed and lower-case; a
    # trace's as it was sent.
    keyed = {(_as_uuid(i) if unit == "sessions" else i): i for i in ids}
    try:
        by_model = found["kind"] == MODEL
        rows = complete(
            read(
                *insights_split.ran_query(
                    project_id, unit, list(keyed), start, end, shared=by_model
                )
            )
        )
    except Exception as exc:
        # Out of time or budget, or the store cannot be reached: try again.
        if is_read_unavailable_error(exc):
            raise SplitUnavailable() from exc
        raise
    groups = {}
    for row in rows:
        unit_id = keyed.get(str(row["unit_id"]))
        shared = row.get("shared_models")
        group = side(found, row.get("prompts"), row.get("models"), shared)
        if unit_id is not None and group is not None:
            groups[unit_id] = group
    return groups


def _as_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return value


def hash_order(unit_ids) -> list[str]:
    """``unit_ids`` once each, in the order of a hash of each: a uniform
    order, the same every time, for rows handed over in no order of their
    own."""
    unique = dict.fromkeys(str(unit_id) for unit_id in unit_ids if unit_id)
    return sorted(unique, key=lambda unit_id: hashlib.sha1(unit_id.encode()).digest())


def balanced(picked: list[str], groups: dict, size: int) -> list[tuple[str, str]]:
    """Up to ``size`` of ``picked`` with their group, half from each group in
    the pick's order; a group with fewer than half gives the rest to the
    other."""
    sides = {
        group: [unit for unit in picked if groups.get(unit) == group]
        for group in GROUPS
    }
    size = max(0, int(size))
    take_a = min(len(sides[GROUP_A]), max(size // 2, size - len(sides[GROUP_B])))
    take_b = min(len(sides[GROUP_B]), size - take_a)
    return [(unit, GROUP_A) for unit in sides[GROUP_A][:take_a]] + [
        (unit, GROUP_B) for unit in sides[GROUP_B][:take_b]
    ]
