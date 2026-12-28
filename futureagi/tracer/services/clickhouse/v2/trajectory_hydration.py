"""Read-side hydration for Phase 0 sentinel compaction and Phase 1 Trajectory Store.

Mirrors the Go write-side contract in ``fi-collector/pkg/trajectory/``:

  - Phase 0 (intra-span compaction):
      ``__fi_promoted_input_key`` / ``__fi_promoted_output_key`` (plus optional
      ``__fi_promoted_*_json`` boolean flags) sit in ``attributes_extra`` when
      duplicate promoted payloads were stripped at ingest. Readers pop these
      sentinels and restore the exact attribute from ``spans.input`` /
      ``spans.output`` (after Phase 1 hydration, when applicable).

  - Phase 1 (content-addressed trajectory store):
      Spans with ``payload_encoding == 'items_v1'`` store compact previews in
      ``spans.input`` / ``spans.output`` alongside ordered hash lists
      (``input_item_hashes``, ``output_item_hashes``, ``tool_def_hashes``),
      ``item_scope_id``, and ``payload_envelope``. A single batched ClickHouse
      read against ``trajectory_items`` keyed by ``(project_id, scope_id)``
      fetches the items, and each extracted side is rebuilt by concatenating
      the envelope's literal gaps with the item contents in slot order. No
      JSON is parsed or re-serialised, so the result is the exact string the
      collector received, checked against the envelope's checksum.

      Envelope (version 2, written by ``pkg/trajectory/reconstruct.go``)::

          {"v": 2,
           "in":  {"g": [gap0, ..., gapN], "r": "smmt...", "sh": "p:<hash>",
                   "il": <code points>, "x": "<sha256 prefix>"},
           "out": {"g": [...], "r": "mm...", "il": ..., "x": ...}}

      ``r`` has one character per slot: ``m`` takes the next entry of the
      side's ``*_item_hashes``, ``t`` the next ``tool_def_hashes`` entry and
      ``s`` the side's ``sh``. ``g`` has ``len(r) + 1`` literals and the side
      is ``g0 + c(r0) + g1 + ... + gN``. ``x`` is the hex of the first 16
      bytes of SHA-256 over the side's UTF-8 bytes, the same digest prefix as
      ``item_hash``.

      Legacy ``payload_encoding == 'inline'`` spans trigger ZERO queries
      against ``trajectory_items``.

  - Read state (``trajectory_read_state``): NOT_READY, READY or KILLED, from
    a schema probe, so the pointer columns are never named before 040 is
    applied and a preview is never served as content once items exist (a
    partial schema, some but not all pointer columns exact or a lagging
    replica, with items refuses instead of reading as NOT_READY; with none of
    the pointer columns on ``spans`` no span row can carry pointers, so that
    is NOT_READY).

  - Failure vocabulary: ``TrajectoryHydrationUnavailable`` (retryable: a
    probe or items query failed, or a fresh span's items are not yet
    visible) and ``TrajectoryContentUnavailable`` (the content is gone:
    missing item, checksum mismatch, kill switch). A side whose content is
    gone keeps its preview for display and is recorded as ``missing``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)

PROJECT_SCOPE_ID = "__project__"
PROJECT_HASH_PREFIX = "p:"

ENCODING_INLINE = "inline"
ENCODING_ITEMS_V1 = "items_v1"

SENTINEL_PROMOTED_INPUT_KEY = "__fi_promoted_input_key"
SENTINEL_PROMOTED_INPUT_JSON = "__fi_promoted_input_json"
SENTINEL_PROMOTED_OUTPUT_KEY = "__fi_promoted_output_key"
SENTINEL_PROMOTED_OUTPUT_JSON = "__fi_promoted_output_json"

_SENTINEL_MARKER = "__fi_promoted_"
_SENTINEL_KEYS = (
    SENTINEL_PROMOTED_INPUT_KEY,
    SENTINEL_PROMOTED_INPUT_JSON,
    SENTINEL_PROMOTED_OUTPUT_KEY,
    SENTINEL_PROMOTED_OUTPUT_JSON,
)

ENVELOPE_VERSION = 2
SLOT_MESSAGE = "m"
SLOT_TOOL = "t"
SLOT_SYSTEM = "s"


class TrajectoryContentUnavailable(Exception):
    """Stored trajectory content is not there or does not rebuild into the
    original payload (missing item, checksum mismatch, kill switch).

    Hydrators record the side as ``missing`` and keep the preview for
    display; consumers that must not use a preview (evals, datasets,
    Insights, RCA) raise this. Not retryable: the content is gone.
    """

    def __init__(
        self,
        message: str = "trajectory content unavailable",
        *,
        span_ids: tuple[str, ...] = (),
        surface: str = "",
    ):
        self.span_ids = span_ids
        self.surface = surface
        super().__init__(message)


def payload_checksum(text: str) -> str:
    """Hex of the first 16 bytes of SHA-256 over ``text`` (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).digest()[:16].hex()


TRAJECTORY_SPAN_COLUMNS: tuple[str, ...] = (
    "input_item_hashes",
    "output_item_hashes",
    "tool_def_hashes",
    "item_scope_id",
    "payload_encoding",
    "payload_envelope",
)
# What a reader projects to hydrate a row: the pointers plus the span's write
# time, which tells replica lag (retried) from a lost item (reported).
TRAJECTORY_FRESHNESS_COLUMN = "created_at"
TRAJECTORY_HYDRATION_COLUMNS: tuple[str, ...] = (
    *TRAJECTORY_SPAN_COLUMNS,
    TRAJECTORY_FRESHNESS_COLUMN,
)


# --------------------------------------------------------------------------- #
# Read state: whether this process may project the pointer columns and fetch
# trajectory_items. One value per call, resolved from a schema probe.
# --------------------------------------------------------------------------- #


class TrajectoryReadState(StrEnum):
    """``NOT_READY``: 040 is not (fully) applied, or the flag is false while
    ``trajectory_items`` is empty; readers emit exactly the dev SQL.
    ``READY``: pointers are projected and items are fetched.
    ``KILLED``: pointers are projected and nothing is fetched; every
    extracted side is reported as content-unavailable, never as content."""

    NOT_READY = "not_ready"
    READY = "ready"
    KILLED = "killed"

    @property
    def projects_pointers(self) -> bool:
        return self is not TrajectoryReadState.NOT_READY

    @property
    def fetches_items(self) -> bool:
        return self is TrajectoryReadState.READY


class TrajectoryHydrationUnavailable(RuntimeError):
    """Trajectory content cannot be read right now (probe or items query
    failure, items not yet visible on this replica), or cannot be answered
    exactly at all (``retryable`` is False). Views answer 503, with
    ``Retry-After`` only when retrying can help; background consumers retry.
    Never turned into a preview."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

    @property
    def retryable(self) -> bool:
        """False for a deterministic refusal: the same request fails the
        same way until the data or the code changes (a read with no exact
        logical SQL, content that is gone, a request too large for one
        items query). True for lag, transport failures and the kill switch.
        """
        return self.code not in _DETERMINISTIC_CODES and not (
            self.code.startswith("logical_")
            and self.code != "logical_content_not_yet_visible"
        )

    @property
    def retry_after_s(self) -> int | None:
        """The ``Retry-After`` a view sends, or None when retrying cannot help."""
        if not self.retryable:
            return None
        if self.code in ("items_not_yet_visible", "logical_content_not_yet_visible"):
            return 5
        return 30


_DETERMINISTIC_CODES = frozenset({"items_query_row_cap", "items_query_unrequested_row"})


# Per-side content states recorded by the hydrators.
CONTENT_INLINE = "inline"
CONTENT_HYDRATED = "hydrated"
CONTENT_MISSING = "missing"
# Dict rows carry ``row[CONTENT_STATE_KEY] = {"input": s, "output": s}``
# (items_v1 rows only); CHSpan carries ``content_state = (input, output)``.
CONTENT_STATE_KEY = "_content_state"
# The UI JSON key listing the sides whose full content is unavailable.
CONTENT_UNAVAILABLE_KEY = "content_unavailable"
CSV_UNAVAILABLE_PREFIX = "[preview — full content unavailable] "

# Indirection so tests drive the cache clock without patching ``time``.
_monotonic = time.monotonic

READ_STATE_NEGATIVE_TTL_S = 15.0
# A NOT_READY seen while trajectory_items exists (a false flag with no items
# yet, a partial or lagging schema) is re-probed this soon: the first items
# can land at any moment, and a cached NOT_READY would then read their
# previews as content.
READ_STATE_NOT_READY_WITH_ITEMS_TABLE_TTL_S = 1.0
# A probe error reuses the last state a probe returned this recently, when
# that state was READY or a NOT_READY with no trajectory_items table.
READ_STATE_PROBE_ERROR_GRACE_S = 60.0
# How long one probe statement may take. A slower one fails, and a failed probe
# is decided as any other (``_base_read_state``).
READ_STATE_PROBE_TIMEOUT_MS = 5_000
# A missing item on a span written this recently is replica lag, not loss.
FRESH_MISSING_WINDOW = timedelta(minutes=10)
DEFAULT_PROBE_ENDPOINT = "ch25"

ProbeRun = Callable[[str, dict[str, Any], tuple[str, ...]], list[tuple[Any, ...]]]


@dataclass(frozen=True)
class ReadStateProbe:
    """Where the schema probe runs. ``endpoint`` keys the state cache, so two
    databases never share a latch; ``run(sql, params, names)`` returns tuple
    rows in ``names`` order."""

    endpoint: str
    run: ProbeRun


def client_read_state_probe(client: Any, *, endpoint: str) -> ReadStateProbe:
    """A probe on a clickhouse-connect style client (``query().result_rows``)."""

    def run(sql: str, params: dict[str, Any], names: tuple[str, ...]):
        del names
        return [tuple(r) for r in client.query(sql, parameters=params).result_rows]

    return ReadStateProbe(endpoint, run)


def analytics_read_state_probe(analytics: Any, *, endpoint: str) -> ReadStateProbe:
    """A probe on an analytics executor (``execute_ch_query`` dict rows). The
    executor decides whether ``timeout_ms`` is a real deadline;
    ``AnalyticsQueryService`` sends none."""

    def run(sql: str, params: dict[str, Any], names: tuple[str, ...]):
        result = analytics.execute_ch_query(
            sql,
            params,
            timeout_ms=READ_STATE_PROBE_TIMEOUT_MS,
            settings={"max_threads": 1},
        )
        return [tuple(row.get(n) for n in names) for row in (result.data or [])]

    return ReadStateProbe(endpoint, run)


def _default_probe() -> ReadStateProbe:
    """The CH25 endpoint every span reader uses (``CLICKHOUSE_V2``).

    A live request waits on this probe, so each statement ends within
    ``READ_STATE_PROBE_TIMEOUT_MS`` on the server and on the socket. The
    application read policy, which the readers' own statements follow, sets
    neither, so the probe runs outside it."""

    def run(sql: str, params: dict[str, Any], names: tuple[str, ...]):
        from tracer.services.clickhouse.application_read_policy import (
            application_read_context,
        )
        from tracer.services.clickhouse.v2.query_service import get_v2_query_client

        del names
        with application_read_context(False):
            result = get_v2_query_client().execute_read_with_progress(
                sql,
                params,
                timeout_ms=READ_STATE_PROBE_TIMEOUT_MS,
                settings={"max_threads": 1},
            )
        return [tuple(row) for row in result[0]]

    return ReadStateProbe(DEFAULT_PROBE_ENDPOINT, run)


def _resolve_probe(source: Any) -> ReadStateProbe:
    if isinstance(source, ReadStateProbe):
        return source
    hook = getattr(source, "trajectory_read_probe", None) if source else None
    if isinstance(hook, ReadStateProbe):
        return hook
    if callable(hook):
        probe = hook()
        if isinstance(probe, ReadStateProbe):
            return probe
    return _default_probe()


def _setting(name: str, default: Any) -> Any:
    try:
        from django.conf import settings as django_settings
        from django.core.exceptions import ImproperlyConfigured
    except ImportError:
        return default
    try:
        return getattr(django_settings, name, default)
    except ImproperlyConfigured:
        return default


def _truthy(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def _read_flag() -> bool | None:
    """``FI_TRAJECTORY_STORE_READ_ENABLED``: True, False, or None (auto)."""
    return _truthy(_setting("FI_TRAJECTORY_STORE_READ_ENABLED", None))


def _kill_switch() -> bool:
    return bool(_truthy(_setting("FI_TRAJECTORY_HYDRATION_KILL", False)))


def _probe_cluster() -> str:
    return str(_setting("FI_TRAJECTORY_READ_PROBE_CLUSTER", "") or "").strip()


_PROBE_COLUMNS_SQL = (
    "SELECT name, type, default_kind, default_expression FROM system.columns "
    "WHERE database = currentDatabase() AND table = 'spans' "
    "AND name IN %(traj_probe_columns)s"
)
_PROBE_TABLE_SQL = (
    "SELECT total_rows FROM system.tables "
    "WHERE database = currentDatabase() AND name = 'trajectory_items'"
)
_PROBE_DATABASE_SQL = "SELECT currentDatabase() AS database"
_PROBE_CLUSTER_HOSTS_SQL = (
    "SELECT DISTINCT hostName() AS host "
    "FROM clusterAllReplicas(%(traj_probe_cluster)s, system.one)"
)
_PROBE_CLUSTER_COLUMNS_SQL = (
    "SELECT hostName() AS host, name, type, default_kind, default_expression "
    "FROM clusterAllReplicas(%(traj_probe_cluster)s, system.columns) "
    "WHERE database = %(traj_probe_database)s AND table = 'spans' "
    "AND name IN %(traj_probe_columns)s"
)
_COLUMN_NAMES = ("name", "type", "default_kind", "default_expression")
# Second-chance probe, run only when the system-table probe fails: it reads
# no system table (a reader may lack that grant) and needs only the access
# a reader has on ``spans``. One 0/1 per pointer column, named c0..c5.
_FALLBACK_COLUMN_NAMES = tuple(f"c{i}" for i in range(len(TRAJECTORY_SPAN_COLUMNS)))
_PROBE_FALLBACK_COLUMNS_SQL = "SELECT " + ", ".join(
    f"hasColumnInTable(%(traj_probe_database)s, 'spans', '{column}') AS {alias}"
    for column, alias in zip(
        TRAJECTORY_SPAN_COLUMNS, _FALLBACK_COLUMN_NAMES, strict=True
    )
)


@dataclass(frozen=True)
class SchemaFacts:
    """What one probe saw. ``exact``: pointer columns with the 040 type and
    default; ``different``: pointer columns declared otherwise."""

    exact: frozenset[str]
    different: frozenset[str]
    table_present: bool
    total_rows: int | None
    lagging_replicas: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return (
            self.exact == frozenset(TRAJECTORY_SPAN_COLUMNS)
            and not self.different
            and self.table_present
            and not self.lagging_replicas
        )

    @property
    def absent(self) -> bool:
        return not self.exact and not self.different and not self.table_present


def _exact_040_columns(rows: Iterable[Sequence[Any]]) -> tuple[set[str], set[str]]:
    """Split probed ``(name, type, default_kind, default_expression)`` rows
    into exact-040 and differently-declared pointer columns, with the
    comparison the OSS inspector makes (``oss_cdc_bootstrap._check_table``)."""
    from tracer.services.clickhouse import oss_cdc_bootstrap as core

    exact: set[str] = set()
    different: set[str] = set()
    for row in rows:
        if len(row) < 4:
            continue
        name, typ, kind, expr = (str(v) if v is not None else "" for v in row[:4])
        declared = core._TRAJECTORY_SPAN_COLUMNS.get(name)
        if declared is None:
            continue
        actual = (core._tokens(typ), kind, core._tokens(expr))
        if actual == core._column(core._tokens(declared)):
            exact.add(name)
        else:
            different.add(name)
    return exact, different


def probe_trajectory_schema(probe: ReadStateProbe, *, cluster: str = "") -> SchemaFacts:
    """Run the schema probe. Raises whatever the executor raises."""
    params = {"traj_probe_columns": TRAJECTORY_SPAN_COLUMNS}
    exact, different = _exact_040_columns(
        probe.run(_PROBE_COLUMNS_SQL, params, _COLUMN_NAMES)
    )
    tables = probe.run(_PROBE_TABLE_SQL, {}, ("total_rows",))
    table_present = bool(tables)
    total_rows: int | None = None
    if tables and tables[0] and tables[0][0] is not None:
        total_rows = int(tables[0][0])
    lagging: list[str] = []
    if cluster:
        database_rows = probe.run(_PROBE_DATABASE_SQL, {}, ("database",))
        database = str(database_rows[0][0]) if database_rows else ""
        cluster_params = {
            **params,
            "traj_probe_cluster": cluster,
            "traj_probe_database": database,
        }
        hosts = {
            str(r[0])
            for r in probe.run(
                _PROBE_CLUSTER_HOSTS_SQL, {"traj_probe_cluster": cluster}, ("host",)
            )
        }
        by_host: dict[str, list[tuple[Any, ...]]] = {h: [] for h in hosts}
        for row in probe.run(
            _PROBE_CLUSTER_COLUMNS_SQL, cluster_params, ("host", *_COLUMN_NAMES)
        ):
            by_host.setdefault(str(row[0]), []).append(tuple(row[1:]))
        any_host_has_pointer_columns = False
        for host, rows in sorted(by_host.items()):
            host_exact, host_different = _exact_040_columns(rows)
            if host_exact or host_different:
                any_host_has_pointer_columns = True
            if host_exact != set(TRAJECTORY_SPAN_COLUMNS) or host_different:
                lagging.append(host)
        if not any_host_has_pointer_columns and not exact and not different:
            # Neither this host nor any replica has a pointer column (040's
            # ALTER has reached none of them): no span row anywhere can carry
            # pointers, so no replica is behind another. Columns seen locally
            # but on no replica keep every host lagging (a wrong cluster or
            # database must not read as complete).
            lagging = []
        if not hosts:
            raise RuntimeError(f"cluster {cluster!r} reported no replicas")
    return SchemaFacts(
        exact=frozenset(exact),
        different=frozenset(different),
        table_present=table_present,
        total_rows=total_rows,
        lagging_replicas=tuple(lagging),
    )


def probe_trajectory_schema_fallback(probe: ReadStateProbe) -> SchemaFacts:
    """The schema facts from ``hasColumnInTable`` on ``spans`` alone.

    Existence only (the types are not read) and no row count
    (``total_rows`` is None, which a false flag reads as empty). The table is
    taken as present when any of the six columns is: 040 creates it before it
    adds them. A partial column set is therefore a partial schema with items
    that may exist, and refuses (never NOT_READY over pointer rows). With none
    of the six columns the facts are ``absent`` (NOT_READY): no span row can
    carry pointers without them, whether or not the table exists. Raises
    whatever the executor raises."""
    database_rows = probe.run(_PROBE_DATABASE_SQL, {}, ("database",))
    database = str(database_rows[0][0]) if database_rows else ""
    if not database:
        raise RuntimeError("currentDatabase() returned nothing")
    rows = probe.run(
        _PROBE_FALLBACK_COLUMNS_SQL,
        {"traj_probe_database": database},
        _FALLBACK_COLUMN_NAMES,
    )
    if not rows or len(rows[0]) != len(TRAJECTORY_SPAN_COLUMNS):
        raise RuntimeError("hasColumnInTable probe returned no row")
    present = frozenset(
        column
        for column, flag in zip(TRAJECTORY_SPAN_COLUMNS, rows[0], strict=True)
        if int(flag or 0) == 1
    )
    return SchemaFacts(
        exact=present,
        different=frozenset(),
        table_present=bool(present),
        total_rows=None,
        lagging_replicas=(),
    )


_state_lock = threading.Lock()
# (endpoint, flag, cluster) -> (state, expires_at monotonic; None = latched).
_state_cache: dict[
    tuple[str, bool | None, str], tuple[TrajectoryReadState, float | None]
] = {}
# (endpoint, flag, cluster) -> (state, probed at, reusable on a probe error).
_last_known: dict[
    tuple[str, bool | None, str], tuple[TrajectoryReadState, float, bool]
] = {}
# (endpoint, flag, cluster) -> expires_at (monotonic) of a partial-schema
# refusal: re-raised until then without a probe, never a last-known state.
_refusal_cache: dict[tuple[str, bool | None, str], float] = {}
_logged_once: set[str] = set()
_pinned_state: ContextVar[TrajectoryReadState | None] = ContextVar(
    "trajectory_read_state_pinned", default=None
)


@dataclass
class ReadStateSnapshot:
    """The state first read inside ``lazy_read_state_snapshot``; None while
    nothing there has read one."""

    state: TrajectoryReadState | None = None


_lazy_snapshot: ContextVar[ReadStateSnapshot | None] = ContextVar(
    "trajectory_read_state_lazy", default=None
)


def _log_error_once(event: str, message: str, *args: Any) -> None:
    with _state_lock:
        if event in _logged_once:
            return
        _logged_once.add(event)
    logger.error(message, *args)


def _log_info_once(event: str, message: str, *args: Any) -> None:
    with _state_lock:
        if event in _logged_once:
            return
        _logged_once.add(event)
    logger.info(message, *args)


def _state_from_facts(
    facts: SchemaFacts, flag: bool | None, endpoint: str
) -> TrajectoryReadState:
    """The state the probed facts allow. Raises
    ``TrajectoryHydrationUnavailable("trajectory_schema_partial_with_items")``
    when the schema is partial (some but not all pointer columns exact, any
    declared otherwise, or lagging on a replica) while ``trajectory_items``
    exists and is not known to be empty: pointer rows may exist, and
    NOT_READY would read their previews as content with no marker.

    With none of the six pointer columns on ``spans`` (and no replica that
    has any) no span row can carry pointers, so the state is NOT_READY even
    when ``trajectory_items`` exists: 040 creates the table before it adds
    the columns. A ``trajectory_items`` not known to be empty with no pointer
    column at all is logged as an error once per endpoint (with a positive
    row count the columns went away after items were written).

    With a false flag a count that cannot be read is taken as empty: every
    collector release since the store existed refuses to start with it on,
    so no trajectory items can exist while it ships dormant, and a probe
    fault must never turn the readers on."""
    if flag is False and facts.total_rows is None:
        _log_info_once(
            f"trajectory_read_flag_false_count_unknown:{endpoint}",
            "trajectory_read_flag_false_count_unknown endpoint=%s",
            endpoint,
        )
        facts = replace(facts, total_rows=0)
    has_pointer_columns = bool(facts.exact or facts.different)
    if (
        not facts.complete
        and facts.table_present
        and facts.total_rows != 0
        and (has_pointer_columns or facts.lagging_replicas)
    ):
        _log_error_once(
            f"trajectory_schema_partial_with_items:{endpoint}",
            "trajectory_schema_partial_with_items endpoint=%s exact=%s "
            "different=%s total_rows=%s lagging_replicas=%s",
            endpoint,
            sorted(facts.exact),
            sorted(facts.different),
            facts.total_rows,
            list(facts.lagging_replicas),
        )
        raise TrajectoryHydrationUnavailable("trajectory_schema_partial_with_items")
    if facts.complete:
        if flag is False:
            if facts.total_rows == 0:
                return TrajectoryReadState.NOT_READY
            # Items exist: turning hydration off would serve previews as
            # content, so the flag is ignored.
            _log_error_once(
                "trajectory_read_flag_overridden",
                "trajectory_read_flag_overridden endpoint=%s total_rows=%s",
                endpoint,
                facts.total_rows,
            )
        return TrajectoryReadState.READY
    partial = has_pointer_columns or bool(facts.lagging_replicas)
    if partial:
        logger.error(
            "trajectory_schema_partial endpoint=%s exact=%s different=%s "
            "table_present=%s lagging_replicas=%s",
            endpoint,
            sorted(facts.exact),
            sorted(facts.different),
            facts.table_present,
            list(facts.lagging_replicas),
        )
    elif facts.table_present and facts.total_rows != 0:
        # trajectory_items exists (and may hold rows) while spans has none of
        # the pointer columns: no span row carries pointers, so NOT_READY.
        _log_error_once(
            f"trajectory_items_without_pointer_columns:{endpoint}",
            "trajectory_items_without_pointer_columns endpoint=%s total_rows=%s",
            endpoint,
            facts.total_rows,
        )
    if flag is True:
        logger.error(
            "trajectory_read_flag_refused endpoint=%s reason=%s",
            endpoint,
            "schema_partial" if partial else "schema_absent",
        )
    return TrajectoryReadState.NOT_READY


def _base_read_state(probe: ReadStateProbe) -> TrajectoryReadState:
    flag = _read_flag()
    cluster = _probe_cluster()
    key = (probe.endpoint, flag, cluster)
    now = _monotonic()
    with _state_lock:
        cached = _state_cache.get(key)
        refused_until = _refusal_cache.get(key)
    if refused_until is not None and refused_until > now:
        # A recent partial-schema refusal: answer it again without another
        # full probe (bounded probe load while the drift lasts).
        raise TrajectoryHydrationUnavailable("trajectory_schema_partial_with_items")
    if cached is not None and (cached[1] is None or cached[1] > now):
        return cached[0]
    latch = True
    try:
        facts = probe_trajectory_schema(probe, cluster=cluster)
    except Exception as exc:
        with _state_lock:
            last = _last_known.get(key)
        # Only a READY, or a NOT_READY seen with no trajectory_items table
        # (so no pointer row could exist), is reused: a NOT_READY seen while
        # the table existed may be stale once the first items land.
        if (
            last is not None
            and last[2]
            and now - last[1] <= READ_STATE_PROBE_ERROR_GRACE_S
        ):
            logger.warning(
                "trajectory_read_state_probe_failed endpoint=%s error=%s "
                "using_last_known=%s",
                probe.endpoint,
                type(exc).__name__,
                last[0].value,
            )
            return last[0]
        fallback = None if cluster else _fallback_facts(probe)
        if fallback is None:
            if flag is True:
                # The operator asserted 040 is applied: read with pointers
                # rather than fail (a reader on a broken endpoint fails on
                # its own query anyway). Not cached.
                logger.error(
                    "trajectory_read_state_probe_failed endpoint=%s error=%s "
                    "assumed=ready flag=true",
                    probe.endpoint,
                    type(exc).__name__,
                )
                return TrajectoryReadState.READY
            if flag is False:
                # Readers are off (the dormant default): read as before the
                # store existed rather than fail. Not cached.
                logger.error(
                    "trajectory_read_state_probe_failed endpoint=%s error=%s "
                    "assumed=not_ready flag=false",
                    probe.endpoint,
                    type(exc).__name__,
                )
                return TrajectoryReadState.NOT_READY
            logger.error(
                "trajectory_read_state_probe_failed endpoint=%s error=%s",
                probe.endpoint,
                type(exc).__name__,
            )
            raise TrajectoryHydrationUnavailable("read_state_probe_failed") from exc
        logger.warning(
            "trajectory_read_state_probe_fallback endpoint=%s error=%s",
            probe.endpoint,
            type(exc).__name__,
        )
        facts, latch = fallback, False
    try:
        state = _state_from_facts(facts, flag, probe.endpoint)
    except TrajectoryHydrationUnavailable:
        # Nothing earlier may stand in for this refusal on a later probe error.
        # The refusal itself is answered again for 1 s with no probe, and is
        # never a last-known state.
        with _state_lock:
            _state_cache.pop(key, None)
            _last_known.pop(key, None)
            _refusal_cache[key] = now + READ_STATE_NOT_READY_WITH_ITEMS_TABLE_TTL_S
        raise
    ready = state is TrajectoryReadState.READY
    if ready:
        _log_info_once(
            f"trajectory_read_state_ready:{probe.endpoint}",
            "trajectory_read_state_ready endpoint=%s cluster=%s latched=%s",
            probe.endpoint,
            cluster or "-",
            latch,
        )
    if ready and latch:
        expires: float | None = None
    elif not ready and facts.table_present and latch:
        # Not for the hasColumnInTable facts (``latch`` is False): NOT_READY
        # with the columns present is then the false flag's answer, and no
        # collector writes items while the store ships dormant.
        expires = now + READ_STATE_NOT_READY_WITH_ITEMS_TABLE_TTL_S
    else:
        expires = now + READ_STATE_NEGATIVE_TTL_S
    with _state_lock:
        _state_cache[key] = (state, expires)
        _last_known[key] = (state, now, ready or not facts.table_present)
        _refusal_cache.pop(key, None)
    return state


def probe_read_state(source: Any = None) -> TrajectoryReadState:
    """The read state from one fresh full schema probe, for operator tools
    that must not act on a guess. (``manage.py trajectory_store_gate`` does
    not call it: its checks run ``probe_trajectory_schema`` through
    ``tracer.services.trajectory_gate``.)

    The same probe and decision as ``trajectory_read_state`` (cluster-wide
    when ``FI_TRAJECTORY_READ_PROBE_CLUSTER`` is set; the flag and the kill
    switch apply), but no pinned or cached state, no reuse of a last-known
    state, no ``hasColumnInTable`` second-chance probe and no READY assumed
    from a true flag. Raises ``TrajectoryHydrationUnavailable`` when the
    probe fails or the schema is partial while items exist.
    """
    probe = _resolve_probe(source)
    try:
        facts = probe_trajectory_schema(probe, cluster=_probe_cluster())
    except Exception as exc:
        raise TrajectoryHydrationUnavailable("read_state_probe_failed") from exc
    state = _state_from_facts(facts, _read_flag(), probe.endpoint)
    if state is TrajectoryReadState.READY and _kill_switch():
        return TrajectoryReadState.KILLED
    return state


def _fallback_facts(probe: ReadStateProbe) -> SchemaFacts | None:
    """The second-chance probe's facts, or None when it fails too."""
    try:
        return probe_trajectory_schema_fallback(probe)
    except Exception:
        # A boundary into the executor: the caller then raises (or reads as
        # READY with a true flag, NOT_READY with a false one); the failure
        # is logged here.
        logger.exception(
            "trajectory_read_state_probe_fallback_failed endpoint=%s",
            probe.endpoint,
        )
        return None


def trajectory_read_state(source: Any = None) -> TrajectoryReadState:
    """The read state for one call.

    A state pinned by ``read_state_snapshot`` / ``pinned_read_state`` wins.
    Otherwise the schema is probed on ``source`` (a ``ReadStateProbe``, or an
    object whose ``trajectory_read_probe`` names one), by default the CH25
    endpoint the span readers use. READY latches for the process (logged once
    per endpoint as ``trajectory_read_state_ready``); a NOT_READY is cached
    for 15 s when ``trajectory_items`` does not exist and for 1 s when it
    does (its first rows can land at any time). A partial 040 schema (some
    but not all pointer columns, or differently declared or lagging ones)
    while ``trajectory_items`` exists and is not known to be empty raises
    ``TrajectoryHydrationUnavailable("trajectory_schema_partial_with_items")``
    instead of NOT_READY (none of the pointer columns is NOT_READY: no span
    row can carry pointers); that refusal is raised again for 1 s with no probe
    (never kept as a last-known state), and the kill switch does not lift it.
    When the system-table probe fails, a READY, or a
    NOT_READY seen with no ``trajectory_items`` table, that a probe returned
    within the last 60 s is reused; otherwise (and with no probe cluster
    configured) a second-chance probe on ``hasColumnInTable`` decides, cached
    for 15 s and never latched. When that fails too, a true flag reads as
    READY and a false one as NOT_READY (neither cached), and an explicit
    ``auto`` raises ``TrajectoryHydrationUnavailable``.

    ``FI_TRAJECTORY_STORE_READ_ENABLED``: true still probes and stays
    NOT_READY when the columns are absent (logged); false is honoured unless
    ``trajectory_items`` is known to have rows (a count that cannot be read
    is taken as empty); None (an explicit
    ``auto``) probes; settings read unset or unrecognised values as false.
    ``FI_TRAJECTORY_HYDRATION_KILL`` turns READY into KILLED.

    Inside ``lazy_read_state_snapshot`` the first state read is kept and
    answered to every later call in that context.
    """
    pinned = _pinned_state.get()
    if pinned is not None:
        return pinned
    snapshot = _lazy_snapshot.get()
    if snapshot is not None and snapshot.state is not None:
        return snapshot.state
    state = _base_read_state(_resolve_probe(source))
    if state is TrajectoryReadState.READY and _kill_switch():
        _log_error_once("trajectory_hydration_killed", "trajectory_hydration_killed")
        state = TrajectoryReadState.KILLED
    if snapshot is not None:
        snapshot.state = state
    return state


@contextmanager
def pinned_read_state(state: TrajectoryReadState) -> Iterator[TrajectoryReadState]:
    """Use ``state`` for every read in this context (one snapshot per call)."""
    token = _pinned_state.set(state)
    try:
        yield state
    finally:
        _pinned_state.reset(token)


@contextmanager
def read_state_snapshot(source: Any = None) -> Iterator[TrajectoryReadState]:
    """Resolve the state once and pin it, so SQL built and rows decoded in
    this context agree. A state already pinned by a caller is kept."""
    pinned = _pinned_state.get()
    if pinned is not None:
        yield pinned
        return
    with pinned_read_state(trajectory_read_state(source)) as state:
        yield state


@contextmanager
def lazy_read_state_snapshot(
    snapshot: ReadStateSnapshot | None = None,
) -> Iterator[ReadStateSnapshot]:
    """Keep the first state read in this context, without reading one up
    front: every later ``trajectory_read_state`` call here answers it, so
    the statements built in this context agree, and a context that reads no
    state probes nothing. A state pinned by a caller still wins. Pass the
    yielded ``snapshot`` back to continue the same snapshot in a later
    block; ``snapshot.state`` is None until something has read it."""
    snapshot = snapshot if snapshot is not None else ReadStateSnapshot()
    token = _lazy_snapshot.set(snapshot)
    try:
        yield snapshot
    finally:
        _lazy_snapshot.reset(token)


def reset_read_state_cache() -> None:
    """Forget every probed state (tests, and an operator's reload hook)."""
    with _state_lock:
        _state_cache.clear()
        _last_known.clear()
        _refusal_cache.clear()
        _logged_once.clear()


def _normalize_hash(value: bytes | bytearray | str) -> str:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("ascii", errors="ignore").rstrip("\x00")
    return str(value).rstrip("\x00")


def _resolve_scope_and_hash(prefixed_hash: str, default_scope: str) -> tuple[str, str]:
    if prefixed_hash.startswith(PROJECT_HASH_PREFIX):
        return PROJECT_SCOPE_ID, prefixed_hash[len(PROJECT_HASH_PREFIX) :]
    return default_scope, prefixed_hash


def _side_slot_refs(
    shape: Mapping[str, Any] | None,
    hashes: Sequence[str] | None,
    tool_hashes: Sequence[str] | None,
) -> list[str] | None:
    """Return the ref of every slot of one side template, in slot order.

    ``None`` when the template is malformed or its slot counts disagree with
    the hash arrays (``count('m') != len(hashes)``, ``count('t') !=
    len(tool_hashes)``, or an ``s`` slot without ``sh``).
    """
    if not isinstance(shape, Mapping):
        return None
    gaps = shape.get("g")
    slots = shape.get("r")
    if (
        not isinstance(gaps, list)
        or not isinstance(slots, str)
        or len(gaps) != len(slots) + 1
        or not all(isinstance(g, str) for g in gaps)
    ):
        return None
    msgs = [str(h) for h in (hashes or ())]
    tools = [str(h) for h in (tool_hashes or ())]
    if slots.count(SLOT_MESSAGE) != len(msgs) or slots.count(SLOT_TOOL) != len(tools):
        return None
    sh = shape.get("sh")
    refs: list[str] = []
    msg_iter = iter(msgs)
    tool_iter = iter(tools)
    for slot in slots:
        if slot == SLOT_MESSAGE:
            refs.append(next(msg_iter))
        elif slot == SLOT_TOOL:
            refs.append(next(tool_iter))
        elif slot == SLOT_SYSTEM:
            if not isinstance(sh, str) or not sh:
                return None
            refs.append(sh)
        else:
            return None
    return refs


def _collect_required_refs(
    *,
    project_id: str,
    item_scope_id: str,
    input_hashes: Sequence[str] | None,
    output_hashes: Sequence[str] | None,
    tool_hashes: Sequence[str] | None,
    envelope: Mapping[str, Any] | None,
) -> list[tuple[str, str, str]]:
    """Return the ``(project_id, scope_id, raw_hash)`` tuples one span's slots reference."""
    if not project_id or not isinstance(envelope, Mapping):
        return []
    side_refs = (
        _side_slot_refs(envelope.get("in"), input_hashes, tool_hashes),
        _side_slot_refs(envelope.get("out"), output_hashes, None),
    )
    refs: list[tuple[str, str, str]] = []
    for slot_refs in side_refs:
        for ref in slot_refs or ():
            if ref:
                scope, raw = _resolve_scope_and_hash(ref, item_scope_id)
                if scope and raw:
                    refs.append((project_id, scope, raw))
    return refs


def _parse_json_item(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw


def reconstruct_payload(
    shape: Mapping[str, Any] | None,
    hashes: Sequence[str] | None,
    tool_hashes: Sequence[str] | None,
    resolve: Callable[[str], str | None],
) -> str | None:
    """Rebuild one side's original text from its envelope template.

    Pure concatenation of the literal gaps and the resolved item contents in
    slot order. Returns ``None`` when the template does not match the hash
    arrays or an item is missing, so callers keep the inline preview. Raises
    ``TrajectoryContentUnavailable`` when the rebuilt text fails the
    template's checksum.
    """
    slot_refs = _side_slot_refs(shape, hashes, tool_hashes)
    if slot_refs is None or not isinstance(shape, Mapping):
        return None
    gaps: list[str] = shape["g"]
    parts = [gaps[0]]
    for ref, gap in zip(slot_refs, gaps[1:], strict=True):
        content = resolve(ref)
        if content is None:
            return None
        parts.append(content)
        parts.append(gap)
    result = "".join(parts)
    if payload_checksum(result) != shape.get("x"):
        raise TrajectoryContentUnavailable("trajectory payload checksum mismatch")
    return result


def _parse_envelope(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    parsed: Any = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("trajectory_envelope_unparseable")
            return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("v") != ENVELOPE_VERSION:
        logger.warning(
            "trajectory_envelope_version_rejected version=%r", parsed.get("v")
        )
        return None
    return parsed


_MAX_SCOPES_PER_QUERY = 500
_MAX_PAIRS_PER_QUERY = 1500
# Kept for callers and tests that bound a batch by hash count.
_MAX_HASHES_PER_QUERY = _MAX_PAIRS_PER_QUERY
ITEMS_QUERY_MAX_EXECUTION_S = 10
ITEMS_QUERY_LOG_COMMENT = "trajectory_hydration"


def _chunk_project_refs(
    refs: Iterable[tuple[str, str, str]],
) -> list[tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]]]:
    """Group refs by project into bounded ``(project, scopes, pairs)`` chunks.

    Each chunk holds at most 1500 ``(scope_id, item_hash)`` pairs over at
    most 500 scopes, which keeps a query far below max_query_size (256 KiB)
    and lets callers cap ``max_result_rows`` at ``len(pairs) + 1``.
    """
    by_project: dict[str, list[tuple[str, str]]] = {}
    seen: set[tuple[str, str, str]] = set()
    for project_id, scope_id, item_hash in refs:
        if not project_id or not scope_id or not item_hash:
            continue
        key = (str(project_id), str(scope_id), str(item_hash))
        if key in seen:
            continue
        seen.add(key)
        by_project.setdefault(key[0], []).append((key[1], key[2]))

    chunks: list[tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]]] = []
    for project_id, pairs in by_project.items():
        pairs.sort()
        cur: list[tuple[str, str]] = []
        cur_scopes: set[str] = set()
        for pair in pairs:
            if cur and (
                len(cur) >= _MAX_PAIRS_PER_QUERY
                or (
                    pair[0] not in cur_scopes
                    and len(cur_scopes) >= _MAX_SCOPES_PER_QUERY
                )
            ):
                chunks.append((project_id, tuple(sorted(cur_scopes)), tuple(cur)))
                cur, cur_scopes = [], set()
            cur.append(pair)
            cur_scopes.add(pair[0])
        if cur:
            chunks.append((project_id, tuple(sorted(cur_scopes)), tuple(cur)))
    return chunks


def build_trajectory_items_query(
    *, project_id: str, pairs: Iterable[tuple[str, str]]
) -> tuple[str, dict[str, Any]]:
    """One PK-pruned query for exactly ``pairs`` of one project.

    ``scope_id IN scopes`` prunes on the primary key; ``(scope_id, item_hash)
    IN pairs`` returns only the requested pairs, never the cross product of
    the batch's scopes and hashes. ``argMax`` collapses a refreshed key's
    unmerged copies to one row.
    """
    exact = tuple(dict.fromkeys((str(s), str(h)) for s, h in pairs if s and h))
    if not project_id or not exact:
        return "", {}
    # A one-element tuple renders as ``(('s', 'h'))``, which ClickHouse reads
    # as a single tuple, not a set of tuples. Repeating the pair keeps the
    # literal a set on both drivers; the set has the same members.
    bound = exact if len(exact) > 1 else exact * 2
    sql = """
        SELECT
            scope_id,
            item_hash,
            argMax(content, persisted_at) AS content
        FROM trajectory_items
        PREWHERE project_id = %(traj_project_id)s
          AND scope_id IN %(traj_scope_ids)s
          AND (scope_id, item_hash) IN %(traj_pairs)s
        GROUP BY scope_id, item_hash
    """
    params = {
        "traj_project_id": str(project_id),
        "traj_scope_ids": tuple(sorted({s for s, _h in exact})),
        "traj_pairs": bound,
    }
    return sql, params


def items_query_row_cap(params: Mapping[str, Any]) -> int:
    """``max_result_rows`` for one items query: its distinct pairs + 1."""
    return len(set(params.get("traj_pairs") or ())) + 1


def items_query_settings(
    params: Mapping[str, Any], base: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Settings for one items query: one thread, a 10 s server timeout and a
    row cap of ``len(pairs) + 1`` that throws. Applied after the application
    read policy, which otherwise zeroes every statement cap."""
    from tracer.services.clickhouse.v2.query_settings import (
        application_read_settings,
    )

    settings = application_read_settings({**(base or {}), "max_threads": 1})
    settings.update(
        max_threads=1,
        max_execution_time=ITEMS_QUERY_MAX_EXECUTION_S,
        timeout_overflow_mode="throw",
        max_result_rows=items_query_row_cap(params),
        result_overflow_mode="throw",
        log_comment=ITEMS_QUERY_LOG_COMMENT,
    )
    return settings


def _fetch_items(
    query_fn: Callable[[str, dict[str, Any]], Iterable[Any]],
    refs: Iterable[tuple[str, str, str]],
    decode: Callable[[Any], tuple[str, str, Any] | None],
) -> dict[tuple[str, str, str], str]:
    resolved: dict[tuple[str, str, str], str] = {}
    for project_id, _scopes, pairs in _chunk_project_refs(refs):
        sql, params = build_trajectory_items_query(project_id=project_id, pairs=pairs)
        if not sql:
            continue
        try:
            rows = list(query_fn(sql, params))
        except TrajectoryHydrationUnavailable:
            raise
        except Exception as exc:
            logger.error(
                "trajectory_hydration_failed project_id=%s pairs=%s error=%s",
                project_id,
                len(pairs),
                type(exc).__name__,
            )
            raise TrajectoryHydrationUnavailable("items_query_failed") from exc
        wanted = set(pairs)
        # An executor may drop the server row cap; the client enforces it too.
        if len(rows) > len(wanted):
            raise TrajectoryHydrationUnavailable("items_query_row_cap")
        for row in rows:
            decoded = decode(row)
            if decoded is None:
                continue
            scope, item_hash, content = decoded
            if (scope, item_hash) not in wanted:
                raise TrajectoryHydrationUnavailable("items_query_unrequested_row")
            if content is not None:
                resolved[(project_id, scope, item_hash)] = str(content)
    return resolved


def _decode_dict_item(row: Any) -> tuple[str, str, Any] | None:
    scope = str(row.get("scope_id") or "")
    item_hash = _normalize_hash(row.get("item_hash") or "")
    if not scope or not item_hash:
        return None
    return scope, item_hash, row.get("content")


def _decode_tuple_item(row: Any) -> tuple[str, str, Any] | None:
    if len(row) < 3:
        return None
    scope = str(row[0] or "")
    item_hash = _normalize_hash(row[1] or "")
    if not scope or not item_hash:
        return None
    return scope, item_hash, row[2]


def fetch_trajectory_items_dict_rows(
    query_fn: Callable[[str, dict[str, Any]], list[dict[str, Any]]],
    refs: Iterable[tuple[str, str, str]],
) -> dict[tuple[str, str, str], str]:
    """Fetch referenced items with a dict-row query callback (analytics executor).

    Raises ``TrajectoryHydrationUnavailable`` when a query fails or returns a
    row that was not asked for; never returns a partial map silently.
    """
    return _fetch_items(query_fn, refs, _decode_dict_item)


def fetch_trajectory_items_tuple_rows(
    query_fn: Callable[[str, dict[str, Any]], Sequence[tuple[Any, ...]]],
    refs: Iterable[tuple[str, str, str]],
) -> dict[tuple[str, str, str], str]:
    """Fetch referenced items with a tuple-row query callback (CHSpanReader)."""
    return _fetch_items(query_fn, refs, _decode_tuple_item)


def _restore_enabled(enabled: bool | None) -> bool:
    if enabled is not None:
        return enabled
    try:
        return trajectory_read_state().projects_pointers
    except TrajectoryHydrationUnavailable as exc:
        # The read itself already resolved (or failed on) the state; leave
        # attributes as stored rather than guessing, and say so.
        logger.warning("trajectory_promoted_restore_skipped reason=%s", exc.code)
        return False


# The attributes a collector-written sentinel can name, per side: the
# collector's content keys (fi-collector converter.go inputContentKeys /
# outputContentKeys).
PROMOTED_INPUT_KEYS = frozenset(
    {"input.value", "span.input", "gen_ai.prompt", "gen_ai.input.messages"}
)
PROMOTED_OUTPUT_KEYS = frozenset(
    {"output.value", "span.output", "gen_ai.completion", "gen_ai.output.messages"}
)


def _collector_sentinels(attrs: Mapping[str, Any]) -> bool:
    """Whether every sentinel key present is shaped exactly as the collector
    writes it: a key sentinel naming one of its side's content keys that the
    row no longer carries, and a JSON sentinel only as ``true`` beside it.
    A customer attribute that merely shares a sentinel's name fails this."""
    for key_sentinel, json_sentinel, allowed in (
        (
            SENTINEL_PROMOTED_INPUT_KEY,
            SENTINEL_PROMOTED_INPUT_JSON,
            PROMOTED_INPUT_KEYS,
        ),
        (
            SENTINEL_PROMOTED_OUTPUT_KEY,
            SENTINEL_PROMOTED_OUTPUT_JSON,
            PROMOTED_OUTPUT_KEYS,
        ),
    ):
        named = attrs.get(key_sentinel)
        if key_sentinel in attrs and (
            not isinstance(named, str) or named not in allowed or named in attrs
        ):
            return False
        if json_sentinel in attrs and (
            attrs[json_sentinel] is not True or key_sentinel not in attrs
        ):
            return False
    return True


def restore_promoted_attributes(
    attrs: dict[str, Any],
    *,
    span_input: str | None = None,
    span_output: str | None = None,
    enabled: bool | None = None,
    payload_encoding: str | None = None,
) -> dict[str, Any]:
    """Pop compaction sentinels and re-inject original promoted attributes.

    While the read state is NOT_READY the attributes are returned untouched:
    the collector writes no sentinels then, and a customer key that merely
    shares a sentinel name must keep its value. ``enabled`` overrides the
    state (the hydrators pass True).

    ``payload_encoding`` says which row the attributes came from:

    - ``items_v1``: the exact four sentinel keys are removed, and a side
      passed with its full content is restored (a side passed as None, such
      as one whose items are missing, stays absent).
    - any other encoding (an inline row): only sentinels shaped exactly as
      the collector writes them (``_collector_sentinels``) are treated as
      sentinels; the inline column is the full content, so the named
      attribute is restored from it. Any other sentinel-named key is customer
      data and is left as stored.
    - None (the caller did not read the encoding): collector-shaped sentinels
      are removed, but nothing is restored, since the column may be a
      preview.
    """
    if not any(k in attrs for k in _SENTINEL_KEYS):
        # No sentinel: nothing to restore, and no read-state lookup.
        return attrs
    if not _restore_enabled(enabled):
        return attrs
    if payload_encoding != ENCODING_ITEMS_V1 and not _collector_sentinels(attrs):
        return attrs
    if payload_encoding is None:
        span_input = span_output = None
    in_key = attrs.pop(SENTINEL_PROMOTED_INPUT_KEY, None)
    in_was_json = attrs.pop(SENTINEL_PROMOTED_INPUT_JSON, False) is True
    out_key = attrs.pop(SENTINEL_PROMOTED_OUTPUT_KEY, None)
    out_was_json = attrs.pop(SENTINEL_PROMOTED_OUTPUT_JSON, False) is True

    if (
        isinstance(in_key, str)
        and in_key
        and in_key not in attrs
        and span_input is not None
    ):
        attrs[in_key] = _parse_json_item(span_input) if in_was_json else span_input

    if (
        isinstance(out_key, str)
        and out_key
        and out_key not in attrs
        and span_output is not None
    ):
        attrs[out_key] = _parse_json_item(span_output) if out_was_json else span_output

    return attrs


def restore_promoted_in_attributes_extra(
    raw_extra: str | dict[str, Any] | None,
    *,
    span_input: str | None = None,
    span_output: str | None = None,
    enabled: bool | None = None,
    payload_encoding: str | None = None,
) -> str | dict[str, Any] | None:
    """Restore promoted attributes inside a raw ``attributes_extra`` JSON
    string or dict (see ``restore_promoted_attributes`` for the rules).

    Fast-paths in O(1) when no sentinel marker is present so legacy spans incur
    zero JSON parsing overhead. A string is re-serialised only when a
    sentinel was actually removed.
    """
    if isinstance(raw_extra, dict):
        if not any(k in raw_extra for k in _SENTINEL_KEYS):
            return raw_extra
        if not _restore_enabled(enabled):
            return raw_extra
        copy = dict(raw_extra)
        restore_promoted_attributes(
            copy,
            span_input=span_input,
            span_output=span_output,
            enabled=True,
            payload_encoding=payload_encoding,
        )
        return copy if copy != raw_extra else raw_extra

    if isinstance(raw_extra, str):
        if _SENTINEL_MARKER not in raw_extra:
            return raw_extra
        if not _restore_enabled(enabled):
            return raw_extra
        try:
            parsed = json.loads(raw_extra)
        except json.JSONDecodeError:
            return raw_extra
        if not isinstance(parsed, dict):
            return raw_extra
        before = dict(parsed)
        restore_promoted_attributes(
            parsed,
            span_input=span_input,
            span_output=span_output,
            enabled=True,
            payload_encoding=payload_encoding,
        )
        if parsed == before:
            return raw_extra
        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))

    return raw_extra


# One warning per side that keeps its preview, named by the reason.
_SIDE_FAILURE_EVENTS = {
    "invalid_template": (
        "trajectory_hydration_invalid_template side=%s project_id=%s span_id=%s"
        " scope_id=%s surface=%s"
    ),
    "missing_items": (
        "trajectory_hydration_missing_items side=%s project_id=%s span_id=%s"
        " scope_id=%s surface=%s"
    ),
    "checksum_mismatch": (
        "trajectory_hydration_checksum_mismatch side=%s project_id=%s span_id=%s"
        " scope_id=%s surface=%s"
    ),
}

_SIDES = ("in", "out")
_SIDE_FIELDS = {"in": "input", "out": "output"}

_SENTRY_INTERVAL_S = 60.0
_sentry_last: dict[str, float] = {}


def _report_content_unavailable(
    reason: str, *, surface: str, project_id: str, span_id: Any, side: str
) -> None:
    """A rate-limited Sentry event (one per reason and surface a minute)."""
    key = f"{reason}:{surface}"
    now = _monotonic()
    with _state_lock:
        if now - _sentry_last.get(key, -_SENTRY_INTERVAL_S) < _SENTRY_INTERVAL_S:
            return
        _sentry_last[key] = now
    try:
        import sentry_sdk
    except ImportError:
        return
    try:
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("trajectory_reason", reason)
            scope.set_tag("trajectory_surface", surface)
            scope.set_extra("project_id", project_id)
            scope.set_extra("span_id", str(span_id or ""))
            scope.set_extra("side", side)
            sentry_sdk.capture_message(f"trajectory_hydration_{reason}", level="error")
    except Exception:  # noqa: BLE001 - reporting must never fail a read
        logger.debug("trajectory_hydration_sentry_report_failed", exc_info=True)


def _hydrate_side(
    shape: Any,
    hashes: Sequence[str] | None,
    tools: Sequence[str] | None,
    resolve: Callable[[str], str | None],
) -> tuple[str | None, str | None]:
    """``(text, None)`` when the side rebuilds, else ``(None, reason)``."""
    if _side_slot_refs(shape, hashes, tools) is None:
        return None, "invalid_template"
    try:
        text = reconstruct_payload(shape, hashes, tools, resolve)
    except TrajectoryContentUnavailable:
        return None, "checksum_mismatch"
    if text is None:
        return None, "missing_items"
    return text, None


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    return None


def _is_fresh(created_at: Any, now: datetime) -> bool:
    """Written within ``FRESH_MISSING_WINDOW``. A row without ``created_at``
    is treated as old: its missing items are reported, not retried."""
    written = _as_utc(created_at)
    return written is not None and now - written <= FRESH_MISSING_WINDOW


@dataclass
class _RowView:
    """The fields one span row contributes to hydration."""

    project_id: str
    item_scope_id: str
    span_id: Any
    input_hashes: Sequence[str] | None
    output_hashes: Sequence[str] | None
    tool_hashes: Sequence[str] | None
    created_at: Any
    envelope: dict[str, Any] | None
    readable: bool


@dataclass
class _RowResult:
    texts: dict[str, str]
    states: dict[str, str]


def _plan(
    views: Sequence[_RowView | None],
    state: TrajectoryReadState,
    fetch: Callable[[list[tuple[str, str, str]]], dict[tuple[str, str, str], str]],
    surface: str,
) -> list[_RowResult | None]:
    """Hydrate every items_v1 row (``None`` entries are inline rows).

    Raises ``TrajectoryHydrationUnavailable`` before anything is applied when
    the items query fails or an item of a freshly written span is not yet
    visible (replica lag); otherwise every side is inline, hydrated or
    missing.
    """
    refs: list[tuple[str, str, str]] = []
    if state.fetches_items:
        for view in views:
            if view is not None and view.envelope is not None:
                refs.extend(
                    _collect_required_refs(
                        project_id=view.project_id,
                        item_scope_id=view.item_scope_id,
                        input_hashes=view.input_hashes,
                        output_hashes=view.output_hashes,
                        tool_hashes=view.tool_hashes,
                        envelope=view.envelope,
                    )
                )
    resolved = fetch(refs) if refs else {}
    now = datetime.now(UTC)
    results: list[_RowResult | None] = []
    pending: list[tuple[str, Any, str]] = []
    reports: list[tuple[str, str, Any, str, str]] = []
    killed = 0
    for view in views:
        if view is None:
            results.append(None)
            continue
        result = _RowResult(texts={}, states={})
        results.append(result)
        if not view.readable or view.envelope is None:
            result.states = {"in": CONTENT_MISSING, "out": CONTENT_MISSING}
            reports.append(
                ("unreadable_envelope", view.project_id, view.span_id, "in", "")
            )
            continue

        row_view: _RowView = view

        def _resolve(prefixed_hash: str, _view: _RowView = row_view) -> str | None:
            s, raw = _resolve_scope_and_hash(prefixed_hash, _view.item_scope_id)
            return resolved.get((_view.project_id, s, raw))

        for side, hashes, tools in (
            ("in", view.input_hashes, view.tool_hashes),
            ("out", view.output_hashes, None),
        ):
            shape = view.envelope.get(side)
            if shape is None:
                result.states[side] = CONTENT_INLINE
                continue
            if not state.fetches_items:
                result.states[side] = CONTENT_MISSING
                killed += 1
                continue
            text, reason = _hydrate_side(shape, hashes, tools, _resolve)
            if reason is None and text is not None:
                result.texts[side] = text
                result.states[side] = CONTENT_HYDRATED
                continue
            if reason == "missing_items" and _is_fresh(view.created_at, now):
                pending.append((view.project_id, view.span_id, side))
                continue
            result.states[side] = CONTENT_MISSING
            reason = reason or "missing_items"
            logger.warning(
                _SIDE_FAILURE_EVENTS[reason],
                side,
                view.project_id,
                view.span_id or "",
                view.item_scope_id,
                surface,
            )
            reports.append((reason, view.project_id, view.span_id, side, surface))
    if pending:
        project_id, span_id, side = pending[0]
        logger.warning(
            "trajectory_hydration_items_not_visible spans=%s project_id=%s "
            "span_id=%s side=%s surface=%s",
            len(pending),
            project_id,
            span_id or "",
            side,
            surface,
        )
        raise TrajectoryHydrationUnavailable("items_not_yet_visible")
    if killed:
        logger.warning(
            "trajectory_content_unavailable reason=kill_switch sides=%s surface=%s",
            killed,
            surface,
        )
    for reason, project_id, span_id, side, report_surface in reports:
        _report_content_unavailable(
            reason,
            surface=report_surface or surface,
            project_id=project_id,
            span_id=span_id,
            side=side,
        )
    return results


def _sequence(value: Any) -> Sequence[str] | None:
    if value is None:
        return None
    return [str(v) for v in value]


def hydrate_span_dicts(
    rows: list[dict[str, Any]],
    query_fn: Callable[[str, dict[str, Any]], list[dict[str, Any]]],
    *,
    project_id_fallback: str | None = None,
    attr_key: str = "span_attributes",
    state: TrajectoryReadState = TrajectoryReadState.READY,
    surface: str = "unknown",
) -> list[dict[str, Any]]:
    """Hydrate ``input``, ``output`` and Phase 0 sentinels on dict rows in place.

    ``state`` is the caller's snapshot; the caller projected the pointer
    columns, so it is READY or KILLED (KILLED fetches nothing). Each items_v1
    row gets ``row[CONTENT_STATE_KEY] = {"input": s, "output": s}`` with s in
    inline / hydrated / missing. A missing side keeps its preview, and its
    promoted attribute is never rebuilt from that preview. Executes ZERO
    queries when no row has ``payload_encoding == 'items_v1'``.
    """
    if not rows:
        return rows

    views: list[_RowView | None] = []
    for row in rows:
        if row.get("payload_encoding") != ENCODING_ITEMS_V1:
            views.append(None)
            continue
        env = _parse_envelope(row.get("payload_envelope"))
        views.append(
            _RowView(
                project_id=str(row.get("project_id") or project_id_fallback or ""),
                item_scope_id=str(row.get("item_scope_id") or ""),
                span_id=row.get("id"),
                input_hashes=_sequence(row.get("input_item_hashes")),
                output_hashes=_sequence(row.get("output_item_hashes")),
                tool_hashes=_sequence(row.get("tool_def_hashes")),
                created_at=row.get("created_at"),
                envelope=env,
                readable=env is not None,
            )
        )

    results = _plan(
        views,
        state,
        lambda refs: fetch_trajectory_items_dict_rows(query_fn, refs),
        surface,
    )

    for row, result in zip(rows, results, strict=True):
        missing: set[str] = set()
        if result is not None:
            for side, text in result.texts.items():
                row[_SIDE_FIELDS[side]] = text
            missing = {s for s, v in result.states.items() if v == CONTENT_MISSING}
            row[CONTENT_STATE_KEY] = {
                _SIDE_FIELDS[s]: result.states.get(s, CONTENT_INLINE) for s in _SIDES
            }
        if attr_key in row:
            # A promoted attribute is never restored from a preview: the
            # sentinel is still removed, and the attribute stays absent.
            row[attr_key] = restore_promoted_in_attributes_extra(
                row[attr_key],
                span_input=None if "in" in missing else row.get("input"),
                span_output=None if "out" in missing else row.get("output"),
                enabled=True,
                # A row that does not carry its encoding restores nothing.
                payload_encoding=(
                    str(row.get("payload_encoding") or ENCODING_INLINE)
                    if "payload_encoding" in row
                    else None
                ),
            )

    return rows


def hydrate_chspans(
    spans: list[Any],
    query_fn: Callable[[str, dict[str, Any]], Sequence[tuple[Any, ...]]],
    *,
    state: TrajectoryReadState = TrajectoryReadState.READY,
    surface: str = "span_reader",
) -> list[Any]:
    """Hydrate ``CHSpan`` instances (frozen dataclasses) via one batched query.

    Sets ``content_state`` on items_v1 spans. Executes ZERO queries when all
    spans have ``payload_encoding != 'items_v1'``.
    """
    if not spans:
        return spans

    views: list[_RowView | None] = []
    for span in spans:
        if getattr(span, "payload_encoding", ENCODING_INLINE) != ENCODING_ITEMS_V1:
            views.append(None)
            continue
        env = _parse_envelope(getattr(span, "payload_envelope", ""))
        views.append(
            _RowView(
                project_id=str(getattr(span, "project_id", "") or ""),
                item_scope_id=str(getattr(span, "item_scope_id", "") or ""),
                span_id=getattr(span, "id", ""),
                input_hashes=_sequence(getattr(span, "input_item_hashes", ())),
                output_hashes=_sequence(getattr(span, "output_item_hashes", ())),
                tool_hashes=_sequence(getattr(span, "tool_def_hashes", ())),
                created_at=getattr(span, "created_at", None),
                envelope=env,
                readable=env is not None,
            )
        )

    results = _plan(
        views,
        state,
        lambda refs: fetch_trajectory_items_tuple_rows(query_fn, refs),
        surface,
    )

    out = list(spans)
    for idx, (span, result) in enumerate(zip(spans, results, strict=True)):
        updates: dict[str, Any] = {}
        missing: set[str] = set()
        if result is not None:
            for side, text in result.texts.items():
                updates[_SIDE_FIELDS[side]] = text
            missing = {s for s, v in result.states.items() if v == CONTENT_MISSING}
            if hasattr(span, "content_state"):
                updates["content_state"] = tuple(
                    result.states.get(s, CONTENT_INLINE) for s in _SIDES
                )

        raw_extra = getattr(span, "attributes_extra", None)
        if isinstance(raw_extra, str) and _SENTINEL_MARKER in raw_extra:
            # A promoted attribute is never restored from a preview: the
            # sentinel is still removed, and the attribute stays absent.
            eff_in = (
                None
                if "in" in missing
                else updates.get("input", getattr(span, "input", None))
            )
            eff_out = (
                None
                if "out" in missing
                else updates.get("output", getattr(span, "output", None))
            )
            restored_extra = restore_promoted_in_attributes_extra(
                raw_extra,
                span_input=eff_in,
                span_output=eff_out,
                enabled=True,
                payload_encoding=str(
                    getattr(span, "payload_encoding", "") or ENCODING_INLINE
                ),
            )
            if restored_extra != raw_extra:
                updates["attributes_extra"] = restored_extra

        if updates:
            out[idx] = replace(span, **updates)

    return out


def content_unavailable_sides(obj: Any) -> list[str]:
    """``["input"]``, ``["output"]``, both or none: the sides of a hydrated
    row (dict or CHSpan) whose full content could not be read."""
    if isinstance(obj, Mapping):
        states = obj.get(CONTENT_STATE_KEY) or {}
        return [f for f in ("input", "output") if states.get(f) == CONTENT_MISSING]
    states = getattr(obj, "content_state", None) or ()
    return [
        f
        for f, s in zip(("input", "output"), states, strict=False)
        if s == CONTENT_MISSING
    ]


def mark_csv_unavailable_previews(rows: Iterable[dict[str, Any]]) -> None:
    """Prefix a missing side's preview with the fixed CSV marker, in place."""
    for row in rows:
        for field_name in content_unavailable_sides(row):
            value = row.get(field_name)
            text = (
                value
                if isinstance(value, str)
                else ("" if value is None else str(value))
            )
            if not text.startswith(CSV_UNAVAILABLE_PREFIX):
                row[field_name] = CSV_UNAVAILABLE_PREFIX + text


def raise_if_content_unavailable(objs: Iterable[Any], *, surface: str) -> None:
    """Fail closed for consumers that must never use a preview as content
    (evals, datasets, Insights, RCA)."""
    unavailable = [
        (getattr(o, "id", None) if not isinstance(o, Mapping) else o.get("id"), sides)
        for o in objs
        if (sides := content_unavailable_sides(o))
    ]
    if unavailable:
        raise TrajectoryContentUnavailable(
            f"trajectory content unavailable for {len(unavailable)} span(s)",
            span_ids=tuple(str(s or "") for s, _sides in unavailable),
            surface=surface,
        )


# What a display or worker record shows in place of a side whose full content
# could not be read: a fixed marker, never the stored preview.
CONTENT_UNAVAILABLE_TEXT = "[full content unavailable]"


def unavailable_sides(obj: Any) -> list[str]:
    """The sides of ``obj`` whose full content could not be read, in every
    shape a reader hands out: a hydrated ``CHSpan`` (``content_state``), a
    hydrated dict row (``_content_state``), or a UI/API payload that carries
    the ``content_unavailable`` list (``CHSpanReader.to_django_dict`` output,
    a span namespace built from it, or a ``span_context`` dict). Inline rows
    and fully hydrated rows give ``[]``."""
    if obj is None:
        return []
    sides = set(content_unavailable_sides(obj))
    marked = (
        obj.get(CONTENT_UNAVAILABLE_KEY)
        if isinstance(obj, Mapping)
        else getattr(obj, CONTENT_UNAVAILABLE_KEY, None)
    )
    if isinstance(marked, (list, tuple, set, frozenset)):
        sides.update(str(side) for side in marked if side in ("input", "output"))
    return [side for side in ("input", "output") if side in sides]


def require_full_content(
    span_or_spans: Any,
    *,
    consumer: str,
    sides: Iterable[str] | None = None,
) -> Any:
    """Fail closed for a consumer that must never use a preview as content
    (an LLM, an eval, a background job, an export).

    Raises ``TrajectoryContentUnavailable`` naming ``consumer`` (as its
    ``surface``) when any requested side of any given span is not full
    content. ``span_or_spans`` is one span/row/payload or an iterable of
    them; every shape ``unavailable_sides`` reads is accepted. ``sides``
    limits the check to the sides the consumer actually reads (default:
    input and output). Inline and fully hydrated spans pass unchanged, and
    the argument is returned so a call can wrap a read."""
    if span_or_spans is None:
        return span_or_spans
    wanted = {"input", "output"} if sides is None else set(sides)
    single = isinstance(span_or_spans, (Mapping, str, bytes)) or not isinstance(
        span_or_spans, Iterable
    )
    objs = [span_or_spans] if single else list(span_or_spans)
    refused: list[tuple[str, list[str]]] = []
    for obj in objs:
        missing = [side for side in unavailable_sides(obj) if side in wanted]
        if missing:
            span_id = obj.get("id") if isinstance(obj, Mapping) else None
            if span_id is None and not isinstance(obj, Mapping):
                span_id = getattr(obj, "id", None)
            refused.append((str(span_id or ""), missing))
    if refused:
        raise TrajectoryContentUnavailable(
            f"{consumer}: full trajectory content unavailable for "
            f"{len(refused)} span(s)",
            span_ids=tuple(span_id for span_id, _sides in refused),
            surface=consumer,
        )
    return span_or_spans
