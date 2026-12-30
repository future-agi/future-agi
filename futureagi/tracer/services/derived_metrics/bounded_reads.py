"""Immutable-key restrictions and finite pages for manifest readers.

Only logical-key predicates commute with replacement collapse. These helpers
never accept caller SQL, mutable ownership, status, deletion or field timestamps
below the collapse. A nominated key page is NOT a final-row page: every allowed
revision of each key must still enter the subsequent committed collapse,
including tombstones.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from tracer.services.derived_metrics.key_slices import (
    paged_slices,
    range_clause,
    slice_column,
    slices,
)
from tracer.services.derived_metrics.storage import (
    FIELD_VALUES,
    TABLES,
    MetricTable,
    utc,
)

if TYPE_CHECKING:
    from tracer.models.derived_metric import MetricReadManifest
    from tracer.services.derived_metrics.publication import MetricStore

Row = dict[str, Any]

MAX_KEY_IN_ITEMS = 1000
MAX_KEY_IN_BYTES = 64 * 1024
# Rows of one page of a committed read, and the most reply bytes it may take.
READ_PAGE_ROWS = 5_000
READ_PAGE_BYTES = 64 * 1024 * 1024
_PREFIX = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,47}\Z")


def validate_prefix(prefix):
    if not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix):
        raise ValueError("invalid metric parameter namespace")
    return prefix


def merge_bindings(*bindings):
    """Refuse to silently change the meaning of an already composed relation."""
    result: dict[str, object] = {}
    for params in bindings:
        for name, value in params.items():
            if name in result and result[name] != value:
                raise ValueError("conflicting metric query bindings")
            result[name] = value
    return result


def _table(table) -> MetricTable:
    return TABLES[table.name if hasattr(table, "name") else table]


def _sequence(values):
    if not isinstance(values, Sequence) or isinstance(values, str | bytes | bytearray):
        raise ValueError("metric key membership requires a finite sequence")
    return values


def _columns(table, columns):
    names = (columns,) if isinstance(columns, str) else columns
    if (
        not isinstance(names, tuple)
        or not names
        or any(not isinstance(name, str) for name in names)
        or len(set(names)) != len(names)
        or set(names) - set(table.logical_key)
    ):
        raise ValueError(
            "only distinct immutable logical keys can be pushed before collapse"
        )
    return names


def _value(kind, value):
    """The bound form of a key value: ids as text, times as UTC datetimes."""
    try:
        if kind == "UUID":
            if not isinstance(value, str | UUID):
                raise ValueError
            return str(UUID(str(value)))
        if kind.startswith("UInt"):
            if type(value) is not int or not 0 <= value < 1 << int(kind[4:]):
                raise ValueError
            return value
        if kind == "String":
            if not isinstance(value, str):
                raise ValueError
            return value
        if kind == "DateTime64":
            if not isinstance(value, datetime) or value.tzinfo is None:
                raise ValueError
            return utc(value)
    except (ValueError, TypeError, OverflowError):
        pass
    # Do not echo private identifiers or values in a type error.
    raise ValueError("invalid metric logical-key value")


def _member(table, columns, value):
    schema = table.types
    names = _columns(table, columns)
    if isinstance(columns, str):
        return _value(schema[columns], value)
    if not isinstance(value, tuple) or len(value) != len(names):
        raise ValueError("metric tuple membership has wrong arity")
    return tuple(
        _value(schema[name], item) for name, item in zip(names, value, strict=True)
    )


def _size(value) -> int:
    """Bytes a value takes in the statement, quotes and separators included."""
    if isinstance(value, tuple):
        return 2 + sum(_size(item) + 1 for item in value)
    if isinstance(value, datetime):
        return 28
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace"))


def normalize_key_in(
    table, key_in, *, max_items=MAX_KEY_IN_ITEMS, max_bytes=MAX_KEY_IN_BYTES
):
    """Validate before SQL generation; count the bytes the bindings take.

    Budgets include fixed clauses and duplicates in the supplied sequences.
    Deduplication is deterministic, but never a way around an input bound.
    None and an empty mapping are unrestricted; an empty sequence is FALSE.
    """
    table = _table(table)
    if key_in is None:
        key_in = {}
    if not isinstance(key_in, Mapping):
        raise ValueError("metric key membership requires a mapping")
    if (
        type(max_items) is not int
        or not 1 <= max_items <= MAX_KEY_IN_ITEMS
        or type(max_bytes) is not int
        or not 1 <= max_bytes <= MAX_KEY_IN_BYTES
    ):
        raise ValueError("invalid metric key membership budget")
    used: set[str] = set()
    result: dict[str | tuple[str, ...], tuple[object, ...]] = {}
    items = size = 0
    for columns, values in key_in.items():
        names = _columns(table, columns)
        if used.intersection(names):
            raise ValueError("overlapping metric key membership columns")
        used.update(names)
        values = _sequence(values)
        items += len(values)
        if items > max_items:
            raise ValueError("metric key membership item cap exceeded")
        unique: dict[object, None] = {}
        for value in values:
            value = _member(table, columns, value)
            size += _size(value) + 1
            if size > max_bytes:
                raise ValueError("metric key membership byte cap exceeded")
            unique[value] = None
        result[columns] = tuple(unique)
    return result


def key_membership_sql(table, key_in, *, param_prefix="pub"):
    """Return only validated, bound, positive immutable-key memberships.

    A membership in several columns is sent as one list per column, which also
    matches mixed pairs: TrajectDB compares a tuple with a list one by one, a
    hundred times slower. ``exact_members`` removes those rows.
    """
    validate_prefix(param_prefix)
    predicates, params = [], {}
    for index, (columns, values) in enumerate(normalize_key_in(table, key_in).items()):
        if not values:
            predicates.append("0")
            continue
        name = f"{param_prefix}_kin_{index}"
        if isinstance(columns, str):
            predicates.append(f"{columns} IN %({name})s")
            params[name] = values
            continue
        for position, column in enumerate(columns):
            predicates.append(f"{column} IN %({name}_{position})s")
            params[f"{name}_{position}"] = tuple(
                dict.fromkeys(value[position] for value in values)  # type: ignore[index]
            )
    return " AND ".join(predicates) or "1", params


def exact_members(table, key_in, rows: Iterable[Row]) -> list[Row]:
    """The rows whose keys are in every membership of several columns."""
    table = _table(table)
    rows = list(rows)
    for columns, values in normalize_key_in(table, key_in).items():
        if isinstance(columns, str):
            continue
        members = set(values)
        rows = [
            row
            for row in rows
            if _member(table, columns, tuple(row[name] for name in columns)) in members
        ]
    return rows


def keyset_after(columns: Sequence[str], values: Sequence[Any], name: str):
    """Expanded lexicographic ``columns > values`` plus its parameters."""
    if len(columns) != len(values) or not columns:
        raise ValueError("keyset columns and values differ")
    params = {f"{name}_{i}": value for i, value in enumerate(values)}
    last = len(columns) - 1
    clause = f"{columns[last]} > %({name}_{last})s"
    for i in range(last - 1, -1, -1):
        clause = (
            f"({columns[i]} > %({name}_{i})s OR "
            f"({columns[i]} = %({name}_{i})s AND {clause}))"
        )
    return clause, params


@dataclass(frozen=True)
class KeyRelation:
    """Keys a statement selects, for the retired published Users lane.

    ``tracer.selectors.user_activity_slice`` still builds one and hands it to
    ``activity_rows``, which refuses every read. Nothing here accepts it.
    """

    columns: tuple[str, ...]
    sql: str
    params: dict


def committed_branches(
    table,
    manifest,
    *,
    org_id,
    project_id,
    key_after=None,
    key_in=None,
    key_range=None,
    param_prefix="pub",
    columns=None,
):
    """The physical reads that together hold every allowed revision.

    A checkpoint has its own table for fields and totals; its attempt is read
    there and the deltas in the ordinary table. ``columns`` are logical; the
    branches project the stored columns that hold them.
    """
    # Lazy imports keep the typed membership helpers independent of ORM setup.
    from tracer.models.derived_metric import MetricStateConflict
    from tracer.services.derived_metrics.publication import physical_table

    table = _table(table)
    prefix = validate_prefix(param_prefix)
    projection = ", ".join(
        table.physical_for(table.columns if columns is None else columns)
    )
    if not projection:
        raise ValueError("invalid committed metric projection")
    params: dict[str, object] = {
        f"{prefix}_org": str(UUID(str(org_id))),
        f"{prefix}_project": str(UUID(str(project_id))),
    }
    scope = f"org_id = %({prefix}_org)s AND project_id = %({prefix}_project)s"
    if key_after:
        if not isinstance(key_after, Mapping) or set(key_after) - set(
            table.logical_key
        ):
            raise ValueError(
                "only immutable logical keys can be pushed before collapse"
            )
        keys = tuple(c for c in table.logical_key if c in key_after)
        predicate, bound = keyset_after(
            keys, _member(table, keys, tuple(key_after[c] for c in keys)), f"{prefix}_after"
        )
        scope += f" AND ({predicate})"
        params.update(bound)
    predicate, bound = key_membership_sql(table, key_in, param_prefix=prefix)
    if predicate != "1":
        scope += f" AND {predicate}"
    params.update(bound)
    if key_range is not None:
        column, bounds = key_range
        kind = table.types[_columns(table, column)[0]]
        predicate, bound = range_clause(
            column,
            tuple(None if b is None else _value(kind, b) for b in bounds),
            f"{prefix}_slice",
        )
        if predicate != "1":
            scope += f" AND {predicate}"
        params.update(bound)
    branches = []
    if manifest is not None:
        if str(manifest.project_id) != str(project_id):
            raise MetricStateConflict("manifest project mismatch")
        checkpoint = manifest.checkpoint_attempt_id
        for is_checkpoint in (True, False):
            # An attempt has one generation, so its id alone is the allowlist.
            selected = tuple(
                str(attempt)
                for _, attempt in manifest.allowed_attempts()
                if (attempt == checkpoint) == is_checkpoint
            )
            if not selected:
                continue
            name = f"{prefix}_base" if is_checkpoint else f"{prefix}_deltas"
            params[name] = selected
            physical = physical_table(table, checkpoint=is_checkpoint)
            branches.append(
                f"SELECT {projection} FROM {physical.name} "
                f"WHERE {scope} AND attempt_id IN %({name})s"
            )
    return branches, params


def sliced_branches(
    store: MetricStore,
    table,
    manifest,
    *,
    org_id,
    project_id,
    columns,
    select: Callable[[str], str],
    params: Mapping[str, Any] | None = None,
) -> Iterator[tuple]:
    """Rows of ``select(branch)`` over every allowed revision, slice by slice.

    Losers are included, and an aggregate comes back once per slice and branch.
    """
    table = _table(table)
    column = slice_column(table)

    def read(bounds):
        branches, bound = committed_branches(
            table,
            manifest,
            org_id=org_id,
            project_id=project_id,
            key_range=(column, bounds),
            columns=columns,
        )
        bound = merge_bindings(bound, params or {})
        return [
            row for branch in branches for row in store.execute(select(branch), bound)
        ]

    for rows in slices(read, kind=table.types[column]):
        yield from rows


def read_committed(
    store: MetricStore,
    table,
    manifest: MetricReadManifest | None,
    *,
    org_id,
    project_id,
    key_in=None,
    key_after=None,
    key_range=None,
    columns: Sequence[str] | None = None,
    where: str = "",
    params: Mapping[str, Any] | None = None,
    order_by: str = "",
    limit: int | None = None,
) -> list[Row]:
    """The current rows of immutable keys, decoded, in one statement.

    ``where`` is compiler-owned and applies to the winning revision only; it
    names stored columns. Without a manifest nothing is committed. Read what may
    be a whole project with ``committed_pages``.
    """
    from tracer.services.derived_metrics.publication import committed_rows_select

    if manifest is None:
        return []
    table = _table(table)
    pairs = {
        name
        for columns_in in (key_in or {})
        if not isinstance(columns_in, str)
        for name in columns_in
    }
    if pairs and limit is not None:
        raise ValueError("a limited metric read needs single-column memberships")
    wanted = tuple(table.columns if columns is None else columns)
    wanted = tuple(dict.fromkeys((*wanted, *sorted(pairs))))
    # Only what the statement names: the server pays for every column it loads.
    named = set(re.findall(r"\w+", f"{where} {order_by}"))
    sql, bound = committed_rows_select(
        table,
        manifest,
        org_id=org_id,
        project_id=project_id,
        key_in=key_in,
        key_after=key_after,
        key_range=key_range,
        columns=tuple(c for c in table.columns if c in wanted or c in named),
        param_prefix="committed",
    )
    if where or order_by or limit is not None:
        sql = (
            f"SELECT {', '.join(table.physical_for(wanted))} FROM ({sql}) "
            f"WHERE {where or '1'}"
            + (f" ORDER BY {order_by}" if order_by else "")
            + (f" LIMIT {int(limit)}" if limit is not None else "")
        )
    rows = store.rows(table, sql, merge_bindings(bound, params or {}), columns=wanted)
    return exact_members(table, key_in, rows) if pairs else rows


def paged_keys(table, key_in=None) -> tuple[str, ...]:
    """Logical keys a page over ``key_in`` still varies in."""
    table = _table(table)
    fixed = {
        columns
        for columns, values in (key_in or {}).items()
        if isinstance(columns, str) and len(values) == 1
    }
    return tuple(
        name
        for name in table.logical_key
        if name not in {"org_id", "project_id"} and name not in fixed
    )


def leading_keys(table, manifest, key_in=None) -> list[dict[str, tuple]]:
    """``key_in`` for every definition and level it leaves open, in key order.

    These lead the sort key but have few values, so a table is read one of them
    at a time and sliced by the key that follows. A definition Postgres no longer
    has is not read: nothing may show it, and its erasure deletes by key.
    """
    from tracer.models.derived_metric import DerivedMetricVersion

    table = _table(table)
    fixed = dict(key_in or {})
    given = {
        name
        for columns in fixed
        for name in ((columns,) if isinstance(columns, str) else columns)
    }
    level = "level" in table.logical_key and "level" not in given
    owner = next((n for n in ("field", "metric") if f"{n}_id" in table.logical_key), "")
    if not level and (not owner or f"{owner}_id" in given):
        return [fixed]
    if not owner:
        return [
            {**fixed, "level": (name,)}
            for name in sorted(DerivedMetricVersion.Level.values)
        ]
    versions = DerivedMetricVersion._base_manager.filter(
        metric__project_id=manifest.project_id
    )
    for name, field in ((f"{owner}_id", "metric_id"), (f"{owner}_version", "version")):
        if name in given:
            versions = versions.filter(**{f"{field}__in": fixed[name]})
    versions = versions.values_list("metric_id", "version", "level")
    return [
        {
            **fixed,
            f"{owner}_id": (metric,),
            f"{owner}_version": (version,),
            # A user-level metric stores the values of its conversations.
            **({"level": ("conversation" if kind == "user" else kind,)} if level else {}),
        }
        for metric, version, kind in sorted(
            versions, key=lambda row: (str(row[0]), row[1])
        )
    ]


def committed_pages(
    store: MetricStore,
    table,
    manifest: MetricReadManifest | None,
    *,
    org_id,
    project_id,
    key_in=None,
    key_range=(None, None),
    columns: Sequence[str] | None = None,
    where: str = "",
    params: Mapping[str, Any] | None = None,
    key_after: Mapping[str, Any] | None = None,
    page_rows: int = READ_PAGE_ROWS,
) -> Iterator[list[Row]]:
    """Every current row in key order, in pages no larger than ``page_rows``.

    The page is cut AFTER the collapse and ``where``, so it is complete. The
    cursor and the slices (key_slices) are logical keys and are pushed below the
    collapse, which never separates two revisions of one key. ``key_range`` is
    ``(lower, upper]`` of the first key that ``key_in`` leaves open.
    """
    table = _table(table)
    if manifest is None:
        return
    varying = paged_keys(table, key_in)
    wanted = tuple(
        dict.fromkeys((*(table.columns if columns is None else columns), *varying))
    )
    if key_after is not None and set(key_after) != set(varying):
        raise ValueError("a metric page cursor names every key it varies in")
    for scope in leading_keys(table, manifest, key_in):
        keys = paged_keys(table, scope)
        after = key_after
        leading = tuple(name for name in varying if name not in keys)
        if after is not None and leading:
            here = _member(table, leading, tuple(scope[n][0] for n in leading))
            there = _member(table, leading, tuple(after[n] for n in leading))
            if here < there:
                continue
            after = {key: after[key] for key in keys} if here == there else None

        def read(cursor, bounds, scope=scope, keys=keys):
            return read_committed(
                store,
                table,
                manifest,
                org_id=org_id,
                project_id=project_id,
                key_in=scope,
                key_after=cursor,
                key_range=(keys[0], bounds),
                columns=wanted,
                where=where,
                params=params,
                order_by=", ".join(keys),
                limit=page_rows,
            )

        yield from paged_slices(
            read,
            keys[0],
            keys,
            page_rows=page_rows,
            after=after,
            bounds=key_range,
            kind=table.types[keys[0]],
        )


def iter_key_membership_batches(
    table,
    *,
    fixed,
    columns,
    values,
    max_items=MAX_KEY_IN_ITEMS,
    max_bytes=MAX_KEY_IN_BYTES,
):
    """Partition a caller-owned finite sequence into disjoint positive queries.

    The input must be canonical, unique and deterministic. We reject duplicates
    (including values normalizing to the same UUID), rather than let consumers
    double-count a logical key across pages. The seen set contains only the keys
    already owned by the caller, not rows or revisions from the physical store.
    This is not a NOT IN batching API: unioning complements is incorrect.
    """
    table = _table(table)
    values = _sequence(values)
    fixed = normalize_key_in(table, fixed, max_items=max_items, max_bytes=max_bytes)
    if any(len(members) != 1 for members in fixed.values()):
        raise ValueError("fixed metric memberships must be singletons")
    normalize_key_in(
        table, {**fixed, columns: ()}, max_items=max_items, max_bytes=max_bytes
    )
    if columns in fixed:
        raise ValueError("overlapping metric key membership columns")
    base_size = sum(_size(members[0]) + 1 for members in fixed.values())
    item_capacity = max_items - len(fixed)
    if item_capacity < 1 or base_size > max_bytes:
        raise ValueError("metric membership budget leaves no varying key capacity")
    page: list[object] = []
    size, seen = base_size, set()
    for value in values:
        value = _member(table, columns, value)
        if value in seen:
            raise ValueError("metric membership batches require distinct keys")
        seen.add(value)
        length = _size(value) + 1
        if base_size + length > max_bytes:
            raise ValueError("metric key membership byte cap exceeded")
        if page and (len(page) == item_capacity or size + length > max_bytes):
            yield {**fixed, columns: tuple(page)}
            page, size = [], base_size
        size += length
        page.append(value)
    if page:
        yield {**fixed, columns: tuple(page)}


def read_keys(
    store: MetricStore,
    table,
    manifest,
    *,
    org_id,
    project_id,
    columns,
    values: Iterable[Any],
    fixed: Mapping[str, tuple] | None = None,
    projection: Sequence[str] | None = None,
    where: str = "",
    params: Mapping[str, Any] | None = None,
) -> list[Row]:
    """Current rows of an arbitrarily long list of distinct keys."""
    values = list(dict.fromkeys(values))
    if manifest is None or not values:
        return []
    rows: list[Row] = []
    for membership in iter_key_membership_batches(
        table, fixed=fixed or {}, columns=columns, values=values
    ):
        rows.extend(
            read_committed(
                store,
                table,
                manifest,
                org_id=org_id,
                project_id=project_id,
                key_in=membership,
                columns=projection,
                where=where,
                params=params,
            )
        )
    return rows


# -- the draft's view of a table ---------------------------------------------


@dataclass(frozen=True)
class Overlay:
    """Frozen rows of an unpublished attempt over its committed parent.

    One logical key has at most one frozen row: a later batch replaces an
    earlier one, as the version column does in the store.
    """

    table: MetricTable
    rows: Mapping[tuple, Row]

    @classmethod
    def of(cls, table, rows: Iterable[Row]) -> Overlay:
        table = _table(table)
        keys = table.logical_key[2:]
        latest: dict[tuple, Row] = {}
        for row in rows:
            key = tuple(row[name] for name in keys)
            held = latest.get(key)
            if held is None or row[table.version_column] > held[table.version_column]:
                latest[key] = row
        return cls(table, latest)

    def key(self, row: Row) -> tuple:
        return tuple(row[name] for name in self.table.logical_key[2:])

    def pages(
        self,
        committed: Iterable[list[Row]],
        keep: Callable[[Row], bool] = lambda row: True,
    ) -> Iterator[list[Row]]:
        """The draft's proposal: its own rows, then the committed ones it leaves.

        ``committed`` must already be collapsed and filtered; ``keep`` applies the
        same filter to the overlay.
        """
        mine = [row for row in self.rows.values() if keep(row)]
        if mine:
            yield mine
        for page in committed:
            rest = [row for row in page if self.key(row) not in self.rows]
            if rest:
                yield rest


def field_window_pages(
    store: MetricStore,
    manifest,
    *,
    org_id,
    project_id,
    field_id,
    field_version,
    bucket_starts: Sequence[datetime],
    overlay: Overlay | None = None,
) -> Iterator[list[Row]]:
    """Field rows whose CURRENT revision lies in the given quarters."""
    wanted = {utc(at) for at in bucket_starts}
    committed = committed_pages(
        store,
        FIELD_VALUES,
        manifest,
        org_id=org_id,
        project_id=project_id,
        where="bucket_start IN %(field_quarters)s",
        params={"field_quarters": tuple(sorted(wanted))},
        key_in={"field_id": (field_id,), "field_version": (field_version,)},
    )
    if overlay is None:
        yield from committed
        return
    yield from overlay.pages(
        committed,
        lambda row: str(row["field_id"]) == str(field_id)
        and row["field_version"] == field_version
        and row["bucket_start"] in wanted,
    )
