"""end_user_dict_reader — batch ``user_id`` label lookups from the CH
``end_users`` table (DESIGN §4.3, the EndUser reads cutover).

Why this exists
---------------
Before the CH-derived-dimensions migration, callers resolved an EndUser's
external ``user_id`` label by traversing the PG ``ObservationSpan.end_user`` FK
into ``tracer_enduser`` (``end_user__user_id``). Once EndUser moves to CH, the PG
``tracer_enduser`` table is gone, so the label now lives in the CH ``end_users``
table keyed by ``end_user_id`` (the span's OWN soft-id column).

A CH read cannot run inside a PG queryset, so the read paths that used a
correlated ``Subquery``/``OuterRef`` must RESTRUCTURE: resolve the per-entity
``end_user_id`` in PG (a plain column read, no FK join), then call this module to
batch-resolve the ``{end_user_id -> user_id}`` labels from CH, and merge in
Python. This module is the CH half of that restructure.

The forward lookups read ``end_users FINAL`` directly, bounded to the looked-up
ids (and the caller's projects when given), instead of the full-table
``end_users_dict``: no in-memory copy of every tenant's users, and a fresh row
is visible at once.

Faithfulness to the old FK semantics (the parity contract)
----------------------------------------------------------
The old ``Subquery(...values("end_user__user_id"))`` yields **NULL** in three
cases: the span's ``end_user_id`` is NULL, the FK points at a row that does not
exist (``db_constraint=False`` allows orphans), or the joined ``user_id`` is
NULL. We reproduce exactly:

  • Callers never pass a NULL ``end_user_id`` here (they map it to ``None``
    label without calling this module), covering the first case.
  • A present ``end_user_id`` with no live curated row maps to ``None``, exactly
    like the FK miss did.

This module is read-only and best-effort-free: a failure here is a real read
error (unlike the ingest dual-write, parity reads must surface problems), so it
does NOT swallow exceptions.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable

import structlog

from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.id_remap_sql import (
    bounded_survivor_map_subquery,
    resolved_id_expr,
)
from tracer.services.clickhouse.v2.query_settings import (
    application_read_settings,
    current_settings,
)

log = structlog.get_logger("ch25.end_user_dict_reader")

# Point-read settings for the bounded ``end_users FINAL`` lookup. The bloom index
# on ``end_user_id`` (017) is off under FINAL by default; it is safe here because
# the id is the row's identity key. ``is_deleted`` is filtered in Python after
# FINAL so no index on it can prune the granule holding a row's latest version.
# Performance only: the server-locked native client sends no settings.
_POINT_READ_SETTINGS = {
    "use_skip_indexes_if_final": 1,
    "optimize_move_to_prewhere_if_final": 0,
}

# Sentinel distinguishing "user_id_type filter omitted" (match on user_id alone)
# from an explicit ``user_id_type=None`` (match the NULL/'' type). A bare default
# of ``None`` could not tell the two apart — and they mean different SQL.
_UNSET = object()

_client = None
_client_lock = threading.Lock()


def _get_client():
    """Lazily build + cache a clickhouse-connect client (mirrors
    ``curated_writer._get_client``; kept separate so a reset here can't disturb
    the writer's cached handle)."""
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            cfg = get_v2_config()
            if cfg["server_enforced_readonly"]:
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
            else:
                from tracer.services.clickhouse.application_read_transport import (
                    create_application_read_http_client,
                )

                _client = create_application_read_http_client(
                    host=cfg["host"],
                    port=cfg["http_port"],
                    username=cfg["user"],
                    password=cfg["password"] or "",
                    database=cfg["database"],
                    # Finite initialization only; application response reads
                    # have no statement cutoff after the client is initialized.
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


def _project_ids(project_ids: Iterable[object] | None) -> tuple[str, ...]:
    return tuple(sorted({str(p) for p in (project_ids or ()) if p}))


def _lookup_curated(
    ids: set[str],
    columns: tuple[str, ...],
    *,
    project_ids: Iterable[object] | None,
    settings: dict,
) -> dict[str, tuple]:
    """``{input end_user_id -> (column values...)}`` for the live curated rows.

    The lookup id is resolved new→old through ``end_user_id_remap`` (a new-id
    span is not a key of the OLD-keyed ``end_users``); the returned key stays the
    ORIGINAL input id so callers key by the id they passed. Pre-flip no id
    matches a ``new_id``, so the resolved id is the input id. ``end_users FINAL``
    is read only for the resolved ids (and ``project_ids`` when given), so it
    never merges the whole table. An id with no live row is absent.
    """
    resolved = resolved_id_expr("ids.eid")
    bounded_map = bounded_survivor_map_subquery(
        "end_user_id_remap", candidate_param="ids"
    )
    params: dict[str, object] = {"ids": list(ids)}
    project_clause = ""
    scoped = _project_ids(project_ids)
    if scoped:
        project_clause = "AND project_id IN %(project_ids)s "
        params["project_ids"] = scoped
    selected = ", ".join(f"eu.{c}" for c in columns)
    inner = ", ".join(columns)
    client = _get_client()
    try:
        result = client.query(
            (
                f"WITH r AS ("
                f"  SELECT ids.eid AS input_id, {resolved} AS resolved_id "
                f"  FROM (SELECT arrayJoin(%(ids)s::Array(UUID)) AS eid) AS ids "
                f"  LEFT JOIN ({bounded_map}) AS id_remap ON ids.eid = id_remap.any_id"
                f") "
                f"SELECT toString(r.input_id), eu.is_deleted, {selected} "
                f"FROM r "
                f"INNER JOIN ("
                f"  SELECT end_user_id, is_deleted, {inner} "
                "  FROM end_users FINAL "
                f"  WHERE end_user_id IN (SELECT resolved_id FROM r) "
                f"  {project_clause}"
                f") AS eu ON eu.end_user_id = r.resolved_id"
            ),
            parameters=params,
            settings={**settings, **_POINT_READ_SETTINGS},
        )
    except Exception:
        # A read error is real (parity must not silently degrade). Reset the
        # cached handle so a transient CH blip doesn't wedge it, then re-raise.
        _reset_client()
        raise
    # is_deleted is judged on the FINAL row, here rather than in WHERE.
    return {row[0]: tuple(row[2:]) for row in result.result_rows if not row[1]}


def resolve_user_ids(
    end_user_ids: Iterable[object],
    *,
    project_ids: Iterable[object] | None = None,
) -> dict[str, str | None]:
    """Batch-resolve ``{end_user_id (str) -> user_id label}`` from the CH
    ``end_users`` table.

    • Input ids are coerced to ``str`` and de-duplicated; ``None``/empty are
      dropped (the caller maps those to a ``None`` label without a lookup).
    • An id with no live curated row maps to ``None`` (faithful to the old
      FK-miss → NULL).
    • ``project_ids``, when given, limits the lookup to those projects.
    • Returns ``{}`` for empty input (no CH round-trip).

    Every looked-up id is a key of the result.
    """
    ids = {str(e) for e in end_user_ids if e}
    if not ids:
        return {}

    found = _lookup_curated(
        ids, ("user_id",), project_ids=project_ids, settings=current_settings()
    )
    return {eid: found[eid][0] if eid in found else None for eid in ids}


def resolve_end_user_fields(
    end_user_ids: Iterable[object],
    *,
    timeout_ms: int | None = None,
    settings: dict | None = None,
    project_ids: Iterable[object] | None = None,
) -> dict[str, dict[str, str | None]]:
    """Batch-resolve ``{end_user_id (str) -> {user_id, user_id_type,
    user_id_hash}}`` from the CH ``end_users`` table — the curated fields the
    session-detail read (``_fetch_end_user_info``) used to traverse the PG
    ``ObservationSpan.end_user`` FK for (DESIGN §4.3, §5.2).

    Faithfulness to the old ``end_user__user_id``/``__user_id_type``/
    ``__user_id_hash`` FK reads (the parity contract):

    • An id with no live curated row (orphan) → every field ``None``, exactly
      like the old FK miss.
    • ``user_id`` and ``user_id_hash`` are non-null String columns: the writer
      coerces PG NULL → ``''`` (schema 017 / ``curated_writer``). The old FK read
      surfaced those NULLs as ``None``, so we normalize ``''`` → ``None`` here to
      match. (A genuine empty-string value would also collapse to ``None`` —
      accepted; both are display labels and the case is unobserved on the box.)
    • ``user_id_type`` is ``Nullable(String)``, so None-vs-``''`` round-trips
      faithfully — it is **NOT** normalized (a row with a genuine ``''`` type
      must stay ``''`` to match the old FK value, NOT collapse to ``None``).

    • Input ids are coerced to ``str`` and de-duplicated; ``None``/empty are
      dropped (the caller maps those to an all-``None`` record without a lookup).
    • ``project_ids``, when given, limits the lookup to those projects.
    • Returns ``{}`` for empty input (no CH round-trip). Every looked-up id is a
      key of the result.
    """
    ids = {str(e) for e in end_user_ids if e}
    if not ids:
        return {}
    if timeout_ms is not None and timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")

    found = _lookup_curated(
        ids,
        ("user_id", "user_id_type", "user_id_hash"),
        project_ids=project_ids,
        settings=application_read_settings(
            {**current_settings(), **(settings or {})},
            timeout_ms=timeout_ms,
        ),
    )
    out: dict[str, dict[str, str | None]] = {}
    for eid in ids:
        user_id, user_id_type, user_id_hash = found.get(eid, (None, None, None))
        out[eid] = {
            # NULL hash/user_id coerced to '' on write → back to None (parity
            # with the old FK-NULL). user_id_type is Nullable end-to-end → keep
            # the stored value verbatim (None stays None, '' stays '').
            "user_id": user_id or None,
            "user_id_type": user_id_type,
            "user_id_hash": user_id_hash or None,
        }
    return out


def resolve_end_user_ids_by_user_id(
    user_id: object,
    *,
    project_id: object | None = None,
    organization_id: object | None = None,
    user_id_type: object | None = _UNSET,
    timeout_ms: int | None = None,
    settings: dict | None = None,
) -> list[str]:
    """Reverse-resolve a human ``user_id`` label → the curated ``end_user_id``
    SET from the CH ``end_users`` RMT (the state-robust reverse lookup,
    PG_ORM_READ_MIGRATION §"The state-robust reverse-resolve pattern").

    This is the CH replacement for the PG ``EndUser.objects.get/filter(
    user_id=…, project_id=…/organization=…)`` natural-key→surrogate lookups that
    go STALE for a NET-NEW user post-step2 (no PG row is ever written for an
    identity first seen after the ingest ``get_or_create`` is dropped). Reading
    the curated ``end_users`` dimension instead catches all three post-flip
    cases in ONE query, with NO ``deterministic_id`` compute (so it works for a
    ``user_id``-only filter where ``user_id_type`` is unavailable):

      • historical user — its OLD-id ``end_users`` row,
      • net-new user — its post-flip deterministic-id ``end_users`` row (rides
        the best-effort ingest dual-write; filterable a few seconds late),
      • straddler — BOTH rows pre-consolidation-sweep, the survivor after.

    The returned ids are the CURATED keys (OLD pre-sweep, survivor post-sweep).
    Callers feed them to a spans filter that resolves each span's stored
    ``end_user_id`` new→old via ``end_user_id_remap`` and matches THIS set
    (``resolved_id_expr(end_user_id) IN <set>``): a historical/net-new span
    (no remap entry) resolves to itself and matches its own curated id; a
    straddler's new-id span resolves to the old id and matches. This is exactly
    the id-set the committed ``filters._build_enduser_string_condition`` builds
    inline — exposed here so a VIEW-level resolve (which cannot embed a CH
    subquery in a PG queryset) gets the same state-robust semantics. NO remap
    is applied HERE: ``end_users`` already holds the curated keys; the remap
    belongs on the SPANS side at filter time.

    Scope (mirrors the PG queries' ``project_id`` / ``organization`` scoping —
    ``end_users`` carries BOTH columns, schema 017): pass ``project_id`` for the
    project-scoped lookup (1265/2768), or ``organization_id`` for the org-wide
    session view's cross-project user filter (2014, org-scope mode), or both
    (2014, project mode). At least one MUST be given — an unscoped reverse
    lookup would leak ids across tenants; a missing scope raises ``ValueError``.

    Parameters
    ----------
    user_id : the external user-id string (coerced to ``str``).
    project_id : optional project UUID scope.
    organization_id : optional organization UUID scope.
    user_id_type : when supplied (including ``None``), adds an exact
        ``user_id_type`` match — ``None``/``''`` map to the SQL ``''`` the
        writer stores for a NULL type (schema 017 coerces NULL→'' on write), so
        a typed filter round-trips faithfully. OMIT it (the default) to match
        on ``user_id`` ALONE across every type — the common product filter,
        and the form that avoids the ``user_id_type``-availability trap.

    Returns a de-duplicated ``list[str]`` of ``end_user_id`` values (``[]`` when
    nothing matches — the caller treats that as "no such user", an EMPTY id-set
    that filters to zero rows). Read-only and NOT best-effort: a CH failure is a
    real read error and re-raises (parity reads must surface problems).
    """
    if project_id is None and organization_id is None:
        raise ValueError(
            "resolve_end_user_ids_by_user_id requires project_id and/or "
            "organization_id (an unscoped reverse lookup would cross tenants)"
        )
    if user_id is None or str(user_id) == "":
        return []
    if timeout_ms is not None and timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")

    client = _get_client()
    if timeout_ms is not None:
        # The readonly=1 native adapter must omit every query setting, including
        # max_execution_time. Returning an empty ID set after silently dropping
        # the caller's hard deadline would make the user detail page lie. Fail
        # as a typed budget error so the API reports a retryable unavailable
        # read instead.
        from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
        from tracer.services.clickhouse.server_readonly import (
            ServerEnforcedReadOnlyNativeClient,
        )

        if isinstance(client, ServerEnforcedReadOnlyNativeClient):
            raise ReadDeadlineExceeded(
                "server-locked end-user lookup cannot enforce request deadline"
            )
    conds = ["user_id = %(uid)s", "is_deleted = 0"]
    params: dict[str, object] = {"uid": str(user_id)}
    if project_id is not None:
        conds.append("project_id = %(pid)s")
        params["pid"] = str(project_id)
    if organization_id is not None:
        conds.append("organization_id = %(oid)s")
        params["oid"] = str(organization_id)
    if user_id_type is not _UNSET:
        # NULL/'' type → the '' the writer stores for a PG-NULL type (017).
        conds.append("user_id_type = %(utype)s")
        params["utype"] = "" if user_id_type in (None, "") else str(user_id_type)
    where = " AND ".join(conds)
    try:
        query_kwargs = {"parameters": params}
        query_kwargs["settings"] = application_read_settings(
            {**current_settings(), **(settings or {})},
            timeout_ms=timeout_ms,
        )
        result = client.query(
            f"SELECT DISTINCT toString(end_user_id) FROM end_users FINAL WHERE {where}",
            **query_kwargs,
        )
    except Exception:
        _reset_client()
        raise

    return [row[0] for row in result.result_rows if row[0]]
