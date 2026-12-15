"""Strict, span-local ADD110 exclusion predicates.

Only the literal span attribute ``fi.trial.after_deadline`` is a carrier.
Metadata, resources, events, input/output and nested compatibility copies are
never searched. These helpers supply no tenancy, deletion or version scope:
callers must select the authorized current physical span version BEFORE
applying the predicate, and record SKIP_REASON for excluded work.

A flat attribute mapping is already a selected canonical bag. Span-shaped
objects read only span_attributes, even when it is missing, None or empty.
Deprecated eval_attributes and nested compatibility copies are never carriers;
no fallback or recursive search of attribute values is performed.

ClickHouse generations share the table name but not their columns. A string
alias selects canonical v2. Pass (alias, "v1"), (alias, "v1_raw") or
(alias, "cdc") explicitly for a legacy schema; generation is never guessed
from alias spelling or deployment settings. An empty alias is unqualified.
"""

import re
from collections.abc import Mapping
from typing import Any

__all__ = [
    "LATE_SPAN_KEY",
    "SKIP_REASON",
    "is_late",
    "ch_late_predicate",
    "ch_not_late_predicate",
    "pg_late_q",
    "pg_not_late_q",
]

LATE_SPAN_KEY = "fi.trial.after_deadline"
SKIP_REASON = "fi.trial.after_deadline"

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CH_MAP_COLUMNS = {
    "v2": ("attrs_bool", "attrs_string"),
    "v1": ("span_attr_bool", "span_attr_str"),
}
_CH_JSON_COLUMNS = {
    "v1_raw": "span_attributes_raw",
    "cdc": "span_attributes",
}


def is_late(attrs):
    """Return a bool for a flat attribute mapping or a span-shaped object.

    Accept only the native boolean True or native string "true", never numeric
    1 or truthiness. Mapping inputs are NOT row envelopes: callers with a dict
    row must select its span-attribute bag rather than pass the whole row. This
    prevents a nested eval_attributes compatibility copy from becoming a tag.
    Invalid/unreadable inputs are not tagged; ordinary access errors never
    escape this guard. No parsing, case folding or string coercion occurs.
    """
    try:
        bag: Any = (
            attrs
            if isinstance(attrs, Mapping)
            else getattr(attrs, "span_attributes", None)
        )
        if not isinstance(bag, Mapping):
            return False
        value = bag.get(LATE_SPAN_KEY)
        return value is True or (type(value) is str and value == "true")
    except Exception:  # noqa: BLE001 - guard against adapter/proxy attribute bag errors without logging payloads
        # Attribute bags may be supplied by compatibility adapters/proxies.
        # Do not stringify/log them: they can contain sensitive payloads.
        return False


def _ch_source(alias):
    schema = "v2"
    if isinstance(alias, tuple) and len(alias) == 2:
        alias, schema = alias
    if type(schema) is not str or schema not in (*_CH_MAP_COLUMNS, *_CH_JSON_COLUMNS):
        raise ValueError("unsupported late-span storage schema")
    if type(alias) is not str or (alias and not _IDENTIFIER.fullmatch(alias)):
        raise ValueError("late-span alias must be an identifier or empty string")
    return (f"`{alias}`." if alias else ""), schema


def ch_late_predicate(alias):
    """Return (SQL, params) for the selected ClickHouse span storage shape.

    alias is a simple SQL alias (v2), or (alias, schema) with schema one of
    v2/v1/v1_raw/cdc. Identifiers are validated, never accepted as SQL fragments;
    the dotted attribute key and accepted values are bound parameters. Numeric
    1 is accepted only in a UInt8 boolean map, never a numeric attribute map.
    Raw-JSON variants guard the JSON type before comparing the extracted value.
    The result normalizes SQL NULL to false in both polarities.

    v1_raw and cdc implement the census's canonical raw JSON predicates, not
    a search of eval_attributes/overflow. Typed-map variants assume canonical
    split invariants; malformed overlapping tiers are not reconciled here.
    """
    qualifier, schema = _ch_source(alias)
    params = {
        "late_key": LATE_SPAN_KEY,
        "late_bool_one": 1,
        "late_string_true": "true",
    }
    if schema in _CH_MAP_COLUMNS:
        bool_column, string_column = _CH_MAP_COLUMNS[schema]
        bool_column = qualifier + bool_column
        string_column = qualifier + string_column
        predicate = (
            f"((mapContains({bool_column}, %(late_key)s) "
            f"AND {bool_column}[%(late_key)s] = %(late_bool_one)s) OR "
            f"(mapContains({string_column}, %(late_key)s) "
            f"AND {string_column}[%(late_key)s] = %(late_string_true)s))"
        )
    else:
        column = qualifier + _CH_JSON_COLUMNS[schema]
        params.update(late_bool_type="Bool", late_string_type="String")
        predicate = (
            f"((JSONType({column}, %(late_key)s) = %(late_bool_type)s "
            f"AND JSONExtractBool({column}, %(late_key)s) = %(late_bool_one)s) OR "
            f"(JSONType({column}, %(late_key)s) = %(late_string_type)s "
            f"AND JSONExtractString({column}, %(late_key)s) = %(late_string_true)s))"
        )
    return f"COALESCE({predicate}, 0)", params


def ch_not_late_predicate(alias):
    """Return the exact NULL-safe complement, retaining untagged spans."""
    predicate, params = ch_late_predicate(alias)
    return f"(NOT {predicate})", params


def _pg_prefix(prefix):
    if type(prefix) is not str:
        raise ValueError("late-span prefix must be a relationship lookup path")
    if not prefix:
        return ""
    parts = prefix.removesuffix("__").split("__")
    if not all(_IDENTIFIER.fullmatch(part) for part in parts):
        raise ValueError("late-span prefix must be a relationship lookup path")
    return "__".join(parts) + "__"


def pg_late_q(prefix=""):
    """Return a NULL-normalized Django Q with typed JSON equality.

    prefix can be empty, "observation_span__", or a nested relationship path.
    Only the canonical span_attributes member can mark a span late: JSON true
    or the exact JSON string "true". Deprecated eval_attributes is never read,
    including when the canonical bag is missing, SQL NULL, JSON null or {}.

    CASE turns an unknown JSON lookup (missing key, SQL NULL, absent relation)
    into false before negation. A bare ~Q(JSON-key equality) does not guarantee
    that behavior. All Django imports are lazy; importing this module and
    using the Python/ClickHouse helpers needs no Django configuration.
    """
    from django.db.models import BooleanField, Case, Q, Value, When

    prefix = _pg_prefix(prefix)
    canonical = f"{prefix}span_attributes"
    canonical_late = Q(**{f"{canonical}__{LATE_SPAN_KEY}__exact": True}) | Q(
        **{f"{canonical}__{LATE_SPAN_KEY}__exact": "true"}
    )
    return Q(
        Case(
            When(canonical_late, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
    )


def pg_not_late_q(prefix=""):
    """Return the complement of the normalized positive Q, not raw lookups."""
    return ~pg_late_q(prefix)
