"""The one eval-quality projection (ADD110).

Every reader that turns raw eval rows into quality (scores, pass rates, tiles,
rollups, metrics, exported eval results) goes through this module, so the rule
lives in one place: an eval whose span carries ``fi.trial.after_deadline`` is
not assessed. It is left out of every score and counted in
``not_assessed_count``; a missing score is never shown as a silent zero.

This is a read-side projection. It never changes stored eval results, and it
supplies no tenancy, deletion or version scope: callers select the authorized
rows first.

Three surfaces share one definition of "not assessed":

* Python rows: ``is_not_assessed``, ``split_rows``, ``not_assessed_count``,
  ``scored_value``.
* ClickHouse: ``ch_eval_not_assessed_expr`` / ``ch_eval_scored_expr`` for an
  eval-row alias (``ch_eval_rows_source`` supplies the lifecycle columns on
  every eval table), ``ch_scored_predicate`` for a span alias.
* Postgres: ``pg_scored_q`` / ``pg_not_assessed_q`` for the ORM, and
  ``pg_raw_scored_sql`` / ``pg_raw_not_assessed_sql`` for raw SQL.

The ClickHouse late-span lookup always takes a project or org scope: there is
no unscoped spans scan.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

from model_hub._compat.eval_quality_late_span import (
    LATE_SPAN_KEY,
    SKIP_REASON,
    ch_late_predicate,
    ch_not_late_predicate,
    is_late,
    pg_late_q,
)

__all__ = [
    "SKIP_REASON",
    "is_not_assessed",
    "split_rows",
    "not_assessed_count",
    "not_assessed_marker",
    "scored_value",
    "ch_not_assessed_predicate",
    "ch_scored_predicate",
    "ch_eval_not_assessed_expr",
    "ch_eval_scored_expr",
    "ch_eval_late_skip_expr",
    "ch_eval_rows_source",
    "pg_not_assessed_q",
    "pg_scored_q",
    "pg_late_skip_q",
    "pg_raw_not_assessed_sql",
    "pg_raw_scored_sql",
]

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Code-owned span tables the late-span lookup may read. Never a request value;
# an isolated test table is added here the way SUPPORTED_EVAL_LOGGER_TABLES is.
SUPPORTED_SPANS_TABLES = frozenset({"spans"})
_COLUMN_REF = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?")
# Inlined as SQL literals by the raw Postgres fragment, so they must stay plain.
_PLAIN_LITERAL = re.compile(r"[a-z_.]+")
if not (
    _PLAIN_LITERAL.fullmatch(LATE_SPAN_KEY) and _PLAIN_LITERAL.fullmatch(SKIP_REASON)
):
    raise ImportError("late-span constants must stay plain SQL literals")


def _status(row: Mapping[str, Any]) -> str:
    return str(row.get("status") or "").strip().lower()


def is_not_assessed(row: Mapping[str, Any]) -> bool:
    """A late span's eval, or an eval persisted as a late-input skip.

    ``row["span_attributes"]`` is the span's canonical attribute bag. A missing
    or NULL bag, or a missing attribute, is not late.
    """

    return is_late(row.get("span_attributes") or {}) or (
        _status(row) == "skipped" and row.get("skipped_reason") == SKIP_REASON
    )


def _target_identity(row: Mapping[str, Any]) -> tuple[str | None, str]:
    target_type = row.get("target_type")
    span_id = row.get("span_id") or row.get("observation_span_id")
    session_id = row.get("session_id") or row.get("trace_session_id")
    trace_id = row.get("trace_id")
    if target_type == "trace":
        target_id = trace_id or span_id or session_id
    elif target_type == "session":
        # A session row never falls back to its trace.
        target_id = session_id or span_id
    else:
        target_id = span_id or trace_id or session_id
    config_id = row.get("eval_config_id") or row.get("custom_eval_config_id")
    # None is the unknown identity, distinct from every real id.
    return (str(target_id) if target_id else None, str(config_id or ""))


def not_assessed_count(
    rows: Iterable[Mapping[str, Any]], *, flag: str | None = None
) -> int:
    """Distinct omitted (target, config) pairs, never retry log identities.

    With ``flag``, a row is omitted when that column is truthy (a SQL reader
    that already evaluated the not-assessed expression); otherwise
    ``is_not_assessed`` decides.
    """

    def omitted(row: Mapping[str, Any]) -> bool:
        return bool(row.get(flag)) if flag else is_not_assessed(row)

    return len({_target_identity(row) for row in rows if omitted(row)})


def split_rows(
    rows: Iterable[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], int]:
    """``(scored, not_assessed, not_assessed_count)`` for a row list."""

    scored: list[Mapping[str, Any]] = []
    omitted: list[Mapping[str, Any]] = []
    for row in rows:
        (omitted if is_not_assessed(row) else scored).append(row)
    return scored, omitted, not_assessed_count(omitted)


def not_assessed_marker(count: int) -> dict[str, Any]:
    """What a reader returns in place of a score when every row was omitted."""

    return {
        "status": "skipped",
        "skipped_reason": SKIP_REASON,
        "not_assessed_count": count,
    }


def scored_value(value: Any, not_assessed: int, *, empty: Any = 0) -> Any:
    """A reader's displayed score for one aggregate.

    The value itself when it is a finite score. When there is no score and
    some evals were not assessed, ``None`` (shown as not assessed, never a
    zero). When there were no evals at all, ``empty`` (the reader's existing
    no-data value).
    """

    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None if not_assessed else empty
    return value


def ch_not_assessed_predicate(alias):
    """``(SQL, params)`` true for a not-assessed (late) span row."""

    return ch_late_predicate(alias)


def ch_scored_predicate(alias):
    """``(SQL, params)`` true for a span row whose evals may be scored."""

    return ch_not_late_predicate(alias)


def _ch_spans_scope(project_param, project_ids_param):
    if (project_param is None) == (project_ids_param is None):
        raise ValueError(
            "the late-span lookup needs exactly one project or org scope "
            "(project_param or project_ids_param)"
        )
    if project_param is not None:
        if type(project_param) is not str or not project_param.isidentifier():
            raise ValueError("project parameter must be an identifier")
        return f"project_id = toUUID(%({project_param})s)"
    if type(project_ids_param) is not str or not project_ids_param.isidentifier():
        raise ValueError("project ids parameter must be an identifier")
    return f"project_id IN %({project_ids_param})s"


def ch_eval_late_skip_expr(eval_alias):
    """``(SQL, params)``: NULL-safe, true for an eval persisted as a late-input skip."""

    if type(eval_alias) is not str or not eval_alias.isidentifier():
        raise ValueError("eval alias must be an identifier")
    e = eval_alias
    sql = (
        f"ifNull((lower(ifNull({e}.status, '')) = 'skipped' "
        f"AND ifNull({e}.skipped_reason, '') = %(late_skip_reason)s), 0)"
    )
    return sql, {"late_skip_reason": SKIP_REASON}


def ch_eval_not_assessed_expr(
    eval_alias,
    window_sql,
    *,
    project_param=None,
    project_ids_param=None,
    spans_table="spans",
    span_schema="v2",
):
    """``(SQL, params)``: a boolean expression, true for a not-assessed eval row.

    ``eval_alias`` names the raw eval-logger row in the caller's query (columns
    ``target_type``, ``trace_id``, ``observation_span_id``, ``status``,
    ``skipped_reason``; ``ch_eval_rows_source`` supplies the last two on the
    v2 table). ``window_sql`` is the caller's own scope over the eval rows it
    scores: a SELECT of exactly two columns,
    ``toString(trace_id), ifNull(observation_span_id, '')``, restricted by the
    same project, config and time window as the outer read. The late-span
    lookup is bounded by those ids, never by a full-project spans scan and
    never by the span's own start time.

    The spans lookup is always tenant-scoped: pass exactly one of
    ``project_param`` (a bound project id) or ``project_ids_param`` (a bound
    tuple of project ids). There is no unscoped form; a caller without a scope
    uses ``ch_eval_late_skip_expr`` (no spans read) or fails.

    Two branches, matching the write side: a span-target eval whose span carries
    the late marker, and an eval persisted as a late-input skip. Trace and
    session targets resolve no span here; they are excluded at write time.
    The expression is NULL-safe (false, never NULL).
    """

    if type(eval_alias) is not str or not eval_alias.isidentifier():
        raise ValueError("eval alias must be an identifier")
    scope = _ch_spans_scope(project_param, project_ids_param)
    if type(spans_table) is not str or spans_table not in SUPPORTED_SPANS_TABLES:
        raise ValueError("unsupported spans table")
    late_sql, params = ch_late_predicate(("late_span", span_schema))
    params = {**params, "late_skip_reason": SKIP_REASON}
    e = eval_alias
    sql = (
        f"ifNull(({e}.target_type = 'span' "
        f"AND (toString({e}.trace_id), ifNull({e}.observation_span_id, '')) IN ("
        "SELECT late_span.trace_id, late_span.id FROM ("
        "SELECT id, trace_id, is_deleted, attrs_bool, attrs_string "
        f"FROM {spans_table} FINAL "
        f"WHERE {scope} "
        f"AND (toString(trace_id), id) IN ({window_sql})"
        ") AS late_span "
        f"WHERE late_span.is_deleted = 0 AND ({late_sql}))) "
        f"OR (lower(ifNull({e}.status, '')) = 'skipped' "
        f"AND ifNull({e}.skipped_reason, '') = %(late_skip_reason)s), 0)"
    )
    return sql, params


def ch_eval_scored_expr(eval_alias, window_sql, **kwargs):
    """``(SQL, params)``: the NULL-safe complement of ``ch_eval_not_assessed_expr``."""

    sql, params = ch_eval_not_assessed_expr(eval_alias, window_sql, **kwargs)
    return f"(NOT {sql})", params


def ch_eval_rows_source(table, alias, *, final=False):
    """FROM-clause source for raw eval rows that always has the lifecycle columns.

    The v2 eval table (011_eval_logger_v2) has no ``status`` or
    ``skipped_reason``. They are synthesized as ``'completed'`` and NULL, so
    the late-span branch still applies there and the late-skip branch is
    inert (a v2 row is never mistaken for a skip, and never fails closed).
    """

    if type(table) is not str or not _COLUMN_REF.fullmatch(table):
        raise ValueError("eval table must be an identifier")
    if type(alias) is not str or not _IDENTIFIER.fullmatch(alias):
        raise ValueError("eval alias must be an identifier")
    final_sql = " FINAL" if final else ""
    if table.endswith("_v2"):
        return (
            "(SELECT *, 'completed' AS status, "
            "CAST(NULL AS Nullable(String)) AS skipped_reason "
            f"FROM {table}{final_sql}) AS {alias}"
        )
    return f"{table} AS {alias}{final_sql}"


_SPAN_RELATION = "observation_span__"


def _eval_prefix_for(prefix):
    """The eval row's own lookup prefix, when ``prefix`` walks eval -> span."""

    if type(prefix) is str and prefix.endswith(_SPAN_RELATION):
        return prefix[: -len(_SPAN_RELATION)]
    return None


def pg_late_skip_q(eval_prefix=""):
    """NULL-safe Q: the eval row at ``eval_prefix`` is a persisted late-input skip."""

    from django.db.models import BooleanField, Case, Q, Value, When

    if type(eval_prefix) is not str:
        raise ValueError("eval prefix must be a relationship lookup path")
    if eval_prefix and not all(
        _IDENTIFIER.fullmatch(part)
        for part in eval_prefix.removesuffix("__").split("__")
    ):
        raise ValueError("eval prefix must be a relationship lookup path")
    skipped = Q(
        **{
            f"{eval_prefix}status": "skipped",
            f"{eval_prefix}skipped_reason": SKIP_REASON,
        }
    )
    return Q(
        Case(
            When(skipped, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
    )


def pg_not_assessed_q(prefix="", *, eval_prefix=None):
    """NULL-safe Q for a not-assessed eval: late span, or persisted late skip.

    ``prefix`` walks to the span (``"observation_span__"`` from an eval row).
    ``eval_prefix`` is the eval row's own prefix; by default it is derived from
    a ``prefix`` that ends in ``observation_span__`` (so ``"observation_span__"``
    reads the skip columns on the queryset's own row). A span queryset
    (``prefix=""``) has no eval row and gets the late-span branch only.
    """

    if eval_prefix is None:
        eval_prefix = _eval_prefix_for(prefix)
    late = _pg_span_late_q(prefix)
    if eval_prefix is None:
        return late
    return late | pg_late_skip_q(eval_prefix)


def _pg_span_late_q(prefix):
    """The late-span branch, with no join to the span from an eval row.

    An eval row's span may live only in ClickHouse (the foreign key has no
    database constraint). A join to ``tracer_observation_span`` drops such a
    row whenever Django makes that join INNER, which it does once the
    queryset also filters the span column (``observation_span_id=...``). So
    for a ``prefix`` ending in ``observation_span__`` the span is read through
    EXISTS on the row's own span column, like ``pg_raw_not_assessed_sql``: a
    missing span is not late, and a late span is still found.
    """

    if type(prefix) is not str or not prefix.endswith(_SPAN_RELATION):
        return pg_late_q(prefix)
    pg_late_q(prefix)  # Validates the prefix exactly as before.
    from django.apps import apps
    from django.db.models import Exists, OuterRef, Q

    # Through the app registry, so callers that stub the models module still
    # build the same predicate.
    spans = apps.get_model("tracer", "ObservationSpan")._base_manager
    span_column = f"{prefix[: -len(_SPAN_RELATION)]}observation_span_id"
    own_span = spans.filter(pk=OuterRef(span_column))
    return Q(Exists(own_span.filter(pg_late_q(""))))


def pg_scored_q(prefix="", *, eval_prefix=None):
    """The NULL-safe complement of ``pg_not_assessed_q``."""

    return ~pg_not_assessed_q(prefix, eval_prefix=eval_prefix)


def pg_raw_not_assessed_sql(eval_alias, *, span_id_sql=None):
    """Raw Postgres boolean (no bound params), true for a not-assessed eval row.

    For hand-written SQL over ``tracer_eval_logger``. ``eval_alias`` names the
    eval row; ``span_id_sql`` is the column holding its span id (default
    ``<alias>.observation_span_id``). Same two branches as ``pg_not_assessed_q``
    (the span's canonical ``span_attributes`` carries JSON true or "true", or
    the row is a persisted late-input skip), never NULL. The key and reason
    are code constants inlined as literals, so the fragment mixes with either
    positional or named parameter styles.
    """

    if type(eval_alias) is not str or not _IDENTIFIER.fullmatch(eval_alias):
        raise ValueError("eval alias must be an identifier")
    span_id_sql = span_id_sql or f"{eval_alias}.observation_span_id"
    if type(span_id_sql) is not str or not _COLUMN_REF.fullmatch(span_id_sql):
        raise ValueError("span id must be a column reference")
    e = eval_alias
    late = (
        "EXISTS (SELECT 1 FROM tracer_observation_span late_os "
        f"WHERE late_os.id = {span_id_sql} "
        f"AND (late_os.span_attributes -> '{LATE_SPAN_KEY}') "
        "IN ('true'::jsonb, '\"true\"'::jsonb))"
    )
    skip = (
        f"(COALESCE({e}.status, '') = 'skipped' "
        f"AND COALESCE({e}.skipped_reason, '') = '{SKIP_REASON}')"
    )
    return f"({late} OR {skip})"


def pg_raw_scored_sql(eval_alias, *, span_id_sql=None):
    """The complement of ``pg_raw_not_assessed_sql`` (also never NULL)."""

    return f"(NOT {pg_raw_not_assessed_sql(eval_alias, span_id_sql=span_id_sql)})"
