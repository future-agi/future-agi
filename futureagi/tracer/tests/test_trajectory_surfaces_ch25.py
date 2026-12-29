"""Live ClickHouse 25.3 proof that the remaining reader surfaces show the
inline span (RD-8, RD-9, RD-10, RD-12).

A private database gets the full v2 schema and one small set of traces,
written twice:

- COMPACT: every conversation side is items_v1: a preview in ``input`` that
  holds none of the content, the pointers, and its items in
  ``trajectory_items`` (system messages in the project scope). A compacted
  root carries the promoted-input sentinel instead of ``input.value``.
- INLINE: the same span ids as plain dev rows.

Every surface is read for COMPACT with the store READY and for INLINE with
it NOT_READY (the dev statement), and the user-visible values must be equal:
session first/last messages and attributes, session navigation, the session
message picker, trace-list roots and the first-LLM fallback, the cluster RCA
search, the instant-eval excerpt source and the Insights activity read. A
second database without 040 runs every touched statement while NOT_READY.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep
from types import SimpleNamespace

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)

pytestmark = pytest.mark.integration

READY = TrajectoryReadState.READY
NOT_READY = TrajectoryReadState.NOT_READY
KILLED = TrajectoryReadState.KILLED

CONTRACT_DIR = Path(__file__).parent / "fixtures" / "trajectory_contract"
with (CONTRACT_DIR / "spans.jsonl").open(encoding="utf-8") as _fh:
    _BASE = json.loads(_fh.readline())

COMPACT = "7c000000-0000-4000-8000-00000000c0de"
INLINE = "7c000000-0000-4000-8000-0000000011e0"
S1 = "7c5e0000-0000-4000-8000-000000000001"
S2 = "7c5e0000-0000-4000-8000-000000000002"
T0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
OLD = "2026-11-01 00:00:00.000000"
PREVIEW = "[preview]"
SERVICE = _BASE["service_name"]
VERSION = int(_BASE["_version"])


def _conversation(messages):
    text = '{"messages":['
    cuts = []
    for index, message in enumerate(messages):
        encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        if index:
            text += ","
        start = len(text)
        text += encoded
        cuts.append((start, len(text), message.get("role") == "system"))
    return text + "]}", cuts


CONV1 = _conversation(
    [
        {"role": "system", "content": "You are a careful planner."},
        {"role": "user", "content": "needle-early: first question"},
        {"role": "assistant", "content": "first reply"},
        {"role": "user", "content": "what is the weather"},
    ]
)
CONV2 = _conversation(
    [
        {"role": "user", "content": "second trace generation prompt"},
        {"role": "assistant", "content": "noted"},
    ]
)
CONV3 = _conversation(
    [
        {"role": "user", "content": "third trace question é with more words"},
        {"role": "assistant", "content": "ok"},
    ]
)
CONV_MEDIA = _conversation(
    [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "https://img"}},
            ],
        },
        {"role": "assistant", "content": "seen"},
        {"role": "user", "content": "and now?"},
    ]
)
CONV_PLAIN = _conversation(
    [{"role": "user", "content": "plain step"}, {"role": "assistant", "content": "a"}]
)
CONV_ERR = _conversation(
    [{"role": "user", "content": "failing step"}, {"role": "assistant", "content": "b"}]
)


def _trace(n):
    return f"7c7a0000-0000-4000-8000-{n:012d}"


T1, T2, T3, T4 = (_trace(i) for i in (1, 2, 3, 4))
# (id, trace, parent, kind, seconds, session, status, input, output, promoted)
SPANS = [
    ("r1", T1, "", "llm", 0, S1, "UNSET", CONV1, "plain answer", True),
    ("r2", T2, "", "chain", 5, S2, "UNSET", "", "", False),
    ("l2", T2, "r2", "llm", 6, S2, "UNSET", CONV2, "llm answer", False),
    ("r3", T3, "", "llm", 10, S1, "UNSET", CONV3, "third answer", False),
    ("r4", T4, "", "chain", 20, None, "UNSET", "activity root", "done", False),
    ("a2", T4, "r4", "llm", 21, None, "UNSET", CONV_MEDIA, "seen", False),
    ("a1", T4, "r4", "tool", 22, None, "OK", '{"q":"tool args"}', "result", False),
    ("a3", T4, "r4", "llm", 23, None, "UNSET", CONV_PLAIN, "a", False),
    ("a4", T4, "r4", "llm", 24, None, "ERROR", CONV_ERR, "b", False),
]


def _span_id(name):
    return f"7c{name}".ljust(16, "0")


def _start(seconds):
    return (T0 + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S.%f")


def _rows(project):
    """The span rows of ``project`` and, for COMPACT, its items."""
    spans, items = [], []
    for (
        name,
        trace,
        parent,
        kind,
        seconds,
        session,
        status,
        inp,
        out,
        promoted,
    ) in SPANS:
        scope = session or trace
        row = {
            **{k: v for k, v in _BASE.items() if k not in ("input", "output")},
            "project_id": project,
            "id": _span_id(name),
            "trace_id": trace,
            "parent_span_id": _span_id(parent) if parent else "",
            "observation_type": kind,
            "name": f"{kind}.{name}",
            "start_time": _start(seconds),
            "end_time": _start(seconds + 1),
            "created_at": OLD,
            "trace_session_id": session,
            "status": status,
            "attrs_string": {"user.tag": name},
            "attributes_extra": {"user.tag": name},
            "input": inp if isinstance(inp, str) else inp[0],
            "output": out,
            "payload_encoding": "inline",
            "payload_envelope": "",
            "input_item_hashes": [],
            "output_item_hashes": [],
            "tool_def_hashes": [],
            "item_scope_id": "",
        }
        if not isinstance(inp, str):
            text, cuts = inp
            if promoted:
                row["attributes_extra"] = {"user.tag": name, "input.value": text}
            if project == COMPACT:
                gaps, hashes, pos = [], [], 0
                for start, end, project_scoped in cuts:
                    gaps.append(text[pos:start])
                    content = text[start:end]
                    digest = payload_checksum(content)
                    item_scope = (
                        trajectory_hydration.PROJECT_SCOPE_ID
                        if project_scoped
                        else scope
                    )
                    hashes.append(("p:" + digest) if project_scoped else digest)
                    items.append(
                        {
                            "project_id": project,
                            "scope_id": item_scope,
                            "item_hash": digest,
                            "item_type": "message",
                            "role": "",
                            "content": content,
                            "persisted_at": OLD,
                        }
                    )
                    pos = end
                gaps.append(text[pos:])
                template = {
                    "g": gaps,
                    "r": "m" * len(cuts),
                    "il": len(text),
                    "x": payload_checksum(text),
                }
                row.update(
                    input=PREVIEW,
                    payload_encoding="items_v1",
                    payload_envelope=json.dumps({"v": 2, "in": template}),
                    input_item_hashes=hashes,
                    item_scope_id=scope,
                )
                if promoted:
                    row["attributes_extra"] = {
                        "user.tag": name,
                        "__fi_promoted_input_key": "input.value",
                    }
        row["attributes_extra"] = json.dumps(row["attributes_extra"])
        spans.append(row)
    return spans, items


def _insert(http, table, rows):
    http.raw_insert(
        table,
        insert_block="".join(json.dumps(r) + "\n" for r in rows).encode("utf-8"),
        fmt="JSONEachRow",
    )


class _Analytics:
    """``execute_ch_query`` over the native client of the private database."""

    def __init__(self, native):
        self.native = native
        self.statements: list[str] = []

    def execute_ch_query(
        self, sql, params=None, timeout_ms=None, settings=None, **_server_caps
    ):
        self.statements.append(sql)
        rows, columns = self.native.execute(sql, params or None, with_column_types=True)
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows],
            columns=names,
        )


@pytest.fixture(autouse=True)
def _fresh_state_cache():
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()


def _open(prefix, apply):
    stack = ExitStack()
    try:
        database = stack.enter_context(_ch_test_owned_database(prefix))
        apply(database)
        http = _open_ch_test_http_client(database=database)
        stack.callback(http.close)
        native = stack.enter_context(_ch_test_native_client(database=database))
    except pytest.skip.Exception as exc:
        stack.close()
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(f"the surface tests must run in CI: {exc}", pytrace=False)
        raise
    assert native.execute("SELECT version()")[0][0].startswith("25.3.")
    return stack, database, http, native


@pytest.fixture(scope="module")
def ch():
    stack, database, http, native = _open("test_traj_surf_", _ch_test_apply_v2_schema)
    with stack:
        for project in (COMPACT, INLINE):
            spans, items = _rows(project)
            if items:
                _insert(http, "trajectory_items", items)
            _insert(http, "spans", spans)
        yield SimpleNamespace(
            database=database, http=http, native=native, analytics=_Analytics(native)
        )


def _items_query(ch):
    from tracer.services.clickhouse.v2.trajectory_refs import analytics_items_query

    return analytics_items_query(ch.analytics)


def _each(ch):
    """(project, state) for the compacted read and the dev read."""
    return ((COMPACT, READY), (INLINE, NOT_READY))


def _time_filter():
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (T0 - timedelta(days=1)).isoformat(),
                (T0 + timedelta(days=1)).isoformat(),
            ],
        },
    }


# --------------------------------------------------------------------------- #
# RD-8 (b): session list first/last message and root attributes, page and CSV
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("csv", [False, True])
def test_session_list_first_last_message_hydrated_page_and_csv(ch, csv):
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SESSION_ATTRIBUTE_REF_LIST,
        SessionListQueryBuilderV2,
        hydrate_session_page_rows,
    )

    seen = {}
    for project, state in _each(ch):
        with pinned_read_state(state):
            builder = SessionListQueryBuilderV2(
                project_id=project,
                filters=[_time_filter()],
                page_number=0,
                page_size=25,
            )
            sql, params = builder.build_page_hydration_query([S1, S2])
            rows = ch.analytics.execute_ch_query(sql, params).data
            if state is READY:
                hydrate_session_page_rows(
                    rows, _items_query(ch), state=READY, surface="test", csv=csv
                )
        assert all(SESSION_ATTRIBUTE_REF_LIST not in row for row in rows)
        seen[project] = {
            str(row["session_id"]): (
                row["first_message"],
                row["last_message"],
                sorted(
                    json.dumps(json.loads(a), sort_keys=True)
                    for a in row["session_attribute_json_list"]
                ),
            )
            for row in rows
        }
    assert seen[COMPACT] == seen[INLINE]
    first, last, attributes = seen[COMPACT][S1]
    assert (first, last) == (CONV1[0], CONV3[0])
    # The compacted root's sentinel is gone and input.value is back.
    assert any('"input.value"' in a for a in attributes)
    assert not any("__fi_promoted_" in a for a in attributes)
    # S2's root has no input: its message falls back to the LLM child.
    assert seen[COMPACT][S2][:2] == (CONV2[0], CONV2[0])


def test_session_list_missing_item_keeps_preview_marked(ch):
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SESSION_MESSAGES_UNAVAILABLE_KEY,
        SessionListQueryBuilderV2,
        hydrate_session_page_rows,
    )

    with pinned_read_state(READY):
        builder = SessionListQueryBuilderV2(
            project_id=COMPACT, filters=[_time_filter()], page_number=0, page_size=25
        )
        sql, params = builder.build_page_hydration_query([S2])
        rows = ch.analytics.execute_ch_query(sql, params).data

        def no_items(_sql, _params):
            return []

        hydrate_session_page_rows(rows, no_items, state=READY, surface="test", csv=True)
    (row,) = rows
    assert row[SESSION_MESSAGES_UNAVAILABLE_KEY] == ["first_message", "last_message"]
    assert row["first_message"] == trajectory_hydration.CSV_UNAVAILABLE_PREFIX + PREVIEW


# --------------------------------------------------------------------------- #
# RD-8 (c): session navigation and the session message picker
# --------------------------------------------------------------------------- #
def test_session_analytics_first_last_message_hydrated(ch):
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2.query_builders.session_analytics import (
        SessionAnalyticsQueryBuilderV2,
    )
    from tracer.utils.session import _hydrate_navigation_messages

    seen = {}
    for project, state in _each(ch):
        with pinned_read_state(state):
            sql, params = SessionAnalyticsQueryBuilderV2(
                project_id=project, filters=[_time_filter()]
            ).build_session_navigation_query()
            rows = ch.analytics.execute_ch_query(sql, params).data
            _hydrate_navigation_messages(
                rows,
                ch.analytics,
                filters=[],
                sort_params=[{"column_id": "first_message", "direction": "asc"}],
                deadline=ReadDeadline.start(30_000),
            )
        seen[project] = {
            str(r["trace_session_id"]): (r["first_message"], r["last_message"])
            for r in rows
        }
    assert seen[COMPACT] == seen[INLINE]
    assert seen[COMPACT][S1] == (CONV1[0], CONV3[0])


@pytest.mark.parametrize("position", ["first", "last"])
@pytest.mark.parametrize("search", ["", "needle-early", "third trace", "mmm", '"x"'])
def test_session_message_filter_values_hydrated(ch, position, search):
    from tracer.services.clickhouse.filter_value_reads import (
        read_session_message_filter_values,
    )

    seen = {}
    for project, state in _each(ch):
        with pinned_read_state(state):
            seen[project] = read_session_message_filter_values(
                ch.analytics,
                project_id=project,
                message_position=position,
                search=search,
                now=T0 + timedelta(days=1),
            ).values
    assert seen[COMPACT] == seen[INLINE]
    if search in ("", "needle-early") and position == "first":
        assert CONV1[0] in seen[COMPACT]
    if search in ("mmm", '"x"'):
        # Envelope structure is never searched.
        assert seen[COMPACT] == ()


# --------------------------------------------------------------------------- #
# Scope gate misses: a scope the item gate finds without items (replica lag on
# a project's first compacted span, or items lost) keeps the stored input, and
# a compacted root a message read evaluates fails the statement with the
# marker instead of supplying its preview. An inline-only scope reads exactly
# the dev values through the same guard.
# --------------------------------------------------------------------------- #
def _message_text_filter(column="first_message", value="needle-early"):
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": "text",
            "filter_op": "contains",
            "filter_value": value,
        },
    }


@pytest.mark.parametrize("position", ["first", "last"])
def test_session_message_picker_fails_on_a_compacted_root_the_gate_missed(ch, position):
    from tracer.services.clickhouse.filter_value_reads import (
        read_session_message_filter_values,
    )

    def values(project, state):
        with (
            pinned_read_state(state),
            trajectory_sql.pinned_compacted_scope(False),
        ):
            return read_session_message_filter_values(
                ch.analytics,
                project_id=project,
                message_position=position,
                now=T0 + timedelta(days=1),
            ).values

    with pytest.raises(trajectory_hydration.TrajectoryHydrationUnavailable) as caught:
        values(COMPACT, READY)
    assert caught.value.code == "logical_content_unavailable"
    dev = values(INLINE, NOT_READY)
    assert dev
    assert values(INLINE, READY) == dev
    assert values(INLINE, KILLED) == dev


def _session_list_ids(ch, project, state, *, filters=(), sort_params=()):
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    with (
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        sql, params = SessionListQueryBuilderV2(
            project_id=project,
            filters=[_time_filter(), *filters],
            sort_params=list(sort_params),
            page_number=0,
            page_size=25,
        ).build()
    rows = ch.analytics.execute_ch_query(sql, params).data
    return [str(row["session_id"]) for row in rows]


@pytest.mark.parametrize(
    ("filters", "sort_params"),
    [
        ((_message_text_filter(),), ()),
        ((), ({"column_id": "first_message", "direction": "asc"},)),
    ],
    ids=["filter", "sort"],
)
def test_session_list_message_read_fails_on_a_compacted_root_the_gate_missed(
    ch, filters, sort_params
):
    shape = {"filters": filters, "sort_params": sort_params}
    with pytest.raises(Exception) as caught:
        _session_list_ids(ch, COMPACT, READY, **shape)
    typed = trajectory_sql.logical_content_error(caught.value)
    assert typed is not None, str(caught.value)[:500]
    assert typed.code == "logical_content_unavailable"
    dev = _session_list_ids(ch, INLINE, NOT_READY, **shape)
    assert S1 in dev
    assert _session_list_ids(ch, INLINE, READY, **shape) == dev


def _graph_session_ids(ch, project, state, item):
    from tracer.services.clickhouse.exact_graph_reads import (
        _session_aggregate_source_sql,
    )

    with (
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        source, params = _session_aggregate_source_sql(
            project_id=project,
            filters=[item],
            start_date=T0 - timedelta(days=1),
            end_date=T0 + timedelta(days=1),
            include_trace_ids=False,
            anchor_by_session_start=True,
        )
    bound = {
        key: tuple(value) if isinstance(value, list) else value
        for key, value in params.items()
    }
    rows = ch.native.execute(
        f"SELECT toString(session_id) FROM ({source}) ORDER BY session_id", bound
    )
    return [row[0] for row in rows]


@pytest.mark.parametrize("column", ["first_message", "last_message"])
def test_session_graph_message_filter_fails_on_a_compacted_root_the_gate_missed(
    ch, column
):
    item = _message_text_filter(column, "e")
    with pytest.raises(Exception) as caught:
        _graph_session_ids(ch, COMPACT, READY, item)
    typed = trajectory_sql.logical_content_error(caught.value)
    assert typed is not None, str(caught.value)[:500]
    assert typed.code == "logical_content_unavailable"
    dev = _graph_session_ids(ch, INLINE, NOT_READY, item)
    assert S1 in dev
    assert _graph_session_ids(ch, INLINE, READY, item) == dev


def _fresh_compacted_project(ch):
    """The COMPACT spans under a new project, written just now (the table's
    default write time) and without items: a project's first compacted spans
    on a replica that does not have their items yet."""
    project = str(uuid.uuid4())
    spans, _items = _rows(COMPACT)
    for row in spans:
        row["project_id"] = project
        row.pop("created_at")
    _insert(ch.http, "spans", spans)
    return project


def test_session_message_reads_retry_a_fresh_compacted_root_the_gate_missed(ch):
    """A compacted root written within the fresh window can be replica lag:
    the picker, the session list and the session graph fail it with the
    retryable marker, not the one for content that is gone (the roots the
    tests above read were written long ago)."""
    from tracer.services.clickhouse.filter_value_reads import (
        read_session_message_filter_values,
    )

    project = _fresh_compacted_project(ch)
    item = _message_text_filter()
    with (
        pinned_read_state(READY),
        trajectory_sql.pinned_compacted_scope(False),
        pytest.raises(trajectory_hydration.TrajectoryHydrationUnavailable) as caught,
    ):
        read_session_message_filter_values(
            ch.analytics,
            project_id=project,
            message_position="first",
            now=T0 + timedelta(days=1),
        )
    assert caught.value.code == "logical_content_not_yet_visible"
    assert caught.value.retryable
    with pytest.raises(Exception) as listed:
        _session_list_ids(ch, project, READY, filters=(item,))
    typed = trajectory_sql.logical_content_error(listed.value)
    assert typed is not None, str(listed.value)[:500]
    assert typed.code == "logical_content_not_yet_visible"
    with pytest.raises(Exception) as graphed:
        _graph_session_ids(ch, project, READY, item)
    typed = trajectory_sql.logical_content_error(graphed.value)
    assert typed is not None, str(graphed.value)[:500]
    assert typed.code == "logical_content_not_yet_visible"


# --------------------------------------------------------------------------- #
# RD-8 (a, d): trace list roots and the first-LLM fallback
# --------------------------------------------------------------------------- #
def _root_identity(project, trace, span, seconds, kind):
    start_us = int((T0 + timedelta(seconds=seconds)).timestamp() * 1_000_000)
    return (
        project,
        trace,
        _span_id(span),
        start_us,
        kind,
        SERVICE,
        start_us // 3_600_000_000 * 3_600_000_000,
        VERSION,
    )


def test_trace_list_page_returns_hydrated_root_content_and_first_llm_fallback(ch):
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        FIRST_LLM_POINTER_COLUMNS,
        TraceListQueryBuilderV2,
        apply_trace_rollup,
        hydrate_trace_content_rows,
    )

    roots = [(T1, "r1", 0, "llm"), (T2, "r2", 5, "chain"), (T3, "r3", 10, "llm")]
    seen = {}
    for project, state in _each(ch):
        with pinned_read_state(state):
            builder = TraceListQueryBuilderV2(
                project_id=project, filters=[_time_filter()]
            )
            sql, params = builder.build_content_query(
                [t for t, *_ in roots],
                root_identities=[_root_identity(project, *r) for r in roots],
                include_trace_rollup=True,
                include_trajectory=True,
            )
            rows = ch.analytics.execute_ch_query(sql, params).data
            if state is READY:
                hydrate_trace_content_rows(
                    rows, _items_query(ch), state=READY, surface="test"
                )
        entries = {}
        for row in rows:
            assert not set(FIRST_LLM_POINTER_COLUMNS) & set(row)
            entry = {"input": row["input"], "output": row["output"]}
            apply_trace_rollup(entry, row)
            entries[row["trace_id"]] = {k: entry[k] for k in ("input", "output")}
        seen[project] = entries
    assert seen[COMPACT] == seen[INLINE]
    assert seen[COMPACT][T1]["input"] == CONV1[0]
    # T2's root is empty: the list shows its first LLM span's content.
    assert seen[COMPACT][T2] == {"input": CONV2[0], "output": "llm answer"}


# --------------------------------------------------------------------------- #
# Voice call list and attribute-key discovery: the promoted root attribute
# --------------------------------------------------------------------------- #
def _voice_root_row(ch, project, state, items_query=None):
    from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
        VoiceCallListQueryBuilderV2,
        restore_voice_promoted_attributes,
    )

    identity = _root_identity(project, T1, "r1", 0, "llm")
    with pinned_read_state(state):
        builder = VoiceCallListQueryBuilderV2(
            project_id=project, filters=[_time_filter()]
        )
        sql, params = builder.build_content_query(
            [identity[2]], root_identities=[identity]
        )
        rows = ch.analytics.execute_ch_query(sql, params).data
        if state is not NOT_READY:
            restore_voice_promoted_attributes(
                rows,
                items_query or _items_query(ch),
                state=state,
                surface="test",
            )
    (row,) = rows
    return row


def test_voice_list_root_attributes_items_v1_equal_inline(ch):
    compact = _voice_root_row(ch, COMPACT, READY)
    inline = _voice_root_row(ch, INLINE, NOT_READY)

    attrs = json.loads(compact["span_attributes"])
    assert attrs == json.loads(inline["span_attributes"])
    assert attrs["input.value"] == CONV1[0]
    assert not set(attrs) & set(trajectory_sql.SENTINEL_KEYS)
    assert trajectory_hydration.CONTENT_UNAVAILABLE_KEY not in compact


def test_voice_list_root_attribute_unavailable_is_marked_never_a_preview(ch):
    def no_items(_sql, _params):
        return []

    def never(_sql, _params):
        raise AssertionError("the kill switch fetches no item")

    for state, items_query in ((READY, no_items), (KILLED, never)):
        row = _voice_root_row(ch, COMPACT, state, items_query=items_query)
        attrs = json.loads(row["span_attributes"])
        assert "input.value" not in attrs, state
        assert PREVIEW not in json.dumps(attrs), state
        assert not set(attrs) & set(trajectory_sql.SENTINEL_KEYS), state
        assert row[trajectory_hydration.CONTENT_UNAVAILABLE_KEY] == ["input"], state


class _AttributeExecutor:
    """``AttributeReadSelector`` executor over the private database."""

    def __init__(self, native):
        self.native = native
        self.statements: list[str] = []

    def execute(self, query, params, *, timeout_ms, settings, retained_until=None):
        from tracer.services.clickhouse.attribute_reads import AttributeQueryPage

        self.statements.append(query)
        rows, columns = self.native.execute(
            query,
            params,
            with_column_types=True,
            settings={**settings, "max_execution_time": max(timeout_ms / 1000, 5.0)},
        )
        names = [name for name, _type in columns]
        return AttributeQueryPage(
            data=[dict(zip(names, row, strict=True)) for row in rows],
            query_time_ms=0.0,
        )


def _attribute_selector(native, *, mode="all"):
    from tracer.services.clickhouse.attribute_reads import AttributeReadSelector

    return AttributeReadSelector(
        _AttributeExecutor(native),
        now=T0 + timedelta(days=1),
        json_attribute_mode=mode,
    )


def _key_types(read):
    return {(row.key, row.type) for row in read.rows}


@pytest.mark.parametrize("exact_key", [None, "input.value"])
@pytest.mark.parametrize("mode", ["all", "scalars"])
def test_attribute_key_discovery_items_v1_equals_inline(ch, exact_key, mode):
    seen = {}
    for project, state in (*_each(ch), (COMPACT, KILLED)):
        with pinned_read_state(state):
            read = _attribute_selector(ch.native, mode=mode).discover_keys(
                [project], exact_key=exact_key
            )
        seen[(project, state)] = _key_types(read)
    compact = seen[(COMPACT, READY)]
    assert compact == seen[(INLINE, NOT_READY)]
    # Key discovery needs no item: the kill switch lists the same keys.
    assert compact == seen[(COMPACT, KILLED)]
    assert ("input.value", "string") in compact
    assert not {key for key, _type in compact} & set(trajectory_sql.SENTINEL_KEYS)


def test_attribute_key_discovery_never_lists_a_sentinel_of_a_compacted_span(ch):
    with pinned_read_state(READY):
        read = _attribute_selector(ch.native).discover_keys(
            [COMPACT], exact_key=trajectory_hydration.SENTINEL_PROMOTED_INPUT_KEY
        )
    assert read.rows == ()


@pytest.mark.parametrize("exact_key", [None, "input.value"])
def test_attribute_key_cursor_page_items_v1_equals_inline(ch, exact_key):
    seen = {}
    for project, state in _each(ch):
        with pinned_read_state(state):
            page = _attribute_selector(ch.native).read_key_cursor_page(
                [project],
                page_size=50,
                window_start=T0 - timedelta(hours=1),
                window_end=T0 + timedelta(hours=1),
                exact_key=exact_key,
            )
        seen[project] = {row.key for row in page.rows}
    assert seen[COMPACT] == seen[INLINE]
    assert "input.value" in seen[COMPACT]
    assert not seen[COMPACT] & set(trajectory_sql.SENTINEL_KEYS)


# --------------------------------------------------------------------------- #
# RD-10: cluster RCA text search
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "query",
    [
        "needle-early",
        # Spans the end of one message item, a gap and the next item.
        'question"},{"role":"assistant',
        "plain answer",
        # Envelope structure and item hashes are never content.
        '"g":',
        "mmm",
        "__project__",
        "SEARCH_HASH_PREFIX",
    ],
)
def test_rca_search_equals_inline(ch, monkeypatch, query):
    from tracer.services.clickhouse import cluster_rca_spans

    if query == "SEARCH_HASH_PREFIX":
        query = payload_checksum(CONV1[0][CONV1[1][1][0] : CONV1[1][1][1]])[:10]
    monkeypatch.setattr(cluster_rca_spans, "_analytics", ch.analytics)
    trace_ids = [T1, T2, T3, T4]
    seen = {}
    for project, state in _each(ch):
        with pinned_read_state(state):
            spans, span_counts = cluster_rca_spans.search_spans_in_traces(
                project, trace_ids, query, limit=50
            )
            traces, trace_count = cluster_rca_spans.search_trace_ids(
                project, trace_ids, query
            )
            sessions, session_counts = cluster_rca_spans.search_sessions_in_traces(
                project, trace_ids, query, limit=50
            )
        seen[project] = (
            sorted((s["span_id"], s["input"], s["output"]) for s in spans),
            sorted(traces),
            sorted(sessions),
            (span_counts, trace_count, session_counts),
        )
    assert seen[COMPACT] == seen[INLINE]
    expected_hit = query in (
        "needle-early",
        'question"},{"role":"assistant',
        "plain answer",
    )
    assert bool(seen[COMPACT][1]) is expected_hit


def test_rca_search_fails_closed_when_items_are_gone(ch, monkeypatch):
    from tracer.services.clickhouse import cluster_rca_spans

    monkeypatch.setattr(cluster_rca_spans, "_analytics", ch.analytics)
    gone = "7c000000-0000-4000-8000-0000000090e0"
    spans, _items = _rows(COMPACT)
    _insert(ch.http, "spans", [{**row, "project_id": gone} for row in spans])
    with (
        pinned_read_state(READY),
        pytest.raises(trajectory_hydration.TrajectoryHydrationUnavailable) as caught,
    ):
        cluster_rca_spans.search_trace_ids(gone, [T1], "needle-early")
    assert caught.value.code == "logical_content_unavailable"


# --------------------------------------------------------------------------- #
# RD-10 cost: the RCA search reads only the searched traces past PREWHERE
# --------------------------------------------------------------------------- #
GROWN = "7c000000-0000-4000-8000-0000000c0575"
# Spans per growth batch, each with its own scope and items. One batch's
# items fill more than a granule (8192 rows), so the granule the searched
# traces' items share is full after the first batch and stays the same.
GROWN_SPANS = 4096
GROWN_ITEMS = 3
STAMP = "%Y-%m-%d %H:%M:%S.%f"


class _QueryLoggedAnalytics(_Analytics):
    """``_Analytics`` that runs every statement under a query id of its own,
    to read the statement's query-log row afterwards."""

    def __init__(self, native):
        super().__init__(native)
        self.query_ids: list[str] = []

    def execute_ch_query(
        self, sql, params=None, timeout_ms=None, settings=None, **_server_caps
    ):
        query_id = f"rca_cost_{uuid.uuid4().hex}"
        self.query_ids.append(query_id)
        self.statements.append(sql)
        rows, columns = self.native.execute(
            sql, params or None, with_column_types=True, query_id=query_id
        )
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows],
            columns=names,
        )


def _rows_read_past_prewhere(native, query_ids):
    """``RowsReadByMainReader`` summed over the statements: the rows each one
    read after its PREWHERE filter, from every table it read."""
    expected = set(query_ids)
    for _attempt in range(50):
        native.execute("SYSTEM FLUSH LOGS")
        rows = native.execute(
            "SELECT query_id, ProfileEvents['RowsReadByMainReader'] "
            "FROM system.query_log "
            "WHERE query_id IN %(ids)s AND type = 'QueryFinish'",
            {"ids": sorted(expected)},
        )
        if {query_id for query_id, _n in rows} == expected:
            return sum(n for _query_id, n in rows)
        sleep(0.1)
    pytest.fail(f"no query-log row for every RCA statement: {sorted(expected)}")


def _statement_costs(native, query_ids):
    """Per statement, in the order of ``query_ids``."""
    expected = set(query_ids)
    rows = []
    for _attempt in range(50):
        native.execute("SYSTEM FLUSH LOGS")
        rows = native.execute(
            "SELECT query_id, query_kind, "
            "ProfileEvents['RowsReadByPrewhereReaders'], "
            "ProfileEvents['RowsReadByMainReader'], "
            "ProfileEvents['SelectedRows'], ProfileEvents['SelectedMarks'], "
            "read_rows, read_bytes, leftUTF8(query, 300) "
            "FROM system.query_log "
            "WHERE query_id IN %(ids)s AND type = 'QueryFinish'",
            {"ids": sorted(expected)},
        )
        if {row[0] for row in rows} == expected:
            break
        sleep(0.1)
    order = {query_id: n for n, query_id in enumerate(query_ids)}
    return sorted(rows, key=lambda row: order[row[0]])


def _cost_line(label, row):
    """One statement's counters on one line."""
    _query_id, kind, prewhere, main, rows, marks, read_rows, read_bytes, text = row
    return (
        f"  {label} {kind}: prewhere={prewhere} main={main} "
        f"selected_rows={rows} selected_marks={marks} "
        f"read_rows={read_rows} read_bytes={read_bytes} | {' '.join(text.split())}"
    )


def _cost_report(native, read, control, search_ids, control_ids):
    lines = [f"read={read} control={control}"]
    try:
        for batch, (ids, controls) in enumerate(
            zip(search_ids, control_ids, strict=True), 1
        ):
            for row in _statement_costs(native, ids):
                lines.append(_cost_line(f"batch {batch} search", row))
            for row in _statement_costs(native, controls):
                lines.append(_cost_line(f"batch {batch} control", row))
    except Exception as exc:  # printed, never raised
        lines.append(f"report failed: {type(exc).__name__}: {str(exc)[:300]!r}")
    return "\n".join(lines)


def _merge_items(native):
    """Merge each trajectory_items partition into one part, and check it: an
    OPTIMIZE that merged nothing would leave the granule layout to chance."""
    for _attempt in range(20):
        native.execute("OPTIMIZE TABLE trajectory_items FINAL")
        (parts,) = native.execute(
            "SELECT max(n) FROM (SELECT count() AS n FROM system.parts "
            "WHERE database = currentDatabase() AND table = 'trajectory_items' "
            "AND active GROUP BY partition_id)"
        )
        if parts[0] == 1:
            return
        sleep(0.1)
    pytest.fail("trajectory_items did not merge to one part per partition")


def _grown_rows(batch):
    """``GROWN_SPANS`` compacted llm spans of GROWN outside the searched
    traces, two days later (another partition), each with ``GROWN_ITEMS``
    items in a scope of its own that sorts after the searched scopes."""
    spans, items = [], []
    day = T0 + timedelta(days=2)
    for n in range(GROWN_SPANS):
        scope = f"zz-{batch}-{n:06d}"
        messages = [
            {"role": "user", "content": f"filler {batch} {n} {k}"}
            for k in range(GROWN_ITEMS)
        ]
        text, cuts = _conversation(messages)
        gaps, hashes, pos = [], [], 0
        for start, end, _project_scoped in cuts:
            gaps.append(text[pos:start])
            digest = payload_checksum(text[start:end])
            hashes.append(digest)
            items.append(
                {
                    "project_id": GROWN,
                    "scope_id": scope,
                    "item_hash": digest,
                    "item_type": "message",
                    "role": "",
                    "content": text[start:end],
                    "persisted_at": OLD,
                }
            )
            pos = end
        gaps.append(text[pos:])
        template = {
            "g": gaps,
            "r": "m" * len(cuts),
            "il": len(text),
            "x": payload_checksum(text),
        }
        start_at = day + timedelta(seconds=n)
        spans.append(
            {
                **{k: v for k, v in _BASE.items() if k not in ("input", "output")},
                "project_id": GROWN,
                "id": f"7d{batch:02d}{n:012d}",
                "trace_id": f"7c7b{batch:04d}-0000-4000-8000-{n:012d}",
                "parent_span_id": "",
                "observation_type": "llm",
                "name": "llm.filler",
                "start_time": start_at.strftime(STAMP),
                "end_time": (start_at + timedelta(seconds=1)).strftime(STAMP),
                "created_at": OLD,
                "trace_session_id": None,
                "status": "UNSET",
                "attrs_string": {"user.tag": "filler"},
                "attributes_extra": json.dumps({"user.tag": "filler"}),
                "input": PREVIEW,
                "output": "filler answer",
                "payload_encoding": "items_v1",
                "payload_envelope": json.dumps({"v": 2, "in": template}),
                "input_item_hashes": hashes,
                "output_item_hashes": [],
                "tool_def_hashes": [],
                "item_scope_id": scope,
            }
        )
    return spans, items


def _relation_scoped_in_where(side, scope):
    """The trace-scoped relation as the RCA search ran it before: the scope
    in WHERE behind the project-only PREWHERE, and the referenced-items set
    filtering the item read in WHERE."""
    sql = trajectory_sql.logical_content_relation_sql(
        side, project_sql="project_id = %(pid)s", span_scope_sql=scope
    )
    suffix = f"\n              AND ({scope})"
    inline = f"AND NOT {trajectory_sql.side_is_inline_sql(side)}"
    items = "(project_id, scope_id, toString(item_hash)) IN ("
    typed = trajectory_sql._TYPED_ITEM_KEYS_OPEN
    prewhere_items = f"PREWHERE (project_id = %(pid)s)\n                AND {typed}"
    where_items = f"PREWHERE project_id = %(pid)s\n                WHERE {items}"
    typed_close = f"\n                {trajectory_sql._TYPED_ITEM_KEYS_CLOSE}\n"
    assert sql.count(suffix) == sql.count(inline) == 2
    assert sql.count(prewhere_items) == sql.count(typed_close) == 1
    sql = sql.replace(suffix, "").replace(inline, inline + suffix)
    sql = sql.replace(typed_close, "\n                )\n")
    return sql.replace(prewhere_items, where_items)


def test_rca_search_reads_no_other_trace_past_prewhere(ch, monkeypatch):
    """Grown by compacted spans and items outside the searched traces, the
    project's RCA search reads no more rows past PREWHERE, and finds what
    the inline spans give. The control is the relation as it was, with the
    trace scope in WHERE: it reads the growth past PREWHERE, so the count
    can see the cost the search had (it grew with the project's compacted
    content, not with the traces searched)."""
    from tracer.services.clickhouse import cluster_rca_spans

    analytics = _QueryLoggedAnalytics(ch.native)
    monkeypatch.setattr(cluster_rca_spans, "_analytics", analytics)
    trace_ids = [T1, T2, T3, T4]
    scope = cluster_rca_spans._RCA_TRACE_SCOPE
    cte = cluster_rca_spans._RCA_TRACE_SCOPE_CTE

    def search(project, state):
        with pinned_read_state(state):
            spans, span_counts = cluster_rca_spans.search_spans_in_traces(
                project, trace_ids, "needle-early", limit=50
            )
            traces, trace_count = cluster_rca_spans.search_trace_ids(
                project, trace_ids, "needle-early"
            )
        found = sorted((s["span_id"], s["input"], s["output"]) for s in spans)
        return found, sorted(traces), (span_counts, trace_count)

    expected = search(INLINE, NOT_READY)
    assert expected[1]
    span_rows, item_rows = _rows(COMPACT)
    for table, rows in (("trajectory_items", item_rows), ("spans", span_rows)):
        _insert(ch.http, table, [{**row, "project_id": GROWN} for row in rows])
    read, control = [], []
    search_ids, control_id_sets = [], []
    for batch in (1, 2):
        grown_spans, grown_items = _grown_rows(batch)
        _insert(ch.http, "trajectory_items", grown_items)
        _insert(ch.http, "spans", grown_spans)
        # One items layout per measurement, whatever merges ran in between:
        # the searched items' granule holds the first batch's items.
        _merge_items(ch.native)
        analytics.query_ids.clear()
        assert search(GROWN, READY) == expected
        read.append(_rows_read_past_prewhere(ch.native, analytics.query_ids))
        search_ids.append(list(analytics.query_ids))
        control_ids = []
        for side in (trajectory_sql.INPUT_SIDE, trajectory_sql.OUTPUT_SIDE):
            query_id = f"rca_cost_{uuid.uuid4().hex}"
            relation = _relation_scoped_in_where(side, scope)
            ch.native.execute(
                f"{cte} SELECT count() FROM ({relation})",
                {"pid": GROWN, "tids": trace_ids},
                query_id=query_id,
            )
            control_ids.append(query_id)
        control.append(_rows_read_past_prewhere(ch.native, control_ids))
        control_id_sets.append(control_ids)
    # The counter is live: the searched spans and their items are read.
    assert read[0] > 0, read
    # The second batch added GROWN_SPANS spans and GROWN_SPANS * GROWN_ITEMS
    # items to the project, outside the searched traces: none is read past
    # PREWHERE (the margin covers merges of the searched traces' small part).
    assert read[1] - read[0] < GROWN_SPANS // 4, _cost_report(
        ch.native, read, control, search_ids, control_id_sets
    )
    # With the scope in WHERE, every span of the second batch is read past
    # PREWHERE (at least once per side): the count sees the old cost.
    assert control[1] - control[0] >= GROWN_SPANS, control


def test_rca_raw_reads_take_the_newest_version_and_drop_tombstones(ch, monkeypatch):
    """Two versions of two spans and a tombstoned span, in separate parts
    with merges stopped: every RCA raw read other than the text searches
    sees the newest versions (a3 ERROR with a new output, r4's new input) and
    nothing of a2, in both read states. Filtered before the dedup, a2's live
    first version comes back and a3 or r4 may read stale. (The text searches
    keep the dev scan and are not version-resolved.)"""
    from tracer.services.clickhouse import cluster_rca_spans

    monkeypatch.setattr(cluster_rca_spans, "_analytics", ch.analytics)
    project = "7c000000-0000-4000-8000-00000000d0d5"
    session = "7c5e0000-0000-4000-8000-0000000000d5"
    first = []
    for row in _rows(INLINE)[0]:
        if row["trace_id"] != T4:
            continue
        row = {
            **row,
            "project_id": project,
            "status_message": "",
            "trace_session_id": session,
        }
        if row["id"] == _span_id("a3"):
            row["output"] = "stale-a3-output"
        if row["id"] == _span_id("a4"):
            row["status_message"] = "a4-error"
        first.append(row)
    by_id = {row["id"]: row for row in first}
    newer = [
        {
            **by_id[_span_id("a3")],
            "status": "ERROR",
            "status_message": "fresh-a3-error",
            "output": "fresh-a3-output",
            "_version": VERSION + 10,
        },
        # T4's root (its earliest span): the roots reads take its input.
        {**by_id[_span_id("r4")], "input": "fresh-r4-input", "_version": VERSION + 10},
        {**by_id[_span_id("a2")], "is_deleted": 1, "_version": VERSION + 10},
    ]
    ch.native.execute("SYSTEM STOP MERGES spans")
    try:
        _insert(ch.http, "spans", first)
        _insert(ch.http, "spans", newer)
        stored = ch.native.execute(
            "SELECT count() FROM spans WHERE project_id = %(p)s", {"p": project}
        )
        assert stored[0][0] == len(first) + len(newer), "versions merged already"
        live = {_span_id(name) for name in ("r4", "a1", "a3", "a4")}
        for state in (NOT_READY, READY):
            with pinned_read_state(state):
                page, total = cluster_rca_spans.list_spans_in_traces(
                    project, [T4], limit=50
                )
                buckets, span_total = cluster_rca_spans.aggregate_span_field(
                    project, [T4], "span_status"
                )
                errors, error_total = cluster_rca_spans.error_messages_in_traces(
                    project, [T4]
                )
                roots = cluster_rca_spans.trace_roots(project, [T4])
                in_session = cluster_rca_spans.traces_in_session(project, session)
                sessions = cluster_rca_spans.distinct_sessions(project, [T4])
                by_session = cluster_rca_spans.aggregate_trace_field(
                    project, [T4], "session_id"
                )
                timeline = cluster_rca_spans.timeline_trace_counts(
                    project, [T4], "hour"
                )
            spans = {s["span_id"]: s for s in page}
            assert set(spans) == live and total == len(live), state
            assert spans[_span_id("a3")]["status"] == "ERROR", state
            assert spans[_span_id("a3")]["output"] == "fresh-a3-output", state
            assert {b["key"]: b["count"] for b in buckets} == {
                "UNSET": 1,
                "OK": 1,
                "ERROR": 2,
            }, state
            assert span_total == len(live), state
            assert {e["key"]: e["count"] for e in errors} == {
                "fresh-a3-error": 1,
                "a4-error": 1,
            }, state
            assert error_total == 2, state
            assert spans[_span_id("r4")]["input"] == "fresh-r4-input", state
            # The root's newest input; a3 and a4 are ERROR.
            assert set(roots) == {T4}, state
            assert roots[T4]["input"] == "fresh-r4-input", state
            assert roots[T4]["trace_session_id"] == session, state
            assert roots[T4]["has_error"] is True, state
            assert set(in_session) == {T4}, state
            assert in_session[T4]["input"] == "fresh-r4-input", state
            assert in_session[T4]["has_error"] is True, state
            assert sessions == [session], state
            assert by_session == ([{"key": session, "count": 1}], 1), state
            assert [bucket["count"] for bucket in timeline] == [1], state
    finally:
        ch.native.execute("SYSTEM START MERGES spans")


def test_rca_trace_count_by_session_counts_each_trace_once(ch, monkeypatch):
    """Traces whose session is stamped only on the root span count once under
    that session (never also under '(none)'), and a trace with no session on
    any span counts once under '(none)'."""
    from tracer.services.clickhouse import cluster_rca_spans

    monkeypatch.setattr(cluster_rca_spans, "_analytics", ch.analytics)
    project = "7c000000-0000-4000-8000-00000000d0d6"
    s1 = "7c5e0000-0000-4000-8000-0000000000d6"
    s2 = "7c5e0000-0000-4000-8000-0000000000d7"
    template = _rows(INLINE)[0][0]
    base_time = template["start_time"]
    tids = [f"7c100000-0000-4000-8000-00000000000{i}" for i in range(1, 6)]
    spans = []
    # 3 traces with session only on root and NULL on children (one ERROR child).
    for idx, tid in enumerate(tids[:3], start=1):
        spans.append(
            {
                **template,
                "project_id": project,
                "trace_id": tid,
                "id": _span_id(f"s1-r{idx}"),
                "parent_id": None,
                "trace_session_id": s1,
                "status": "OK",
                "start_time": base_time,
            }
        )
        spans.append(
            {
                **template,
                "project_id": project,
                "trace_id": tid,
                "id": _span_id(f"s1-c{idx}a"),
                "parent_id": _span_id(f"s1-r{idx}"),
                "trace_session_id": None,
                "status": "OK",
                "start_time": base_time,
            }
        )
        spans.append(
            {
                **template,
                "project_id": project,
                "trace_id": tid,
                "id": _span_id(f"s1-c{idx}b"),
                "parent_id": _span_id(f"s1-r{idx}"),
                "trace_session_id": None,
                "status": "ERROR",
                "start_time": base_time,
            }
        )
    # 1 trace with no session on any span.
    spans.append(
        {
            **template,
            "project_id": project,
            "trace_id": tids[3],
            "id": _span_id("none-r4"),
            "parent_id": None,
            "trace_session_id": None,
            "status": "ERROR",
            "start_time": base_time,
        }
    )
    # 1 trace with root stamped s1 and a child stamped s2 -> earliest wins (s1).
    spans.append(
        {
            **template,
            "project_id": project,
            "trace_id": tids[4],
            "id": _span_id("mix-a-root"),
            "parent_id": None,
            "trace_session_id": s1,
            "status": "OK",
            "start_time": base_time,
        }
    )
    spans.append(
        {
            **template,
            "project_id": project,
            "trace_id": tids[4],
            "id": _span_id("mix-z-child"),
            "parent_id": _span_id("mix-a-root"),
            "trace_session_id": s2,
            "status": "ERROR",
            "start_time": base_time,
        }
    )
    _insert(ch.http, "spans", spans)
    buckets, total = cluster_rca_spans.aggregate_trace_field(
        project, tids[:4], "session_id"
    )
    assert buckets == [{"key": s1, "count": 3}, {"key": "(none)", "count": 1}]
    assert total == 4
    assert sum(b["count"] for b in buckets) == total

    mixed_buckets, mixed_total = cluster_rca_spans.aggregate_trace_field(
        project, [tids[4]], "session_id"
    )
    assert mixed_buckets == [{"key": s1, "count": 1}]
    assert mixed_total == 1


# --------------------------------------------------------------------------- #
# RD-9: instant-eval excerpt source
# --------------------------------------------------------------------------- #
_FACET_IDS = {
    "traces": (T1, T2, T3),
    "sessions": (S1, S2),
    "spans": tuple(_span_id(name) for name, *_rest in SPANS),
}


@pytest.mark.parametrize("row_type", ["traces", "sessions", "spans"])
@pytest.mark.parametrize("cut", ["whole", "ends_on_non_ascii", "short"])
def test_instant_eval_row_excerpt_items_v1_equals_inline(
    ch, monkeypatch, cut, row_type
):
    from tracer.services import instant_eval_rows
    from tracer.services.clickhouse.v2 import query_service

    limit = {
        "whole": 6000,
        # Ends on the "é" of CONV3; a byte cut would split it.
        "ends_on_non_ascii": CONV3[0].index("é") + 1,
        "short": 20,
    }[cut]
    monkeypatch.setattr(instant_eval_rows, "_RAW_INPUT_CHARS", limit)
    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", lambda: ch.analytics)
    window, window_params = instant_eval_rows._facet_window(None, None)
    seen = {}
    for project, state in _each(ch):
        with pinned_read_state(state):
            sql = instant_eval_rows._facet_sql(row_type).format(window=window, hours="")
            rows = ch.analytics.execute_ch_query(
                sql,
                {
                    "pid": project,
                    "ids": list(_FACET_IDS[row_type]),
                    "raw": limit,
                    **window_params,
                },
            ).data
            instant_eval_rows._hydrate_excerpt_sources(rows)
        seen[project] = {
            str(r["rid"]): (r["raw"], instant_eval_rows.excerpt_of(r["raw"]))
            if isinstance(r["raw"], str)
            else (r["raw"], None)
            for r in rows
        }
    assert seen[COMPACT] == seen[INLINE]
    assert seen[COMPACT], "the facet read returned no rows"
    if row_type == "traces":
        raw_t3 = seen[COMPACT][T3][0]
        if cut == "ends_on_non_ascii":
            assert isinstance(raw_t3, str) and raw_t3.endswith("é")
            assert "\ufffd" not in raw_t3
        if cut == "whole":
            assert raw_t3 == CONV3[0]


def _instant_eval_excerpt_rows(ch, monkeypatch, project, row_type, state):
    """The facet read of ``project`` built under ``state``, before hydration."""
    from tracer.services import instant_eval_rows
    from tracer.services.clickhouse.v2 import query_service

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", lambda: ch.analytics)
    window, window_params = instant_eval_rows._facet_window(None, None)
    sql = instant_eval_rows._facet_sql(row_type, state).format(window=window, hours="")
    return ch.analytics.execute_ch_query(
        sql,
        {
            "pid": project,
            "ids": list(_FACET_IDS[row_type]),
            "raw": instant_eval_rows._RAW_INPUT_CHARS,
            **window_params,
        },
    ).data


@pytest.mark.parametrize("row_type", ["traces", "sessions", "spans"])
def test_instant_eval_excerpt_under_the_kill_switch_is_empty_and_flagged(
    ch, monkeypatch, row_type
):
    """KILLED fetches no items: every compacted excerpt source is "" and
    flagged, never the stored preview; an inline source is unchanged."""
    from tracer.services import instant_eval_rows

    with pinned_read_state(KILLED):
        rows = _instant_eval_excerpt_rows(ch, monkeypatch, COMPACT, row_type, KILLED)
        instant_eval_rows._hydrate_excerpt_sources(rows, KILLED)
    assert rows, "the facet read returned no rows"
    by_id = {str(r["rid"]): r for r in rows}
    assert all(PREVIEW not in str(r["raw"]) for r in rows)
    # S2's first root (r2) is a chain span with an empty inline input.
    compacted = {
        "traces": (T1, T3),
        "sessions": (S1,),
        "spans": (_span_id("r1"), _span_id("l2"), _span_id("r3"), _span_id("a2")),
    }[row_type]
    for rid in compacted:
        assert by_id[rid]["raw"] == "", rid
        assert by_id[rid].get("excerpt_unavailable") is True, rid
    if row_type == "spans":
        tool = by_id[_span_id("a1")]
        assert tool["raw"] == '{"q":"tool args"}'
        assert "excerpt_unavailable" not in tool


def test_instant_eval_excerpt_with_its_items_gone_is_empty_and_flagged(ch, monkeypatch):
    """READY with the items lost (and the span not fresh): the excerpt source
    is "" and flagged rather than cut from the preview."""
    from tracer.services import instant_eval_rows

    gone = "7c000000-0000-4000-8000-0000000090e1"
    spans, _items = _rows(COMPACT)
    _insert(ch.http, "spans", [{**row, "project_id": gone} for row in spans])
    with pinned_read_state(READY):
        rows = _instant_eval_excerpt_rows(ch, monkeypatch, gone, "traces", READY)
        instant_eval_rows._hydrate_excerpt_sources(rows, READY)
    by_id = {str(r["rid"]): r for r in rows}
    for rid in (T1, T3):
        assert by_id[rid]["raw"] == "", rid
        assert by_id[rid].get("excerpt_unavailable") is True, rid
    assert all(PREVIEW not in str(r["raw"]) for r in rows)


def test_instant_eval_excerpt_hydrates_under_the_state_its_sql_was_built_with(
    ch, monkeypatch
):
    """The refs were selected under READY; a state read again at hydration
    time (here NOT_READY) neither passes the preview on as inline text nor
    changes what the build-time state hydrates."""
    from tracer.services import instant_eval_rows

    with pinned_read_state(READY):
        built = _instant_eval_excerpt_rows(ch, monkeypatch, COMPACT, "traces", READY)
    pinned = [dict(row) for row in built]
    with pinned_read_state(NOT_READY):
        instant_eval_rows._hydrate_excerpt_sources(pinned, READY)
    by_id = {str(r["rid"]): r for r in pinned}
    assert by_id[T3]["raw"] == CONV3[0]
    assert all("excerpt_unavailable" not in r for r in pinned)
    # Without the build-time state, a NOT_READY re-read refuses the refs.
    with (
        pinned_read_state(NOT_READY),
        pytest.raises(trajectory_hydration.TrajectoryHydrationUnavailable) as caught,
    ):
        instant_eval_rows._hydrate_excerpt_sources([dict(r) for r in built])
    assert caught.value.code == "read_state_changed"


# --------------------------------------------------------------------------- #
# RD-12: Insights activity
# --------------------------------------------------------------------------- #
def _reader(ch):
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = ch.http
    return reader


@pytest.mark.parametrize("per_trace", [1, 2, 3, 100])
def test_activity_items_v1_equals_inline_including_per_trace_cap(ch, per_trace):
    from ee.agenthub.insights.units import AUDIO_PART, IMAGE_PART

    reader = _reader(ch)
    seen = {}
    for project, state in (*_each(ch), (INLINE, READY)):
        with pinned_read_state(state):
            seen[(project, state)] = reader.activity_by_trace_ids(
                [T4],
                project_id=project,
                media_patterns=(IMAGE_PART, AUDIO_PART),
                field_chars=12,
                per_trace=per_trace,
            )
    dev = seen[(INLINE, NOT_READY)]
    assert seen[(COMPACT, READY)] == dev
    assert seen[(INLINE, READY)] == dev
    ids = {row["id"] for row in dev}
    # Failed first, then by start: the compacted media step (a2) is ranked
    # by its real media count, ahead of the later tool call (a1).
    expected = [_span_id("a4"), _span_id("a2"), _span_id("a1")][:per_trace]
    assert ids == set(expected)
    if per_trace >= 2:
        media = next(r for r in dev if r["id"] == _span_id("a2"))
        assert media["images"] == 1 and media["input_chars"] == len(CONV_MEDIA[0])


def test_activity_under_the_kill_switch_never_shows_a_preview(ch):
    from ee.agenthub.insights.units import AUDIO_PART, IMAGE_PART

    reader = _reader(ch)
    with (
        pinned_read_state(TrajectoryReadState.KILLED),
        pytest.raises(trajectory_hydration.TrajectoryContentUnavailable),
    ):
        reader.activity_by_trace_ids(
            [T4], project_id=COMPACT, media_patterns=(IMAGE_PART, AUDIO_PART)
        )


def test_activity_items_v1_memory_bounded(ch):
    """The compacted path reads no step's full content: heads are prefixes,
    lengths come from the envelope and media from per-item counts. The
    statement still caps every row it can decide."""
    from ee.agenthub.insights.units import AUDIO_PART, IMAGE_PART

    reader = _reader(ch)
    statements: list[str] = []
    real_query = ch.http.query

    returned: list[int] = []

    def recording(sql, *args, **kwargs):
        statements.append(sql)
        result = real_query(sql, *args, **kwargs)
        returned.append(len(result.result_rows))
        return result

    reader._client = SimpleNamespace(query=recording)
    with pinned_read_state(READY):
        reader.activity_by_trace_ids(
            [T4],
            project_id=COMPACT,
            media_patterns=(IMAGE_PART, AUDIO_PART),
            field_chars=12,
            per_trace=1,
        )
    # T4: the decided rows (a1 tool call, a4 failed) are capped to one; the
    # two undecided compacted steps (a2, a3) wait for their media counts.
    assert returned[0] == 3
    items_reads = [s for s in statements if "trajectory_items" in s]
    assert items_reads, "the compacted steps were not read from their items"
    # One media count read, then prefix reads: never more than the steps'
    # slots, and the counts never return content.
    assert any("countMatches(content" in s for s in items_reads)
    assert all("lengthUTF8(input)" not in s for s in statements)


# --------------------------------------------------------------------------- #
# Dormant: every touched statement runs on a database without 040
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def pre040():
    from tracer.tests.test_trajectory_dormant_ch25 import _apply_pre040_schema

    stack, database, http, native = _open("test_traj_surf_pre_", _apply_pre040_schema)
    with stack:
        yield SimpleNamespace(
            database=database, http=http, native=native, analytics=_Analytics(native)
        )


def test_flag_off_surfaces_execute_without_040(pre040, monkeypatch):
    from ee.agenthub.insights.units import AUDIO_PART, IMAGE_PART
    from tracer.services import instant_eval_rows
    from tracer.services.clickhouse import cluster_rca_spans
    from tracer.services.clickhouse.filter_value_reads import (
        read_session_message_filter_values,
    )
    from tracer.services.clickhouse.v2.query_builders.session_analytics import (
        SessionAnalyticsQueryBuilderV2,
    )
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )
    from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
        VoiceCallListQueryBuilderV2,
    )

    run = pre040.analytics.execute_ch_query

    def raising(query, params, **_kwargs):
        result = run(query, params)
        return [tuple(row[c] for c in result.columns) for row in result.data]

    monkeypatch.setattr(cluster_rca_spans, "_execute_read", raising)
    monkeypatch.setattr(cluster_rca_spans, "_execute_read_raising", raising)
    with pinned_read_state(NOT_READY):
        builder = SessionListQueryBuilderV2(
            project_id=INLINE, filters=[_time_filter()], page_number=0, page_size=25
        )
        run(*builder.build_page_hydration_query([S1]))
        run(
            *SessionAnalyticsQueryBuilderV2(
                project_id=INLINE, filters=[_time_filter()]
            ).build_session_navigation_query()
        )
        read_session_message_filter_values(
            pre040.analytics,
            project_id=INLINE,
            message_position="first",
            now=T0 + timedelta(days=1),
        )
        run(
            *TraceListQueryBuilderV2(
                project_id=INLINE, filters=[_time_filter()]
            ).build_content_query(
                [T1],
                root_identities=[_root_identity(INLINE, T1, "r1", 0, "llm")],
                include_trace_rollup=True,
                include_trajectory=True,
            )
        )
        window, window_params = instant_eval_rows._facet_window(None, None)
        for row_type in ("sessions", "traces", "spans"):
            run(
                instant_eval_rows._facet_sql(row_type).format(window=window, hours=""),
                {"pid": INLINE, "ids": [T1], "raw": 6000, **window_params},
            )
        cluster_rca_spans.search_spans_in_traces(INLINE, [T1], "needle")
        cluster_rca_spans.search_trace_ids(INLINE, [T1], "needle")
        reader = _reader(pre040)
        reader.activity_by_trace_ids(
            [T4], project_id=INLINE, media_patterns=(IMAGE_PART, AUDIO_PART)
        )
        voice_root = _root_identity(INLINE, T1, "r1", 0, "llm")
        run(
            *VoiceCallListQueryBuilderV2(
                project_id=INLINE, filters=[_time_filter()]
            ).build_content_query([voice_root[2]], root_identities=[voice_root])
        )
        selector = _attribute_selector(pre040.native)
        selector.discover_keys([INLINE])
        selector.discover_keys([INLINE], exact_key="input.value")
        selector.read_key_cursor_page(
            [INLINE],
            page_size=50,
            window_start=T0 - timedelta(hours=1),
            window_end=T0 + timedelta(hours=1),
            exact_key="input.value",
        )
    assert not any("payload_envelope" in s for s in pre040.analytics.statements)
    assert not any("payload_encoding" in s for s in selector.executor.statements), (
        "attribute discovery must keep the dev statement without 040"
    )
