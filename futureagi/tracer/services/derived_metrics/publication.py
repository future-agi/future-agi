"""Manifest-only reads and synchronous, verified TrajectDB batch receipts.

A batch is frozen as text before it is sent: one canonical JSON object per
stored row (``storage.MetricTable.encode``). The digest of that text is what the
Postgres ledger records, what a replay sends again byte for byte, and what the
rows read back from TrajectDB must reproduce. Payloads are private, bounded and
never included in errors.
"""

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

from tracer.models.derived_metric import MetricGenerationPin, MetricStateConflict
from tracer.services.derived_metrics.deletion_protocol import (
    capture_pin,
    serialized_project,
)
from tracer.services.derived_metrics.key_slices import (
    range_clause,
    slice_column,
    slices,
)
from tracer.services.derived_metrics.storage import (
    ALL_TABLES,
    BUCKET_CHECKPOINT,
    BUCKET_TOTALS,
    FIELD_CHECKPOINT,
    FIELD_VALUES,
    TABLES,
    MetricTable,
    canonical_json,
)
from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded
from tracer.services.trajectdb.errors import (
    TrajectDbPermissionError,
    TrajectDbQueryError,
)
from tracer.services.trajectdb.params import identifier

MAX_BATCH_ROWS = 500
# Checkpoint transport is independent of discovery/admission's 500-row pages.
# Its byte cap closes a page long before the row cap does.
MAX_COMPACTION_ROWS = 50_000
MAX_BATCH_BYTES = 16 * 1024 * 1024
MAX_COMPACTION_BYTES = 4 * 1024 * 1024
# TrajectDB ignores per-query SETTINGS, so every statement is bounded by the
# client's wall clock, which also cancels the query on the server.
STATEMENT_SECONDS = 60
# A replica may serve the read that follows a write a moment later.
_VISIBILITY_WAITS = (0.0, 0.2, 0.5, 1.5)


class MetricVisibilityError(MetricStateConflict):
    code = "metric_visibility_unavailable"


class MetricStatementTimeout(MetricVisibilityError):
    """The client-side statement wall elapsed while the reply was pending."""


def statement_timed_out(exc):
    """Only transport/statement walls, never a memory, storage or query error."""
    return isinstance(
        exc, (MetricStatementTimeout, TimeoutError, ReadDeadlineExceeded)
    )


def pass_bounded(lease, statement_deadline):
    """Whether the reservation's monotonic pass deadline bounded a statement.

    int() flooring of the statement wall leaves at most one second of slack. The
    60-second statement cap, a compaction wall or lease expiry are not ours.
    """
    deadline = getattr(lease, "deadline", None)
    return (
        deadline is not None
        and statement_deadline is not None
        and deadline <= statement_deadline + 1
    )


def cooperative_timeout(lease, statement_deadline, exc):
    """Map a timeout caused by OUR pass-budget clamp to cooperative cancellation.

    Only a timeout of a statement whose wall was reduced to the reservation's
    remaining pass budget qualifies. Unclamped timeouts and every other backend
    failure still fail.
    """
    if not statement_timed_out(exc) or not pass_bounded(lease, statement_deadline):
        return None
    from tracer.services.derived_metrics.lease import MetricPassDeadline

    return MetricPassDeadline()


@dataclass(frozen=True, repr=False)
class FrozenRows:
    """Exact serialized rows in version order; safe for equal-version retries."""

    rows: tuple[str, ...]
    row_limit: int = MAX_BATCH_ROWS

    def __post_init__(self):
        if self.row_limit not in (MAX_BATCH_ROWS, MAX_COMPACTION_ROWS):
            raise ValueError("invalid metric batch row cap")
        if len(self.rows) > self.row_limit:
            raise ValueError("metric batch row cap exceeded")
        # The digest proves the content; the store refuses text that is no object.
        if any(not isinstance(row, str) or not row for row in self.rows):
            raise ValueError("invalid frozen metric payload")
        if sum(len(row.encode("utf-8")) for row in self.rows) > self.byte_limit:
            raise ValueError("metric batch byte cap exceeded")

    @property
    def byte_limit(self):
        return (
            MAX_COMPACTION_BYTES
            if self.row_limit == MAX_COMPACTION_ROWS
            else MAX_BATCH_BYTES
        )

    @classmethod
    def from_plan(cls, plan):
        return cls(tuple(plan["rows"]), row_limit=plan.get("row_limit", MAX_BATCH_ROWS))

    @classmethod
    def freeze(
        cls,
        table: MetricTable,
        rows: Iterable[Mapping[str, Any]],
        *,
        row_limit: int = MAX_BATCH_ROWS,
    ):
        """Serialize complete logical rows of one table."""
        return cls(tuple(frozen_text(table, row) for row in rows), row_limit=row_limit)

    def decode(self, table: MetricTable) -> list[dict[str, Any]]:
        """The logical rows of this payload, without reading the store."""
        return [table.decode(json.loads(row)) for row in self.rows]

    @property
    def digest(self):
        return sha256("\n".join(self.rows).encode("utf-8")).hexdigest()

    def __repr__(self):
        return f"<FrozenRows count={len(self.rows)}>"


def frozen_text(table: MetricTable, row: Mapping[str, Any]) -> str:
    return canonical_json(table.encode(row))


def physical_table(table, *, checkpoint=False):
    table = TABLES[table.name if hasattr(table, "name") else table]
    if checkpoint:
        return {
            FIELD_VALUES.name: FIELD_CHECKPOINT,
            BUCKET_TOTALS.name: BUCKET_CHECKPOINT,
        }.get(table.name, table)
    return table


def committed_rows_select(
    table,
    manifest,
    *,
    org_id,
    project_id,
    key_after=None,
    key_in=None,
    key_range=None,
    columns=None,
    param_prefix="pub",
):
    """Collapse an exact allowlist BEFORE any mutable/time/deletion predicate.

    Returns ``(sql, params)`` over *stored* columns; ``bounded_reads`` has the
    readers that decode them. Tombstones are included, also for compaction.
    Callers may wrap this SQL with post-collapse filters. key_in accepts bounded
    scalar or tuple memberships in immutable logical keys ONLY; an empty
    membership is false, and one in several columns matches a superset that
    ``bounded_reads.exact_members`` narrows. Give composed readers distinct param_prefix values so
    their bindings cannot overwrite each other. No mutable/time/deletion
    pushdown is exposed.
    """
    from tracer.services.derived_metrics.bounded_reads import committed_branches

    table = TABLES[table.name if hasattr(table, "name") else table]
    wanted = table.columns if columns is None else tuple(columns)
    projection = ", ".join(table.physical_for(wanted))
    # The winner is chosen by these columns, whatever the caller projects.
    inner = tuple(
        dict.fromkeys(
            (*wanted, *table.logical_key, "generation", table.version_column)
        )
    )
    branches, params = committed_branches(
        table,
        manifest,
        org_id=org_id,
        project_id=project_id,
        key_after=key_after,
        key_in=key_in,
        key_range=key_range,
        columns=inner,
        param_prefix=param_prefix,
    )
    if not branches:
        branches.append(
            f"SELECT {', '.join(table.physical_for(inner))} FROM {table.name} WHERE 0"
        )
    return (
        f"SELECT {projection} FROM (SELECT * FROM ({' UNION ALL '.join(branches)}) "
        f"ORDER BY generation DESC, {table.version_column} DESC "
        f"LIMIT 1 BY {', '.join(table.logical_key)})",
        params,
    )


_READ_ONLY = re.compile(r"\A\s*(?:SELECT|WITH)\b", re.I)


_UNKNOWN_TABLE = 60


def described(client, name: str) -> frozenset[str] | None:
    """Column names of ``name``; None when it does not exist.

    TrajectDB describes a view without columns, or refuses it to a role that may
    not read it. Both prove that it exists.
    """
    try:
        reply = client.query(f"DESCRIBE TABLE {identifier(name)}", timeout_seconds=30)
    except TrajectDbPermissionError:
        return frozenset()
    except TrajectDbQueryError as exc:
        if exc.code == _UNKNOWN_TABLE:
            return None
        raise
    return frozenset(str(row[0]) for row in reply.rows)


class MetricStore:
    """TrajectDB as the metric writer and its readers use it.

    Every statement has a wall clock: the reservation's lease and pass budget,
    an enclosing ``compaction_budget``, and ``STATEMENT_SECONDS``.
    """

    def __init__(self, client=None, *, lease=None, statement_seconds=STATEMENT_SECONDS):
        self._client = client
        # A client the caller chose serves every statement of this store.
        self._admin = client
        self.lease = lease
        self.statement_seconds = statement_seconds

    @property
    def client(self):
        if self._client is None:
            from tracer.services.trajectdb import get_trajectdb_client

            self._client = get_trajectdb_client()
        return self._client

    @property
    def admin(self):
        """Deletes, merges and catalog reads need TrajectDB's admin role.

        The schema's tables belong to no role, and only an admin may remove rows
        from such a table. Without API keys this is the ordinary client.
        """
        if self._admin is None:
            from tracer.services.trajectdb import get_trajectdb_client

            self._admin = get_trajectdb_client("admin")
        return self._admin

    def catalog(self, sql, params=None):
        """Rows of a ``system`` table.

        Never read one as another role: its tables look absent to it, without an
        error. ``system.processes`` lists queries and DELETEs but no INSERT.
        """
        return self._run(
            lambda seconds: self.admin.query(sql, params or {}, timeout_seconds=seconds)
        ).rows

    def stored_columns(self, table) -> frozenset[str] | None:
        """The columns of a table, or None when no such table exists.

        A view has none, and every role gets the same answer.
        """
        return described(self.client, _name(table))

    @contextmanager
    def compaction_budget(self, deadline):
        """One invocation budget, including preparation, digesting and staging.

        A client deadline excludes an ambiguous write; it does not claim that
        the server stopped. Durable submission obligations remain with callers.
        """
        previous = getattr(self, "_compaction_deadline", None)
        self._compaction_deadline = min(previous, deadline) if previous else deadline
        try:
            yield
        finally:
            self._compaction_deadline = previous

    def _run(self, send):
        """Run ``send(seconds)`` within the smallest remaining budget."""
        deadline = getattr(self, "_compaction_deadline", None)
        if self.lease is not None:
            self.lease.keepalive()
            lease_deadline = monotonic() + self.lease.remaining_seconds()
            deadline = min(deadline, lease_deadline) if deadline else lease_deadline
        if deadline is None:
            return send(self.statement_seconds)
        seconds = min(self.statement_seconds, int(deadline - monotonic()))
        if seconds < 1:
            if self.lease is not None:
                from tracer.services.derived_metrics.lease import MetricPassDeadline

                self.lease.check()
                raise MetricPassDeadline()
            raise MetricVisibilityError("checkpoint compaction deadline exceeded")
        statement_deadline = min(deadline, monotonic() + seconds)
        try:
            return send(seconds)
        except Exception as exc:
            # Our own remaining-budget clamp is a cooperative yield: resumable,
            # not a refresh failure.
            cancelled = cooperative_timeout(self.lease, statement_deadline, exc)
            if cancelled is not None:
                raise cancelled from exc
            raise

    def execute(self, sql, params=None, *, max_response_bytes=None, query_id=None):
        """Positional rows of one read. Times are as TrajectDB returned them."""
        if not _READ_ONLY.match(sql):
            raise ValueError("MetricStore.execute only reads")
        return self._run(
            lambda seconds: self.client.query(
                sql,
                params or {},
                timeout_seconds=seconds,
                max_response_bytes=max_response_bytes,
                query_id=query_id,
            )
        ).rows

    def rows(self, table, sql, params=None, *, columns=None):
        """Decoded logical rows of a statement over ``table``'s stored columns.

        ``columns`` are the logical columns the statement projects, in the order
        of ``table.physical_for(columns)``.
        """
        names = table.physical_for(table.columns if columns is None else columns)
        return [
            table.decode(dict(zip(names, row, strict=True)))
            for row in self.execute(sql, params)
        ]

    def exists(self, table, predicate, params=None):
        """Whether any stored row matches, however many there are."""
        return any(
            rows
            for rows in self.sliced(
                table, f"SELECT 1 FROM {_name(table)} WHERE ({predicate})", params, "LIMIT 1"
            )
        )

    def sliced(self, table, head, params=None, tail=""):
        """The reply of ``head [AND slice] tail`` for each slice of the table.

        ``head`` ends in its WHERE clause. An aggregate has to be combined over
        the slices by the caller.
        """
        table = ALL_TABLES[_name(table)]
        column = slice_column(table)

        def read(bounds):
            clause, bound = range_clause(column, bounds, "table_slice")
            return self.execute(
                f"{head} AND {clause} {tail}", {**(params or {}), **bound}
            )

        return slices(read, kind=table.types[column])

    def identity(self):
        """Which physical store this is; receipts are only valid for that one.

        TrajectDB has no server UUID. The first entry of its migration ledger is
        written once when a store is created and is never replaced, so a rebuilt
        or restored-elsewhere store differs and its receipts fail closed.
        """
        created = self.execute(
            "SELECT applied_at FROM fi_schema_migrations ORDER BY applied_at LIMIT 1"
        )
        if not created:
            raise MetricVisibilityError("the store has no schema ledger")
        return ["trajectdb", self.client.database, str(created[0][0])]

    def insert(self, table, payload):
        """Send one frozen batch. The same batch may be sent again.

        Each call has its own idempotency key: it makes the client's retries
        inside this call safe, while a later replay after a delete still writes.
        """
        if payload.rows:
            self._run(
                lambda seconds: self.client.insert_rows(
                    table.name,
                    [json.loads(row) for row in payload.rows],
                    idempotency_key=uuid4().hex,
                    timeout_seconds=seconds,
                )
            )

    def insert_logical(self, table, rows):
        """Insert logical rows of a run table; returns how many were stored."""
        stored = [table.encode(row) for row in rows]
        if stored:
            self._run(
                lambda seconds: self.client.insert_rows(
                    table.name,
                    stored,
                    idempotency_key=uuid4().hex,
                    timeout_seconds=seconds,
                )
            )
        return len(stored)

    def delete(self, table, predicate, params=None):
        """Physically delete the matching rows; returns how many there were."""
        result = self._run(
            lambda seconds: self.admin.command(
                f"DELETE FROM {_name(table)} WHERE {predicate}",
                params or {},
                idempotency_key=uuid4().hex,
                timeout_seconds=seconds,
            )
        )
        return int(result.rows[0][-1]) if result.rows else 0

    def optimize(self, table):
        """Merge a table's segments. ``delete`` has already freed its rows' bytes.

        Not ``FINAL CLEANUP``: TrajectDB refuses it for a table without an
        ``is_deleted`` column, and these tables must not have one (storage.py).
        """
        self._run(
            lambda seconds: self.admin.command(
                f"OPTIMIZE TABLE {_name(table)} FINAL",
                idempotency_key=uuid4().hex,
                timeout_seconds=seconds,
            )
        )

    def verify(self, table, attempt, batch):
        """Read one batch back and require the frozen text, row for row."""
        lo = (attempt.fencing_epoch << 32) | batch.row_sequence_first
        hi = (attempt.fencing_epoch << 32) | batch.row_sequence_last
        sql = (
            f"SELECT {', '.join(table.physical_columns)} FROM {table.name} "
            "WHERE project_id = %(project)s AND attempt_id = %(attempt)s "
            f"AND generation = %(generation)s AND {table.version_column} >= %(lo)s "
            f"AND {table.version_column} <= %(hi)s ORDER BY {table.version_column}"
        )
        params = {
            "project": str(attempt.project_id),
            "attempt": str(attempt.id),
            "generation": attempt.generation,
            "lo": lo,
            "hi": hi,
        }
        expected = (batch.row_count, batch.payload_sha256)
        for wait in _VISIBILITY_WAITS:
            if wait:
                sleep(wait)
            actual = FrozenRows.freeze(
                table,
                self.rows(table, sql, params),
                row_limit=MAX_COMPACTION_ROWS
                if attempt.purpose == "compaction"
                else MAX_BATCH_ROWS,
            )
            if (len(actual.rows), actual.digest) == expected:
                return {"count": len(actual.rows), "sha256": actual.digest}
        raise MetricVisibilityError("frozen batch is not visible in the store")

    def assert_visible(self, manifest):
        receipts = manifest.visibility_receipts
        if receipts.get("shard") != self.identity() or "batches" not in receipts:
            raise MetricVisibilityError(
                "manifest visibility is not proven on this store"
            )


# The name callers outside this package import.
ClickHousePublicationStore = MetricStore


def _name(table) -> str:
    return identifier(table.name if hasattr(table, "name") else table)


def batches(
    table: MetricTable,
    rows: Iterable[Mapping[str, Any]],
    *,
    row_limit: int = MAX_BATCH_ROWS,
) -> Iterator[list[Mapping[str, Any]]]:
    """Split complete logical rows into pages that fit one frozen batch.

    One row over the byte cap is a page of its own, and ``FrozenRows`` then
    refuses it: an oversized key must fail, not be dropped.
    """
    limit = FrozenRows((), row_limit=row_limit).byte_limit
    page: list[Mapping[str, Any]] = []
    size = 0
    for row in rows:
        length = len(frozen_text(table, row).encode("utf-8"))
        if page and (len(page) == row_limit or size + length > limit):
            yield page
            page, size = [], 0
        page.append(row)
        size += length
    if page:
        yield page


@contextmanager
def pinned_read(store, project_id, *, metric_id=None, pin=None, now=None):
    """Freeze ONE definition/head/remap; native reads never own lifecycle locks.

    A live pin roots immutable history against GC. Erasure may revoke it and
    purge during a multi-table read: the final serialized validation then rejects
    the entire assembled response, never returns partial or pre-erasure evidence.
    Completed snapshots are a separate store and are not read here.
    """
    owned = pin is None
    with serialized_project(project_id):
        if owned:
            pin = capture_pin(
                project_id,
                metric_id=metric_id,
                consumer_kind="request",
                ttl=timedelta(minutes=5),
                now=now,
            )
        if str(pin.project_id) != str(project_id) or not pin.is_usable(now):
            raise MetricStateConflict("expired generation")
        manifest = pin.manifest
    try:
        store.assert_visible(manifest)
        yield manifest, pin.definition_version
        with serialized_project(project_id):
            if not pin.is_usable(now):
                raise MetricStateConflict("expired generation")
    finally:
        if owned:
            MetricGenerationPin.objects.filter(id=pin.id).delete()
