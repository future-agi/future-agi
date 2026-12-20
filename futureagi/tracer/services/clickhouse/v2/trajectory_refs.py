"""Content refs: one side's stored text plus what hydrating it needs.

Some readers do not select a span row; they select one side's text as a
value inside an aggregate (a session's first message, a trace's first LLM
input, an eval row's excerpt). On an items_v1 span that value is a preview.
While the read state projects pointers, such a reader selects a content ref
in its place: ``content_ref_sql`` is one tuple holding the stored text and
the span's pointers, and travels through ``argMin`` / ``argMax`` /
``groupArray`` exactly as the text did, so the chosen row is the same. The
reader then turns each ref back into text here, in one batched items read,
before any consumer sees it.

- ``hydrate_refs`` rebuilds the full side, as ``hydrate_span_dicts`` does.
- ``hydrate_ref_prefixes`` rebuilds only the first ``limit`` bytes or code
  points, reading the side's items in slot order and stopping once the
  prefix is complete. Each item it uses is checked against its own hash
  (``item_hash`` is the digest prefix of the item's content), and a side it
  rebuilds completely is checked against the envelope's checksum too.

Values are decoded by shape, never by re-reading the read state: a plain
string is inline text. A missing side keeps its preview and is reported as
``missing`` (RD-4); items that a freshly written span points at but that are
not visible yet raise ``TrajectoryHydrationUnavailable`` (retry).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tracer.services.clickhouse.v2 import trajectory_hydration as th

logger = logging.getLogger(__name__)

REF_WIDTH = 8
_INPUT = "input"
_OUTPUT = "output"
_SIDE_KEYS = {_INPUT: "in", _OUTPUT: "out"}


def content_ref_sql(
    column: str, alias: str = "", *, text_sql: str = "", encoding_sql: str = ""
) -> str:
    """A tuple of the side's stored text and its pointers.

    ``(text, project_id, payload_encoding, payload_envelope, item_scope_id,
    hashes, tool_hashes, created_at)``; ``text_sql`` replaces the text (for
    a reader that selects a substring of it) and ``encoding_sql`` the
    encoding (a reader whose value does not always come from the column
    says 'inline' for the rows where it does not). Only emitted while the
    read state projects pointers: the columns do not exist before 040.
    """
    if column not in _SIDE_KEYS:
        raise ValueError(f"content refs exist for input and output, not {column!r}")
    a = f"{alias}." if alias else ""
    if column == _INPUT:
        hashes, tools = f"{a}input_item_hashes", f"{a}tool_def_hashes"
    else:
        hashes, tools = f"{a}output_item_hashes", "emptyArrayString()"
    text = text_sql or f"{a}{column}"
    encoding = encoding_sql or f"{a}payload_encoding"
    return (
        f"tuple({text}, toString({a}project_id), {encoding}, "
        f"{a}payload_envelope, {a}item_scope_id, {hashes}, {tools}, "
        f"{a}created_at)"
    )


def is_content_ref(value: Any) -> bool:
    return isinstance(value, (tuple, list)) and len(value) == REF_WIDTH


def ref_text(value: Any) -> Any:
    """The stored text of a ref, or the value itself when it is not one."""
    return value[0] if is_content_ref(value) else value


@dataclass(frozen=True)
class SideText:
    """One side's text and its content state (inline / hydrated / missing)."""

    text: Any
    state: str

    @property
    def missing(self) -> bool:
        return self.state == th.CONTENT_MISSING


def _one_side_envelope(raw: Any, side_key: str) -> Any:
    """The envelope with only ``side_key``'s template, so hydrating one side
    never reads the other side's items. An unreadable envelope is passed on
    as is (the hydrator reports it)."""
    parsed = th._parse_envelope(raw)
    if parsed is None:
        return raw or "\x00unreadable"
    kept = {"v": parsed.get("v")}
    if side_key in parsed:
        kept[side_key] = parsed[side_key]
    return kept


def _uuid_text(value: object) -> str:
    return str(value).strip().lower()


def _allowed_projects(
    project_id: str | None = None,
    project_ids: Iterable[str] | None = None,
) -> frozenset[str] | None:
    """Normalize caller-authorized project ids, matching ``_ReadScope.of``.

    Returns ``None`` only when neither ``project_id`` nor ``project_ids`` is
    supplied. An explicitly supplied empty ``project_id`` or empty
    ``project_ids`` returns an empty frozenset (fail-closed).
    """
    allowed: frozenset[str] | None = None
    if project_id is not None:
        cleaned = _uuid_text(project_id)
        allowed = frozenset({cleaned}) if cleaned else frozenset()
    if project_ids is not None:
        listed = frozenset(
            cleaned
            for pid in project_ids
            if pid is not None and (cleaned := _uuid_text(pid))
        )
        allowed = listed if allowed is None else allowed & listed
    return allowed


def _project_allowed(ref_project_id: object, allowed: frozenset[str] | None) -> bool:
    if allowed is None:
        return True
    if ref_project_id is None:
        return False
    cleaned = _uuid_text(ref_project_id)
    if not cleaned:
        return False
    return cleaned in allowed


def _log_scope_violation(
    ref_project_id: object, allowed: frozenset[str], surface: str
) -> None:
    logger.error(
        "trajectory_hydration_scope_violation span_id=%s project_id=%s "
        "allowed_project_ids=%s surface=%s",
        "",
        ref_project_id,
        sorted(allowed),
        surface,
    )


def _ref_row(value: Sequence[Any], column: str) -> dict[str, Any]:
    text, project_id, encoding, envelope, scope, hashes, tools, created_at = value
    side_key = _SIDE_KEYS[column]
    return {
        "id": None,
        "project_id": str(project_id or ""),
        "payload_encoding": encoding,
        "payload_envelope": _one_side_envelope(envelope, side_key),
        "item_scope_id": str(scope or ""),
        "input_item_hashes": list(hashes or ()) if column == _INPUT else [],
        "tool_def_hashes": list(tools or ()) if column == _INPUT else [],
        "output_item_hashes": list(hashes or ()) if column == _OUTPUT else [],
        "created_at": created_at,
        column: text,
    }


def hydrate_refs(
    values: Sequence[Any],
    *,
    column: str,
    query_fn: Callable[[str, dict[str, Any]], list[dict[str, Any]]],
    state: th.TrajectoryReadState,
    surface: str,
    project_id: str | None = None,
    project_ids: Iterable[str] | None = None,
) -> list[SideText]:
    """The full text of every value, in order (one batched items read).

    Plain values and refs of non-items_v1 rows are inline. ZERO items
    queries when no ref is items_v1. When ``project_id`` / ``project_ids``
    is provided, refs outside the caller's project scope are never fetched
    and are marked ``CONTENT_MISSING``. Raises
    ``TrajectoryHydrationUnavailable`` as ``hydrate_span_dicts`` does.
    """
    allowed = _allowed_projects(project_id, project_ids)
    out: list[SideText] = []
    rows: list[dict[str, Any]] = []
    positions: list[int] = []
    for index, value in enumerate(values):
        out.append(SideText(ref_text(value), th.CONTENT_INLINE))
        if (
            is_content_ref(value)
            and value[2] == th.ENCODING_ITEMS_V1
            and state.projects_pointers
        ):
            if not _project_allowed(value[1], allowed):
                assert allowed is not None
                _log_scope_violation(value[1], allowed, surface)
                out[index] = SideText(ref_text(value), th.CONTENT_MISSING)
                continue
            rows.append(_ref_row(value, column))
            positions.append(index)
    if not rows:
        return out
    th.hydrate_span_dicts(
        rows,
        query_fn,
        attr_key="\x00no_attributes",
        state=state,
        surface=surface,
    )
    for index, row in zip(positions, rows, strict=True):
        side_state = (row.get(th.CONTENT_STATE_KEY) or {}).get(
            column, th.CONTENT_INLINE
        )
        out[index] = SideText(row.get(column), side_state)
    return out


# --------------------------------------------------------------------------- #
# Prefixes
# --------------------------------------------------------------------------- #
UNIT_BYTES = "bytes"
UNIT_CHARS = "chars"
PREFIX_FIRST_BATCH = 8


def _measure(text: str, unit: str) -> int:
    return len(text.encode("utf-8")) if unit == UNIT_BYTES else len(text)


def cut_prefix(text: str, limit: int, unit: str) -> Any:
    """``text`` cut as ClickHouse cuts it.

    ``chars``: ``substringUTF8(text, 1, limit)``, the first ``limit`` code
    points. ``bytes``: ``substring(text, 1, limit)``, the first ``limit``
    bytes; a cut through a code point is not valid UTF-8, and the native
    driver then returns the raw bytes instead of a string, so the same is
    returned here.
    """
    if unit == UNIT_CHARS:
        return text[:limit]
    raw = text.encode("utf-8")[:limit]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


@dataclass
class _Prefix:
    index: int
    view: Any
    side_key: str
    gaps: list[str]
    refs: list[str]
    parts: list[str]
    size: int
    pos: int = 0
    done: bool = False
    failure: str = ""

    @property
    def open(self) -> bool:
        return not (self.done or self.failure)


def _prefix_ref_key(view: Any, prefixed: str) -> tuple[str, str, str]:
    scope, raw = th._resolve_scope_and_hash(prefixed, view.item_scope_id)
    return (view.project_id, scope, raw)


def hydrate_ref_prefixes(
    values: Sequence[Any],
    *,
    column: str,
    limit: int,
    unit: str,
    query_fn: Callable[[str, dict[str, Any]], list[dict[str, Any]]],
    state: th.TrajectoryReadState,
    surface: str,
    first_batch: int = PREFIX_FIRST_BATCH,
    project_id: str | None = None,
    project_ids: Iterable[str] | None = None,
) -> list[SideText]:
    """The first ``limit`` bytes or code points of every value's full text.

    An inline value is returned as stored (the reader cut it in SQL). For a
    compacted side, the leading ``first_batch`` slots are fetched first and
    the batch doubles while a prefix is still short, so a long conversation
    reads only the items its prefix needs. The prefix is exactly the cut of
    the full text: every item used must match its hash, and a side rebuilt
    to its end must match the envelope checksum.
    """
    if unit not in (UNIT_BYTES, UNIT_CHARS) or limit < 0:
        raise ValueError("prefix needs a unit of bytes or chars and limit >= 0")
    side_key = _SIDE_KEYS[column]
    allowed = _allowed_projects(project_id, project_ids)
    out: list[SideText] = [SideText(ref_text(v), th.CONTENT_INLINE) for v in values]
    pending: list[_Prefix] = []
    for index, value in enumerate(values):
        if not (
            is_content_ref(value)
            and value[2] == th.ENCODING_ITEMS_V1
            and state.projects_pointers
        ):
            continue
        if not _project_allowed(value[1], allowed):
            assert allowed is not None
            _log_scope_violation(value[1], allowed, surface)
            out[index] = SideText(ref_text(value), th.CONTENT_MISSING)
            continue
        row = _ref_row(value, column)
        env = th._parse_envelope(value[3])
        view = th._RowView(
            project_id=row["project_id"],
            item_scope_id=row["item_scope_id"],
            span_id=None,
            input_hashes=row["input_item_hashes"],
            output_hashes=row["output_item_hashes"],
            tool_hashes=row["tool_def_hashes"],
            created_at=row["created_at"],
            envelope=env,
            readable=env is not None,
        )
        if env is None:
            out[index] = SideText(value[0], th.CONTENT_MISSING)
            th._report_content_unavailable(
                "unreadable_envelope",
                surface=surface,
                project_id=view.project_id,
                span_id="",
                side=side_key,
            )
            continue
        shape = env.get(side_key)
        if shape is None:
            # A readable envelope without the side: the column is the text.
            continue
        if not state.fetches_items:
            out[index] = SideText(value[0], th.CONTENT_MISSING)
            continue
        hashes = view.input_hashes if column == _INPUT else view.output_hashes
        tools = view.tool_hashes if column == _INPUT else None
        refs = th._side_slot_refs(shape, hashes, tools)
        if refs is None:
            out[index] = SideText(value[0], th.CONTENT_MISSING)
            _warn(view, side_key, "invalid_template", surface)
            continue
        gaps = list(shape["g"])
        prefix = _Prefix(
            index=index,
            view=view,
            side_key=side_key,
            gaps=gaps,
            refs=refs,
            parts=[gaps[0]],
            size=_measure(gaps[0], unit),
        )
        if prefix.size >= limit:
            prefix.done = True
        pending.append(prefix)

    batch = max(1, int(first_batch))
    resolved: dict[tuple[str, str, str], str] = {}
    asked: set[tuple[str, str, str]] = set()
    while any(p.open for p in pending):
        wanted: list[tuple[str, str, str]] = []
        for p in pending:
            if not p.open:
                continue
            for prefixed in p.refs[p.pos : p.pos + batch]:
                key = _prefix_ref_key(p.view, prefixed)
                if key not in asked:
                    asked.add(key)
                    wanted.append(key)
        if wanted:
            resolved.update(th.fetch_trajectory_items_dict_rows(query_fn, wanted))
            batch *= 2
        progressed = _advance_all(pending, resolved, asked, limit, unit)
        if not wanted and not progressed:
            break
    for p in pending:
        if p.open:
            p.failure = "missing_items"

    now = datetime.now(UTC)
    fresh_missing = [
        p
        for p in pending
        if p.failure == "missing_items" and th._is_fresh(p.view.created_at, now)
    ]
    if fresh_missing:
        logger.warning(
            "trajectory_hydration_items_not_visible spans=%s project_id=%s "
            "side=%s surface=%s",
            len(fresh_missing),
            fresh_missing[0].view.project_id,
            side_key,
            surface,
        )
        raise th.TrajectoryHydrationUnavailable("items_not_yet_visible")
    for p in pending:
        stored = ref_text(values[p.index])
        if p.failure:
            out[p.index] = SideText(stored, th.CONTENT_MISSING)
            _warn(p.view, side_key, p.failure, surface)
            continue
        text = "".join(p.parts)
        out[p.index] = SideText(cut_prefix(text, limit, unit), th.CONTENT_HYDRATED)
    return out


def _advance_all(
    pending: Iterable[_Prefix],
    resolved: Mapping[tuple[str, str, str], str],
    asked: set[tuple[str, str, str]],
    limit: int,
    unit: str,
) -> bool:
    """Append every known slot of every open prefix; True if any moved.

    A slot whose item was asked for and not returned fails the side
    (``missing_items``); one not asked for yet waits for the next round."""
    progressed = False
    for p in pending:
        if not p.open:
            continue
        while p.pos < len(p.refs):
            key = _prefix_ref_key(p.view, p.refs[p.pos])
            content = resolved.get(key)
            if content is None:
                if key in asked:
                    p.failure = "missing_items"
                break
            if th.payload_checksum(content) != key[2]:
                p.failure = "checksum_mismatch"
                break
            gap = p.gaps[p.pos + 1]
            p.parts.append(content)
            p.parts.append(gap)
            p.size += _measure(content, unit) + _measure(gap, unit)
            p.pos += 1
            progressed = True
            if p.size >= limit:
                p.done = True
                break
        if p.open and p.pos == len(p.refs):
            # Rebuilt to its end: the whole side must match its checksum.
            shape = (p.view.envelope or {}).get(p.side_key) or {}
            if th.payload_checksum("".join(p.parts)) == shape.get("x"):
                p.done = True
            else:
                p.failure = "checksum_mismatch"
            progressed = True
    return progressed


def _warn(view: Any, side_key: str, reason: str, surface: str) -> None:
    logger.warning(
        th._SIDE_FAILURE_EVENTS.get(reason, th._SIDE_FAILURE_EVENTS["missing_items"]),
        side_key,
        view.project_id,
        "",
        view.item_scope_id,
        surface,
    )
    th._report_content_unavailable(
        reason, surface=surface, project_id=view.project_id, span_id="", side=side_key
    )


# --------------------------------------------------------------------------- #
# The items read, on an analytics executor
# --------------------------------------------------------------------------- #
def analytics_items_query(
    analytics: Any,
    *,
    timeout_ms: Callable[[], int | None] | int | None = None,
    base_settings: Mapping[str, Any] | None = None,
) -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
    """An items query callback on ``analytics.execute_ch_query``: one
    thread, a 10 s server timeout and ``max_result_rows = pairs + 1``
    (``items_query_settings``), under the caller's deadline."""

    def run(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        remaining = timeout_ms() if callable(timeout_ms) else timeout_ms
        result = analytics.execute_ch_query(
            sql,
            params,
            timeout_ms=remaining,
            settings=th.items_query_settings(params, base_settings),
        )
        return list(result.data or [])

    return run


__all__ = [
    "PREFIX_FIRST_BATCH",
    "REF_WIDTH",
    "SideText",
    "UNIT_BYTES",
    "UNIT_CHARS",
    "analytics_items_query",
    "content_ref_sql",
    "cut_prefix",
    "hydrate_ref_prefixes",
    "hydrate_refs",
    "is_content_ref",
    "ref_text",
]
