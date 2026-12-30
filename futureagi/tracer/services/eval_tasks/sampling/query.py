"""The population of a sampling policy, read from TrajectDB.

The statements read plain columns of spans, which is what TrajectDB is fast at,
and ``units`` turns them into units, strata and a selection. A read is whole or it
raises: a sample of a part of the population is never returned.

TrajectDB keeps the newest version of a span only. A span written again after a
closed window froze counts as one that arrived then, and a deleted one is gone.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from tracer.services.eval_tasks.sampling.errors import (
    SamplingProofBoundExceeded,
    ceiling_exceeded,
    read_pressure,
)
from tracer.services.eval_tasks.sampling.policy import parse_time, selection_seed
from tracer.services.eval_tasks.sampling.units import (
    Attributes,
    ClosedSample,
    Decision,
    Fact,
    PolicyReader,
    Selection,
    TooFewKept,
    Unit,
    UnitFold,
    number_text,
    parsed_number,
    rows_of,
)
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    COLUMNS_AMONG_ATTRIBUTES,
    LIVE_SQL,
    ROOT_SQL,
    SESSION_REMAP,
    USER_REMAP,
    TrajectDbSpanReader,
    from_ns,
    to_ns,
)
from tracer.services.trajectdb.writers.adapter import _is_overflow_key

if TYPE_CHECKING:
    from tracer.models.eval_task import EvalTask
    from tracer.selectors.eval_tasks.eligible_rows import EligibleRows

BATCH_SIZE = 1000
PREVIEW_READ_MS = 30_000
_STATEMENT_MS = 30_000
_PART_BYTES = 64 * 1024 * 1024
# A trace whose first root began at most this long before the window is known not
# to begin in it when the whole window is read.
_EARLIER_ROOT_NS = 24 * 3600 * 1_000_000_000

_VERSION = "attributes['_version']"
_INGESTED = "attributes['ingested_at_ns']"
_SPAN = ("trace_id", "span_id", "start_ns", "session_id", "end_user_id")
# Columns that are also names a sender uses, with the value of "nothing sent".
_SENT_COLUMNS = {"environment": "default", "release": ""}
_EXACT_INT = 2**53

RowUnit = tuple[str, str]


def _setting(name: str, default: int, *, low: int, high: int) -> int:
    from django.conf import settings

    value = int(getattr(settings, name, default))
    if not low <= value <= high:
        raise ValueError(f"{name} must be {low}-{high}.")
    return value


def max_population_rows() -> int:
    """Eligible rows one read may hold in memory."""

    return _setting(
        "EVAL_SAMPLING_MAX_POPULATION_ROWS", 1_000_000, low=1, high=20_000_000
    )


def live_proof_max_lookback() -> timedelta:
    """Configured bound on a live first-admission proof's eligibility span."""

    return timedelta(
        days=_setting("EVAL_SAMPLING_LIVE_PROOF_MAX_DAYS", 366, low=1, high=3660)
    )


def live_proof_max_rows() -> int:
    rows = _setting(
        "EVAL_SAMPLING_LIVE_PROOF_MAX_ROWS", 20_000_000, low=1, high=20_000_000
    )
    return min(rows, max_population_rows())


def _blocks(rows: Iterable[Any]) -> Iterator[list[Any]]:
    block: list[Any] = []
    for row in rows:
        block.append(row)
        if len(block) == BATCH_SIZE:
            yield block
            block = []
    if block:
        yield block


class SamplingQuery:
    """One policy's population at ``snapshot``.

    ``read_ms`` bounds each call. A preview of a live policy covers the last day;
    every other read of one starts where the policy does.
    """

    def __init__(
        self,
        task: EvalTask,
        policy: dict,
        version: str,
        snapshot: datetime,
        *,
        read_ms: int = PREVIEW_READ_MS,
    ) -> None:
        self.task, self.policy, self.snapshot = task, policy, snapshot
        self.project_id = str(task.project_id)
        self.row_type = task.row_type
        self.closed = policy["mode"] == "closed"
        self._read_ms = read_ms
        self._reader = PolicyReader(policy, task.row_type)
        # Independent policies hash with their own version; coordinated policies
        # share one permanent seed per project and panel.
        self._selection = Selection(
            self._reader,
            selection_seed(policy, version=version, project_id=self.project_id),
        )
        start = parse_time(policy["window"]["start"])
        self._window = (
            (start, parse_time(policy["window"]["end"]))
            if self.closed
            else (start, snapshot)
        )
        self._service = TrajectDbQueryService()
        self._deadline = ReadDeadline.start(read_ms)
        self._survivors: dict[str, dict[str, str] | None] = {}
        self._changed: tuple[datetime, frozenset[str] | None] | None = None
        self._snapshot_ns: int | None = to_ns(snapshot)
        self._facts_read = 0
        self._facts_limit = max_population_rows()
        self._proof = False

    @property
    def scan_window(self) -> dict[str, str]:
        """The window ``preview`` covers."""
        start, end = self._window
        if not self.closed:
            start = max(start, self.snapshot - timedelta(days=1))
        return {"start": start.isoformat(), "end": end.isoformat()}

    def check(self) -> None:
        """Refuse filters that cannot define a population: ``ValueError``."""
        self._eligible()

    # -- what the callers ask ------------------------------------------------------------

    def preview(self) -> list[tuple[str, int, int, float, float, int, int]]:
        """By stratum: ``(stratum, eligible units, eligible rows, expected units,
        expected rows, selected units, selected rows)``. 1001 strata mean more."""
        self._begin()
        window = self.scan_window
        self._window = parse_time(window["start"]), parse_time(window["end"])
        with self._typed_errors():
            return self._closed_preview() if self.closed else self._live_preview()

    def _closed_preview(self) -> list[tuple[str, int, int, float, float, int, int]]:
        cells = []
        for stratum, cell, taken in self._closed_sample():
            share = len(taken) / cell.population
            rows = sum(row_count for _, _, row_count in taken)
            cells.append(
                (
                    stratum,
                    cell.population,
                    cell.rows,
                    float(len(taken)),
                    cell.rows * share,
                    len(taken),
                    rows,
                )
            )
        return sorted(cells)[:1001]

    def _live_preview(self) -> list[tuple[str, int, int, float, float, int, int]]:
        cells: dict[str, list[Any]] = {}
        for unit in self._units(self._population()):
            made = self._selection.live(unit)
            cell = cells.setdefault(made.stratum, [0, 0, 0.0, 0.0, 0, 0])
            cell[0] += 1
            cell[1] += unit.rows
            cell[2] += made.probability
            cell[3] += made.probability * unit.rows
            cell[4] += made.selected
            cell[5] += unit.rows if made.selected else 0
        return [(stratum, *cells[stratum]) for stratum in sorted(cells)][:1001]  # type: ignore[misc]

    def members(self) -> Iterator[list[tuple[str, str, float, int]]]:
        """The frozen sample of a closed window, in blocks: ``(unit, stratum,
        inclusion probability, units of the stratum)``."""
        if not self.closed:
            raise ValueError("Frozen membership requires a closed sampling window.")
        self._begin()
        with self._typed_errors():
            strata = self._closed_sample()
        yield from _blocks(
            (unit_id, stratum, len(taken) / cell.population, cell.population)
            for stratum, cell, taken in strata
            for _, unit_id, _ in taken
        )

    def member_rows(
        self, unit_ids: Sequence[str], *, arrival_floor: datetime | None = None
    ) -> Iterator[list[RowUnit]]:
        """``(row, unit)`` of the rows of these units of a closed window. With
        ``arrival_floor``, only of rows that may have changed since then."""
        if not self.closed or not unit_ids:
            raise ValueError("Member expansion requires one bounded closed page.")
        self._begin()
        with self._typed_errors():
            rows = self._rows_of_units(unit_ids)
            changed = (
                None if arrival_floor is None else self._changed_rows(arrival_floor)
            )
        yield from _blocks(
            (row.row_id, row.unit_id)
            for row in rows
            if changed is None or row.row_id in changed
        )

    def live_rows(self, arrival_floor: datetime | None) -> Iterator[list[RowUnit]]:
        """``(row, unit)`` of the eligible rows of a live policy that arrived or
        changed since ``arrival_floor``, or of all of them."""
        self._begin()
        with self._typed_errors():
            if arrival_floor is None:
                rows: Iterable[Fact] = list(self._population())
            elif self.row_type == "spans":
                arrived = self._eligible_spans(
                    _ARRIVED_SINCE, floor_ns=to_ns(arrival_floor)
                )
                rows = rows_of(self._facts(self._in_parts(arrived)))
            else:
                rows = self._rows_among(self._changed_owners(arrival_floor))
        yield from _blocks((row.row_id, row.unit_id) for row in rows if row.unit_id)

    def live_decisions(self, unit_ids: Sequence[str]) -> list[Decision]:
        """The decision on each of these units, over all of its eligible rows since
        the policy started: the part of them that arrived last never decides."""
        if self.closed or not unit_ids:
            raise ValueError("Live decisions require one bounded candidate-unit page.")
        lookback = live_proof_max_lookback()
        if self.snapshot - self._window[0] > lookback:
            # The proof must classify a new contact across its whole eligible
            # history. Refuse rather than certify a classification of a slice.
            raise SamplingProofBoundExceeded(
                "This live policy started more than "
                f"{lookback.days} days before the current "
                "snapshot, beyond the configured first-admission proof bound. "
                "Start a new live policy with a later start; no partial decision "
                "was saved."
            )
        self._begin()
        self._proof, self._facts_limit = True, live_proof_max_rows()
        with self._typed_errors():
            rows = self._rows_of_units(unit_ids)
        return [self._selection.live(unit) for unit in self._units(rows)]

    def current_rows(self, row_ids: Sequence[str]) -> list[RowUnit]:
        """``(row, unit)`` of those of these rows that are eligible now.

        Missing rows are negative only after this read of the rows themselves;
        absence from a poll or a page of units is never such a proof.
        """
        if not row_ids or len(row_ids) > BATCH_SIZE:
            raise ValueError("Pending row proofs require 1–1000 identities.")
        self._begin()
        self._snapshot_ns = None
        with self._typed_errors():
            return [(row.row_id, row.unit_id) for row in self._rows_among(row_ids)]

    # -- units ----------------------------------------------------------------------------

    @staticmethod
    def _units(rows: Iterable[Fact]) -> Iterable[Unit]:
        fold = UnitFold()
        for row in rows:
            fold.add(row)
        return fold.units()

    def _closed_sample(self) -> list[tuple[str, Any, list[tuple[int, str, int]]]]:
        own_unit = self._reader.unit == self._reader.row_kind
        for keep_all in (False, True):
            sample = ClosedSample(self._selection, keep_all=keep_all)
            rows = self._population()
            if own_unit:
                # Every row is its own unit: nothing to hold but the sample.
                for row in rows:
                    if row.unit_id:
                        sample.add(Unit(row.unit_id, row.rule_index, row.groups))
            else:
                for unit in self._units(rows):
                    sample.add(unit)
            try:
                return list(sample.strata())
            except TooFewKept:
                self._facts_read = 0
        raise AssertionError("a sample of every unit has enough of them")

    # -- rows -----------------------------------------------------------------------------

    def _population(self) -> Iterator[Fact]:
        """Every eligible row of the window, once."""
        if self.row_type == "sessions":
            yield from self._all_sessions()
            return
        several = self._ids_with_several_spans()
        together: list[Fact] = []
        for fact in self._facts(self._in_parts(self._eligible_spans())):
            if fact.row_id not in several:
                yield fact
            elif self.row_type == "spans":
                together.append(fact)
        if self.row_type == "spans":
            yield from rows_of(together)
        else:
            yield from self._rows_among(several)

    def _ids_with_several_spans(self) -> set[str]:
        """The rows of the window with more than one span: a span id in two
        traces, a trace with several roots."""
        column, extra, earlier = "span_id", "", 0
        if self.row_type == "traces":
            column, extra, earlier = "trace_id", f" AND {ROOT_SQL}", _EARLIER_ROOT_NS
        rows = self._in_parts(
            lambda low, high: (
                f"SELECT {column} AS id, count() AS spans FROM spans "  # noqa: S608
                f"WHERE {_SCOPE}{extra} GROUP BY {column} HAVING spans > 1",
                {**self._scope(), "low_ns": low, "high_ns": high},
            ),
            earlier=earlier,
            whole=True,
        )
        return {str(row[0]) for row in rows}

    def _all_sessions(self) -> list[Fact]:
        pages = self._eligible().newest_first(deadline=self._deadline)
        eligible = {row.id for page in pages for row in page}
        facts = self._facts(self._in_parts(self._roots("session_id != ''")))
        return rows_of(fact for fact in facts if fact.row_id in eligible)

    def _rows_among(self, row_ids: Iterable[str]) -> list[Fact]:
        """Those of these rows that are eligible."""
        wanted = [str(one) for one in dict.fromkeys(row_ids) if one]
        if not wanted:
            return []
        eligible = self._eligible()
        if self.row_type == "spans":
            builder = eligible.list_builder()
            builder.params.update(self._keys)
            facts = []
            for block in _blocks(wanted):
                builder.limit_to(block)
                facts += list(self._facts(self._rows(*builder.spans_query(self._columns))))
            return rows_of(facts)
        found = [row.id for row in eligible.among(wanted, deadline=self._deadline)]
        column = "trace_id"
        if self.row_type == "sessions":
            column, kept = "session_id", set(found)
            _, aliases = self._spans_reader().resolve_ids(SESSION_REMAP, found)
            found = sorted(aliases)
        roots = self._roots(f"{column} IN {{ids:Array(String)}}")
        rows = []
        low, high = map(to_ns, self._window)
        for block in _blocks(found):
            sql, params = roots(low, high)
            rows += list(self._facts(self._rows(sql, {**params, "ids": block})))
        if self.row_type == "sessions":
            rows = [row for row in rows if row.row_id in kept]
        return rows_of(rows)

    def _rows_of_units(self, unit_ids: Sequence[str]) -> list[Fact]:
        """Every eligible row of the window of these units."""
        asked = set(unit_ids)
        by_kind: dict[str, list[str]] = {}
        for unit_id in asked:
            kind, separator, value = unit_id.partition(":")
            if not separator or not value:
                raise ValueError("Sampling unit escaped the policy namespace.")
            by_kind.setdefault(kind, []).append(value)
        if by_kind.keys() - {self._reader.unit, self._reader.row_kind}:
            raise ValueError("Sampling unit escaped the policy namespace.")
        rows: dict[str, Fact] = {}
        for kind, values in by_kind.items():
            if kind == self._reader.row_kind:
                found = self._rows_among(values)
            else:
                found = self._rows_naming(kind, values)
            rows.update({row.row_id: row for row in found})
        return [row for row in rows.values() if row.unit_id in asked]

    def _rows_naming(self, kind: str, values: list[str]) -> list[Fact]:
        test, params = self._unit_test(kind, values)
        if self.row_type == "spans":
            read = self._eligible_spans(test, **params)
            return rows_of(self._facts(self._in_parts(read)))
        # The unit of a trace or session is that of its first root. Any root can
        # name the unit; the whole row then says whether it is its unit.
        column = "trace_id" if self.row_type == "traces" else "session_id"
        named = " AND ".join(part for part in (f"{column} != ''", test) if part)
        owners = self._in_parts(
            lambda low, high: (
                f"SELECT {column} AS id, count() AS spans FROM spans "  # noqa: S608
                f"WHERE {_SCOPE} AND {ROOT_SQL} AND {named} GROUP BY {column}",
                {**self._scope(), **params, "low_ns": low, "high_ns": high},
            )
        )
        return self._rows_among(str(row[0]) for row in owners)

    def _unit_test(self, kind: str, values: list[str]) -> tuple[str, dict[str, Any]]:
        """A test every span that names one of these units meets. Others may meet
        it too. Empty when only the span's documents can tell."""
        if kind == "trace":
            return "trace_id IN {units:Array(String)}", {"units": values}
        if kind in ("session", "user"):
            table = SESSION_REMAP if kind == "session" else USER_REMAP
            column = "session_id" if kind == "session" else "end_user_id"
            _, aliases = self._spans_reader().resolve_ids(table, values)
            return f"{column} IN {{units:Array(String)}}", {"units": sorted(aliases)}
        item = self.policy["unit_attribute"]
        key = item["key"]
        numbers = [
            number
            for text in values
            if (number := parsed_number(text)) is not None
            and number_text(number) == text
        ]
        digits_only = any(
            text.lstrip("-").isdigit() and abs(int(text)) >= _EXACT_INT for text in values
        )
        if (
            item.get("source", "span") != "span"
            or digits_only
            or key in COLUMNS_AMONG_ATTRIBUTES
            or _is_overflow_key(key)
        ):
            return "", {}
        named = "attributes[{unit_key:String}]"
        tests = [f"{named} IN {{units:Array(String)}}"]
        params: dict[str, Any] = {"unit_key": key, "units": values}
        if numbers:
            tests.append(f"{named} IN {{unit_numbers:Array(Float64)}}")
            params["unit_numbers"] = numbers
        for text in {"true", "false"} & set(values):
            tests.append(f"{named} = {text}")
        return f"({' OR '.join(tests)})", params

    # -- what changed -------------------------------------------------------------------------

    def _changed_rows(self, floor: datetime) -> frozenset[str] | None:
        """The rows with a span that arrived since ``floor``. None when a changed
        score may have changed any row of a task that filters by scores."""
        if self._changed is None or self._changed[0] != floor:
            changed = None if self._scores_changed(floor) else self._changed_owners(floor)
            self._changed = floor, changed
        return self._changed[1]

    def _changed_owners(self, floor: datetime) -> frozenset[str]:
        params = {"project_id": self.project_id, "floor_ns": to_ns(floor)}

        def owners(column: str, where: str, **more: Any) -> set[str]:
            sql = (
                f"SELECT {column} AS id, count() AS spans FROM spans "  # noqa: S608
                f"WHERE project_id = {{project_id:String}} AND {LIVE_SQL} AND {where} "
                f"GROUP BY {column}"
            )
            return {str(row[0]) for row in self._rows(sql, {**params, **more}) if row[0]}

        if self.row_type == "spans":
            return frozenset(owners("span_id", _ARRIVED_SINCE))
        traces = owners("trace_id", _ARRIVED_SINCE)
        if self.row_type == "traces":
            return frozenset(traces)
        # A child can change its session though only the root names it.
        sessions = owners("session_id", _ARRIVED_SINCE)
        for block in _blocks(sorted(traces)):
            sessions |= owners(
                "session_id",
                f"{ROOT_SQL} AND trace_id IN {{ids:Array(String)}}",
                ids=block,
            )
        merged = self._merged(SESSION_REMAP, sessions)
        return frozenset(merged[one] for one in sessions)

    def _scores_changed(self, floor: datetime) -> bool:
        """Whether a score of the project changed since ``floor`` and the task's
        filters read scores. The rows it is of are then read again, all of them:
        reading a row again changes nothing when it still matches."""
        from tracer.selectors.eval_tasks.continuous_candidates import (
            SCORE_TABLE,
            _arrival_window_bounds,
            _cdc_arrival_window_sql,
            _trigger_domains,
        )
        from tracer.selectors.eval_tasks.row_resolver import _task_ui_filters

        filters = _task_ui_filters(self.task.filters, row_type=self.row_type)
        _, scored = _trigger_domains(filters)
        if not scored:
            return False
        window = _cdc_arrival_window_sql("_peerdb_synced_at", "updated_at")
        rows = self._rows(
            f"SELECT id FROM {SCORE_TABLE} "  # noqa: S608 - fixed SQL; values are bound
            f"WHERE tracer_project_id = %(project_id)s AND {window} LIMIT 1",
            {
                "project_id": self.project_id,
                **_arrival_window_bounds(floor, self.snapshot),
            },
        )
        return bool(rows)

    # -- spans to facts ------------------------------------------------------------------------

    @property
    def _columns(self) -> list[str]:
        """What is read of a span. The keys are in ``_keys``: a name is data and
        never part of a statement."""
        columns = [*_SPAN, _VERSION, _INGESTED]
        columns += [f"attributes[{{key_{n}:String}}]" for n in range(len(self._keys))]
        if self._reader.named("span"):
            columns.append("attributes['attributes_extra']")
        for source in ("resource", "metadata"):
            if self._reader.named(source):
                name = "resource_attrs" if source == "resource" else source
                columns.append(f"attributes['{name}']")
        return columns

    @property
    def _keys(self) -> dict[str, str]:
        return {f"key_{n}": key for n, key in enumerate(self._reader.named("span"))}

    def _facts(self, rows: Iterable[Sequence[Any]]) -> Iterator[Fact]:
        keys = list(self._keys.values())
        first_key = len(_SPAN) + 2
        documents = first_key + len(keys)
        for block in _blocks(rows):
            self._facts_read += len(block)
            if self._facts_read > self._facts_limit:
                raise ceiling_exceeded(proof=self._proof)
            sessions = self._merged(SESSION_REMAP, {str(row[3] or "") for row in block})
            users = self._merged(USER_REMAP, {str(row[4] or "") for row in block})
            for row in block:
                arrived = max(int(row[5] or 0), int(row[6] or 0))
                if self._snapshot_ns is not None and arrived >= self._snapshot_ns:
                    continue
                rest = list(row[documents:])
                extra = rest.pop(0) if keys else None
                resource = rest.pop(0) if self._reader.named("resource") else None
                metadata = rest.pop(0) if self._reader.named("metadata") else None
                stored = {
                    key: value
                    for key, value in zip(keys, row[first_key:documents], strict=True)
                    if _was_sent(key, value)
                }
                attributes = Attributes(stored, extra, resource, metadata)
                trace_id, span_id = str(row[0]), str(row[1])
                session_id = sessions[str(row[3] or "")]
                row_id = {
                    "spans": span_id,
                    "traces": trace_id,
                    "sessions": session_id,
                }[self.row_type]
                yield Fact(
                    row_id,
                    self._reader.unit_id(
                        row_id,
                        span_id=span_id,
                        trace_id=trace_id,
                        session_id=session_id,
                        user_id=users[str(row[4] or "")],
                        attributes=attributes,
                    ),
                    self._reader.rule_index(attributes),
                    self._reader.groups(attributes),
                    int(row[2]),
                    span_id,
                )

    def _merged(self, table: str, ids: set[str]) -> dict[str, str]:
        """``{id: the id it stands for}``. A merged session or user has several."""
        known = self._survivors.get(table, {})
        if table not in self._survivors:
            any_merged = self._rows(f"SELECT old_id FROM {table} LIMIT 1", {})  # noqa: S608
            known = self._survivors[table] = {} if any_merged else None
        if known is None:
            return {one: one for one in ids}
        if unknown := {one for one in ids if one and one not in known}:
            groups = self._spans_reader().remap_groups(table, unknown)
            known.update({one: groups.get(one, one) for one in unknown})
        return {one: known.get(one, one) for one in ids}

    # -- statements ----------------------------------------------------------------------------

    def _begin(self) -> None:
        self._deadline = ReadDeadline.start(self._read_ms)
        self._facts_read = 0

    def _spans_reader(self) -> TrajectDbSpanReader:
        return TrajectDbSpanReader(self._service.client, deadline=self._deadline)

    def _eligible(self) -> EligibleRows:
        from tracer.selectors.eval_tasks.row_resolver import (
            _task_ui_filters,
            eligible_rows_for_filters,
        )

        start, end = self._window
        filters = _task_ui_filters(
            self.task.filters, row_type=self.row_type, bounded_trace_root=True
        )
        filters.append(
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [start.isoformat(), end.isoformat()],
                },
            }
        )
        return eligible_rows_for_filters(
            self.project_id, self.row_type, filters, service=self._service
        )

    def _eligible_spans(self, test: str = "", **params: Any) -> Statements:
        """The spans of the eligible rows; ``test`` is one more of the span."""
        builder = self._eligible().list_builder()
        builder.row_test = test
        builder.params.update(self._keys, **params)
        columns = self._columns
        return lambda low, high: builder.spans_query(columns, start_ns=low, end_ns=high)

    def _scope(self) -> dict[str, Any]:
        return {"project_id": self.project_id}

    def _roots(self, where: str) -> Statements:
        """The root spans that meet ``where``."""
        sql = f"SELECT {', '.join(self._columns)} FROM spans WHERE {_SCOPE} AND {ROOT_SQL} AND {where}"  # noqa: S608
        params = {**self._scope(), **self._keys}
        return lambda low, high: (sql, {**params, "low_ns": low, "high_ns": high})

    def _in_parts(
        self, statement: Statements, *, earlier: int = 0, whole: bool = False
    ) -> Iterator[Sequence[Any]]:
        """The rows of the window. It is read in shorter parts when it is too much
        for one statement; ``whole`` says that the parts cannot be added up."""
        from tracer.selectors.eval_tasks.eligible_rows import read_in_parts

        low, end = to_ns(self._window[0]) - earlier, to_ns(self._window[1])
        if whole:
            yield from self._rows(*statement(low, end))
            return
        for rows in read_in_parts(self._rows, statement, low, end):
            yield from rows

    def _rows(self, sql: str, params: dict[str, Any]) -> list[Sequence[Any]]:
        return self._service.execute(
            sql,
            params,
            deadline=self._deadline,
            timeout_ms=_STATEMENT_MS,
            max_response_bytes=_PART_BYTES,
        ).rows

    @contextmanager
    def _typed_errors(self) -> Iterator[None]:
        """A read that ran out of time is retried later, one of too much is not."""
        try:
            yield
        except Exception as exc:
            if getattr(exc, "error_class", None) == "payload_too_large":
                raise ceiling_exceeded(proof=self._proof) from exc
            if (typed := read_pressure(exc)) is not None:
                raise typed from exc
            raise


Statements = Callable[[int, int], tuple[str, dict[str, Any]]]
_SCOPE = (
    f"project_id = {{project_id:String}} AND {LIVE_SQL} "
    "AND start_ns >= {low_ns:Int64} AND start_ns < {high_ns:Int64}"
)
_ARRIVED_SINCE = f"({_VERSION} >= {{floor_ns:Int64}} OR {_INGESTED} >= {{floor_ns:Int64}})"


def _was_sent(key: str, value: Any) -> bool:
    if value is None:
        return False
    if key in _SENT_COLUMNS:
        return bool(value != _SENT_COLUMNS[key])
    return key not in COLUMNS_AMONG_ATTRIBUTES


def sampling_clock() -> datetime:
    """The database's clock, not the API host's."""
    rows = (
        TrajectDbQueryService()
        .execute("SELECT toUnixTimestamp64Nano(now64(6, 'UTC')) AS now", {})
        .rows
    )
    now = from_ns(rows[0][0]) if rows else None
    if now is None:
        raise RuntimeError("Could not resolve the sampling arrival watermark.")
    return now
