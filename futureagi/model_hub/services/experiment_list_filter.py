"""The strict ``filter=`` expression on the experiment list.

The grammar and caps are the results read's
(``tracer.services.public_query.expression``): an ``and(...)`` of
``op(field, value)`` comparisons, with or/not refused. This module only says
which fields the list can answer and turns each into a queryset condition:

* ``name`` (eq, in, has_substring): the experiment's name; has_substring is
  case-insensitive and takes at most ``MAX_SUBSTRING_CHARS`` characters;
* ``status`` (eq, in): the experiment's status;
* ``created_at`` (gt, gte, lt, lte): an ISO date and time, UTC when no offset;
* ``tag`` (eq, in): a tag of the experiment's workspace, names compared as the
  tag registry compares them (trimmed, inner whitespace collapsed, any case);
* ``dataset_id`` (eq): the experiment's dataset.

Per-evaluator score averages are not a field: runs store no score summary, and
reading every cell to average it is not a list filter.

The conditions only narrow the queryset they are given; they never widen it.
"""

import re
import uuid
from datetime import UTC

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from model_hub.models.workspace_tags import ExperimentTag, tag_name_key
from model_hub.services.experiment_waiting_rerun import shown_status_in
from model_hub.services.results_filter_expression import (
    MAX_SUBSTRING_CHARS,
    PublicQueryError,
    parse_filter_expression,
)

OPERATORS = frozenset({"eq", "in", "has_substring", "gt", "gte", "lt", "lte"})
FIELD_OPERATORS = {
    "name": ("eq", "in", "has_substring"),
    "status": ("eq", "in"),
    "created_at": ("gt", "gte", "lt", "lte"),
    "tag": ("eq", "in"),
    "dataset_id": ("eq",),
}
_FIELDS = "name, status, created_at, tag, dataset_id"
# Text Postgres cannot hold: NUL, and surrogates the \\u escape can make.
_UNSTORABLE = re.compile("[\\x00\\ud800-\\udfff]")


def _bad(message):
    return PublicQueryError("invalid_filter", message)


def _texts(field, op, value):
    values = value if op == "in" else [value]
    if not all(isinstance(v, str) for v in values):
        raise _bad(f"{op}({field}, ...) takes text values.")
    if any(_UNSTORABLE.search(v) for v in values):
        raise _bad(f"{op}({field}, ...) takes text without NUL or lone surrogates.")
    return values


def _time(field, op, value):
    try:
        parsed = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        # Well shaped but not a real time, such as 30 February.
        parsed = None
    if parsed is None:
        raise _bad(
            f"{op}({field}, ...) takes an ISO date and time, "
            'for example "2026-01-31T00:00:00Z".'
        )
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, UTC)
    return parsed


def _tagged(keys):
    """Experiments carrying one of the tags named by ``keys`` in their workspace."""
    links = ExperimentTag.objects.filter(
        experiment_id=OuterRef("pk"),
        tag__name_key__in=keys,
        tag__organization_id=OuterRef("dataset__organization_id"),
    )
    own_workspace = Exists(
        links.filter(tag__workspace_id=OuterRef("dataset__workspace_id"))
    )
    # A dataset without a workspace belongs to its organization's default one.
    default_workspace = Q(dataset__workspace__isnull=True) & Exists(
        links.filter(tag__workspace__is_default=True)
    )
    return own_workspace | default_workspace


def _condition(comparison):
    field, op, value = comparison.field, comparison.op, comparison.value
    if field not in FIELD_OPERATORS:
        if field.startswith("eval."):
            raise _bad(
                f"Field {field!r} is not available on the experiment list: "
                "runs store no score summary to compare."
            )
        raise _bad(f"Unknown field {field!r}. Supported fields: {_FIELDS}.")
    allowed = FIELD_OPERATORS[field]
    if op not in allowed:
        raise _bad(f"{field} supports {', '.join(allowed)}, not {op}.")
    if field == "created_at":
        return Q(**{f"created_at__{op}": _time(field, op, value)})
    values = _texts(field, op, value)
    if field == "name":
        if op == "has_substring":
            if not value:
                raise _bad(f"has_substring({field}, ...) needs non-empty text.")
            if len(value) > MAX_SUBSTRING_CHARS:
                raise _bad(
                    f"has_substring({field}, ...) takes at most "
                    f"{MAX_SUBSTRING_CHARS} characters."
                )
            return Q(name__icontains=value)
        return Q(name__in=values)
    if field == "status":
        return shown_status_in(values)
    if field == "tag":
        return _tagged([tag_name_key(v) for v in values])
    try:
        dataset_id = uuid.UUID(values[0])
    except ValueError as exc:
        raise _bad(f"{op}({field}, ...) takes a dataset id.") from exc
    return Q(dataset_id=dataset_id)


def experiment_list_conditions(text):
    """The conditions of a ``filter=`` expression; PublicQueryError if invalid."""
    try:
        return [_condition(c) for c in parse_filter_expression(text, OPERATORS)]
    except OverflowError as exc:
        raise _bad("filter holds a number too large to read.") from exc


def filter_experiment_list(queryset, text):
    """``queryset`` narrowed by every condition of the expression ``text``."""
    for condition in experiment_list_conditions(text):
        queryset = queryset.filter(condition)
    return queryset
