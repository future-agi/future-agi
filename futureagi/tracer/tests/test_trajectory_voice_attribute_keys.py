"""Voice call list/CSV and attribute-key discovery on items_v1 rows.

On an items_v1 span the collector removes the promoted content attribute
(``input.value``, ``gen_ai.input.messages`` ...) from ``attributes_extra`` and
writes four sentinel keys instead. These readers must show the attribute an
inline span would have had, never a sentinel, and say so visibly when the
side the attribute stands for cannot be rebuilt:

- the voice list rebuilds the promoted attribute from the hydrated side
  (``restore_voice_promoted_attributes``), or marks the row
  ``content_unavailable`` and the CSV cell with the fixed marker;
- attribute-key discovery (browse, exact key, eval-mapping inventory) lists
  the promoted key, typed as the hydrated value, and no sentinel.

Inline rows are read exactly as before.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from tracer.services.clickhouse.attribute_reads import (
    AttributeQueryPage,
    AttributeReadSelector,
    _trajectory_key_projection,
    adaptive_attribute_windows,
)
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
    VOICE_PROMOTED_SENTINELS,
    VOICE_PROMOTED_UNAVAILABLE_KEYS,
    _VoiceTraceReplayBuilder,
    restore_voice_promoted_attributes,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_UNAVAILABLE_KEY,
    CSV_UNAVAILABLE_PREFIX,
    SENTINEL_PROMOTED_INPUT_JSON,
    SENTINEL_PROMOTED_INPUT_KEY,
    SENTINEL_PROMOTED_OUTPUT_JSON,
    SENTINEL_PROMOTED_OUTPUT_KEY,
    TRAJECTORY_HYDRATION_COLUMNS,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)
from tracer.services.clickhouse.v2.trajectory_sql import SENTINEL_KEYS

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_state_cache():
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()


READY = TrajectoryReadState.READY
KILLED = TrajectoryReadState.KILLED
NOT_READY = TrajectoryReadState.NOT_READY

PROJECT = "7d000000-0000-4000-8000-0000000000a1"
TRACE = "7d7a0000-0000-4000-8000-000000000001"
SPAN = "7d5p000000000001"
OLD = datetime(2026, 11, 1, tzinfo=UTC)
PREVIEW = "[preview]"
START = datetime(2026, 11, 20, 12, 30, tzinfo=UTC)
NOW = datetime(2026, 11, 21, tzinfo=UTC)


def _side(messages: list[dict[str, Any]]) -> tuple[str, dict[str, Any], dict]:
    """A message-array side: its text, its template and its items."""
    parts = [json.dumps(m, separators=(",", ":")) for m in messages]
    gaps = ['{"messages":[', *[","] * (len(parts) - 1), "]}"]
    text = gaps[0] + "".join(p + g for p, g in zip(parts, gaps[1:], strict=True))
    template = {
        "g": gaps,
        "r": "m" * len(parts),
        "il": len(text),
        "x": payload_checksum(text),
    }
    items = {(TRACE, payload_checksum(p)): p for p in parts}
    return text, template, items


IN_TEXT, IN_TEMPLATE, IN_ITEMS = _side(
    [
        {"role": "user", "content": "voice caller asks about the refund"},
        {"role": "assistant", "content": "the agent explains the policy"},
    ]
)
OUT_TEXT, OUT_TEMPLATE, OUT_ITEMS = _side(
    [{"role": "assistant", "content": "voice reply that is long"}]
)
IN_HASHES = [h for _s, h in IN_ITEMS]
OUT_HASHES = [h for _s, h in OUT_ITEMS]


class _Items:
    """An items query callback over a fixed store; records every call."""

    def __init__(self, store: dict | None = None, error: Exception | None = None):
        self.store = {**IN_ITEMS, **OUT_ITEMS} if store is None else store
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def __call__(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append(params)
        if self.error is not None:
            raise self.error
        return [
            {"scope_id": s, "item_hash": h, "content": self.store[(s, h)]}
            for s, h in sorted(set(params["traj_pairs"]))
            if (s, h) in self.store
        ]


def _content_row(
    *,
    encoding: str = "items_v1",
    sentinels: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    envelope: dict[str, Any] | None = None,
    created_at: datetime = OLD,
    with_trajectory: bool = True,
) -> dict[str, Any]:
    """One voice content-replay row as the READY statement returns it."""
    sentinels = (
        {SENTINEL_PROMOTED_INPUT_KEY: "input.value"} if sentinels is None else sentinels
    )
    stored = {"call.status": "ended", **(extra or {})}
    row: dict[str, Any] = {
        "project_id": PROJECT,
        "trace_id": TRACE,
        "root_span_id": SPAN,
        "span_id": SPAN,
        "provider": "vapi",
        # The replay already dropped the sentinels from span_attributes.
        "span_attributes": json.dumps(stored, separators=(",", ":")),
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
    }
    if not with_trajectory:
        return row
    items_v1 = encoding == "items_v1"
    named_in = items_v1 and SENTINEL_PROMOTED_INPUT_KEY in sentinels
    named_out = items_v1 and SENTINEL_PROMOTED_OUTPUT_KEY in sentinels
    row.update(
        {
            VOICE_PROMOTED_SENTINELS: json.dumps(sentinels) if items_v1 else "",
            "input": PREVIEW if named_in else "",
            "output": PREVIEW if named_out else "",
            "input_item_hashes": IN_HASHES if items_v1 else [],
            "output_item_hashes": OUT_HASHES if items_v1 else [],
            "tool_def_hashes": [],
            "item_scope_id": TRACE if items_v1 else "",
            "payload_encoding": encoding,
            "payload_envelope": json.dumps(
                envelope
                if envelope is not None
                else {"v": 2, "in": IN_TEMPLATE, "out": OUT_TEMPLATE}
            )
            if items_v1
            else "",
            "created_at": created_at,
        }
    )
    return row


def _attrs(row: dict[str, Any]) -> dict[str, Any]:
    return json.loads(row["span_attributes"])


# --------------------------------------------------------------------------- #
# Voice content replay: restore_voice_promoted_attributes
# --------------------------------------------------------------------------- #
def test_voice_restore_rebuilds_promoted_key_from_full_content():
    row = _content_row()
    items = _Items()
    restore_voice_promoted_attributes([row], items, state=READY, surface="test")

    attrs = _attrs(row)
    assert attrs["input.value"] == IN_TEXT
    assert attrs["call.status"] == "ended"
    assert not set(attrs) & set(SENTINEL_KEYS)
    assert PREVIEW not in json.dumps(attrs)
    assert CONTENT_UNAVAILABLE_KEY not in row
    # The helper columns never reach the list row.
    for column in (*TRAJECTORY_HYDRATION_COLUMNS, VOICE_PROMOTED_SENTINELS, "input"):
        assert column not in row
    # Only the side a sentinel names is fetched.
    assert len(items.calls) == 1
    assert {h for _s, h in items.calls[0]["traj_pairs"]} == set(IN_HASHES)


def test_voice_restore_parses_a_json_promoted_value_and_both_sides():
    row = _content_row(
        sentinels={
            SENTINEL_PROMOTED_INPUT_KEY: "gen_ai.input.messages",
            SENTINEL_PROMOTED_INPUT_JSON: True,
            SENTINEL_PROMOTED_OUTPUT_KEY: "output.value",
        }
    )
    restore_voice_promoted_attributes([row], _Items(), state=READY, surface="test")

    attrs = _attrs(row)
    assert attrs["gen_ai.input.messages"] == json.loads(IN_TEXT)
    assert attrs["output.value"] == OUT_TEXT
    assert not set(attrs) & set(SENTINEL_KEYS)


def test_voice_restore_marks_the_row_when_the_named_side_is_unavailable():
    row = _content_row()
    restore_voice_promoted_attributes([row], _Items(store={}), state=READY, surface="t")

    attrs = _attrs(row)
    assert "input.value" not in attrs
    assert PREVIEW not in json.dumps(attrs)
    assert row[CONTENT_UNAVAILABLE_KEY] == ["input"]
    assert row[VOICE_PROMOTED_UNAVAILABLE_KEYS] == ["input.value"]


def test_voice_restore_never_fetches_under_the_kill_switch():
    row = _content_row()
    items = _Items()
    restore_voice_promoted_attributes([row], items, state=KILLED, surface="test")

    assert items.calls == []
    assert "input.value" not in _attrs(row)
    assert row[CONTENT_UNAVAILABLE_KEY] == ["input"]


def test_voice_restore_raises_while_a_fresh_spans_items_are_not_visible():
    row = _content_row(created_at=datetime.now(UTC))
    with pytest.raises(TrajectoryHydrationUnavailable):
        restore_voice_promoted_attributes(
            [row], _Items(store={}), state=READY, surface="test"
        )


def test_voice_restore_a_missing_unnamed_side_does_not_refuse_the_row():
    # Output items are gone, but no sentinel names the output side.
    row = _content_row()
    restore_voice_promoted_attributes(
        [row], _Items(store=dict(IN_ITEMS)), state=READY, surface="test"
    )
    assert _attrs(row)["input.value"] == IN_TEXT
    assert CONTENT_UNAVAILABLE_KEY not in row


def test_voice_restore_leaves_inline_and_dev_rows_exactly_as_stored():
    customer = {SENTINEL_PROMOTED_OUTPUT_KEY: "mine", "input.value": "inline text"}
    inline = _content_row(encoding="inline", extra=customer)
    dev = _content_row(with_trajectory=False, extra=customer)
    inline_attrs, dev_before = inline["span_attributes"], dict(dev)
    items = _Items()

    restore_voice_promoted_attributes([inline, dev], items, state=READY, surface="t")

    assert items.calls == []
    assert inline["span_attributes"] == inline_attrs
    assert CONTENT_UNAVAILABLE_KEY not in inline
    assert dev == dev_before


def test_voice_replay_projects_pointers_only_while_readable():
    builder = _VoiceTraceReplayBuilder.__new__(_VoiceTraceReplayBuilder)
    with pinned_read_state(READY):
        ready = {alias: expr for expr, alias in builder._root_replay_content_fields()}
    with pinned_read_state(NOT_READY):
        dev = {alias: expr for expr, alias in builder._root_replay_content_fields()}

    helper = {
        VOICE_PROMOTED_SENTINELS,
        "input",
        "output",
        *TRAJECTORY_HYDRATION_COLUMNS,
    }
    assert helper <= set(ready)
    assert not helper & set(dev)
    assert "payload_encoding = 'items_v1'" in ready["input"]
    assert SENTINEL_PROMOTED_INPUT_KEY in ready["input"]
    assert SENTINEL_PROMOTED_OUTPUT_KEY in ready["output"]


# --------------------------------------------------------------------------- #
# Voice list view and CSV
# --------------------------------------------------------------------------- #
def _identity() -> dict[str, Any]:
    return {
        "project_id": PROJECT,
        "trace_id": TRACE,
        "root_span_id": SPAN,
        "start_time": START,
        "_root_observation_type": "conversation",
        "_root_service_name": "vapi",
        "_root_start_hour": START.replace(minute=0, second=0, microsecond=0),
        "_root_version": 1,
    }


def _run_voice_list(
    monkeypatch,
    content_row,
    *,
    items=None,
    include_export_fields=False,
    on_statement=None,
):
    import tracer.views.trace as trace_views
    from tracer.selectors import trace_filter_reads
    from tracer.selectors.trace_filter_reads import BoundedFilterPage
    from tracer.services.clickhouse.query_service import QueryResult

    items = items or _Items()
    identity = _identity()
    page = BoundedFilterPage(
        rows=[{**identity, "end_time": START + timedelta(minutes=2)}],
        has_more=False,
        complete=True,
        status="complete",
        error_code=None,
        total_rows_lower_bound=1,
        elapsed_ms=0.0,
        query_count=1,
        rows_returned=1,
        result_payload_bytes=0,
        attempts=(),
    )
    statements: list[str] = []

    def execute_ch_query(sql, params, *args, **kwargs):
        statements.append(sql)
        if on_statement is not None:
            on_statement(sql)
        data = (
            items(sql, params)
            if "trajectory_items" in sql
            else [{**identity, **content_row}]
        )
        return QueryResult(
            data=data, row_count=len(data), backend_used="clickhouse", query_time_ms=0.0
        )

    analytics = mock.MagicMock()
    analytics.execute_ch_query.side_effect = execute_ch_query
    monkeypatch.setattr(trace_views, "get_project_eval_configs", lambda _pid: ([], []))
    monkeypatch.setattr(
        trace_views, "get_annotation_labels_for_project", lambda _pid: []
    )
    monkeypatch.setattr(
        trace_views, "_build_annotation_map_from_scores", lambda *a, **kw: {}
    )
    monkeypatch.setattr(
        trace_filter_reads, "read_bounded_filter_page", lambda **_kwargs: page
    )
    # The recording gate asks whether the organization has any simulation
    # call, to decide whether the call's trace is read; this one has none.
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: organization is None,
    )
    organization_id = uuid.UUID("7d000000-0000-4000-8000-0000000000a2")
    organization = SimpleNamespace(id=organization_id, pk=organization_id)
    request = SimpleNamespace(
        organization=organization,
        user=SimpleNamespace(pk="voice-user", organization=organization),
        query_params={},
    )
    window = [
        (START - timedelta(hours=1)).isoformat(),
        (START + timedelta(hours=1)).isoformat(),
    ]
    response = trace_views.TraceView()._list_voice_calls_clickhouse(
        request,
        project_id=PROJECT,
        validated_data={
            "filters": [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": window,
                    },
                }
            ],
            "page": 1,
            "page_size": 30,
        },
        remove_simulation_calls=False,
        analytics=analytics,
        include_export_fields=include_export_fields,
    )
    return response, statements, items


def test_voice_list_row_shows_the_rebuilt_promoted_key(monkeypatch):
    with pinned_read_state(READY):
        response, statements, items = _run_voice_list(monkeypatch, _content_row())

    assert response.status_code == 200, response.data
    assert VOICE_PROMOTED_SENTINELS in statements[0]
    [entry] = response.data["results"]
    assert entry["input.value"] == IN_TEXT
    assert CONTENT_UNAVAILABLE_KEY not in entry
    assert not set(entry) & set(SENTINEL_KEYS)
    # page + content + items statements.
    assert len(items.calls) == 1
    assert response.data["query_count"] == 3


def test_voice_list_and_csv_refuse_an_unavailable_promoted_key(monkeypatch):
    from tracer.views.trace import _voice_call_export_projection

    with pinned_read_state(READY):
        response, _statements, _items = _run_voice_list(
            monkeypatch, _content_row(), items=_Items(store={})
        )
        export, _s, _i = _run_voice_list(
            monkeypatch,
            _content_row(),
            items=_Items(store={}),
            include_export_fields=True,
        )

    assert response.status_code == 200, response.data
    [entry] = response.data["results"]
    assert "input.value" not in entry
    assert entry[CONTENT_UNAVAILABLE_KEY] == ["input"]

    assert export.status_code == 200, export.data
    rows, fieldnames = _voice_call_export_projection(
        export.data["results"], attribute_keys=["input.value"]
    )
    assert "input.value" in fieldnames
    assert rows[0]["input.value"] == CSV_UNAVAILABLE_PREFIX.rstrip()


def test_voice_list_answers_503_when_items_are_not_yet_visible(monkeypatch):
    with pinned_read_state(READY):
        response, _statements, _items = _run_voice_list(
            monkeypatch,
            _content_row(created_at=datetime.now(UTC)),
            items=_Items(store={}),
        )
    assert response.status_code == 503


def test_voice_list_answers_503_when_the_replay_read_state_is_unknown(monkeypatch):
    """A probe failure while the content replay is built is not read as
    NOT_READY (sentinel keys shown as call attributes, the promoted input
    dropped, no marker): it reaches the view's 503 before any content
    statement runs."""

    def _unknown(*_args, **_kwargs):
        raise TrajectoryHydrationUnavailable("read_state_probe_failed")

    monkeypatch.setattr(trajectory_sql, "logical_lengths_readable", _unknown)
    with pinned_read_state(READY):
        response, statements, items = _run_voice_list(monkeypatch, _content_row())

    assert response.status_code == 503
    assert statements == []
    assert items.calls == []


def test_voice_list_restores_under_the_state_its_content_sql_was_built_under(
    monkeypatch,
):
    """The read state flips to NOT_READY once the content SQL has run with
    the pointers (an unlatched READY probed again). The restore still uses
    the state that SQL was built under: the row shows the rebuilt key, never
    a row whose promoted attribute is silently gone."""
    executed: list[str] = []
    monkeypatch.setattr(
        trajectory_hydration,
        "_base_read_state",
        lambda _probe: NOT_READY if executed else READY,
    )
    response, statements, items = _run_voice_list(
        monkeypatch, _content_row(), on_statement=executed.append
    )

    assert response.status_code == 200, response.data
    assert VOICE_PROMOTED_SENTINELS in statements[0]
    [entry] = response.data["results"]
    assert entry["input.value"] == IN_TEXT
    assert CONTENT_UNAVAILABLE_KEY not in entry
    assert len(items.calls) == 1


def test_voice_list_inline_row_is_unchanged(monkeypatch):
    row = _content_row(encoding="inline", extra={"input.value": "inline text"})
    with pinned_read_state(READY):
        response, _statements, items = _run_voice_list(monkeypatch, row)

    assert response.status_code == 200, response.data
    [entry] = response.data["results"]
    assert entry["input.value"] == "inline text"
    assert CONTENT_UNAVAILABLE_KEY not in entry
    assert items.calls == []
    assert response.data["query_count"] == 2


# --------------------------------------------------------------------------- #
# Attribute-key discovery
# --------------------------------------------------------------------------- #
def _latest_row(
    span_id: str,
    *,
    encoding: str | None = "items_v1",
    extra: dict[str, Any] | None = None,
    promoted: dict[str, Any] | None = None,
    exact: str | None = None,
) -> dict[str, Any]:
    """One latest-state replay row (browse and target columns together).

    ``encoding=None`` is a row replayed without the trajectory fields.
    """
    extra = {"user.tag": span_id} if extra is None else extra
    row: dict[str, Any] = {
        "project_id": PROJECT,
        "id": span_id,
        "start_time": NOW - timedelta(minutes=5),
        "is_deleted": 0,
        "trace_id": f"trace-{span_id}",
        "trace_session_id": "",
        "parent_span_id": "",
        "string_keys": ["typed.key"],
        "number_keys": [],
        "boolean_keys": [],
        "attributes_extra": json.dumps(extra),
        "string_present": False,
        "string_value": "",
        "number_present": False,
        "number_value": 0,
        "boolean_present": False,
        "boolean_value": 0,
        "legacy_present": exact in extra if exact else False,
        "legacy_value_raw": json.dumps(extra.get(exact)) if exact in extra else "",
        "legacy_value_fingerprint": "0" * 64,
    }
    if encoding is not None:
        row["payload_encoding"] = encoding
        for side in ("input", "output"):
            row[f"promoted_{side}_key"] = ""
            row[f"promoted_{side}_json"] = 0
            row[f"promoted_{side}_head"] = ""
        row.update(promoted or {})
    return row


COMPACT_EXTRA = {
    "user.tag": "c",
    SENTINEL_PROMOTED_INPUT_KEY: "input.value",
    SENTINEL_PROMOTED_OUTPUT_KEY: "gen_ai.output.messages",
    SENTINEL_PROMOTED_OUTPUT_JSON: True,
}
COMPACT_PROMOTED = {
    "promoted_input_key": "input.value",
    "promoted_output_key": "gen_ai.output.messages",
    "promoted_output_json": 1,
    "promoted_output_head": '[{"role":"assistant","content":',
}


@pytest.mark.parametrize(
    ("mode", "expected", "degraded"),
    [
        ("all", {"input.value": "string", "gen_ai.output.messages": "array"}, False),
        # The array value is the legacy scalar-mode degraded signal.
        ("scalars", {"input.value": "string"}, True),
        ("structured", {"gen_ai.output.messages": "array"}, False),
        ("arrays", {"gen_ai.output.messages": "array"}, False),
    ],
)
def test_browse_lists_promoted_keys_and_hides_sentinels(mode, expected, degraded):
    row = _latest_row("c", extra=COMPACT_EXTRA, promoted=COMPACT_PROMOTED)
    keys, unsupported = AttributeReadSelector._browse_row_keys(
        row, json_attribute_mode=mode
    )
    assert not set(keys) & set(SENTINEL_KEYS)
    promoted = {
        key: keys[key]
        for key in ("input.value", "gen_ai.output.messages")
        if key in keys
    }
    assert promoted == expected
    assert keys["typed.key"] == "string"
    assert unsupported is degraded


def test_browse_object_promoted_value_is_typed_like_the_hydrated_object():
    promoted = {
        "promoted_input_key": "input.value",
        "promoted_input_json": 1,
        "promoted_input_head": ' {"messages":[',
    }
    row = _latest_row(
        "o",
        extra={
            SENTINEL_PROMOTED_INPUT_KEY: "input.value",
            SENTINEL_PROMOTED_INPUT_JSON: True,
        },
        promoted=promoted,
    )
    assert (
        AttributeReadSelector._browse_row_keys(row, json_attribute_mode="all")[0][
            "input.value"
        ]
        == "json"
    )
    assert (
        AttributeReadSelector._browse_row_keys(row, json_attribute_mode="structured")[
            0
        ]["input.value"]
        == "map"
    )
    # A structured value is the legacy scalar-mode degraded signal.
    keys, unsupported = AttributeReadSelector._browse_row_keys(
        row, json_attribute_mode="scalars"
    )
    assert "input.value" not in keys and unsupported is True


def test_browse_refuses_visibly_when_the_promoted_type_is_not_provable():
    promoted = {
        "promoted_input_key": "input.value",
        "promoted_input_json": 1,
        "promoted_input_head": "",
    }
    row = _latest_row(
        "u",
        extra={
            SENTINEL_PROMOTED_INPUT_KEY: "input.value",
            SENTINEL_PROMOTED_INPUT_JSON: True,
        },
        promoted=promoted,
    )
    keys, unsupported = AttributeReadSelector._browse_row_keys(
        row, json_attribute_mode="all"
    )
    assert "input.value" not in keys
    assert not set(keys) & set(SENTINEL_KEYS)
    assert unsupported is True


@pytest.mark.parametrize("encoding", ["inline", None])
def test_browse_inline_and_dev_rows_list_stored_keys_as_before(encoding):
    customer = {SENTINEL_PROMOTED_OUTPUT_KEY: "mine", "input.value": "text"}
    row = _latest_row("i", encoding=encoding, extra=customer)
    keys, unsupported = AttributeReadSelector._browse_row_keys(
        row, json_attribute_mode="all"
    )
    assert keys == {
        "typed.key": "string",
        SENTINEL_PROMOTED_OUTPUT_KEY: "string",
        "input.value": "string",
    }
    assert unsupported is False


def _compact_target(exact: str) -> dict[str, Any]:
    return _latest_row("c", extra=COMPACT_EXTRA, promoted=COMPACT_PROMOTED, exact=exact)


def test_exact_key_decode_on_items_v1_inline_and_dev_rows():
    decode = AttributeReadSelector._decode_target_key
    assert decode(
        _compact_target("input.value"), "input.value", json_attribute_mode="all"
    ) == (("string", None), False)
    decoded, unsupported = decode(
        _compact_target("gen_ai.output.messages"),
        "gen_ai.output.messages",
        json_attribute_mode="all",
    )
    assert decoded == ("array", None) and unsupported is False
    # A sentinel is not an attribute of an items_v1 span.
    sentinel = SENTINEL_PROMOTED_INPUT_KEY
    assert decode(_compact_target(sentinel), sentinel, json_attribute_mode="all") == (
        None,
        False,
    )
    customer = {SENTINEL_PROMOTED_OUTPUT_KEY: "mine"}
    for encoding in ("inline", None):
        row = _latest_row(
            "i", encoding=encoding, extra=customer, exact=SENTINEL_PROMOTED_OUTPUT_KEY
        )
        assert decode(row, SENTINEL_PROMOTED_OUTPUT_KEY, json_attribute_mode="all") == (
            ("string", "mine"),
            False,
        )


def test_latest_replay_projects_trajectory_fields_only_while_readable():
    from tracer.services.clickhouse.attribute_reads import (
        _LATEST_BROWSE_SQL,
        _LATEST_TARGET_SQL,
        _LATEST_TYPED_TARGET_SQL,
    )
    from tracer.services.simulation_recordings import recording_resource_path_sql

    with pinned_read_state(READY):
        target = _LATEST_TARGET_SQL.format(
            candidate_predicate="1",
            resource_mark=recording_resource_path_sql(),
            **_trajectory_key_projection(_LATEST_TARGET_SQL),
        )
        browse = _LATEST_BROWSE_SQL.format(
            candidate_predicate="1", **_trajectory_key_projection(_LATEST_BROWSE_SQL)
        )
        typed = _trajectory_key_projection(_LATEST_TYPED_TARGET_SQL)
    with pinned_read_state(KILLED):
        killed = _trajectory_key_projection(_LATEST_BROWSE_SQL)
    with pinned_read_state(NOT_READY):
        dev = _LATEST_BROWSE_SQL.format(
            candidate_predicate="1", **_trajectory_key_projection(_LATEST_BROWSE_SQL)
        )

    assert "tupleElement(latest_state, 14) AS payload_encoding" in target
    assert "tupleElement(latest_state, 10) AS payload_encoding" in browse
    assert "tupleElement(latest_state, 13) AS promoted_input_head" in browse
    assert "tupleElement(latest_state, 16) AS promoted_output_head" in browse
    assert "AS promoted_output_head" in target
    assert killed["trajectory_select"]
    assert typed == {"trajectory_tuple": "", "trajectory_select": ""}
    assert "payload_encoding" not in dev and "payload_envelope" not in dev


class _Executor:
    """Answers candidate statements with one identity per first segment and
    replays with the given latest-state rows."""

    def __init__(self, rows: list[dict[str, Any]], *, first_segment_end=NOW):
        # Every window's newest segment ends at NOW (adaptive and explicit).
        self.rows = rows
        self.first_segment_end = first_segment_end
        self.sql: list[str] = []

    def execute(self, query, params, *, timeout_ms, settings):
        self.sql.append(query)
        if "segment_start" in params:
            if params["segment_end"] != self.first_segment_end:
                data = []
            else:
                data = [
                    {
                        "project_id": row["project_id"],
                        "trace_id": row["trace_id"],
                        "id": row["id"],
                        "start_time": row["start_time"],
                        "candidate_version": 1,
                    }
                    for row in self.rows
                ]
        else:
            data = self.rows
        return AttributeQueryPage(data=list(data), query_time_ms=1.0)


def _compact_and_inline_rows(exact: str | None = None) -> list[dict[str, Any]]:
    return [
        _latest_row("c", extra=COMPACT_EXTRA, promoted=COMPACT_PROMOTED, exact=exact),
        _latest_row("i", encoding="inline", extra={"inline.key": "x"}, exact=exact),
    ]


def test_discover_keys_browse_lists_promoted_keys_without_sentinels():
    executor = _Executor(_compact_and_inline_rows())
    with pinned_read_state(READY):
        read = AttributeReadSelector(
            executor, now=NOW, json_attribute_mode="all"
        ).discover_keys(
            [PROJECT], window_start=NOW - timedelta(hours=6), window_end=NOW
        )

    keys = {row.key: row.type for row in read.rows}
    assert keys["input.value"] == "string"
    assert keys["gen_ai.output.messages"] == "array"
    assert keys["inline.key"] == "string"
    assert not set(keys) & set(SENTINEL_KEYS)
    assert any("AS payload_encoding" in sql for sql in executor.sql)


@pytest.mark.parametrize(
    ("exact_key", "expected"),
    [
        ("input.value", {("input.value", "string")}),
        ("gen_ai.output.messages", {("gen_ai.output.messages", "array")}),
        (SENTINEL_PROMOTED_INPUT_KEY, set()),
    ],
)
def test_discover_keys_exact_key_answers_from_the_logical_keys(exact_key, expected):
    assert adaptive_attribute_windows(NOW)[0][1] == NOW
    executor = _Executor(_compact_and_inline_rows(exact=exact_key))
    with pinned_read_state(READY):
        read = AttributeReadSelector(
            executor, now=NOW, typed_only=True, json_attribute_mode="all"
        ).discover_keys([PROJECT], exact_key=exact_key)

    assert {(row.key, row.type) for row in read.rows} == expected


def test_eval_mapping_inventory_lists_promoted_keys_with_and_without_q():
    from tracer.views.observation_span import ObservationSpanView

    def selector(rows):
        return AttributeReadSelector(
            _Executor(rows),
            now=NOW,
            typed_only=True,
            json_attribute_mode="all",
        )

    with pinned_read_state(READY):
        browse, _metadata = ObservationSpanView._get_span_attribute_inventory(
            PROJECT, selector=selector(_compact_and_inline_rows()), exact_key=None
        )
        exact, _metadata = ObservationSpanView._get_span_attribute_inventory(
            PROJECT,
            selector=selector(_compact_and_inline_rows(exact="input.value")),
            exact_key="input.value",
        )
        sentinel, _metadata = ObservationSpanView._get_span_attribute_inventory(
            PROJECT,
            selector=selector(
                _compact_and_inline_rows(exact=SENTINEL_PROMOTED_INPUT_KEY)
            ),
            exact_key=SENTINEL_PROMOTED_INPUT_KEY,
        )

    assert {"input.value", "gen_ai.output.messages", "inline.key"} <= set(browse)
    assert not set(browse) & set(SENTINEL_KEYS)
    assert exact == ["input.value"]
    assert sentinel == []


def test_key_cursor_exact_candidates_include_rows_whose_sentinel_names_the_key():
    from tracer.services.clickhouse.attribute_reads import _promoted_key_candidate_sql

    with pinned_read_state(READY):
        clause = _promoted_key_candidate_sql("input.value")
        other = _promoted_key_candidate_sql("customer.key")
    with pinned_read_state(NOT_READY):
        dev = _promoted_key_candidate_sql("input.value")

    assert "payload_encoding = 'items_v1'" in clause
    assert SENTINEL_PROMOTED_INPUT_KEY in clause and "%(attribute_key)s" in clause
    assert other == "" and dev == ""
