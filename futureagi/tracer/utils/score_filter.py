"""The value of an ANNOTATION filter of type ``score``.

The other annotation filter types each compare one part of a score: its value,
or who gave it. Two of them on the same label may be met by two different
scores. This one names one score by all its parts at once, so a list filtered
by it holds exactly the traces, spans or sessions behind a number on the
Annotation scores page:

``answer``        one or two comparisons of the score's value, both of which
                  the same score must meet: ``{filter_type, filter_op,
                  filter_value}`` with the operators those types already have.
                  ``is_not_null``, without a value, is any answer that can be
                  read as one of that type: what the page counts.
``scored_from``   the score was given at or after this instant,
``scored_to``     and before this one. This is the time of the score, which
                  the list's own date range (the time of the trace) is not.
``source_type``   what was scored: a trace, a span or a session.
``score_source``  how the score came in: human, end_user, api, auto, imported.
``annotator_id``  who gave it; null for a score that names nobody.

Every part is optional, but one must be there.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from tracer.utils.filter_operators import (
    LIST_FILTER_OPS,
    NO_VALUE_FILTER_OPS,
    RANGE_FILTER_OPS,
    filter_op_is_allowed,
    normalize_filter_type,
)

SCORE_FILTER_TYPE = "score"
SCORE_FILTER_KEYS = frozenset(
    {
        "answer",
        "scored_from",
        "scored_to",
        "source_type",
        "score_source",
        "annotator_id",
    }
)
# Where a stored value holds its answer, by the type of the answer: under the
# first of these keys that is there. The annotation forms write the first one;
# the API, older writers and end users leave the others, or a bare answer.
SCORE_ANSWER_KEYS_BY_TYPE = {
    "number": ("rating", "value", "score"),
    "thumbs": ("value",),
    "categorical": ("selected",),
    "text": ("text", "value"),
}
# The words a stored thumbs answer is up or down by, matched as ``thumbs_word``
# gives them (SQL readers trim THUMBS_TRIM with BTRIM, then lowercase).
# TODO: public_query.scores.normalize_score_value still keeps its own sets,
# which also take yes/no.
THUMBS_UP_WORDS = frozenset({"up", "true", "1"})
THUMBS_DOWN_WORDS = frozenset({"down", "false", "0"})
THUMBS_TRIM = " \t\n\r\x0b\x0c"
SCORE_ANSWER_TYPES = frozenset(SCORE_ANSWER_KEYS_BY_TYPE)
SCORE_ANSWER_KEYS = frozenset({"filter_type", "filter_op", "filter_value"})
# A histogram bar is a closed lower and an open upper bound.
SCORE_ANSWER_MAX_CONDITIONS = 2
# Scores on Observe objects; dataset rows, prompt runs and calls are not here.
OBSERVE_SCORE_SOURCE_TYPES = ("trace", "observation_span", "trace_session")


def thumbs_word(answer: str) -> str:
    """A stored thumbs word as the word sets are matched: trimmed, lowercased."""
    return answer.strip(THUMBS_TRIM).lower()


def thumb_of(answer: Any) -> str | None:
    """A stored thumbs answer as "up" or "down" (true is up), else None."""
    if isinstance(answer, bool):
        return "up" if answer else "down"
    if isinstance(answer, str):
        word = thumbs_word(answer)
        if word in THUMBS_UP_WORDS:
            return "up"
        if word in THUMBS_DOWN_WORDS:
            return "down"
    return None


def _instant(value: Any, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(f"{field} must be an ISO 8601 date and time") from exc
    else:
        raise ValueError(f"{field} must be an ISO 8601 date and time")
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must name its time zone")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        # Near year 1 or 9999 a time can have no UTC form.
        raise ValueError(f"{field} is out of range") from exc


def checked_choices(raw: Any) -> list[str]:
    """The categories or annotators of a filter, one or a list, as they were
    sent. Raises ValueError unless every one is a text that is not blank: a
    member that is dropped, or turned into a text, from a negated list would
    match scores that nobody asked for."""
    choices = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    if not choices:
        raise ValueError("A choice filter needs a value")
    if not all(isinstance(choice, str) and choice.strip() for choice in choices):
        raise ValueError("Choices must be texts that are not blank")
    return choices


def checked_annotator_id(raw: Any) -> str:
    """One annotator UUID as sent, returned in canonical hyphenated form.

    Rejects non-strings (including JSON integers that happen to have 32
    digits), blank strings, and invalid UUIDs so negated filters cannot
    bind an impossible ID and match every annotated owner.
    """
    if not isinstance(raw, str):
        raise ValueError("annotator_id must be a UUID string")
    trimmed = raw.strip()
    if not trimmed:
        raise ValueError("annotator_id must be a UUID string")
    try:
        return str(uuid.UUID(trimmed))
    except ValueError as exc:
        raise ValueError("annotator_id must be a valid UUID") from exc


def checked_annotators(raw: Any) -> list[str]:
    """One or a list of annotator UUIDs, validated before binding or negation."""
    values = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    if not values:
        raise ValueError("An annotator filter needs a value")
    return list(dict.fromkeys(checked_annotator_id(one) for one in values))


def _answer_condition(condition: Any) -> dict[str, Any]:
    if not isinstance(condition, dict):
        raise ValueError("answer must hold comparisons")
    unknown = sorted(set(condition) - SCORE_ANSWER_KEYS)
    if unknown:
        raise ValueError(f"Unknown answer keys: {', '.join(unknown)}")
    filter_type = normalize_filter_type(condition.get("filter_type"))
    filter_op = condition.get("filter_op")
    if filter_type not in SCORE_ANSWER_TYPES:
        raise ValueError(f"Unsupported answer type {filter_type!r}")
    if (
        not isinstance(filter_op, str)
        or filter_op == "is_null"
        or not filter_op_is_allowed(filter_type, filter_op)
    ):
        raise ValueError(
            f"Unsupported answer operator {filter_op!r} for {filter_type!r}"
        )
    value = condition.get("filter_value")
    if filter_op in NO_VALUE_FILTER_OPS:
        if value is not None:
            raise ValueError(f"{filter_op!r} takes no value")
    elif filter_op in RANGE_FILTER_OPS:
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError(f"{filter_op!r} requires two values")
    elif filter_op in LIST_FILTER_OPS:
        if not isinstance(value, list) or not value:
            raise ValueError(f"{filter_op!r} requires a list of values")
    elif value is None or isinstance(value, (list, dict)):
        raise ValueError(f"{filter_op!r} requires one value")
    if filter_type == "categorical" and filter_op not in NO_VALUE_FILTER_OPS:
        checked_choices(value)
    return {
        "filter_type": filter_type,
        "filter_op": filter_op,
        "filter_value": value,
    }


def parse_score_filter_value(value: Any) -> dict[str, Any]:
    """The parts of one ``score`` filter, checked and typed.

    ``scored_from`` and ``scored_to`` come back as UTC datetimes. Raises
    ValueError for anything else than the shape above, so no part can be
    dropped and widen the list.
    """
    if not isinstance(value, dict) or not value:
        raise ValueError("A score filter needs at least one part")
    unknown = sorted(set(value) - SCORE_FILTER_KEYS)
    if unknown:
        raise ValueError(f"Unknown score filter keys: {', '.join(unknown)}")
    parsed: dict[str, Any] = {}
    if "answer" in value:
        answer = value["answer"]
        if (
            not isinstance(answer, list)
            or not 1 <= len(answer) <= SCORE_ANSWER_MAX_CONDITIONS
        ):
            raise ValueError(
                f"answer must be a list of 1 to {SCORE_ANSWER_MAX_CONDITIONS} comparisons"
            )
        parsed["answer"] = [_answer_condition(condition) for condition in answer]
    for field in ("scored_from", "scored_to"):
        if field in value:
            parsed[field] = _instant(value[field], field)
    if (
        "scored_from" in parsed
        and "scored_to" in parsed
        and parsed["scored_from"] >= parsed["scored_to"]
    ):
        raise ValueError("scored_to must be after scored_from")
    if "source_type" in value:
        if (
            not isinstance(value["source_type"], str)
            or value["source_type"] not in OBSERVE_SCORE_SOURCE_TYPES
        ):
            raise ValueError(f"Unsupported source_type {value['source_type']!r}")
        parsed["source_type"] = value["source_type"]
    if "score_source" in value:
        # Imported here: the query builders load this module before the apps.
        from model_hub.models.choices import ScoreSource

        if not isinstance(value["score_source"], str) or value["score_source"] not in {
            source.value for source in ScoreSource
        }:
            raise ValueError(f"Unsupported score_source {value['score_source']!r}")
        parsed["score_source"] = value["score_source"]
    if "annotator_id" in value:
        annotator_id = value["annotator_id"]
        if annotator_id is not None:
            try:
                annotator_id = checked_annotator_id(annotator_id)
            except ValueError as exc:
                raise ValueError("annotator_id must be a UUID or null") from exc
        parsed["annotator_id"] = annotator_id
    return parsed
