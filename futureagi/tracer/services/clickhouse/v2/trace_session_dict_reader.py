"""trace_session_dict_reader — batch ``external_session_id`` lookups from the CH
``trace_sessions`` table (DESIGN §5.2, the Session-name reads cutover).

Why this exists
---------------
Before the CH-derived-dimensions migration the session list/detail builders
emitted ``session_name=None`` and the view back-filled it from PG
``TraceSession.name``. Once TraceSession's *external identity* moves to CH
(``trace_sessions`` RMT), the session's external id — the OTel ``session.id``
string the user passed — lives in that table keyed by
``trace_session_id`` (the span's OWN soft-id column), NOT in PG.

The session display name is then
``COALESCE(overlay.display_name, trace_sessions.external_session_id)``
(DESIGN §5.2): this module resolves the CH half (``external_session_id``); the
PG ``TraceSessionOverlay.display_name`` override is layered on top by the caller.

A CH read cannot run inside a PG queryset, so the read path resolves the
per-session ``trace_session_id`` in PG/CH-spans first (a plain column read, no FK
join), then calls this module to batch-resolve the
``{trace_session_id -> external_session_id}`` labels from CH and merges in Python.
This module is the CH half of that restructure — a sibling of
``end_user_dict_reader`` for the Session dimension.

Faithfulness to the old back-fill semantics (the parity contract)
-----------------------------------------------------------------
The old back-fill produced ``None`` whenever no PG ``TraceSession`` row matched
the span's ``trace_session_id``. We reproduce it: a session id with no live
curated row resolves to ``None`` exactly like the old PG miss did.

NOTE on the empty-string coercion: ``trace_sessions.external_session_id`` is a
non-null String (schema 018) populated from PG ``TraceSession.name`` (which is
``null=True``); the backfill/collector coerce PG NULL → ``''``. So a session
whose PG ``name`` was NULL surfaces ``''`` here, whereas the old back-fill (which
read ``name`` straight off the row) would surface ``None``. We normalize ``''`` →
``None`` so a name-less session renders identically OLD vs NEW. (A genuine
empty-string external id — none observed on the box — would also collapse to
``None``; accepted, the column is a display label.)

This module is read-only: a failure here is a real read error (parity reads must
surface problems, unlike the best-effort ingest dual-write), so it does NOT
swallow exceptions.

EXISTENCE + FIELDS (P3b step2 — the Slice C/D/E/F building block)
----------------------------------------------------------------
``resolve_external_session_ids`` above is *forward id → display label* only.
Step2 needs two MORE resolutions:

  • ``session_exists(project_id, trace_session_id)`` — does this id name a known
    session? Used by the annotation-queue / eval-dispatch validation branches
    (Slices C/E) that today do a PG ``TraceSession`` ``.get``/``.first`` — which
    404s a *net-new* session (no PG row post-flip) and a *straddler* queried by
    its NEW deterministic id.
  • ``resolve_session_fields(trace_session_ids)`` — the curated identity
    (``external_session_id``, ``first_seen``) PLUS the PG overlay
    (``bookmarked``, ``display_name``) for a batch of ids (Slices C/D).

Both read the ``trace_sessions`` TABLE (``FINAL``), **not** ``trace_sessions_dict``,
for two reasons the dict cannot satisfy: (a) the dict (schema 018) exposes only
``external_session_id`` — it has **no ``first_seen``**, which the fields read must
return; (b) the dict's ``LIFETIME(60,120)`` means a just-written net-new row is
invisible for up to 120 s, which would make an eval-dispatch existence check
flap. Reading the RMT with ``FINAL`` gives ``first_seen`` AND immediate
visibility of the collector's dual-write row. Both resolutions are **remap-aware**
(``id_remap_sql``): a straddler answers true / resolves to ONE unified entity
whether queried by its OLD curated id or its NEW deterministic id.

``resolve_session_fields`` is therefore NOT CH-only — it overlays PG
``TraceSessionOverlay`` (the UI-sourced ``bookmarked``/``display_name``, DESIGN
§5) by the **resolved** (old/survivor) ``trace_session_id``, exactly the
Score/annotation soft-id overlay pattern. (Keying the overlay by the resolved id
— not the input id — is load-bearing: a bookmark is written on the OLD PG id, so
a straddler queried by its NEW id must resolve to the old id BEFORE the overlay
lookup or the bookmark is silently missed.)
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import Any

import structlog

from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.id_remap_sql import (
    REMAP_ALIAS,
    resolved_id_expr,
    seeded_survivor_map_subquery,
)
from tracer.services.clickhouse.v2.query_settings import (
    application_read_settings,
    current_settings,
)

log = structlog.get_logger("ch25.trace_session_dict_reader")

# The id-remap TABLE (schema 019) that the existence/fields reads of
# ``trace_sessions`` (schema 018) resolve through. Unqualified names: resolved in
# the connection's configured database (CH25_DATABASE) — the single dev/test/prod
# switch, same rule as ``end_user_dict_reader``.
_SESSION_REMAP = "trace_session_id_remap"

# Column the external session id is read from.
_LABEL_ATTR = "external_session_id"

# Point-read settings for the bounded ``trace_sessions FINAL`` lookup: the bloom
# index on ``trace_session_id`` (018) is off under FINAL by default and is safe
# here because the id is the row's identity key. ``is_deleted`` carries no index
# and stays out of PREWHERE, so it is judged on a row's latest version.
# Performance only: the server-locked native client sends no settings.
_POINT_READ_SETTINGS = {
    "use_skip_indexes_if_final": 1,
    "optimize_move_to_prewhere_if_final": 0,
}

# Project ids one statement may bind. Parameters are inlined (about 40 bytes a
# UUID) and ClickHouse parses at most max_query_size (256 KiB) of a statement.
_MAX_BOUND_PROJECT_IDS = 4096

_client = None
_client_lock = threading.Lock()
# Per-thread cached client for non-empty settings contexts. Thread-local (not a
# module global) so a concurrent caller with a different settings key can never
# ``.close()`` a client another thread is mid-query on — ``_get_client`` returns
# the cached handle and the caller queries it outside ``_client_lock``, so a
# shared module-global client was a cross-thread close race. At most one live
# settings-client per thread; replaced (old closed) when that thread's key changes.
_settings_tls = threading.local()


def _get_client():
    """Lazily build + cache a clickhouse-connect client (mirrors
    ``end_user_dict_reader._get_client``; kept separate so a reset here can't
    disturb the enduser reader's or writer's cached handle).

    When ``ch_query_settings`` is active, returns a thread-local client keyed by
    the merged settings dict. Reuses it while this thread's key matches; closes
    and replaces this thread's cached client when the key changes. Thread-local,
    so a settings-client is never shared across threads and a concurrent caller
    with a different key cannot close a client this thread is mid-query on. The
    empty-settings path is unchanged."""
    cfg = get_v2_config()
    if cfg["server_enforced_readonly"]:
        global _client
        if _client is not None:
            return _client
        with _client_lock:
            if _client is None:
                from tracer.services.clickhouse.server_readonly import (
                    ServerEnforcedReadOnlyNativeClient,
                )

                _client = ServerEnforcedReadOnlyNativeClient(
                    host=cfg["host"],
                    port=cfg["tcp_port"],
                    username=cfg["user"],
                    password=cfg["password"] or "",
                    database=cfg["database"],
                    application_read=True,
                )
        return _client

    overrides = current_settings()
    if overrides:
        key = tuple(sorted(overrides.items()))
        client = getattr(_settings_tls, "client", None)
        if client is not None and getattr(_settings_tls, "key", None) == key:
            return client
        # Key changed or first use on this thread: close this thread's old
        # client and build a new one. Only ever touches this thread's client,
        # so no other thread's in-flight query can be closed out from under it.
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        from tracer.services.clickhouse.application_read_transport import (
            create_application_read_http_client,
        )

        client = create_application_read_http_client(
            host=cfg["host"],
            port=cfg["http_port"],
            username=cfg["user"],
            password=cfg["password"] or "",
            database=cfg["database"],
            send_receive_timeout=9.5,
            settings=overrides,
        )
        _settings_tls.client = client
        _settings_tls.key = key
        return client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            from tracer.services.clickhouse.application_read_transport import (
                create_application_read_http_client,
            )

            _client = create_application_read_http_client(
                host=cfg["host"],
                port=cfg["http_port"],
                username=cfg["user"],
                password=cfg["password"] or "",
                database=cfg["database"],
                send_receive_timeout=9.5,
            )
    return _client


def _reset_client() -> None:
    global _client
    with _client_lock:
        try:
            if _client is not None:
                _client.close()
        except Exception:
            pass
        _client = None
    # Settings-clients are thread-local; only the calling thread's is reachable.
    client = getattr(_settings_tls, "client", None)
    if client is not None:
        try:
            client.close()
        except Exception:
            pass
    _settings_tls.client = None
    _settings_tls.key = None


def resolve_external_session_ids(
    trace_session_ids: Iterable[object],
    *,
    timeout_ms: int | None = None,
    settings: dict | None = None,
    project_ids: Iterable[object] | None = None,
) -> dict[str, str | None]:
    """Batch-resolve ``{trace_session_id (str) -> external_session_id}`` from the
    CH ``trace_sessions`` table.

    • Input ids are coerced to ``str`` and de-duplicated; ``None``/empty are
      dropped (the caller maps those to a ``None`` label without a lookup).
    • An id with no live curated row maps to ``None`` (faithful to the old
      PG-name-miss → NULL).
    • A present-but-empty ``external_session_id`` (PG NULL ``name`` coerced to
      ``''`` on write) is normalized back to ``None`` so a name-less session
      renders identically OLD vs NEW.
    • ``project_ids``, when given, limits the lookup to those projects.
    • Returns ``{}`` for empty input (no CH round-trip).

    Every looked-up id is a key of the result. ``trace_sessions FINAL`` is read
    only for the given ids, never merged whole; no remap, like the dictionary
    lookup it replaces.
    """
    ids = {str(s) for s in trace_session_ids if s}
    if not ids:
        return {}
    if timeout_ms is not None and timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")

    params: dict[str, object] = {"ids": list(ids)}
    project_clause = ""
    scoped = tuple(sorted({str(p) for p in (project_ids or ()) if p}))
    if scoped:
        project_clause = " AND project_id IN %(project_ids)s"
        params["project_ids"] = scoped
    client = _get_client()
    try:
        result = client.query(
            (
                f"SELECT toString(trace_session_id), is_deleted, "
                f"{_LABEL_ATTR} "
                "FROM trace_sessions FINAL "
                f"WHERE trace_session_id IN %(ids)s{project_clause}"
            ),
            parameters=params,
            settings={
                **application_read_settings(
                    {**current_settings(), **(settings or {})},
                    timeout_ms=timeout_ms,
                ),
                **_POINT_READ_SETTINGS,
            },
        )
    except Exception:
        # A read error is real (parity must not silently degrade). Reset the
        # cached handle so a transient CH blip doesn't wedge it, then re-raise.
        _reset_client()
        raise

    # is_deleted is judged on the FINAL row, here rather than in WHERE.
    found = {row[0]: row[2] for row in result.result_rows if not row[1]}
    # Normalize the non-null-String '' (PG NULL name coerced on write) back to
    # None — matches the old back-fill that read NULL straight off PG.
    return {sid: found.get(sid) or None for sid in ids}


def _live_sessions_sql(columns: str, project_clause: str = "") -> str:
    """SQL of the CH resolution shared by ``session_exists`` +
    ``resolve_session_fields``: join each id of ``%(ids)s`` (``r.input_id``) to
    the live ``trace_sessions`` row it identifies (``s``, keyed by
    ``r.resolved_id``, its OLD/survivor id). An id with no such row has no row.

    Resolution (DESIGN §3 / ``id_remap_sql``) — ONE backbone for all three states:

      • historical (old id): no ``trace_session_id_remap`` match → resolves to
        itself → found as the ``trace_sessions`` row keyed by that old id.
      • straddler queried by NEW id: matches ``remap.new_id`` → resolves to its
        ``old_id`` (the still-primary curated key) → found, UNIFIED with the
        historical rows. Queried by the OLD id: no match → itself → same row.
      • net-new (deterministic id, collector dual-write): no remap row → resolves
        to itself → found as the ``trace_sessions`` row the dual-write keyed by
        that deterministic id.

    Reads ``trace_sessions FINAL`` (NOT the dict): immediate visibility of a
    just-dual-written net-new row + access to the table's own key. It is read
    only for the resolved ids (and ``project_clause``), never merged whole, and
    the remap expands only the groups the input ids touch. The ids are bound
    once: a caller's list is limited by the statement size.
    """
    resolved = resolved_id_expr("input_ids.sid")
    remap = seeded_survivor_map_subquery(
        _SESSION_REMAP, seed_cte="input_ids", seed_column="sid"
    )
    # Resolve new→old in a CTE that yields (input_id, resolved_id) as plain
    # columns, THEN join the curated rows on the resolved id as a plain column
    # equality — keeping the ``if(...)`` resolved expression OUT of the JOIN ON
    # (CH is finicky about expression-keyed joins; this is robust).
    return (
        "WITH input_ids AS (SELECT arrayJoin(%(ids)s::Array(UUID)) AS sid), "
        "r AS ("
        f"  SELECT input_ids.sid AS input_id, {resolved} AS resolved_id "
        "  FROM input_ids "
        f"  LEFT JOIN ({remap}) AS {REMAP_ALIAS} "
        f"  ON input_ids.sid = {REMAP_ALIAS}.any_id"
        ") "
        f"SELECT {columns} "
        "FROM r "
        "INNER JOIN ("
        "  SELECT ts.trace_session_id AS trace_session_id, "
        "    ts.project_id AS project_id, "
        "    ts.external_session_id AS external_session_id, "
        "    ts.first_seen AS first_seen, ts.is_deleted AS is_deleted "
        # `AS <alias> FINAL` (alias BEFORE FINAL) — the only order CH accepts;
        # `FINAL AS` is a syntax error.
        "  FROM trace_sessions AS ts FINAL "
        "  WHERE ts.trace_session_id IN (SELECT resolved_id FROM r)"
        f"  {project_clause}"
        ") AS s ON s.trace_session_id = r.resolved_id "
        "WHERE s.is_deleted = 0"
    )


def _read_live_sessions(query: str, params: dict[str, object]) -> list[Any]:
    """Rows of a ``_live_sessions_sql`` statement on the cached client."""
    client = _get_client()
    try:
        rows: list[Any] = client.query(
            query,
            parameters=params,
            settings={**current_settings(), **_POINT_READ_SETTINGS},
        ).result_rows
    except Exception:
        # A read error is real (parity must not silently degrade). Reset the
        # cached handle so a transient CH blip doesn't wedge it, then re-raise.
        _reset_client()
        raise
    return rows


def session_exists(project_id: object, trace_session_id: object) -> bool:
    """Return ``True`` iff ``trace_session_id`` names a known, live session in
    ``project_id`` — straddler-safe and net-new-aware (P3b step2, the Slice C/E
    validation building block).

    Replaces the PG ``TraceSession.objects.filter(id=…, project=…).exists()`` /
    ``.get`` existence checks that 404 a session with no PG row (every net-new
    session post-flip) or one queried by its NEW deterministic id (a straddler).

    ``True`` for: a historical session by its old id, a straddler by EITHER its
    old or its new id (both resolve to the one curated row via
    ``trace_session_id_remap``), and a net-new session by its deterministic id
    (the collector's ``trace_sessions`` dual-write row). ``False`` for an unknown
    id, a tombstoned (``is_deleted=1``) session, or a session in a DIFFERENT
    project (the surrogate id is globally unique, so this read is project-scoped
    to stop a cross-tenant existence leak).
    """
    if not trace_session_id or not project_id:
        return False

    # The resolution is project-agnostic (the id is globally unique); the project
    # is pinned on the row read so the check can't answer True for another
    # tenant's session.
    rows = _read_live_sessions(
        _live_sessions_sql("toString(r.resolved_id)", "AND ts.project_id = %(pid)s"),
        {"ids": [str(trace_session_id)], "pid": str(project_id)},
    )
    return bool(rows)


def resolve_session_fields(
    trace_session_ids: Iterable[object],
    *,
    project_id: str | None = None,
    project_ids: Iterable[object] | None = None,
    deadline: ReadDeadline | None = None,
    include_canonical_id: bool = False,
) -> dict[str, dict[str, object]]:
    """Batch-resolve ``{trace_session_id (str) -> {external_session_id,
    first_seen, project_id, bookmarked, display_name}}`` — the curated CH identity
    overlaid with the PG user fields (P3b step2, the Slice C/D building block).

    Replaces the PG ``TraceSession.objects.get(...)`` field reads that 404 a
    net-new / straddler-by-new-id session. The record unifies:

      • ``external_session_id`` / ``first_seen`` / ``project_id`` — from the CH
        ``trace_sessions`` RMT (``FINAL``), resolved through
        ``trace_session_id_remap`` so a straddler returns its (old) survivor row
        whether queried by old or new id, and a net-new session returns its
        dual-write row. ``project_id`` is the session's owning tenant (Slice D:
        the eval-context detail org-scopes on it and feeds it to
        ``session_trace_ids``, which has no other way to learn a net-new session's
        project).
      • ``bookmarked`` / ``display_name`` — overlaid from PG ``TraceSessionOverlay``
        (DESIGN §5), one cheap soft-id query keyed by the **resolved** id. A
        session with no overlay row → ``bookmarked=False`` / ``display_name=None``
        (the un-bookmarked, un-renamed default). The overlay is keyed by the
        OLD/survivor id, so a straddler's UI bookmark (written on the old PG id)
        is still found when the session is queried by its NEW id.

    Semantics:
      • Input ids are coerced to ``str`` + de-duplicated; ``None``/empty dropped.
      • A MISSING id (no live ``trace_sessions`` row) is **absent** from the
        result — the caller decides 404 (mirrors the old ``.get`` raising).
      • ``external_session_id`` ``''`` (PG NULL ``name`` coerced on write) is
        normalized back to ``None`` — same as ``resolve_external_session_ids``.
      • ``project_id`` is returned as a ``str``.
      • When several input ids resolve to the SAME survivor (straddler old+new
        both passed), each input id maps to its own copy of the one entity.
      • ``project_id`` / ``project_ids`` (optional kwargs): scope the WHERE to
        one or more already-authorized projects, pruning on
        the ``trace_sessions`` ORDER BY ``(project_id, trace_session_id)``
        sort-key prefix so an eval-path caller reads ~its own sessions instead
        of the whole table. A scope too large to bind in one statement is
        applied to the rows read instead: the same sessions resolve.
      • Returns ``{}`` for empty input (no CH round-trip).
    """
    ids = {str(s) for s in trace_session_ids if s}
    if not ids:
        return {}

    params: dict[str, object] = {"ids": list(ids)}
    project_clause = ""
    scope_rows = False
    if project_id and project_ids is not None:
        raise ValueError("project_id and project_ids are mutually exclusive")
    normalized_project_ids = {str(value) for value in (project_ids or ()) if value}
    if project_id:
        normalized_project_ids = {str(project_id)}
        params["pid"] = str(project_id)
        project_clause = "AND ts.project_id = %(pid)s"
    elif len(normalized_project_ids) > _MAX_BOUND_PROJECT_IDS:
        scope_rows = True
    elif normalized_project_ids:
        params["pids"] = tuple(sorted(normalized_project_ids))
        project_clause = "AND ts.project_id IN %(pids)s"
    # FINAL provides immediate visibility of the net-new dual-write row.
    query = _live_sessions_sql(
        "toString(r.input_id) AS input_id, "
        "toString(r.resolved_id) AS resolved_id, "
        "s.external_session_id AS external_session_id, "
        "s.first_seen AS first_seen, "
        "toString(s.project_id) AS project_id",
        project_clause,
    )
    if deadline is not None:
        # The ordinary reader's cached HTTP client owns a 9.5s socket timeout.
        # Picker label hydration instead uses the deadline-aware native service,
        # which narrows admission, socket, and server execution to the request's
        # remaining four-second wall (also on server-enforced-readonly lanes).
        from tracer.services.clickhouse.v2.query_service import (
            V2AnalyticsQueryService,
        )

        result = V2AnalyticsQueryService().execute_ch_query(
            query,
            params,
            timeout_ms=deadline.remaining_ms(),
            settings={
                "max_threads": 2,
                "max_result_rows": len(ids),
                "result_overflow_mode": "throw",
                "timeout_overflow_mode": "throw",
                **_POINT_READ_SETTINGS,
            },
        )
        result_rows = [
            (
                row["input_id"],
                row["resolved_id"],
                row["external_session_id"],
                row["first_seen"],
                row["project_id"],
            )
            for row in result.data
        ]
    else:
        result_rows = _read_live_sessions(query, params)

    out: dict[str, dict[str, object]] = {}
    resolved_by_input: dict[str, str] = {}
    for row in result_rows:
        input_id, resolved_id, external, first_seen, proj_id = row
        if scope_rows and str(proj_id) not in normalized_project_ids:
            continue
        resolved_by_input[input_id] = resolved_id
        record: dict[str, object] = {
            # '' (PG NULL name coerced on write) → None, parity with the old
            # PG-name read. Overlay defaults filled below.
            "external_session_id": external or None,
            "first_seen": first_seen,
            "project_id": proj_id,
            "bookmarked": False,
            "display_name": None,
        }
        if include_canonical_id:
            record["canonical_session_id"] = resolved_id
        out[input_id] = record

    if not out:
        return out

    # Overlay the PG user fields by the RESOLVED (old/survivor) id and the
    # resolved ClickHouse project_id — one query. Lazy import: this module is
    # otherwise CH-only and import-cycle-sensitive.
    from tracer.models.trace_session import TraceSessionOverlay

    survivor_ids = set(resolved_by_input.values())
    resolved_project_ids = {
        str(rec["project_id"]) for rec in out.values() if rec.get("project_id")
    }
    overlay_project_ids = (
        normalized_project_ids if normalized_project_ids else resolved_project_ids
    )
    overlay_by_key: dict[tuple[str, str], dict[str, object]] = {}
    overlay_queryset = TraceSessionOverlay.objects.filter(
        trace_session_id__in=survivor_ids
    )
    if overlay_project_ids:
        overlay_queryset = overlay_queryset.filter(project_id__in=overlay_project_ids)
    overlay_values_qs = overlay_queryset.values_list(
        "trace_session_id", "project_id", "bookmarked", "display_name"
    )
    from django.db import DatabaseError, connection, transaction

    from tracer.services.postgres_read_policy import (
        ApplicationPostgresReadError,
        application_postgres_reads,
    )

    try:
        with application_postgres_reads(
            connection=connection,
            atomic=transaction.atomic,
            check_request=deadline.remaining_ms if deadline is not None else None,
            read_only=True,
        ):
            overlay_rows = list(overlay_values_qs)
    except DatabaseError as exc:
        raise ApplicationPostgresReadError(
            "Session-label PostgreSQL read unavailable"
        ) from exc

    for tsid, ov_project_id, bookmarked, display_name in overlay_rows:
        overlay_by_key[(str(tsid), str(ov_project_id))] = {
            "bookmarked": bool(bookmarked),
            "display_name": display_name,
        }

    for input_id, record in out.items():
        ov = overlay_by_key.get(
            (resolved_by_input[input_id], str(record["project_id"]))
        )
        if ov is not None:
            record["bookmarked"] = ov["bookmarked"]
            record["display_name"] = ov["display_name"]
    return out
