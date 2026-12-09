"""Cost run of the trace evidence read, on the test ClickHouse.

A temporary measurement: the change that sets the evidence bounds in
``simulation_recordings`` from its numbers removes it.

It seeds synthetic spans into the real v2 ``spans`` table, built from
``002_spans_v2.sql`` and then ``013_attributes_extra_as_string.sql``, plus
``019_id_remap.sql``, which the session statements read. Merges are
stopped, so every superseded and deleted version stays a physical row. Each
scenario runs the real evidence read (``read_trace_evidence`` over trace
keys, or over a session page scope) through ``evidence_execute``, so each
statement reaches the server with the settings the read sends, under a
query id of its own.

Nothing here asserts a measured number. A test asserts only that its own
setup worked: the rows it seeded, and a query log row for every statement
it sent. The numbers go to the JUnit report as ``record_property`` entries
named ``cost::<scenario>::<metric>``: rows and bytes read, duration, peak
memory, result rows and bytes and marks selected, from
``system.query_log``; the distinct evidence tuples of each trace, from the
statements' results. No row content, id, URL or setting value is recorded.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from clickhouse_driver.errors import ServerException
from django.conf import settings as django_settings

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services import simulation_recordings
from tracer.services.clickhouse.client import ClickHouseClient
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.clickhouse.v2.query_builders.session_trace_evidence import (
    MAX_PAGE_SESSIONS,
    session_trace_evidence_query,
)
from tracer.services.simulation_recordings import (
    SIMULATOR_CALL_EXECUTION_KEYS,
    STRICT_CAP_OVERRUN,
    STRICT_NO_ROWS,
    STRICT_OVER_BOUND,
    STRICT_OVERFLOW,
    STRICT_PAGE_BUDGET,
    TraceEvidence,
    TraceEvidenceUnavailable,
    TraceKey,
    _key_params,
    evidence_statement,
    evidence_statement_settings,
    is_cap_overrun,
    read_trace_evidence,
    trace_evidence_key,
)
from tracer.tests._base_list_parity import filters

pytestmark = pytest.mark.integration

SCHEMA = Path(__file__).parents[1] / "services" / "clickhouse" / "v2" / "schema"
SCHEMA_FILES = (
    "002_spans_v2.sql",
    "013_attributes_extra_as_string.sql",
    "019_id_remap.sql",
)

# The widest time scope measured. The session list names no limit of its
# own; the table deletes a row 90 days after its start.
WINDOW_DAYS: int = 90
WINDOW_END: datetime = datetime(2026, 12, 8, tzinfo=UTC)
WINDOW_START: datetime = WINDOW_END - timedelta(days=WINDOW_DAYS)
# Where the rows of the clustered scenarios start: one hour of the window.
CLUSTER_START: datetime = WINDOW_END - timedelta(hours=12)
# The rows of one granule of ``spans`` (its ``index_granularity``).
GRANULE_ROWS: int = 8192
# The spread session page: hours between two of its traces, and the rows of
# one trace of the other traffic in each of those hours.
SPREAD_HOUR_STEP: int = 10
BACKGROUND_TRACE_ROWS: int = 16
# A read of more statements than this is recorded per kind only.
PER_STATEMENT_LIMIT: int = 24
# The number of a trace's last span (``span-9999999``).
LAST_SPAN: int = 9_999_999
# The one-session probes measured at their read cap.
SESSIONS_WITHIN_CAP: int = 8
SESSIONS_OVER_CAP: int = 8
TRACES_PER_SESSION_OVER_CAP: int = 10
# The statement rows of the session key path run: below every cell's rows.
KEY_PATH_BATCH_ROWS: int = 1000
# A per-query memory limit the evidence statement over a large trace exceeds.
TRIP_MEMORY_BYTES: int = 1024 * 1024
QUERY_MEMORY_PHRASE = "Memory limit (for query) exceeded"
# Fixed wordings ClickHouse versions use for a memory limit; each is recorded as
# found or not, never the message.
Q2_CANDIDATE_PHRASES = {
    "for_query": "(for query)",
    "query_memory_limit": "Query memory limit exceeded",
    "query_memory_limit_lower": "query memory limit exceeded",
    "memory_limit_total": "(total)",
    "total_memory_limit": "total memory limit exceeded",
    "max_memory_usage": "max_memory_usage",
    "memory_limit_exceeded_code": "MEMORY_LIMIT_EXCEEDED",
    "memory_limit_word": "Memory limit",
    "memory_limit_word_lower": "memory limit",
    "overcommit": "OvercommitTracker",
    "for_user": "(for user)",
    "would_use": "would use",
}
LINK_KEY = SIMULATOR_CALL_EXECUTION_KEYS[0]
STRICT_REASONS = (
    STRICT_OVER_BOUND,
    STRICT_PAGE_BUDGET,
    STRICT_CAP_OVERRUN,
    STRICT_OVERFLOW,
    STRICT_NO_ROWS,
)
# The statements that return each trace's evidence tuples.
EVIDENCE_KINDS = frozenset({"evidence", "session_cells"})

# What an ordinary traceAI span carries. Its ``metadata`` attribute mentions
# the words simulation and simulator without a link, so the read decodes it
# on every row and finds nothing in it.
ORDINARY_STRINGS: dict[str, str] = {
    "gen_ai.request.model": "model-a",
    "input.value": "What is the weather like this week?",
    "output.value": "Mild, with rain on Thursday.",
    "metadata": json.dumps(
        {"user_id": "u-1", "source": "simulation", "simulator": {"name": "run-1"}}
    ),
}
# The same span with no attribute text the read decodes.
PLAIN_STRINGS: dict[str, str] = {
    **ORDINARY_STRINGS,
    "metadata": json.dumps({"user_id": "u-1", "tier": "gold"}),
}
ORDINARY_METADATA = json.dumps({"user_id": "u-1", "tier": "gold"})
ORDINARY_RESOURCE = json.dumps({"service.name": "svc-a"})
# 64 bytes of text that hold no token the read looks for.
FILLER = "abcdefghijklmnopqrstuvwxyz ABCDEFGHIJKLMNOPQRSTUVWXYZ 0123456789"


@dataclass(frozen=True)
class _Extra:
    """An ``attributes_extra`` text: ``head``, then ``filler`` ``repeat``
    times, then the row's number where ``vary`` (so each row's text is its
    own), then ``tail``."""

    head: str
    tail: str
    filler: str = ""
    repeat: int = 0
    vary: bool = False


ORDINARY_EXTRA = _Extra(
    head=(
        '{"eval_attributes": {"score": 1, "label": "grounded"}, '
        '"llm.input_messages": [{"role": "user", "content": "'
    ),
    tail='"}]}',
    filler="A question about the weather and the week ahead. ",
    repeat=8,
)
# The text arm: LLM-payload-sized ``attributes_extra`` values.
EXTRA_VARIANTS: dict[str, _Extra] = {
    # Valid JSON holding no token: never decoded.
    "plain": _Extra(
        head='{"llm.input_messages": [{"role": "user", "content": "',
        tail='"}]}',
    ),
    # Valid JSON naming a link spelling in a value: decoded, names nothing.
    "token": _Extra(
        head=(
            '{"note": "call_execution_id", '
            '"llm.input_messages": [{"role": "user", "content": "'
        ),
        tail='"}]}',
    ),
    # Text the store cannot read as JSON that holds a token, its own on every
    # row: each row projects its whole text.
    "fallback": _Extra(
        head='{"note": "call_execution_id", "score": NaN, "content": "',
        tail='"}',
        vary=True,
    ),
}
# Payload bytes of the text arm, each with the rows that make about 64 MiB.
EXTRA_SIZES = ((16 * 1024, 4096), (64 * 1024, 1024))


def _clock(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _extra_text(extra: _Extra) -> str:
    return extra.head + extra.filler * extra.repeat + extra.tail


@dataclass(frozen=True)
class _Rows:
    """One bulk insert of synthetic spans of ``project``: ``count`` rows,
    ``rows_per_trace`` to a trace (ids ``<prefix>-<n>`` from 0, the first
    span of each its root), ``traces_per_session`` traces to a session (ids
    ``session_base`` and the session's number in 12 digits; no session
    without a base), ``traces_per_hour`` traces to an hour, ``hour_step``
    hours apart from ``start``. Every ``deleted_every``-th row is a deleted
    version; none where it is 0."""

    project: str
    prefix: str
    count: int
    rows_per_trace: int
    start: datetime = CLUSTER_START
    traces_per_session: int = 1
    session_base: str = ""
    traces_per_hour: int = 1
    hour_step: int = 0
    id_offset: int = 0
    strings: Mapping[str, str] = field(default_factory=lambda: dict(ORDINARY_STRINGS))
    extra: _Extra = ORDINARY_EXTRA
    version: int = 1
    deleted_every: int = 0

    def params(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "prefix": self.prefix,
            "count": self.count,
            "rows_per_trace": self.rows_per_trace,
            "start": _clock(self.start),
            "traces_per_session": self.traces_per_session,
            "session_base": self.session_base,
            "traces_per_hour": self.traces_per_hour,
            "hour_step": self.hour_step,
            "id_offset": self.id_offset,
            "s_keys": list(self.strings),
            "s_values": list(self.strings.values()),
            "extra_head": self.extra.head,
            "filler": self.extra.filler,
            "filler_repeat": self.extra.repeat,
            "vary": int(self.extra.vary),
            "extra_tail": self.extra.tail,
            "metadata": ORDINARY_METADATA,
            "resource": ORDINARY_RESOURCE,
            "deleted_every": self.deleted_every or self.count + 1,
            "version": self.version,
        }


SEED = """
INSERT INTO spans (
    project_id, observation_type, start_time, trace_id, id, parent_span_id,
    trace_session_id, name, attrs_string, attrs_number, attributes_extra,
    metadata, resource_attrs, is_deleted, _version
)
SELECT
    toUUID(%(project)s),
    'span',
    addMicroseconds(
        addHours(
            toDateTime64(%(start)s, 6, 'UTC'),
            intDiv(seed_trace, %(traces_per_hour)s) * %(hour_step)s
        ),
        seed_row
    ),
    concat(%(prefix)s, '-', toString(seed_trace)),
    concat('span-', leftPad(toString(seed_row + %(id_offset)s), 7, '0')),
    if(seed_row + %(id_offset)s = 0, '', 'span-0000000'),
    toUUIDOrNull(concat(
        %(session_base)s,
        leftPad(toString(intDiv(seed_trace, %(traces_per_session)s)), 12, '0')
    )),
    'span',
    mapFromArrays(
        CAST(%(s_keys)s, 'Array(String)'), CAST(%(s_values)s, 'Array(String)')
    ),
    map(
        'llm.token_count.prompt', toFloat64(12),
        'llm.token_count.completion', toFloat64(34)
    ),
    concat(
        %(extra_head)s,
        repeat(%(filler)s, %(filler_repeat)s),
        if(%(vary)s = 1, toString(number), ''),
        %(extra_tail)s
    ),
    CAST(%(metadata)s, 'JSON'),
    CAST(%(resource)s, 'JSON'),
    if(modulo(number, %(deleted_every)s) = %(deleted_every)s - 1, 1, 0),
    %(version)s
FROM (
    SELECT
        number,
        intDiv(number, %(rows_per_trace)s) AS seed_trace,
        modulo(number, %(rows_per_trace)s) AS seed_row
    FROM numbers(%(count)s)
)
"""

# One insert, so each page trace shares its part and granules with the other
# traffic of its hour: per hour, the page trace's rows, then a granule's
# worth of rows of traces of another session.
SEED_SPREAD = """
INSERT INTO spans (
    project_id, observation_type, start_time, trace_id, id, parent_span_id,
    trace_session_id, name, attrs_string, attrs_number, attributes_extra,
    metadata, resource_attrs, _version
)
SELECT
    toUUID(%(project)s),
    'span',
    addMicroseconds(
        addHours(toDateTime64(%(start)s, 6, 'UTC'), seed_hour * %(hour_step)s),
        seed_row
    ),
    if(
        seed_page,
        concat(%(prefix)s, '-', toString(seed_hour)),
        concat(
            %(background)s, '-', toString(seed_hour), '-',
            toString(intDiv(seed_background, %(background_trace_rows)s))
        )
    ),
    concat('span-', leftPad(toString(seed_row), 7, '0')),
    if(seed_row = 0, '', 'span-0000000'),
    toUUID(concat(
        if(seed_page, %(session_base)s, %(background_base)s),
        leftPad(toString(seed_hour), 12, '0')
    )),
    'span',
    mapFromArrays(
        CAST(%(s_keys)s, 'Array(String)'), CAST(%(s_values)s, 'Array(String)')
    ),
    map(
        'llm.token_count.prompt', toFloat64(12),
        'llm.token_count.completion', toFloat64(34)
    ),
    %(extra)s,
    CAST(%(metadata)s, 'JSON'),
    CAST(%(resource)s, 'JSON'),
    1
FROM (
    SELECT
        intDiv(number, %(hour_rows)s) AS seed_hour,
        modulo(number, %(hour_rows)s) AS seed_slot,
        seed_slot < %(page_rows)s AS seed_page,
        toUInt64(if(seed_page, 0, seed_slot - %(page_rows)s)) AS seed_background,
        if(
            seed_page,
            seed_slot,
            toUInt64(modulo(seed_background, %(background_trace_rows)s))
        ) AS seed_row
    FROM numbers(%(count)s)
)
"""

LOG_METRICS = (
    "read_rows",
    "read_bytes",
    "duration_ms",
    "peak_memory",
    "result_rows",
    "result_bytes",
    "marks",
    "exception_code",
)
QUERY_LOG = (
    "SELECT query_id, read_rows, read_bytes, query_duration_ms, memory_usage, "
    "result_rows, result_bytes, ProfileEvents['SelectedMarks'], exception_code "
    "FROM system.query_log "
    "WHERE query_id IN %(ids)s AND type != 'QueryStart' "
    "ORDER BY event_time_microseconds"
)


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _statement_kind(query: str) -> str:
    """Which statement of the evidence read ``query`` is."""
    if "AS ev_cell_traces" in query:
        return "session_probe"
    if "ev_counts.ev_rows AS ev_rows" in query:
        return "session_keys"
    if "ev_named.ev_cell_sessions AS ev_sessions" in query:
        return "session_cells"
    if "groupUniqArrayIf" in query:
        return "evidence"
    if "AS ev_rows" in query:
        return "probe"
    if "getSetting(" in query:
        return "setting"
    return "other"


@dataclass
class _Sent:
    """One statement as the driver sent it, and the sizes of its result."""

    kind: str
    query_id: str
    client_ms: float = 0.0
    returned_rows: int = 0
    projections_max: int = 0
    projections_sum: int = 0
    evidence_rows: int = 0

    def numbers(self) -> dict[str, float]:
        numbers: dict[str, float] = {
            "client_ms": self.client_ms,
            "returned_rows": self.returned_rows,
        }
        if self.kind in EVIDENCE_KINDS:
            numbers["projections_max"] = self.projections_max
            numbers["projections_sum"] = self.projections_sum
            numbers["evidence_rows"] = self.evidence_rows
        return numbers


def _count_evidence(sent: _Sent, rows: Sequence[Any], columns: Sequence[Any]) -> None:
    """Count, from a statement's result, its rows and each trace's distinct
    evidence tuples. Nothing of the rows is kept."""
    names = [column[0] for column in columns]
    sent.returned_rows = len(rows)
    if "evidence" in names:
        index = names.index("evidence")
        sizes = [len(row[index]) for row in rows]
        sent.projections_max = max(sizes, default=0)
        sent.projections_sum = sum(sizes)
    if "evidence_rows" in names:
        index = names.index("evidence_rows")
        sent.evidence_rows = sum(int(row[index]) for row in rows)


class _TaggedDriver:
    """The test ClickHouse's native client as the trace store client's
    driver. Each statement reaches the server as the client sends it, its
    settings included, under a query id of its own; the driver keeps the
    id, the statement's kind and the sizes of its result."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.sent: list[_Sent] = []

    def execute(
        self,
        query: str,
        params: Any = None,
        *,
        with_column_types: bool = False,
        settings: Mapping[str, Any] | None = None,
    ) -> Any:
        kind = _statement_kind(query)
        if kind == "session_probe" and not any(
            item.kind in ("page_probe", "session_probe") for item in self.sent
        ):
            # The first probe of a session read is the page probe.
            kind = "page_probe"
        sent = _Sent(kind=kind, query_id=str(uuid.uuid4()))
        self.sent.append(sent)
        started = time.perf_counter()
        try:
            result = self._client.execute(
                query,
                params,
                with_column_types=with_column_types,
                settings=settings,
                query_id=sent.query_id,
            )
        finally:
            sent.client_ms = _ms(started)
        if with_column_types:
            rows, columns = result
            _count_evidence(sent, rows, columns)
        return result

    def disconnect(self) -> None:
        """Kept open: the module's fixture owns the connection, and the
        trace store client calls this when its pool is full."""


def _error_code(exc: BaseException) -> int | None:
    """The server error code a failure was raised from, where it has one."""
    current: BaseException | None = exc
    for _ in range(8):
        if current is None:
            return None
        code = getattr(current, "code", None)
        if isinstance(code, int) and not isinstance(code, bool):
            return code
        current = current.__cause__ or current.__context__
    return None


class _Measurement:
    """One test's measurements: the test ClickHouse, the driver every
    evidence statement reaches it through, and the report the numbers go
    to."""

    def __init__(
        self,
        client: Any,
        driver: _TaggedDriver,
        record: Callable[[str, object], None],
    ) -> None:
        self.client = client
        self.driver = driver
        self._record = record
        self.unlogged = 0

    def record(self, name: str, value: float) -> None:
        """Record one number as ``cost::<name>``."""
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, int | float):
            raise TypeError("a cost property holds a number")
        self._record(f"cost::{name}", value)

    def record_sizes(self, scenario: str, **sizes: int) -> None:
        for name, value in sizes.items():
            self.record(f"{scenario}::{name}", value)

    def seed(self, rows: _Rows) -> None:
        self.client.execute(SEED, rows.params())

    def seed_spread(
        self,
        *,
        project: str,
        prefix: str,
        session_base: str,
        sessions: int,
        page_rows: int,
    ) -> None:
        """A session page spread over the window among other traffic of its
        project: session ``n`` holds one trace of ``page_rows`` rows,
        ``SPREAD_HOUR_STEP * n`` hours after ``WINDOW_START``, inserted with
        a granule's worth of rows of another session in the same hour."""
        self.client.execute(
            SEED_SPREAD,
            {
                "project": project,
                "start": _clock(WINDOW_START),
                "hour_step": SPREAD_HOUR_STEP,
                "hour_rows": page_rows + GRANULE_ROWS,
                "page_rows": page_rows,
                "background_trace_rows": BACKGROUND_TRACE_ROWS,
                "prefix": prefix,
                "background": uuid.uuid4().hex,
                "session_base": session_base,
                "background_base": _session_base(),
                "s_keys": list(ORDINARY_STRINGS),
                "s_values": list(ORDINARY_STRINGS.values()),
                "extra": _extra_text(ORDINARY_EXTRA),
                "metadata": ORDINARY_METADATA,
                "resource": ORDINARY_RESOURCE,
                "count": sessions * (page_rows + GRANULE_ROWS),
            },
        )

    def physical_rows(self, project: str, prefix: str = "") -> int:
        """The physical rows of ``project`` whose trace id starts with
        ``prefix``: every version, superseded and deleted ones included."""
        rows = self.client.execute(
            "SELECT count() FROM spans WHERE project_id = toUUID(%(project)s) "
            "AND startsWith(trace_id, %(prefix)s)",
            {"project": project, "prefix": prefix},
        )
        return int(rows[0][0])

    def trace_versions(self, project: str, trace: str) -> tuple[int, int, int]:
        """A trace's physical rows, its deleted rows, and its rows of the
        older version."""
        rows = self.client.execute(
            "SELECT count(), countIf(is_deleted = 1), countIf(_version = 1) "
            "FROM spans WHERE project_id = toUUID(%(project)s) "
            "AND trace_id = %(trace)s",
            {"project": project, "trace": trace},
        )
        physical, deleted, older = rows[0]
        return int(physical), int(deleted), int(older)

    def read(self, scenario: str, run: Callable[[], TraceEvidence]) -> None:
        """Run one evidence read; record what it decided and what each of its
        statements cost. A read that reaches no verdict is recorded as
        unavailable, with the server's error code where it has one."""
        self.driver.sent.clear()
        started = time.perf_counter()
        evidence: TraceEvidence | None = None
        try:
            evidence = run()
        except TraceEvidenceUnavailable as exc:
            self.record(f"{scenario}::unavailable", 1)
            code = _error_code(exc)
            if code is not None:
                self.record(f"{scenario}::error_code", code)
        else:
            self.record(f"{scenario}::unavailable", 0)
        self.record(f"{scenario}::read_ms", _ms(started))
        if evidence is not None:
            self._record_evidence(scenario, evidence)
        self.record_statements(scenario)

    def _record_evidence(self, scenario: str, evidence: TraceEvidence) -> None:
        elements = evidence.elements
        self.record(f"{scenario}::kept_traces", len(elements))
        self.record(
            f"{scenario}::traces_with_evidence",
            sum(1 for found in elements.values() if found),
        )
        self.record(
            f"{scenario}::evidence_tuples_max",
            max((len(found) for found in elements.values()), default=0),
        )
        self.record(f"{scenario}::strict_traces", len(evidence.strict))
        for reason in STRICT_REASONS:
            self.record(
                f"{scenario}::strict_{reason}",
                sum(1 for found in evidence.strict.values() if found == reason),
            )
        self.record(f"{scenario}::sessions_read", len(evidence.session_traces))
        self.record(f"{scenario}::strict_sessions", len(evidence.strict_sessions))

    def record_statements(self, scenario: str) -> None:
        """Record each statement sent since the driver was last cleared, from
        ``system.query_log`` by its query id and from its result: each one
        where the read sent few, and per kind their count, sums and
        maxima."""
        sent = list(self.driver.sent)
        logged = self._logged([item.query_id for item in sent])
        unlogged = sum(1 for item in sent if item.query_id not in logged)
        self.unlogged += unlogged
        self.record(f"{scenario}::statements", len(sent))
        self.record(f"{scenario}::statements_unlogged", unlogged)
        each = len(sent) <= PER_STATEMENT_LIMIT
        totals: dict[str, dict[str, list[float]]] = {}
        for index, item in enumerate(sent):
            numbers = {**logged.get(item.query_id, {}), **item.numbers()}
            for metric, value in numbers.items():
                totals.setdefault(item.kind, {}).setdefault(metric, []).append(value)
                if each:
                    self.record(f"{scenario}::{index:02d}_{item.kind}::{metric}", value)
        for kind, count in Counter(item.kind for item in sent).items():
            self.record(f"{scenario}::{kind}::count", count)
            for metric, values in totals.get(kind, {}).items():
                if metric == "exception_code":
                    errors = sum(1 for value in values if value)
                    self.record(f"{scenario}::{kind}::errors", errors)
                    self.record(f"{scenario}::{kind}::exception_code_max", max(values))
                    continue
                self.record(f"{scenario}::{kind}::{metric}_sum", sum(values))
                self.record(f"{scenario}::{kind}::{metric}_max", max(values))

    def _logged(self, query_ids: Sequence[str]) -> dict[str, dict[str, float]]:
        if not query_ids:
            return {}
        self.client.execute("SYSTEM FLUSH LOGS")
        rows = self.client.execute(QUERY_LOG, {"ids": tuple(query_ids)})
        logged: dict[str, dict[str, float]] = {}
        for query_id, *values in rows:
            logged[str(query_id)] = {
                metric: int(value)
                for metric, value in zip(LOG_METRICS, values, strict=True)
            }
        return logged


def _wall_ms() -> int:
    """The deadline of a read measured in full: long enough that a slow
    statement is measured rather than stopped, within the client's
    ceiling."""
    ceiling = int(django_settings.CLICKHOUSE_REVIEWED_READ_TIMEOUT_CEILING_MS)
    return min(120_000, ceiling)


def _key_read(
    keys: Sequence[TraceKey], wall_ms: int | None = None
) -> Callable[[], TraceEvidence]:
    """The evidence read of a page of trace keys, under ``wall_ms`` (else
    ``_wall_ms``)."""

    def read() -> TraceEvidence:
        return read_trace_evidence(
            list(keys),
            execute=simulation_recordings.evidence_execute,
            deadline=ReadDeadline.start(wall_ms or _wall_ms()),
        )

    return read


def _session_read(project: str, sessions: Sequence[str]) -> Callable[[], TraceEvidence]:
    """The evidence read of a session list page of ``sessions`` of
    ``project``, in page order, over the widest time scope."""

    def read() -> TraceEvidence:
        scope = session_trace_evidence_query(
            project_id=project,
            project_ids=None,
            filters=filters(WINDOW_START, WINDOW_END),
            candidates=[(project, session) for session in sessions],
        )
        return read_trace_evidence(
            scope,
            execute=simulation_recordings.evidence_execute,
            deadline=ReadDeadline.start(_wall_ms()),
        )

    return read


def _session_base() -> str:
    """The first 24 characters of a session id; the session's number in 12
    digits completes it."""
    return str(uuid.uuid4())[:24]


def _session_ids(base: str, count: int) -> list[str]:
    return [str(uuid.UUID(f"{base}{index:012d}")) for index in range(count)]


def _probe_read_caps(
    patch: pytest.MonkeyPatch, *, page: int | None, session: int | None
) -> None:
    """Set the session probes' read caps (``max_rows_to_read``; 0 is none)
    where given."""
    if page is not None:
        patch.setattr(simulation_recordings, "EVIDENCE_PROBE_READ_ROWS", page)
    if session is not None:
        patch.setattr(
            simulation_recordings, "EVIDENCE_SESSION_PROBE_READ_ROWS", session
        )


def _seed_versioned_trace(
    m: _Measurement,
    project: str,
    *,
    strings: Mapping[str, str],
    link: str | None,
) -> str:
    """One trace of ``EVIDENCE_MAX_ROWS`` physical rows: half of them an
    older version of spans the other half writes again, every 50th row of
    the newer version a deleted one; with ``link``, its last span names
    that call. Returns its id."""
    total = simulation_recordings.EVIDENCE_MAX_ROWS
    prefix = uuid.uuid4().hex
    older = total // 2
    newer = total - older - (1 if link else 0)
    m.seed(
        _Rows(
            project=project,
            prefix=prefix,
            count=older,
            rows_per_trace=total,
            strings=strings,
            version=1,
        )
    )
    m.seed(
        _Rows(
            project=project,
            prefix=prefix,
            count=newer,
            rows_per_trace=total,
            strings=strings,
            version=2,
            deleted_every=50,
        )
    )
    if link:
        m.seed(
            _Rows(
                project=project,
                prefix=prefix,
                count=1,
                rows_per_trace=total,
                strings={**strings, LINK_KEY: link},
                version=2,
                id_offset=LAST_SPAN,
            )
        )
    return f"{prefix}-0"


def _seed_trace_page(
    m: _Measurement, project: str, *, traces: int, total: int
) -> list[TraceKey]:
    """``traces`` traces of one size, ``total`` rows in all, the rest in one
    more trace. Returns their keys."""
    prefix = uuid.uuid4().hex
    rows = max(1, total // traces)
    m.seed(
        _Rows(project=project, prefix=prefix, count=traces * rows, rows_per_trace=rows)
    )
    ids = [f"{prefix}-{index}" for index in range(traces)]
    rest = total - traces * rows
    if rest > 0:
        m.seed(
            _Rows(project=project, prefix=f"{prefix}r", count=rest, rows_per_trace=rest)
        )
        ids.append(f"{prefix}r-0")
    return [trace_evidence_key(project, trace) for trace in ids]


def _seed_session_page(
    m: _Measurement,
    project: str,
    *,
    sessions: int,
    traces: int,
    total: int,
    base: str,
) -> list[str]:
    """``sessions`` sessions of ``traces`` traces of one size each, ``total``
    rows in all, the rest in one more trace of the first session. Returns
    the sessions' ids, in page order."""
    prefix = uuid.uuid4().hex
    rows = max(1, total // (sessions * traces))
    m.seed(
        _Rows(
            project=project,
            prefix=prefix,
            count=sessions * traces * rows,
            rows_per_trace=rows,
            traces_per_session=traces,
            session_base=base,
        )
    )
    rest = total - sessions * traces * rows
    if rest > 0:
        m.seed(
            _Rows(
                project=project,
                prefix=f"{prefix}r",
                count=rest,
                rows_per_trace=rest,
                session_base=base,
            )
        )
    return _session_ids(base, sessions)


@pytest.fixture(scope="module")
def trace_store() -> Iterator[tuple[str, Any]]:
    """An owned test database holding the v2 ``spans`` table, merges
    stopped, and its native client."""
    with (
        _ch_test_owned_database("test_evidence_cost_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        for filename in SCHEMA_FILES:
            for sql in split_statements((SCHEMA / filename).read_text()):
                client.execute(sql)
        client.execute("ALTER TABLE spans REMOVE TTL")
        client.execute("SYSTEM STOP MERGES spans")
        yield database, client


@pytest.fixture
def measured(
    trace_store: tuple[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> _Measurement:
    """The trace store's client as ``evidence_execute`` reaches it, built as
    the application builds it, on the test database through a
    ``_TaggedDriver``. Its own connection settings are never used: every
    statement goes through the driver."""
    database, client = trace_store
    driver = _TaggedDriver(client)
    ceiling = django_settings.CLICKHOUSE_REVIEWED_READ_TIMEOUT_CEILING_MS
    store = ClickHouseClient(
        host="test-clickhouse",
        port=9000,
        user="default",
        password="",
        database=database,
        server_enforced_readonly=False,
        read_timeout_ceiling_ms=ceiling,
    )
    monkeypatch.setattr(store, "_get_client", lambda: driver)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: store,
    )
    return _Measurement(client, driver, record_property)


# --- P1: the settings each statement sends --------------------------------------


def _setting_text(value: Any) -> str:
    """A setting's value as text, a flag as ``1`` or ``0``."""
    if isinstance(value, bool):
        return str(int(value))
    text = str(value)
    return {"true": "1", "false": "0"}.get(text.lower(), text)


def test_each_evidence_setting_is_recorded_as_the_server_takes_it(
    measured: _Measurement,
) -> None:
    """Each setting an evidence statement or a session probe sends, alone on
    a statement that reads its value back. One the server refuses is
    recorded as declined, with its error code; one it holds at another
    value is recorded as not applied. No value is recorded."""
    m = measured
    sent = {
        **evidence_statement_settings(1),
        "max_rows_to_read": simulation_recordings.EVIDENCE_PROBE_READ_ROWS,
    }
    declined = applied = 0
    for name, value in sent.items():
        try:
            rows = simulation_recordings.evidence_execute(
                f"SELECT toString(getSetting('{name}')) AS ev_value",
                {},
                {name: value},
                _wall_ms(),
            )
        except ServerException as exc:
            declined += 1
            m.record(f"declined_setting::{name}", 1)
            m.record(f"declined_setting_code::{name}", int(exc.code))
            continue
        if _setting_text(rows[0]["ev_value"]) == _setting_text(value):
            applied += 1
        else:
            m.record(f"setting_not_applied::{name}", 1)
    m.record("settings::checked", len(sent))
    m.record("settings::declined", declined)
    m.record("settings::applied", applied)


# --- 1: one trace at the per-trace bound -----------------------------------------


def test_cost_of_one_trace_at_the_per_trace_bound(measured: _Measurement) -> None:
    """A trace of ``EVIDENCE_MAX_ROWS`` physical rows, older and deleted
    versions included, of ordinary spans: their metadata mentioning
    simulation, the same with no text the read decodes, and the first with
    a link on its last span. Each is read in full, then under the span
    detail's wall."""
    from model_hub.utils.eval_playground_span_context import TRACE_SPAN_EVIDENCE_WALL_MS

    m = measured
    m.record("walls::trace_span_evidence_wall_ms", int(TRACE_SPAN_EVIDENCE_WALL_MS))
    bound = simulation_recordings.EVIDENCE_MAX_ROWS
    for scenario, strings, link in (
        ("trace_at_max_rows", ORDINARY_STRINGS, None),
        ("trace_at_max_rows_no_token", PLAIN_STRINGS, None),
        ("trace_at_max_rows_link_last", ORDINARY_STRINGS, str(uuid.uuid4())),
    ):
        project = str(uuid.uuid4())
        trace = _seed_versioned_trace(m, project, strings=strings, link=link)
        physical, deleted, older = m.trace_versions(project, trace)
        assert physical == bound, "the trace was not seeded"
        m.record_sizes(
            scenario,
            physical_rows=physical,
            older_version_rows=older,
            deleted_rows=deleted,
        )
        keys = [trace_evidence_key(project, trace)]
        m.read(scenario, _key_read(keys))
        wall = int(TRACE_SPAN_EVIDENCE_WALL_MS)
        m.read(f"{scenario}_under_span_detail_wall", _key_read(keys, wall))
    assert m.unlogged == 0, "a statement has no query log row"


# --- 2: a page at the page budget, against each surface wall ----------------------


def test_cost_of_a_trace_page_at_the_page_budget(measured: _Measurement) -> None:
    """A page of traces totalling ``EVIDENCE_PAGE_ROWS`` rows, as few large
    traces and as many small ones: read in full, then under the wall of
    each surface that reads such a page, each wall recorded beside it."""
    from tracer.views.observation_span import SPAN_LIST_ENRICHMENT_TIMEOUT_MS
    from tracer.views.trace import TRACE_ROW_RECORDING_GATE_WALL_MS
    from tracer.views.trace_session import SESSION_LIST_ENRICHMENT_TIMEOUT_MS

    m = measured
    walls = {
        "span_list": int(SPAN_LIST_ENRICHMENT_TIMEOUT_MS),
        "session_list": int(SESSION_LIST_ENRICHMENT_TIMEOUT_MS),
        "trace_row_gate": int(TRACE_ROW_RECORDING_GATE_WALL_MS),
    }
    for name, wall in walls.items():
        m.record(f"walls::{name}_ms", wall)
    budget = simulation_recordings.EVIDENCE_PAGE_ROWS
    for traces in (50, 500):
        scenario = f"page_{traces}_traces"
        project = str(uuid.uuid4())
        keys = _seed_trace_page(m, project, traces=traces, total=budget)
        physical = m.physical_rows(project)
        assert physical == budget, "the page was not seeded"
        m.record_sizes(scenario, physical_rows=physical, traces=len(keys))
        m.read(scenario, _key_read(keys))
        for name, wall in walls.items():
            m.read(f"{scenario}_under_{name}_wall", _key_read(keys, wall))
    assert m.unlogged == 0, "a statement has no query log row"


# --- 3: sessions through the session scope ----------------------------------------


def test_cost_of_a_five_thousand_trace_session(
    measured: _Measurement, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One session of 5,000 traces, within the page budget: read with the
    probe read caps as they stand, with none, and with none and every cell
    read by key."""
    m = measured
    project = str(uuid.uuid4())
    base = _session_base()
    traces = 5_000
    rows = max(1, simulation_recordings.EVIDENCE_PAGE_ROWS // traces)
    m.seed(
        _Rows(
            project=project,
            prefix=uuid.uuid4().hex,
            count=traces * rows,
            rows_per_trace=rows,
            traces_per_session=traces,
            session_base=base,
        )
    )
    physical = m.physical_rows(project)
    assert physical == traces * rows, "the session was not seeded"
    m.record_sizes(
        "session_5000_traces",
        physical_rows=physical,
        traces=traces,
        sessions=1,
        key_path_batch_rows=KEY_PATH_BATCH_ROWS,
        window_days=WINDOW_DAYS,
    )
    read = _session_read(project, _session_ids(base, 1))
    m.read("session_5000_traces", read)
    with monkeypatch.context() as patch:
        _probe_read_caps(patch, page=0, session=0)
        m.read("session_5000_traces_probe_uncapped", read)
        patch.setattr(simulation_recordings, "EVIDENCE_BATCH_ROWS", KEY_PATH_BATCH_ROWS)
        m.read("session_5000_traces_cells_by_key", read)
    assert m.unlogged == 0, "a statement has no query log row"


def test_cost_of_a_clustered_session_page_at_the_page_budget(
    measured: _Measurement, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full page of sessions totalling ``EVIDENCE_PAGE_ROWS`` rows, all in
    one hour: read with the probe read caps as they stand; with none; and
    with a page probe that overruns its cap, so each session is probed
    alone with no cap and the page's cells are then read."""
    m = measured
    project = str(uuid.uuid4())
    budget = simulation_recordings.EVIDENCE_PAGE_ROWS
    traces = 5
    sessions = _seed_session_page(
        m,
        project,
        sessions=MAX_PAGE_SESSIONS,
        traces=traces,
        total=budget,
        base=_session_base(),
    )
    physical = m.physical_rows(project)
    assert physical == budget, "the page was not seeded"
    m.record_sizes(
        "session_page_clustered",
        physical_rows=physical,
        sessions=len(sessions),
        traces_per_session=traces,
        window_days=WINDOW_DAYS,
    )
    read = _session_read(project, sessions)
    m.read("session_page_clustered", read)
    with monkeypatch.context() as patch:
        _probe_read_caps(patch, page=0, session=0)
        m.read("session_page_clustered_probe_uncapped", read)
    with monkeypatch.context() as patch:
        _probe_read_caps(patch, page=1, session=0)
        m.read("session_page_clustered_page_probe_overrun", read)
    assert m.unlogged == 0, "a statement has no query log row"


# --- 4 and 5: the session probe's read caps ----------------------------------------


def test_cost_of_a_spread_session_page_at_the_widest_time_scope(
    measured: _Measurement, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full page of one-trace sessions totalling ``EVIDENCE_PAGE_ROWS``
    rows, spread over the widest time scope, each trace sharing its
    granules with other traffic of its project: the rows the page probe
    reads with no read cap, then the read with the caps as they stand."""
    m = measured
    project = str(uuid.uuid4())
    budget = simulation_recordings.EVIDENCE_PAGE_ROWS
    sessions = MAX_PAGE_SESSIONS
    page_rows = budget // sessions
    prefix = uuid.uuid4().hex
    base = _session_base()
    m.seed_spread(
        project=project,
        prefix=prefix,
        session_base=base,
        sessions=sessions,
        page_rows=page_rows,
    )
    rest = budget - sessions * page_rows
    if rest > 0:
        m.seed(
            _Rows(
                project=project,
                prefix=f"{prefix}r",
                count=rest,
                rows_per_trace=rest,
                session_base=base,
                start=WINDOW_START,
            )
        )
    page = m.physical_rows(project, prefix)
    background = m.physical_rows(project) - page
    assert page == budget, "the page was not seeded"
    assert background == sessions * GRANULE_ROWS, "the traffic was not seeded"
    m.record_sizes(
        "session_page_spread",
        physical_rows=page,
        background_rows=background,
        sessions=sessions,
        traces=sessions + (1 if rest > 0 else 0),
        hours_between_traces=SPREAD_HOUR_STEP,
        window_days=WINDOW_DAYS,
    )
    read = _session_read(project, _session_ids(base, sessions))
    with monkeypatch.context() as patch:
        _probe_read_caps(patch, page=0, session=0)
        m.read("session_page_spread_probe_uncapped", read)
    m.read("session_page_spread", read)
    assert m.unlogged == 0, "a statement has no query log row"


def test_cost_of_one_session_probes_at_their_read_cap(
    measured: _Measurement, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page whose page probe overruns its read cap, so each session is
    probed alone at ``EVIDENCE_SESSION_PROBE_READ_ROWS`` as it stands:
    one-trace sessions that together fill the page budget, whose probes
    finish and whose cells are then read, and sessions just over that cap,
    whose probes stop at it."""
    m = measured
    project = str(uuid.uuid4())
    cap = simulation_recordings.EVIDENCE_SESSION_PROBE_READ_ROWS
    budget = simulation_recordings.EVIDENCE_PAGE_ROWS
    within = _seed_session_page(
        m,
        project,
        sessions=SESSIONS_WITHIN_CAP,
        traces=1,
        total=budget,
        base=_session_base(),
    )
    over_base = _session_base()
    over_rows = cap // TRACES_PER_SESSION_OVER_CAP + 1
    over_total = SESSIONS_OVER_CAP * TRACES_PER_SESSION_OVER_CAP * over_rows
    m.seed(
        _Rows(
            project=project,
            prefix=uuid.uuid4().hex,
            count=over_total,
            rows_per_trace=over_rows,
            traces_per_session=TRACES_PER_SESSION_OVER_CAP,
            session_base=over_base,
        )
    )
    over = _session_ids(over_base, SESSIONS_OVER_CAP)
    physical = m.physical_rows(project)
    assert physical == budget + over_total, "the page was not seeded"
    m.record_sizes(
        "session_probe_at_read_cap",
        physical_rows=physical,
        sessions_within_cap=len(within),
        rows_within_cap=budget,
        sessions_over_cap=len(over),
        rows_over_cap=over_total,
        window_days=WINDOW_DAYS,
    )
    with monkeypatch.context() as patch:
        _probe_read_caps(patch, page=1, session=None)
        m.read("session_probe_at_read_cap", _session_read(project, [*within, *over]))
    assert m.unlogged == 0, "a statement has no query log row"


# --- 6: the attributes_extra text arm ----------------------------------------------


def test_cost_of_the_attributes_extra_text_arm(measured: _Measurement) -> None:
    """One trace per payload size and text: ``attributes_extra`` holding
    LLM-payload-sized text with no token, with a token in valid JSON, and
    with a token in text the store cannot read as JSON, its own on every
    row."""
    m = measured
    for size, count in EXTRA_SIZES:
        for variant, extra in EXTRA_VARIANTS.items():
            scenario = f"extra_{variant}_{size // 1024}k"
            project = str(uuid.uuid4())
            prefix = uuid.uuid4().hex
            m.seed(
                _Rows(
                    project=project,
                    prefix=prefix,
                    count=count,
                    rows_per_trace=count,
                    strings=PLAIN_STRINGS,
                    extra=replace(extra, filler=FILLER, repeat=size // len(FILLER)),
                )
            )
            physical = m.physical_rows(project)
            assert physical == count, "the trace was not seeded"
            m.record_sizes(scenario, physical_rows=physical, payload_bytes=size)
            m.read(scenario, _key_read([trace_evidence_key(project, f"{prefix}-0")]))
    assert m.unlogged == 0, "a statement has no query log row"


# --- 7 (Q2): a statement over its own memory limit --------------------------------


def test_a_statement_over_its_own_memory_limit_is_recorded_with_its_code(
    measured: _Measurement, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One evidence statement sent with a per-query memory limit far below
    what it needs. Recorded: whether it stopped, its error code, whether the
    error text names the per-query limit, and whether the read counts it as
    a cap overrun. Neither the text nor its numbers are recorded."""
    m = measured
    project = str(uuid.uuid4())
    prefix = uuid.uuid4().hex
    rows = 2048
    extra = replace(EXTRA_VARIANTS["plain"], filler=FILLER, repeat=256)
    m.seed(
        _Rows(
            project=project,
            prefix=prefix,
            count=rows,
            rows_per_trace=rows,
            strings=PLAIN_STRINGS,
            extra=extra,
        )
    )
    assert m.physical_rows(project) == rows, "the trace was not seeded"
    m.record_sizes("q2_memory_limit", physical_rows=rows)
    key = trace_evidence_key(project, f"{prefix}-0")
    monkeypatch.setattr(
        simulation_recordings, "EVIDENCE_MAX_MEMORY_USAGE", TRIP_MEMORY_BYTES
    )
    m.driver.sent.clear()
    tripped = code = phrase = overrun = 0
    candidates = {name: 0 for name in Q2_CANDIDATE_PHRASES}
    try:
        simulation_recordings.evidence_execute(
            evidence_statement(simulation_recordings.EVIDENCE_CAP),
            _key_params([key]),
            evidence_statement_settings(1),
            _wall_ms(),
        )
    except ServerException as exc:
        tripped = 1
        code = int(exc.code)
        text = str(exc)
        phrase = int(QUERY_MEMORY_PHRASE in text)
        overrun = int(is_cap_overrun(exc))
        for name, fixed in Q2_CANDIDATE_PHRASES.items():
            candidates[name] = int(fixed in text)
    m.record("q2_memory_limit::tripped", tripped)
    m.record("q2_memory_limit::error_code", code)
    m.record("q2_memory_limit::query_limit_phrase", phrase)
    m.record("q2_memory_limit::is_cap_overrun", overrun)
    for name, found in candidates.items():
        # Whether a fixed wording appears; never the message itself.
        m.record(f"q2_memory_limit::phrase::{name}", found)
    m.record_statements("q2_memory_limit")
    assert m.unlogged == 0, "a statement has no query log row"
