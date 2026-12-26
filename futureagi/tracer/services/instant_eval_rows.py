"""Which rows an Instant eval run reads, and what each row is grouped by.

A run is asked about a view: its unit, its filters and its date window. The
server resolves that population itself, with the same ClickHouse list builders
as the view's grid, so a run is not limited to the ids a browser can collect.

- ``count_population`` is the grid's own count query, without the rows a
  deletion has not merged out of ClickHouse yet.
- ``pick_rows`` takes the next ``n`` rows of the view in ``cityHash64(row id)``
  order. That order is a uniform random sample, the same every time, and it
  extends: the next pick continues after the largest hash already read.
- ``read_facets`` reads, for those rows, what the Ask page groups by (time,
  user, model, turns, duration, error, a short excerpt) in a few ClickHouse
  reads, and ``write_rows`` stores them once in ``tracer_instant_eval_row``.
  It reads the rows in the order their spans start, so each read covers a
  slice of the window; the pick hands it when each row's spans start.

``resolve_instant_rows`` is the eval-task resolver's hook: the first reconcile
of a run (and the one after "Read more") picks and stores the rows, and every
reconcile returns the run's rows in sample order.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.db import transaction
from django.db.models.constants import OnConflict

logger = structlog.get_logger(__name__)

EXCERPT_CHARS = 280
# Enough of a span's input to find its first user message.
_RAW_INPUT_CHARS = 6000
_FACET_BATCH = 5000
_WRITE_BATCH = 5000
# Users per label lookup: it binds their ids three times over, at some 40
# bytes each, and ClickHouse parses at most 256 KiB of a statement. A lookup
# past that fails, and comes back with no labels.
_LABEL_BATCH = 1000
SESSIONS_PER_USER = 5

# The eval task row type and the id column each grid's builder emits.
_BUILDER = {
    "traces": ("TRACE_LIST", "trace_id"),
    "spans": ("SPAN_LIST", "id"),
    "sessions": ("SESSION_LIST", "session_id"),
}

# What the count and the pick ask of a builder besides the view's filters: a
# deleted row must not be read while ClickHouse still holds its older versions.
# The session builder reads the newest versions already (``spans FINAL``).
_COUNT_OPTIONS = {
    "traces": {"exact": True, "exclude_deleted": True},
    "spans": {"exclude_deleted": True},
    "sessions": {},
}
_PICK_OPTIONS = {
    "traces": {"exclude_deleted": True},
    "spans": {"exclude_deleted": True},
    "sessions": {},
}

# Set in the task's filters by the start endpoint: the task reads the rows its
# run stored, not a filter query of its own.
RUN_MARKER = "instant_eval_run"

ROW_TYPE = {
    "traces": "traces",
    "spans": "spans",
    "sessions": "sessions",
    "users": "sessions",
}


def is_instant_task(task) -> bool:
    """A task the Ask page started (it carries RUN_MARKER), or a one-off task
    whose questions are all Instant eval questions (asked through the plain
    eval-task API)."""
    from tracer.models.eval_task import RunType

    if (task.filters or {}).get(RUN_MARKER):
        return True
    if task.run_type != RunType.HISTORICAL:
        return False
    configs = list(task.evals.all())
    return bool(configs) and all((c.config or {}).get("instant_eval") for c in configs)


class PopulationUnavailable(ValueError):
    """The view's filters can't be resolved on the server; the caller says so
    and the page hands over the rows it can see instead."""


@dataclass
class Population:
    count: int
    lower_bound: bool
    date_from: datetime | None
    date_to: datetime | None
    filters: list[dict]


def _frozen_filters(
    filters: list[dict], row_type: str
) -> tuple[list[dict], datetime, datetime]:
    """The view's filters with its window pinned to absolute times, so the
    run reads the same rows whenever its resolver runs."""
    from tracer.selectors.eval_tasks.row_resolver import _task_ui_filters
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    try:
        ui_filters = _task_ui_filters(
            {"filters": list(filters or [])}, row_type=row_type
        )
        start, end = BaseQueryBuilder.parse_time_range(ui_filters)
    except (TypeError, ValueError) as exc:
        raise PopulationUnavailable(
            "These filters can't be read on the server."
        ) from exc
    # The builders read naive datetimes as UTC.
    start, end = (_aware(v) for v in (start, end))
    pinned = [
        item
        for item in ui_filters
        if not (
            (item.get("column_id") in ("created_at", "start_time"))
            and (item.get("filter_config") or {}).get("filter_op") == "between"
        )
    ]
    pinned.append(
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start.isoformat(), end.isoformat()],
            },
        }
    )
    return pinned, start, end


def window_problem(filters: list[dict]) -> str | None:
    """Why a view's window can't be read, refused as the bounded lists
    refuse it, rather than read as the last 30 days: a range that ends before
    it starts, or a date that can't be read. None when it reads."""
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    try:
        BaseQueryBuilder.parse_time_range(filters, strict=True)
    except ValueError as exc:
        if "before or equal to its end" in str(exc):
            return "The date range ends before it starts."
        return "The date range has a date that can't be read."
    return None


_USER_OPS = {"in", "equals", "not_in", "not_equals", "is_null", "is_not_null"}


def _session_user_filters(
    project_id: str, filters: list[dict], *, lookup=None
) -> list[dict]:
    """A User ID filter as the Sessions grid reads it: its view resolves each
    label to the users' ids first (the session builder can't read the label),
    a positive set of no one matching nothing and a negative one restricting
    nothing. ``lookup`` maps a label to its user ids; by default each label
    is read on its own."""
    from tracer.services.clickhouse.query_builders.base import NIL_UUID
    from tracer.services.clickhouse.v2.end_user_dict_reader import (
        resolve_end_user_ids_by_user_id,
    )
    from tracer.services.user_filter_capabilities import is_native_user_id_filter
    from tracer.utils.filters import FilterEngine

    out = []
    resolved: dict[str, list[str]] = {}
    for item in filters:
        if not is_native_user_id_filter(item):
            out.append(item)
            continue
        _, config = FilterEngine._normalize_filter_params(item)
        op = config.get("filter_op") or "in"
        if op not in _USER_OPS:
            raise PopulationUnavailable(
                "The Sessions view can't filter users that way."
            )
        leaf = {"col_type": "SYSTEM_METRIC", "filter_type": "text", "filter_op": op}
        if op not in ("is_null", "is_not_null"):
            values = config.get("filter_value")
            values = values if isinstance(values, list) else [values]
            values = [str(v) for v in values if v not in (None, "")]
            if not values:
                continue
            ids: list[str] = []
            for value in dict.fromkeys(values):
                if value not in resolved:
                    resolved[value] = (
                        lookup(value)
                        if lookup is not None
                        else resolve_end_user_ids_by_user_id(
                            value, project_id=str(project_id)
                        )
                    )
                ids.extend(resolved[value])
            negated = op in ("not_in", "not_equals")
            if not ids:
                if negated:
                    continue
                ids = [NIL_UUID]
            leaf["filter_op"] = "not_in" if negated else "in"
            leaf["filter_value"] = list(dict.fromkeys(ids))
        out.append({"column_id": "end_user_id", "filter_config": leaf})
    return out


def _builder(project_id: str, row_type: str, ui_filters: list[dict]):
    from tracer.services.clickhouse.v2.dispatch import get_v2_class

    query_type, id_col = _BUILDER[row_type]
    if row_type == "sessions":
        ui_filters = _session_user_filters(project_id, ui_filters)
    return (
        get_v2_class(query_type)(project_id=str(project_id), filters=ui_filters),
        id_col,
    )


def _ch(sql: str, params: dict) -> list[dict]:
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    return (
        V2AnalyticsQueryService()
        .execute_ch_query(sql, params, timeout_ms=None, settings={})
        .data
    )


def count_population(
    project_id: str, unit: str, filters: list[dict], *, search: str | None = None
) -> Population:
    """How many rows the view holds, from the grid's own count query (for
    users, the Users list's: ``instant_eval_users``, with its search text; it
    keeps a count for ten minutes). A deleted trace, span or session is left
    out at once, as ``pick_rows`` leaves it out, not when ClickHouse merges the
    deletion; the grid's quick trace total keeps counting it. Until parts merge
    the count can still be off for other rewrites: a live span written twice
    counts twice, a filter can match the version a row had before, and a root
    given a parent and then deleted still counts as a trace."""
    if unit == "users":
        from tracer.services.instant_eval_users import count_users

        return count_users(project_id, filters, search=search)
    row_type = ROW_TYPE[unit]
    pinned, start, end = _frozen_filters(filters, row_type)
    try:
        builder, _ = _builder(project_id, row_type, pinned)
        # The grids build their page first; that binds the window the count
        # query reads.
        builder.build()
        sql, params = builder.build_count_query(**_COUNT_OPTIONS[row_type])
    except PopulationUnavailable:
        raise
    except ValueError as exc:
        raise PopulationUnavailable(
            "These filters can't be counted on the server."
        ) from exc
    rows = _ch(sql, params)
    total = int((rows[0].get("total") if rows else 0) or 0)
    return Population(total, False, start, end, pinned)


def pick_rows(
    project_id: str,
    unit: str,
    filters: list[dict],
    *,
    n: int,
    after: int | None,
    extents: dict[str, Extent | None] | None = None,
    window: tuple[datetime | None, datetime | None] = (None, None),
    search: str | None = None,
) -> list[tuple[str, int]]:
    """The next ``n`` rows of the view in hash order, as (row id, hash). A
    deleted row is left out, merged or not, as ``count_population`` does.

    Given ``extents``, the same statement also fills it with each row's
    ``Extent`` in the facet window of the run's ``window``, or None for a row
    with no spans there: what ``read_facets`` batches and bounds its reads
    by. The rows are picked again inside it, rather than bound as ids. Users
    are the Users list's (``instant_eval_users``), with its search text."""
    if n <= 0:
        return []
    if unit == "users":
        from tracer.services.instant_eval_users import pick_users

        return pick_users(project_id, filters, n=n, after=after, search=search)
    row_type = ROW_TYPE[unit]
    builder, id_col = _builder(project_id, row_type, filters)
    inner, params = builder.build_id_query(**_PICK_OPTIONS[row_type])
    params = dict(params)
    params["ie_n"] = int(n)
    where = ""
    if after is not None:
        params["ie_after"] = int(after)
        where = "WHERE h > %(ie_after)s"
    sql = (
        "SELECT rid, h FROM ("
        f"SELECT toString({id_col}) AS rid, cityHash64(toString({id_col})) AS h "
        f"FROM ({inner})) {where} ORDER BY h, rid LIMIT %(ie_n)s"
    )
    if extents is None:
        return [(str(r["rid"]), int(r["h"])) for r in _ch(sql, params) if r.get("rid")]
    span_window, window_params = _facet_window(*window, prefix="ie_")
    params.update(window_params, ie_pid=str(project_id))
    spans = _extent_sql(
        row_type, f"(SELECT rid FROM ({sql}))", span_window, pid="ie_pid"
    )
    rows = _ch(
        "SELECT p.rid AS rid, p.h AS h, e.rid AS spanned, e.t0 AS t0, e.t1 AS t1 "
        f"FROM ({sql}) AS p LEFT JOIN ({spans}) AS e ON p.rid = e.rid "
        "ORDER BY h, rid",
        params,
    )
    picked = []
    for r in rows:
        if not r.get("rid"):
            continue
        rid = str(r["rid"])
        picked.append((rid, int(r["h"])))
        extents[rid] = (
            Extent(_naive_utc(r["t0"]), _naive_utc(r["t1"]))
            if r.get("spanned")
            else None
        )
    return picked


# Hand-over ids hashed in one statement. The ids go inline, about 40 bytes
# each, and ClickHouse parses at most max_query_size (256 KiB) of a statement;
# a topic's run holds up to max_rows() ids, so they are hashed a part at a time.
ROW_HASH_BATCH = 5000
_ROW_HASH_SQL = (
    "SELECT x AS rid, cityHash64(x) AS h FROM (SELECT arrayJoin(%(ids)s) AS x)"
)


def row_hashes(ids: Iterable[str]) -> dict[str, int]:
    """cityHash64 of hand-over ids, so they are read in the same order a sample
    would read them. ``ROW_HASH_BATCH`` ids are hashed per statement."""
    ids = [str(i) for i in ids if i]
    hashes: dict[str, int] = {}
    for chunk in _chunks(ids, ROW_HASH_BATCH):
        rows = _ch(_ROW_HASH_SQL, {"ids": chunk})
        hashes.update((str(r["rid"]), int(r["h"])) for r in rows)
    return hashes


# Rows written at once past which the planner is told about them straight
# away: a run's rows are a new task id its statistics don't know, and an
# estimate of one row turns the summary's joins into nested loops.
ANALYZE_AFTER = 1000


def analyze(table: str) -> None:
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute(f"ANALYZE {table}")


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


_USER_CONTENT = re.compile(
    r'"role"\s*:\s*"(?:user|human)"[^{}]*?"content"\s*:\s*"((?:[^"\\]|\\.)*)"', re.S
)


def message_text(value) -> str:
    """Readable text from a span input/output, which may be a chat array: its
    last user message, a text field, or the value itself (the same object,
    when nothing in it is more readable, or when it can't be parsed or nests
    too deep to). A user message with no content reads the text of its
    ``parts`` (``_parts_content``), and nothing when no part holds text; so
    does one user message object that is the whole input. Insights reads a
    span's input the same way; its output is the agent's side
    (``agent_text``)."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value)
    stripped = text.strip()
    if stripped[:1] in "[{":
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            return text
        if isinstance(parsed, dict):
            for key in ("content", "text", "message", "output", "input", "query"):
                if isinstance(parsed.get(key), str):
                    return parsed[key]
            messages = parsed.get("messages")
            if parsed.get("role") in _USER_ROLES and messages is None:
                return _user_content(parsed)
            parsed = messages if isinstance(messages, list) else parsed
        if isinstance(parsed, list):
            for message in reversed(parsed):
                if isinstance(message, dict) and message.get("role") in _USER_ROLES:
                    return _user_content(message)
    return text


_USER_ROLES = ("user", "human")


def _user_content(message: dict) -> str:
    """A user message's content, as its JSON when ingest parsed it into an
    object or an array; the text of its ``parts`` when it has no content, and
    nothing when no part holds text."""
    content = message.get("content")
    if content is None:
        return _parts_content(message.get("parts")) or ""
    return content if isinstance(content, str) else _json(content)


_AGENT_ROLES = ("assistant", "ai", "agent", "model", "bot")
# LangChain and LangGraph write a message's role as its ``type``, or as the class
# named last in a serialised constructor object's ``id``.
_LANGCHAIN_TYPES = ("human", "ai", "system", "tool", "function", "chat", "developer")
_LANGCHAIN_CLASSES = {
    "HumanMessage": "human",
    "HumanMessageChunk": "human",
    "AIMessage": "ai",
    "AIMessageChunk": "ai",
    "SystemMessage": "system",
    "ToolMessage": "tool",
    "FunctionMessage": "function",
    "ChatMessage": "chat",
}
# The agent's text fields in an output object; never ``input`` or ``query``,
# which hold the user's side.
_AGENT_TEXT_KEYS = (
    "content",
    "text",
    "message",
    "output",
    "answer",
    "result",
    "response",
)
# The user's side of an output object, never shown as the reply.
_QUESTION_KEYS = ("input", "query")
# The roles, matched exactly, that make an object one message; any other
# ``role`` is data the object holds.
_MESSAGE_ROLES = {*_AGENT_ROLES, *_LANGCHAIN_TYPES, "user"}
# The fields that hold a message's text: its ``parts`` or one of
# ``_AGENT_TEXT_KEYS``. An object with a user ``role`` and none of them is a
# record (an account, a member), not a message.
_MESSAGE_TEXT_KEYS = ("parts", *_AGENT_TEXT_KEYS)


def agent_text(value) -> str:
    """The agent's reply in a root's output, which is JSON or plain text;
    nothing when there is no output.

    The output is parsed once and read by ``_agent_reply``. When nothing in it
    reads as a reply, an output holding ``input`` or ``query`` at any depth
    gives its JSON without them or messages from the user (``_raw_reply``),
    so the user's question is never the reply. Anything else, including text
    that is not JSON or nests too deep to parse, is its raw text; an output
    that nests too deep to read is its raw text too, or nothing when it holds
    the user's question."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value)
    stripped = text.strip()
    if stripped[:1] not in ("[", "{"):
        return text
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return text
    try:
        reply = _agent_reply(parsed)
        if reply is None and _asks(parsed):
            reply = _raw_reply(parsed)
    except RecursionError:
        return "" if _asks(parsed) else text
    return text if reply is None else reply


def _agent_reply(parsed) -> str | None:
    """The agent's reply in a parsed output (``_reply``); None when nothing in
    it reads as one. A top-level array that is not a chat gives None, so it is
    its raw text, and its items are read only when it holds the user's
    question (``_raw_reply``)."""
    if isinstance(parsed, list) and _chat_messages(parsed) is None:
        return None
    return _reply(parsed)


def _reply(node) -> str | None:
    """The agent's reply in part of an output: its text; nothing when what
    it holds is settled as no reply (a message from someone else, or a chat
    with no agent message); None when nothing in it reads as one.

    One message object that is the whole part (``_single_message``) gives its
    content (``_said``) when its role is in ``_AGENT_ROLES``, else its agent
    fields (``_fields_reply``) when its content and parts hold no text; a
    message from anyone else gives nothing. An object whose role is not a
    message role is read as any other object. A chat (``_chat_messages``)
    gives the content of its last agent message, read the same way. An array
    holding no agent message gives nothing, while an object's ``messages``
    with none fall through to the object's fields. An object gives its agent
    fields; an array that is not a chat its last item that reads
    (``_items_reply``)."""
    single = _single_message(node)
    if single is not None:
        role, content = single
        if role not in _AGENT_ROLES:
            return ""
        return _said(content) or _fields_reply(node) or ""
    messages = _chat_messages(node)
    if messages is not None:
        for role, content in reversed(messages):
            if role in _AGENT_ROLES:
                return _said(content)
    if isinstance(node, dict):
        reply = _fields_reply(node)
        return "" if reply is None and messages is not None else reply
    if isinstance(node, list):
        return "" if messages is not None else _items_reply(node)
    return None


def _single_message(node) -> tuple[str, object] | None:
    """An object's role and content when it is one message (``_as_message``,
    with no ``messages``) whose role is exactly one of ``_MESSAGE_ROLES``.
    None for any other object, which is then read by its fields: one whose
    ``role`` is other data (``admin``, ``Researcher``, ``User`` in a record)
    or a Document. The match is exact so a record's capitalised ``role`` is
    not taken for a message; ``{"role": "Assistant", "content": "A"}`` still
    reads ``A`` through its ``content`` field."""
    if not isinstance(node, dict) or "messages" in node:
        return None
    single = _as_message(node)
    if single is None:
        return None
    return single if single[0] in _MESSAGE_ROLES else None


def _said(content) -> str:
    """An agent message's content as text: nothing when it is null, and its
    JSON when ingest parsed it into an object or an array."""
    if content is None:
        return ""
    return content if isinstance(content, str) else _json(content)


def _fields_reply(node: dict) -> str | None:
    """An object's reply among its ``_AGENT_TEXT_KEYS``, never ``input`` or
    ``query``: its first string field that holds text, else the first field
    that ingest parsed into an object or an array and reads as a reply
    (``_reply``). Nothing when an empty string field or a settled field is
    all there is; None when no field reads."""
    fields = [node.get(key) for key in _AGENT_TEXT_KEYS]
    settled = False
    for field in fields:
        if isinstance(field, str):
            if field:
                return field
            settled = True
    for field in fields:
        if isinstance(field, (dict, list)):
            reply = _reply(field)
            if reply:
                return reply
            settled = settled or reply is not None
    return "" if settled else None


def _items_reply(items: list) -> str | None:
    """The reply of the last item of an array that is not a chat whose reply
    holds text, reading objects and arrays only (a string item is not a
    reply). Nothing when an item is settled as no reply and none reads; None
    when no item reads."""
    settled = False
    for item in reversed(items):
        if isinstance(item, (dict, list)):
            reply = _reply(item)
            if reply:
                return reply
            settled = settled or reply is not None
    return "" if settled else None


def _raw_reply(node) -> str:
    """The JSON of an output that holds the user's question, when nothing in
    it reads as the reply. An agent field that ingest parsed into an object
    or an array is followed down while it is the only field outside ``input``
    and ``query`` that holds a value (``_inner_field``), so no sibling is
    dropped; an array that is not a chat gives its items' reply first
    (``_items_reply``). The JSON leaves out ``input``, ``query`` and messages
    from the user at every depth (``_without_question``); nothing when no
    value is left."""
    # Which parts hold a value is worked out once for the whole output, so
    # following the fields down costs one pass, not one walk per level.
    holding = _holding(node)
    inner = _inner_field(node, holding)
    while inner is not None:
        node, inner = inner, _inner_field(inner, holding)
    if isinstance(node, list):
        reply = _items_reply(node)
        if reply is not None:
            return reply
    if not holding.get(id(node), False):
        return ""
    return _json(_without_question(node), ensure_ascii=False)


def _inner_field(node, holding: dict[int, bool]):
    """An object's only field outside ``input`` and ``query`` that holds a
    value (``_held``), when it is one of ``_AGENT_TEXT_KEYS`` and ingest
    parsed it into an object or an array; None otherwise, and when more than
    one field holds a value. ``holding`` is ``_holding`` of the output, so
    this reads only the object's own fields."""
    if not isinstance(node, dict):
        return None
    found = None
    for key, value in node.items():
        if key in _QUESTION_KEYS or not _held(value, holding):
            continue
        if found is not None:
            return None
        found = key
    field = node.get(found) if found in _AGENT_TEXT_KEYS else None
    return field if isinstance(field, (dict, list)) else None


def _held(value, holding: dict[int, bool]) -> bool:
    """Whether a value holds something other than null or an empty string
    outside ``input``, ``query`` and messages from the user (``_from_user``),
    which ``_holding`` never records: an object or an array as ``holding``
    (``_holding``) records it, without walking it again."""
    if isinstance(value, (dict, list)):
        return holding.get(id(value), False)
    return value is not None and value != ""


def _holding(root) -> dict[int, bool]:
    """Whether every object and array in an output holds a value outside its
    ``input``, ``query`` and messages from the user (``_from_user``), keyed
    by ``id``, in one pass with a stack (children before their parent)."""
    holding: dict[int, bool] = {}
    stack: list[tuple[object, bool]] = [(root, False)]
    while stack:
        node, children_done = stack.pop()
        if isinstance(node, dict):
            children = [v for k, v in node.items() if k not in _QUESTION_KEYS]
        elif isinstance(node, list):
            children = node
        else:
            continue
        if not children_done:
            stack.append((node, True))
            # A message from the user is left out of the record, so it never
            # counts as a value (``_held``); each child is checked once.
            stack.extend(
                (child, False)
                for child in children
                if isinstance(child, (dict, list)) and not _from_user(child)
            )
            continue
        holding[id(node)] = any(_held(child, holding) for child in children)
    return holding


def _asks(node) -> bool:
    """Whether a parsed output holds ``input`` or ``query`` at any depth;
    walked with a stack, not by recursion, so a deep output can't exhaust
    it."""
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if any(key in item for key in _QUESTION_KEYS):
                return True
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _without_question(node):
    """Part of an output without ``input``, ``query`` or a message from the
    user (``_from_user``) at any depth; each part is checked once."""
    if isinstance(node, dict):
        return {
            k: _without_question(v)
            for k, v in node.items()
            if k not in _QUESTION_KEYS and not _from_user(v)
        }
    if isinstance(node, list):
        return [_without_question(item) for item in node if not _from_user(item)]
    return node


def _from_user(node) -> bool:
    """Whether part of an output is one message from the user: an object with
    no ``messages`` whose role, read as ``_as_message`` reads it, is exactly
    one of ``_USER_ROLES``. An object matched by its ``role`` alone must also
    hold one of ``_MESSAGE_TEXT_KEYS``, so a record whose ``role`` is ``user``
    is kept. Only its role fields and which keys it has are read (``role``, a
    LangChain ``type``, or a constructor's role as ``_constructor_role`` reads
    it), never the value of its content or parts, and a role field that is not
    a string is never written out, so this costs the same at any depth."""
    if not isinstance(node, dict) or "messages" in node:
        return False
    kwargs = node.get("kwargs")
    constructor = node.get("lc") and node.get("type") == "constructor"
    if constructor and isinstance(kwargs, dict):
        return _constructor_role(node, kwargs) in _USER_ROLES
    role = node.get("role")
    kind = node.get("type")
    kind = _LANGCHAIN_CLASSES.get(kind, kind) if isinstance(kind, str) else None
    if not role and kind in _LANGCHAIN_TYPES and "content" in node:
        return kind in _USER_ROLES
    if not isinstance(role, str) or role not in _USER_ROLES:
        return False
    return any(key in node for key in _MESSAGE_TEXT_KEYS)


def _constructor_role(node: dict, kwargs: dict) -> str:
    """A LangChain constructor object's role: ``kwargs.type``, else the class
    named last in its ``id`` (``_LANGCHAIN_CLASSES``), read as its base role;
    a ``ChatMessage`` takes ``kwargs.role``. A ``kwargs.type`` or class that
    is not a string is no role and is never written out, so this costs the
    same however much it holds; nothing when no role is found."""
    named = kwargs.get("type")
    if not named:
        ids = node.get("id")
        name = ids[-1] if isinstance(ids, list) and ids else ""
        named = _LANGCHAIN_CLASSES.get(name, "") if isinstance(name, str) else ""
    if not isinstance(named, str):
        return ""
    named = _LANGCHAIN_CLASSES.get(named, named)
    if named == "chat" and isinstance(kwargs.get("role"), str):
        named = kwargs["role"]
    return named


def _json(value, *, ensure_ascii: bool = True) -> str:
    """``value`` as JSON; nothing when it nests too deep to write."""
    try:
        return json.dumps(value, ensure_ascii=ensure_ascii)
    except RecursionError:
        return ""


def _chat_messages(parsed) -> list[tuple[str, object]] | None:
    """A chat's messages as (role, content): the messages of an array, or of
    one held under ``messages``. None when it holds no message, such as a list
    of documents or content parts."""
    messages = parsed.get("messages") if isinstance(parsed, dict) else parsed
    if not isinstance(messages, list):
        return None
    found = [m for item in messages if (m := _as_message(item)) is not None]
    return found or None


def _as_message(item) -> tuple[str, object] | None:
    """An item's role and content when it is a chat message: an object with a
    string ``role``; a LangChain message, whose ``type`` (in ``_LANGCHAIN_TYPES``)
    is its role when it has no role, and which has ``content``; or a LangChain
    constructor object, whose role is ``kwargs.type`` or the class named last in
    its ``id`` and whose content is ``kwargs.content``. A class name in ``type``
    (``AIMessageChunk``) reads as its base role (``ai``). A message with a
    string ``role`` whose ``content`` is missing or null but which has a
    ``parts`` list reads the text of those parts as its content
    (``_parts_content``), and null when no part holds text. None otherwise."""
    if not isinstance(item, dict):
        return None
    kwargs = item.get("kwargs")
    constructor = item.get("lc") and item.get("type") == "constructor"
    if constructor and isinstance(kwargs, dict):
        return _constructor_role(item, kwargs), kwargs.get("content")
    role = item.get("role")
    kind = item.get("type")
    kind = _LANGCHAIN_CLASSES.get(kind, kind) if isinstance(kind, str) else None
    if not role and kind in _LANGCHAIN_TYPES and "content" in item:
        return kind, item["content"]
    if isinstance(role, str):
        content = item.get("content")
        if content is None:
            content = _parts_content(item.get("parts"))
        return role, content
    return None


def _parts_content(parts) -> str | None:
    """The text of a message's ``parts`` joined with a space: a part's
    ``content`` when its ``type`` is ``text`` (OpenTelemetry GenAI), else its
    ``text`` (Gemini). A value that ingest parsed into an object or a number
    reads as its JSON, as a message's ``content`` does. None when no part
    yields text."""
    if not isinstance(parts, list):
        return None
    found = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("content") is not None:
            value = part["content"]
        elif part.get("text") is not None:
            value = part["text"]
        else:
            continue
        found.append(value if isinstance(value, str) else json.dumps(value))
    return " ".join(found) if found else None


def _user_labels(end_user_ids) -> dict[str, str]:
    """Each user's label from the end-user dictionary, for the users that
    have one; none when the dictionary can't be read."""
    from tracer.services.clickhouse.v2.end_user_dict_reader import resolve_user_ids

    try:
        return {k: v for k, v in resolve_user_ids(end_user_ids).items() if v}
    except Exception:
        logger.warning("instant_eval_user_labels_unreadable", exc_info=True)
        return {}


def excerpt_of(raw: str | None) -> str:
    """The first readable line of a span's input: a chat input's user message,
    or the text itself."""
    raw = raw or ""
    text = message_text(raw)
    if text is raw and raw.lstrip()[:1] in "[{":
        # Cut off mid-JSON: find a user message the parser couldn't reach.
        match = _USER_CONTENT.search(raw)
        if match:
            try:
                text = json.loads(f'"{match.group(1)}"')
            except ValueError:
                text = match.group(1)
    text = " ".join(str(text or "").split())
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 1] + "…"


def _naive_utc(value):
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _aware(value) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# The rows of a batch, for a statement that names them more than once: written
# in it once, since they take most of the 256 KiB ClickHouse parses.
_ASKED_SQL = "WITH asked AS (SELECT arrayJoin(%(ids)s) AS rid) "


# Keeps, of the spans ``found_by`` finds, each one's newest version, and only
# when that version is not deleted. ``spans`` is a ReplacingMergeTree: until its
# parts merge, a deleted span still has the rows it had before, words and all,
# and ``is_deleted = 0`` alone brings them back. ``found_by`` and the hours may
# only filter what every version of a span shares, as in the span reader's
# ``_dedup_sql``. The versions to read are named, rather than the rows reduced,
# so no input is held while versions are compared. The whole sort key names one:
# a span id can be written under two (another type, service or hour), and the two
# can share a version.
_SPAN_KEY = "observation_type, service_name, toStartOfHour(start_time), trace_id, id"
_NEWEST_SPANS_SQL = (
    f"AND ({_SPAN_KEY}, _version) IN ("
    f"SELECT {_SPAN_KEY}, max(_version) FROM spans "
    "WHERE project_id = %(pid)s AND {found_by} {{hours}} "
    f"GROUP BY {_SPAN_KEY} HAVING argMax(is_deleted, _version) = 0) "
)

# One ClickHouse read per batch of rows. Errors count on any span of the row:
# a failed tool call is a child span. A span can move to another session, so a
# session's are looked for in every trace it ever had one in.
_FACET_SQL = {
    "sessions": (
        f"{_ASKED_SQL}SELECT toString(trace_session_id) AS rid, min(start_time) AS t, min(created_at) AS source_created_at, "
        "anyIf(end_user_id, end_user_id IS NOT NULL) AS uid, "
        "uniqExactIf(trace_id, parent_span_id = '' OR parent_span_id IS NULL) AS turns, "
        "dateDiff('millisecond', min(start_time), max(coalesce(end_time, start_time))) AS dur, "
        "max(status = 'ERROR') AS err, argMinIf(model, start_time, model != '') AS m, "
        "argMinIf(substring(if(attrs_string['input.value'] != '', attrs_string['input.value'], input), 1, %(raw)s), "
        "start_time, parent_span_id = '' OR parent_span_id IS NULL) AS raw, '' AS tid, '' AS kind, '' AS name, "
        # What a session read under several ids needs to be put together.
        "max(coalesce(end_time, start_time)) AS t_end, "
        "groupUniqArrayIf(trace_id, parent_span_id = '' OR parent_span_id IS NULL) AS traces, "
        "minIf(start_time, model != '') AS m_at, "
        "minIf(start_time, parent_span_id = '' OR parent_span_id IS NULL) AS raw_at "
        ", groupUniqArrayIf(toString(trace_session_id), isNotNull(trace_session_id)) AS source_session_ids "
        "FROM spans WHERE project_id = %(pid)s AND is_deleted = 0 "
        + _NEWEST_SPANS_SQL.format(
            found_by="trace_id IN (SELECT trace_id FROM spans "
            "WHERE project_id = %(pid)s AND toString(trace_session_id) IN "
            "(SELECT rid FROM asked) {hours})"
        )
        + "AND toString(trace_session_id) IN (SELECT rid FROM asked) {window} "
        "GROUP BY trace_session_id"
    ),
    "traces": (
        f"{_ASKED_SQL}SELECT trace_id AS rid, minIf(start_time, parent_span_id = '' OR parent_span_id IS NULL) AS t, min(created_at) AS source_created_at, "
        "anyIf(end_user_id, end_user_id IS NOT NULL) AS uid, toUInt64(0) AS turns, "
        "maxIf(latency_ms, parent_span_id = '' OR parent_span_id IS NULL) AS dur, "
        "max(status = 'ERROR') AS err, argMinIf(model, start_time, model != '') AS m, "
        "argMinIf(substring(if(attrs_string['input.value'] != '', attrs_string['input.value'], input), 1, %(raw)s), "
        "start_time, parent_span_id = '' OR parent_span_id IS NULL) AS raw, '' AS tid, '' AS kind, '' AS name "
        ", groupUniqArrayIf(toString(trace_session_id), isNotNull(trace_session_id)) AS source_session_ids "
        "FROM spans WHERE project_id = %(pid)s AND is_deleted = 0 "
        + _NEWEST_SPANS_SQL.format(found_by="trace_id IN (SELECT rid FROM asked)")
        + "AND trace_id IN (SELECT rid FROM asked) {window} GROUP BY trace_id"
    ),
    "spans": (
        f"{_ASKED_SQL}SELECT id AS rid, any(start_time) AS t, min(created_at) AS source_created_at, any(end_user_id) AS uid, toUInt64(0) AS turns, "
        "any(latency_ms) AS dur, max(status = 'ERROR') AS err, any(model) AS m, "
        "any(substring(if(attrs_string['input.value'] != '', attrs_string['input.value'], input), 1, %(raw)s)) AS raw, "
        "any(trace_id) AS tid, any(observation_type) AS kind, any(name) AS name "
        ", groupUniqArrayIf(toString(trace_session_id), isNotNull(trace_session_id)) AS source_session_ids "
        "FROM spans WHERE project_id = %(pid)s AND is_deleted = 0 "
        + _NEWEST_SPANS_SQL.format(found_by="id IN (SELECT rid FROM asked)")
        + "AND id IN (SELECT rid FROM asked) {window} GROUP BY id"
    ),
}


# The excerpt source each facet read selects: the first bytes of a span's
# ``input.value`` attribute, else of its input.
_RAW_VALUE_SQL = (
    "substring(if(attrs_string['input.value'] != '', attrs_string['input.value'], "
    "input), 1, %(raw)s)"
)


def _facet_sql(row_type: str, state=None) -> str:
    """The facet read for ``row_type``.

    While the trajectory store is readable the excerpt source is a content
    ref (``trajectory_refs``) in the same aggregate, so it names the span the
    dev read would; ``read_facets`` turns it into the first ``_RAW_INPUT_CHARS``
    bytes of that span's full input. A value taken from the ``input.value``
    attribute is marked inline: it is never compacted.

    ``state`` is the read state the caller hydrates under (``read_facets``
    resolves it once); without it the current state is read."""
    sql = _FACET_SQL[row_type]
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        trajectory_read_state,
    )

    if state is None:
        state = trajectory_read_state()
    if not state.projects_pointers:
        return sql
    from tracer.services.clickhouse.v2.trajectory_refs import content_ref_sql

    ref = content_ref_sql(
        "input",
        text_sql=_RAW_VALUE_SQL,
        encoding_sql=(
            "if(attrs_string['input.value'] != '', 'inline', "
            "toString(payload_encoding))"
        ),
    )
    if _RAW_VALUE_SQL not in sql:
        raise RuntimeError(f"facet read for {row_type!r} no longer selects its excerpt")
    return sql.replace(_RAW_VALUE_SQL, ref, 1)


def _hydrate_excerpt_sources(
    rows: list[dict], state=None, *, project_id: str | None = None
) -> None:
    """Replace each row's excerpt-source ref with the first
    ``_RAW_INPUT_CHARS`` bytes of the span's full input, in place (one
    batched items read).

    A side whose content is gone (an unreadable envelope, the kill switch,
    an invalid template, lost items) is never cut from its stored preview:
    its source becomes ``""`` and the row carries ``excerpt_unavailable``.

    ``state`` is the read state the refs were selected under
    (``read_facets`` passes the one it built the SQL with), pinned for the
    hydration: a state read again here could have turned NOT_READY and
    passed every ref's preview on as inline text."""
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
        pinned_read_state,
        trajectory_read_state,
    )
    from tracer.services.clickhouse.v2.trajectory_refs import (
        UNIT_BYTES,
        analytics_items_query,
        hydrate_ref_prefixes,
        is_content_ref,
    )

    refs = [row for row in rows if is_content_ref(row.get("raw"))]
    if not refs:
        return
    if state is None:
        state = trajectory_read_state()
    if not state.projects_pointers:
        # Refs are only selected while pointers are projected: a state that
        # no longer projects them would pass each preview on as inline text.
        raise TrajectoryHydrationUnavailable("read_state_changed")
    with pinned_read_state(state):
        prefixes = hydrate_ref_prefixes(
            [row["raw"] for row in refs],
            column="input",
            limit=_RAW_INPUT_CHARS,
            unit=UNIT_BYTES,
            query_fn=analytics_items_query(V2AnalyticsQueryService()),
            state=state,
            surface="instant_eval_excerpt",
            project_id=project_id,
        )
    for row, prefix in zip(refs, prefixes, strict=True):
        if prefix.missing:
            # "" rather than None: the session merge compares sources.
            row["raw"] = ""
            row["excerpt_unavailable"] = True
        else:
            row["raw"] = prefix.text


# The column a row's spans are found by, as each facet read matches it.
_FACET_KEY = {
    "sessions": "toString(trace_session_id)",
    "traces": "trace_id",
    "spans": "id",
}
# Read only while Ask's split by version is on, after the facet read and over
# the same spans: the prompt version of a row's first LLM span linked to one,
# first by start and then by span id. Each LLM span counts at its latest
# revision, so a version since cleared, a start since corrected or a span
# since deleted counts as it is now. A span's revisions share the hour of its
# start, not always the start itself, so the read takes whole hours and the
# facet read's own bounds apply to each span's latest start after. One state
# per LLM span read, then one per row, whatever the number of versions.
_VERSION_SQL = (
    "SELECT rid, argMin(v, (t, sid)) AS pv, min(t) AS pv_at, "
    "argMin(sid, (t, sid)) AS pv_sid FROM ("
    "SELECT rid, sid, tupleElement(cur, 1) AS t, "
    "toString(assumeNotNull(tupleElement(cur, 2))) AS v FROM ("
    "SELECT {key} AS rid, id AS sid, "
    "argMax(tuple(start_time, prompt_version_id, is_deleted), _version) AS cur "
    "FROM spans WHERE project_id = %(pid)s AND observation_type = 'llm' "
    "AND {key} IN %(ids)s {hours}"
    "GROUP BY rid, sid, toStartOfHour(start_time)"
    ") WHERE tupleElement(cur, 3) = 0 AND isNotNull(tupleElement(cur, 2)) "
    "{after}) GROUP BY rid"
)


def _version_sql(row_type: str, edges: tuple[tuple[str, str], ...] = ()) -> str:
    """The version read of ``row_type``'s rows inside ``edges``, each
    ``(op, param)`` on a span's start: as whole hours (``_whole_hours``)
    before a span's revisions are collapsed, as given after."""
    after = "".join(f"AND tupleElement(cur, 1) {op} %({name})s " for op, name in edges)
    return _VERSION_SQL.format(
        key=_FACET_KEY[row_type], hours=_hours_sql(edges), after=after
    )


def _hours_sql(edges: tuple[tuple[str, str], ...]) -> str:
    """``edges`` as whole hours (``_whole_hours``), which every revision of a
    span shares: what may narrow the spans before they are collapsed."""
    return "".join(
        f"AND start_time {'>=' if op[0] == '>' else '<'} %(h_{name})s "
        for op, name in edges
    )


def _whole_hours(edges: tuple[tuple[str, str], ...], values: dict[str, Any]) -> dict:
    """The ``h_`` parameters of ``_hours_sql``: a lower edge moved back to
    the start of its hour, an upper one on to the start of the next."""
    out: dict[str, datetime] = {}
    for op, name in edges:
        hour = _naive_utc(values[name]).replace(minute=0, second=0, microsecond=0)
        out[f"h_{name}"] = hour if op[0] == ">" else hour + timedelta(hours=1)
    return out


# A batch reads a minute either side of its rows' spans: bound parameters
# keep whole seconds.
_EDGE = timedelta(minutes=1)


@dataclass(frozen=True)
class Extent:
    """When a row's spans start inside the facet window: the first and the
    last of them."""

    first: datetime
    last: datetime


def _facet_window(
    start: datetime | None, end: datetime | None, *, prefix: str = ""
) -> tuple[str, dict[str, Any]]:
    """The window a row's spans are read in: the run's window and a day either
    side, since sessions and traces run past its edges. Unbounded without a
    run window (hand-overs name rows from any time)."""
    if start is None or end is None:
        return "", {}
    return (
        f"AND start_time >= %({prefix}w_start)s AND start_time < %({prefix}w_end)s",
        {
            f"{prefix}w_start": _naive_utc(start) - timedelta(days=1),
            f"{prefix}w_end": _naive_utc(end) + timedelta(days=1),
        },
    )


def _extent_sql(row_type: str, ids: str, window: str, *, pid: str = "pid") -> str:
    """Each row's first and last span start, over the spans its facets read.
    A span not merged yet counts at every start it was written with, so the
    bounds hold its newest one: they can be wider than needed, never too
    narrow."""
    key = _FACET_KEY[row_type]
    return (
        f"SELECT {key} AS rid, min(start_time) AS t0, max(start_time) AS t1 "
        f"FROM spans WHERE project_id = %({pid})s AND is_deleted = 0 "
        f"AND {key} IN {ids} {window} GROUP BY rid"
    )


def _row_extents(
    project_id: str,
    row_type: str,
    ids: list[str],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, Extent]:
    """Each row's ``Extent`` in the facet window, for rows the pick didn't
    read it for (hand-overs, a user's sessions). One narrow read per batch of
    rows; a row with no spans in the window is left out."""
    window, params = _facet_window(start, end)
    sql = _extent_sql(row_type, "%(ids)s", window)
    out: dict[str, Extent] = {}
    for chunk in _chunks(ids, _FACET_BATCH):
        for row in _ch(sql, {"pid": str(project_id), "ids": tuple(chunk), **params}):
            out[str(row["rid"])] = Extent(_naive_utc(row["t0"]), _naive_utc(row["t1"]))
    return out


def _resolve(row_type: str, ids: list[str]) -> tuple[dict, dict[str, str]]:
    """``({survivor: the ids asked that resolve to it}, {raw id: survivor})``:
    a session through the id remap (``CHSpanReader.resolve_ids``); a trace or
    a span is only itself."""
    if row_type != "sessions":
        return {i: [i] for i in ids}, {i: i for i in ids}
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        return reader.resolve_ids("trace_session_id_remap", ids)


def _user_survivors(user_ids: set[str]) -> dict[str, str]:
    """``{end user id: its survivor}`` for the ids a remap group holds."""
    if not user_ids:
        return {}
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        return reader.remap_groups("end_user_id_remap", user_ids)


def _ms(value: datetime) -> int:
    """Whole milliseconds since the epoch, as ClickHouse's ``dateDiff``
    counts them."""
    return (_naive_utc(value) - datetime(1970, 1, 1)) // timedelta(milliseconds=1)


def _merged(parts: list[dict]) -> dict:
    """One session's facet row from its rows under each id it was read by:
    its first start, user, model and message, every turn once, and the time
    from its first start to its last end."""
    if len(parts) == 1:
        return parts[0]
    parts = sorted(parts, key=lambda r: _naive_utc(r["t"]))
    rooted = [r for r in parts if r["traces"]]
    modelled = [r for r in parts if r["m"]]
    t_end = max(_naive_utc(r["t_end"]) for r in parts)
    # The excerpt and whether it could be read come from the same part. At
    # the same instant a readable part wins over one whose content is gone.
    source = (
        min(
            rooted,
            key=lambda r: (
                _naive_utc(r["raw_at"]),
                bool(r.get("excerpt_unavailable")),
                r["raw"],
            ),
        )
        if rooted
        else None
    )
    return {
        **parts[0],
        "uid": next((r["uid"] for r in parts if r["uid"]), None),
        "source_created_at": min(_naive_utc(r["source_created_at"]) for r in parts)
        if all(r.get("source_created_at") for r in parts)
        else None,
        "turns": len({trace for r in parts for trace in r["traces"]}),
        "dur": _ms(t_end) - _ms(parts[0]["t"]),
        "err": max(r["err"] for r in parts),
        "m": (
            min(modelled, key=lambda r: (_naive_utc(r["m_at"]), r["m"]))["m"]
            if modelled
            else ""
        ),
        "raw": source["raw"] if source is not None else "",
        "excerpt_unavailable": bool(
            source is not None and source.get("excerpt_unavailable")
        ),
    }


class FacetRows(dict):
    """Server-read facets with the source deletion epoch captured before the read."""

    def __init__(self, *, source_generation: int):
        super().__init__()
        self.source_generation = source_generation


def read_facets(
    project_id: str,
    row_type: str,
    ids: list[str],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    extents: dict[str, Extent | None] | None = None,
    versions: bool = False,
) -> dict[str, dict]:
    """What the Ask page shows and groups each row by. Rows with no spans in
    the project are left out, which is also how hand-over ids are checked.
    With ``versions`` (Ask's split by version is on), each row also carries
    its ``prompt_version`` from a second read of the same spans; without,
    the read is the same as it always was.

    A session reads through the id remap: a straddler's or a consolidated
    group's spans make one row, under every session id asked for that
    resolves to the group, and every row's user is its survivor.

    More rows than one read takes are read in the order their spans start,
    and each read covers only its rows' spans (their ``extents``, from the
    pick, or read here first) rather than the whole window: a sample spread
    over a month reads each day about once. Every span a row reads starts
    inside its batch's bounds, so its facets are what a read of the whole
    window gives.

    The trajectory read state is resolved once: the SQL is built and every
    batch's excerpt sources are hydrated under that same state."""
    from tracer.services.analysis_retention import deleted_source_ids, source_generation
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        trajectory_read_state,
    )

    generation = source_generation(project_id)
    askers, aliases = _resolve(row_type, list(dict.fromkeys(str(i) for i in ids)))
    raw_ids = list(aliases)
    window, params_window = _facet_window(start, end)
    read_state = trajectory_read_state()
    template = _facet_sql(row_type, read_state)
    # The bounds the read puts on a span's start.
    edges: tuple[tuple[str, str], ...] = (
        ((">=", "w_start"), ("<", "w_end")) if window else ()
    )
    batches: list[tuple[list[str], dict[str, Any]]] = [(raw_ids, {})] if raw_ids else []
    if len(raw_ids) > _FACET_BATCH:
        # Spans are read by the ids they carry, so batches are of those ids.
        known = {i: e for i, e in (extents or {}).items() if i in aliases}
        missing = [i for i in raw_ids if i not in known]
        if missing:
            known.update(dict.fromkeys(missing))
            known.update(
                _row_extents(project_id, row_type, missing, start=start, end=end)
            )
        spanned = sorted(
            (i for i in raw_ids if known.get(i) is not None),
            key=lambda i: (known[i].first, i),
        )
        window += " AND start_time >= %(b_start)s AND start_time <= %(b_end)s"
        edges += ((">=", "b_start"), ("<=", "b_end"))
        batches = [
            (
                chunk,
                {
                    "b_start": min(known[i].first for i in chunk) - _EDGE,
                    "b_end": max(known[i].last for i in chunk) + _EDGE,
                },
            )
            for chunk in _chunks(spanned, _FACET_BATCH)
        ]
    sql = template.format(window=window, hours=_hours_sql(edges))
    parts: dict[str, list[dict]] = defaultdict(list)
    for chunk, bounds in batches:
        given = {**params_window, **bounds}
        rows = _ch(
            sql,
            {
                "pid": str(project_id),
                "ids": list(chunk),
                "raw": _RAW_INPUT_CHARS,
                **given,
                **_whole_hours(edges, given),
            },
        )
        _hydrate_excerpt_sources(rows, read_state, project_id=str(project_id))
        for row in rows:
            parts[aliases[str(row["rid"])]].append(row)
    # A session read under several ids takes its earliest versioned span.
    first: dict[str, tuple[tuple, str]] = {}
    if versions:
        version_sql = _version_sql(row_type, edges)
        for chunk, bounds in batches:
            given = {**params_window, **bounds}
            for row in _ch(
                version_sql,
                {
                    "pid": str(project_id),
                    "ids": tuple(chunk),
                    **given,
                    **_whole_hours(edges, given),
                },
            ):
                survivor = aliases[str(row["rid"])]
                key = (_naive_utc(row["pv_at"]), str(row["pv_sid"]))
                if survivor not in first or key < first[survivor][0]:
                    first[survivor] = (key, str(row["pv"]))
    out = FacetRows(source_generation=generation)
    raw_trace_ids = (
        [str(row.get("tid") or rid) for rid, values in parts.items() for row in values]
        if row_type != "sessions"
        else [
            str(trace_id)
            for values in parts.values()
            for row in values
            for trace_id in row.get("traces", [])
        ]
    )
    # Trace/span copies also belong to sessions. Resolve their owning ids to
    # the same remap groups as session reads before consulting PG tombstones.
    owning_sessions = {
        str(sid)
        for rows in parts.values()
        for row in rows
        for sid in row.get("source_session_ids", [])
        if sid
    }
    session_aliases = (
        aliases
        if row_type == "sessions"
        else (_resolve("sessions", list(owning_sessions))[1] if owning_sessions else {})
    )
    session_groups = defaultdict(set)
    for alias, canonical in session_aliases.items():
        session_groups[canonical].update((alias, canonical))
    deleted_traces, deleted_sessions = deleted_source_ids(
        project_id,
        raw_trace_ids,
        [*owning_sessions, *session_aliases, *session_aliases.values()],
        sessions_resolved=True,
    )
    for survivor, rows in parts.items():
        source_ids = (
            {str(trace_id) for row in rows for trace_id in row.get("traces", [])}
            if row_type == "sessions"
            else {str(row.get("tid") or survivor) for row in rows}
        )
        session_ids = {
            str(sid) for row in rows for sid in row.get("source_session_ids", []) if sid
        }
        if row_type == "sessions":
            session_ids.update((survivor, *askers[survivor]))
        expanded = set(session_ids)
        for sid in session_ids:
            expanded.update(session_groups.get(session_aliases.get(sid, sid), ()))
        if source_ids & deleted_traces or expanded & deleted_sessions:
            continue
        row = _merged(rows)
        # A source whose content is gone is "" here, never its preview.
        unavailable = bool(row.get("excerpt_unavailable"))
        text = "" if unavailable else excerpt_of(row.get("raw"))
        if row_type == "spans":
            kind = str(row.get("kind") or "span").lower()
            text = (
                f"{kind} · {row.get('name') or ''}: {text}"
                if text
                else f"{kind} · {row.get('name') or ''}"
            )
        duration = row.get("dur")
        facets = {
            "time": _aware(row.get("t")),
            "source_created_at": _aware(row.get("source_created_at")),
            "source_session_ids": sorted(
                session_ids | {session_aliases.get(sid, sid) for sid in session_ids}
            ),
            "end_user_id": str(row["uid"]) if row.get("uid") else None,
            "model": str(row.get("m") or "")[:255],
            "turns": (
                int(row["turns"])
                if row_type == "sessions" and row.get("turns")
                else None
            ),
            "duration_ms": (
                int(duration) if duration is not None and int(duration) >= 0 else None
            ),
            "error": bool(row.get("err")),
            "excerpt": text,
            "excerpt_unavailable": unavailable,
            "trace_id": str(row.get("tid") or "") or None,
        }
        if versions:
            facets["prompt_version"] = first[survivor][1] if survivor in first else ""
        for asker in askers[survivor]:
            out[asker] = dict(facets)
    survivors = _user_survivors(
        {f["end_user_id"] for f in out.values() if f["end_user_id"]}
    )
    for facets in out.values():
        user = facets["end_user_id"]
        facets["end_user_id"] = survivors.get(user, user) if user else user
    labels = {}
    users = list({f["end_user_id"] for f in out.values() if f["end_user_id"]})
    for chunk in _chunks(users, _LABEL_BATCH):
        labels.update(_user_labels(chunk))
    for facets in out.values():
        facets["user_label"] = str(labels.get(facets["end_user_id"] or "", "") or "")[
            :255
        ]
    return out


def write_rows(
    task_id,
    unit: str,
    ranked: list[tuple[str, int]],
    facets: dict[str, dict],
    *,
    versions: bool = False,
) -> int:
    """Store the rows a run reads with their facets, in sample order. A row
    already stored keeps its place (the unique index ignores it). Only with
    ``versions`` (Ask's split by version is on) is a row's prompt version
    stored; otherwise it stays NULL."""
    from tfc.ee_gates import trace_retention_cutoff
    from tracer.models.eval_task import EvalTask
    from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
    from tracer.services.analysis_retention import _retire_instant_task, source_time

    task = EvalTask._base_manager.select_related("project").get(id=task_id)
    if task.deleted:
        return 0
    cutoff = trace_retention_cutoff(task.project.organization_id)
    if cutoff is not None and any(
        (stamp := source_time(facets[row_id].get("source_created_at"))) is None
        or stamp < cutoff
        for row_id, _ in ranked
        if row_id in facets
    ):
        _retire_instant_task(task_id, organization_id=task.project.organization_id)
        return 0
    row_type = ROW_TYPE[unit]
    objs = [
        InstantEvalRow(
            task_id=task_id,
            row_id=row_id,
            unit=row_type,
            sample_rank=rank,
            time=f["time"],
            source_created_at=f.get("source_created_at"),
            source_session_ids=f.get("source_session_ids"),
            end_user_id=f["end_user_id"],
            user_label=f["user_label"],
            model=f["model"],
            turns=f["turns"],
            duration_ms=f["duration_ms"],
            error=f["error"],
            excerpt=f["excerpt"],
            excerpt_unavailable=bool(f.get("excerpt_unavailable")),
            trace_id=f["trace_id"] if row_type == "spans" else None,
            **(
                {"prompt_version": f.get("prompt_version")}
                if versions and f.get("prompt_version") is not None
                else {}
            ),
        )
        for row_id, rank in ranked
        if (f := facets.get(row_id)) is not None
    ]
    from tracer.models.project import Project

    with transaction.atomic():
        project = Project._base_manager.select_for_update(
            no_key=True, of=("self",)
        ).get(id=task.project_id)
        if project.deleted or (
            getattr(facets, "source_generation", 0)
            != project.analysis_source_generation
        ):
            _retire_instant_task(task_id, organization_id=project.organization_id)
            return 0
        run = (
            InstantEvalRun.objects.select_for_update(of=("self",))
            .filter(eval_task_id=task_id)
            .first()
        )
        if (
            run is not None and run.cancelled_at is not None
        ) or EvalTask._base_manager.filter(pk=task_id, deleted=True).exists():
            return 0
        # Off, the INSERT names only the columns it named before the prompt
        # version: ``bulk_create`` names every column the model has.
        base = [
            f
            for f in InstantEvalRow._meta.concrete_fields
            if not f.primary_key and f.name != "prompt_version"
        ]
        for chunk in _chunks(objs, _WRITE_BATCH):
            if versions:
                InstantEvalRow.objects.bulk_create(chunk, ignore_conflicts=True)
            else:
                # Django's private bulk INSERT; the stubs do not declare it.
                InstantEvalRow.objects._insert(  # type: ignore[attr-defined]
                    chunk, fields=base, on_conflict=OnConflict.IGNORE
                )
    if len(objs) >= ANALYZE_AFTER:
        analyze("tracer_instant_eval_row")
    return len(objs)


def extend_run(run) -> int:
    """Pick and store rows until the run holds ``rows_requested`` of them (or
    the view runs out). Returns how many rows were added."""
    from tracer.models.instant_eval import InstantEvalRow
    from tracer.services import instant_eval_users
    from tracer.services import instant_eval_version_split as version_split

    task = run.eval_task
    stored = InstantEvalRow.objects.filter(task_id=task.id)
    users = run.unit == "users"
    # A user question counts the users it read; each brings its sessions.
    done = {
        str(v)
        for v in stored.values_list("end_user_id" if users else "row_id", flat=True)
        if v is not None
    }
    wanted = int(run.rows_requested or 0) - len(done)
    if wanted <= 0:
        return 0
    rank_base = stored.count()
    project_id = str(run.project_id)
    row_type = ROW_TYPE[run.unit]
    explicit = _explicit_ids(task)
    # Hand-overs name rows from any time; a view's rows sit in its window. A
    # user's sessions are read inside the run's window either way: one started
    # before runs kept it reads the 30 days before it started, as the lists do.
    start, end = (
        (run.date_from, run.date_to) if explicit is None or users else (None, None)
    )
    if users and (start is None or end is None):
        start, end = run.created_at - timedelta(days=30), run.created_at
    # Past one facet read, when each picked row's spans start: each read
    # then covers a slice of time.
    extents: dict[str, Extent | None] = {}
    if explicit is not None:
        hashes = row_hashes(explicit)
        picked = sorted(hashes.items(), key=lambda x: (x[1], x[0]))
        picked = [p for p in picked if p[0] not in done][:wanted]
    else:
        after = int(run.hash_cursor) if run.hash_cursor else None
        picked = pick_rows(
            project_id,
            run.unit,
            run.filters,
            n=wanted,
            after=after,
            extents=extents if wanted > _FACET_BATCH else None,
            window=(start, end),
            search=run.search,
        )
    if not picked:
        return 0
    cursor = max(h for _, h in picked)
    if users:
        # A user's sessions are read like a session question's: in the run's
        # window and a day either side.
        session_ids = instant_eval_users.user_sessions(
            project_id, [rid for rid, _ in picked], start, end
        )
        hashes = row_hashes(session_ids)
        ranked_ids = sorted(session_ids, key=lambda s: (hashes.get(s, 0), s))
    else:
        ranked_ids = [rid for rid, _ in picked]
    # Once a run holds a row read without its versions, later rows are read
    # without them too: one run never mixes the two.
    versions = version_split.enabled_for_id(
        run.organization_id, run.created_by_id or None
    )
    if versions and rank_base:
        versions = not stored.filter(prompt_version__isnull=True).exists()
    read = {"versions": True} if versions else {}
    facets = read_facets(
        project_id, row_type, ranked_ids, start=start, end=end, extents=extents, **read
    )
    ranked = [(rid, rank_base + i) for i, rid in enumerate(ranked_ids)]
    with transaction.atomic():
        added = write_rows(task.id, run.unit, ranked, facets, **read)
        type(run).objects.filter(id=run.id, cancelled_at__isnull=True).update(
            hash_cursor=str(cursor)
        )
    logger.info(
        "instant_eval_rows_written",
        task_id=str(task.id),
        picked=len(picked),
        added=added,
    )
    return added


def _explicit_ids(task) -> list[str] | None:
    """Rows handed over by id (a selection, an Insights category), if any."""
    raw = (task.filters or {}).get("instant_ids")
    if not isinstance(raw, list):
        return None
    return list(dict.fromkeys(str(v) for v in raw if v not in (None, "")))


def resolve_instant_rows(task) -> tuple[str, ...] | None:
    """The eval-task resolver's hook: a task started by Instant eval reads the
    rows its run picked, in sample order. None for any other task."""
    filters = getattr(task, "filters", None)
    if not isinstance(filters, dict) or not filters.get(RUN_MARKER):
        return None
    from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun

    run = (
        InstantEvalRun.objects.filter(eval_task_id=task.id)
        .select_related("eval_task")
        .first()
    )
    if run is None:
        return None
    extend_run(run)
    return tuple(
        InstantEvalRow.objects.filter(task_id=task.id)
        .order_by("sample_rank", "id")
        .values_list("row_id", flat=True)
    )
