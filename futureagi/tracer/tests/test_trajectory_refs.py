"""Content refs and prefix hydration (RD-8, RD-9, RD-12), without ClickHouse.

``trajectory_refs`` turns a content ref selected in place of a side's text
back into the text, fully or as a prefix. These cases pin the decoding by
shape, the fail-closed vocabulary, that a prefix reads only the items it
needs, and that every surface the store now reaches keeps the dev SQL while
the read state is NOT_READY.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import trajectory_hydration as th
from tracer.services.clickhouse.v2 import trajectory_refs, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)

pytestmark = pytest.mark.unit

PROJECT = "7d000000-0000-4000-8000-000000000001"
SCOPE = "7d5e0000-0000-4000-8000-000000000001"
OLD = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh_caches():
    th.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()
    yield
    th.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()


def _conversation(messages):
    """``{"messages":[m0,m1,...]}`` with the char range of each message."""
    text = '{"messages":['
    cuts = []
    for index, message in enumerate(messages):
        encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        if index:
            text += ","
        start = len(text)
        text += encoded
        cuts.append((start, len(text)))
    return text + "]}", cuts


def _compact(text, cuts, *, project_scoped=()):
    """The ref of a compacted input side and the items it points at."""
    gaps, hashes, items = [], [], {}
    pos = 0
    for index, (start, end) in enumerate(cuts):
        gaps.append(text[pos:start])
        content = text[start:end]
        digest = payload_checksum(content)
        scope = th.PROJECT_SCOPE_ID if index in project_scoped else SCOPE
        hashes.append(("p:" + digest) if index in project_scoped else digest)
        items[(PROJECT, scope, digest)] = content
        pos = end
    gaps.append(text[pos:])
    template = {
        "g": gaps,
        "r": "m" * len(cuts),
        "il": len(text),
        "x": payload_checksum(text),
    }
    envelope = json.dumps({"v": 2, "in": template})
    ref = ("[preview]", PROJECT, "items_v1", envelope, SCOPE, hashes, [], OLD)
    return ref, items


class _Items:
    """An items query callback over a dict, counting the queries and pairs."""

    def __init__(self, items):
        self.items = dict(items)
        self.queries = 0
        self.pairs: list[tuple[str, str]] = []

    def __call__(self, sql, params):
        self.queries += 1
        project = params["traj_project_id"]
        out = []
        for scope, item_hash in set(params["traj_pairs"]):
            self.pairs.append((scope, item_hash))
            content = self.items.get((project, scope, item_hash))
            if content is not None:
                out.append(
                    {"scope_id": scope, "item_hash": item_hash, "content": content}
                )
        return out


MESSAGES = [
    {"role": "system", "content": "You are a careful planner."},
    {"role": "user", "content": "needle-early: first question"},
    {"role": "assistant", "content": "first reply"},
    {"role": "user", "content": "what is the weather é"},
]


def test_content_ref_sql_is_one_tuple_of_text_and_pointers():
    sql = trajectory_refs.content_ref_sql("input", "s")
    assert sql == (
        "tuple(s.input, toString(s.project_id), s.payload_encoding, "
        "s.payload_envelope, s.item_scope_id, s.input_item_hashes, "
        "s.tool_def_hashes, s.created_at)"
    )
    out = trajectory_refs.content_ref_sql("output")
    assert "output_item_hashes, emptyArrayString()" in out
    with pytest.raises(ValueError):
        trajectory_refs.content_ref_sql("attributes_extra")


def test_plain_values_and_inline_refs_issue_no_items_query():
    items = _Items({})
    inline_ref = ("full text", PROJECT, "inline", "", "", [], [], OLD)
    out = trajectory_refs.hydrate_refs(
        ["plain", inline_ref, None],
        column="input",
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="test",
    )
    assert [o.text for o in out] == ["plain", "full text", None]
    assert {o.state for o in out} == {th.CONTENT_INLINE}
    assert items.queries == 0


def test_hydrate_refs_rebuilds_the_exact_side_with_project_scoped_items():
    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts, project_scoped={0})
    (out,) = trajectory_refs.hydrate_refs(
        [ref],
        column="input",
        query_fn=_Items(stored),
        state=TrajectoryReadState.READY,
        surface="test",
    )
    assert out.text == text and out.state == th.CONTENT_HYDRATED


def test_hydrate_refs_missing_item_keeps_the_preview_marked_missing():
    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts)
    stored.pop(next(iter(stored)))
    (out,) = trajectory_refs.hydrate_refs(
        [ref],
        column="input",
        query_fn=_Items(stored),
        state=TrajectoryReadState.READY,
        surface="test",
    )
    assert out.missing and out.text == "[preview]"


def test_hydrate_refs_under_the_kill_switch_reads_nothing():
    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts)
    items = _Items(stored)
    (out,) = trajectory_refs.hydrate_refs(
        [ref],
        column="input",
        query_fn=items,
        state=TrajectoryReadState.KILLED,
        surface="test",
    )
    assert out.missing and items.queries == 0


@pytest.mark.parametrize(
    "unit", [trajectory_refs.UNIT_CHARS, trajectory_refs.UNIT_BYTES]
)
@pytest.mark.parametrize("limit", [0, 5, 14, 40, 75, 10_000])
def test_prefix_equals_the_cut_of_the_full_text(unit, limit):
    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts, project_scoped={0})
    (out,) = trajectory_refs.hydrate_ref_prefixes(
        [ref],
        column="input",
        limit=limit,
        unit=unit,
        query_fn=_Items(stored),
        state=TrajectoryReadState.READY,
        surface="test",
        first_batch=1,
    )
    assert out.text == trajectory_refs.cut_prefix(text, limit, unit)
    assert out.state == th.CONTENT_HYDRATED


def test_byte_prefix_through_a_code_point_is_bytes_as_the_driver_returns():
    text = "aé"
    assert trajectory_refs.cut_prefix(text, 2, trajectory_refs.UNIT_BYTES) == b"a\xc3"
    assert trajectory_refs.cut_prefix(text, 3, trajectory_refs.UNIT_BYTES) == "aé"
    assert trajectory_refs.cut_prefix(text, 1, trajectory_refs.UNIT_CHARS) == "a"


def test_prefix_reads_only_the_leading_items_it_needs():
    messages = [{"role": "user", "content": f"turn {i} " + "x" * 50} for i in range(40)]
    text, cuts = _conversation(messages)
    ref, stored = _compact(text, cuts)
    items = _Items(stored)
    (out,) = trajectory_refs.hydrate_ref_prefixes(
        [ref],
        column="input",
        limit=100,
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="test",
    )
    assert out.text == text[:100]
    # The first batch of 8 slots covers 100 chars: one query, 8 pairs, not 40.
    assert items.queries == 1 and len(items.pairs) == 8


def test_prefix_extends_the_batch_until_the_prefix_is_complete():
    messages = [{"role": "user", "content": f"turn {i}"} for i in range(28)]
    text, cuts = _conversation(messages)
    ref, stored = _compact(text, cuts)
    items = _Items(stored)
    (out,) = trajectory_refs.hydrate_ref_prefixes(
        [ref],
        column="input",
        limit=len(text),
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="test",
        first_batch=4,
    )
    assert out.text == text
    # 4, then 8, then 16: three reads, every slot read once.
    assert items.queries == 3 and len(items.pairs) == 28


def test_prefix_rejects_an_item_that_does_not_match_its_hash():
    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts)
    first = next(iter(stored))
    stored[first] = stored[first].replace("planner", "plotter")
    (out,) = trajectory_refs.hydrate_ref_prefixes(
        [ref],
        column="input",
        limit=10_000,
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=_Items(stored),
        state=TrajectoryReadState.READY,
        surface="test",
    )
    assert out.missing and out.text == "[preview]"


def test_prefix_of_old_span_with_missing_item_is_missing_fresh_one_retries():
    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts)
    stored.pop(next(iter(stored)))
    (old,) = trajectory_refs.hydrate_ref_prefixes(
        [ref],
        column="input",
        limit=10_000,
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=_Items(stored),
        state=TrajectoryReadState.READY,
        surface="test",
    )
    assert old.missing
    fresh = (*ref[:7], datetime.now(UTC) - timedelta(seconds=5))
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        trajectory_refs.hydrate_ref_prefixes(
            [fresh],
            column="input",
            limit=10_000,
            unit=trajectory_refs.UNIT_CHARS,
            query_fn=_Items(stored),
            state=TrajectoryReadState.READY,
            surface="test",
        )
    assert caught.value.code == "items_not_yet_visible"


def test_prefix_of_a_complete_side_checks_the_envelope_checksum():
    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts)
    envelope = json.loads(ref[3])
    envelope["in"]["g"][-1] = "]} "
    tampered = (ref[0], ref[1], ref[2], json.dumps(envelope), *ref[4:])
    (out,) = trajectory_refs.hydrate_ref_prefixes(
        [tampered],
        column="input",
        limit=10_000,
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=_Items(stored),
        state=TrajectoryReadState.READY,
        surface="test",
    )
    assert out.missing


# --------------------------------------------------------------------------- #
# Trace list: first LLM pointers are hydrated with the roots and stripped
# --------------------------------------------------------------------------- #
def _compact_side(text, cuts, *, side="in", project_scoped=()):
    """Envelope template, hash list, and stored items for one side."""
    gaps, hashes, items = [], [], {}
    pos = 0
    for index, (start, end) in enumerate(cuts):
        gaps.append(text[pos:start])
        content = text[start:end]
        digest = payload_checksum(content)
        scope = th.PROJECT_SCOPE_ID if index in project_scoped else SCOPE
        hashes.append(("p:" + digest) if index in project_scoped else digest)
        items[(PROJECT, scope, digest)] = content
        pos = end
    gaps.append(text[pos:])
    template = {
        "g": gaps,
        "r": "m" * len(cuts),
        "il": len(text),
        "x": payload_checksum(text),
    }
    return {side: template}, hashes, items


def test_trace_content_rows_hydrate_first_llm_and_strip_pointers():
    from tracer.services.clickhouse.v2.query_builders import trace_list

    text, cuts = _conversation(MESSAGES)
    ref, stored = _compact(text, cuts)
    row = {
        "project_id": PROJECT,
        "trace_id": "t1",
        "input": "",
        "output": "",
        "payload_encoding": "inline",
        "trace_rollup_present": 1,
        "first_llm_input": "[preview]",
        "last_llm_output": "answer",
        "first_llm_span_id": "llm-1",
        "first_llm_payload_encoding": "items_v1",
        "first_llm_payload_envelope": ref[3],
        "first_llm_item_scope_id": SCOPE,
        "first_llm_input_item_hashes": ref[5],
        "first_llm_tool_def_hashes": [],
        "first_llm_created_at": OLD,
        "last_llm_span_id": "llm-1",
        "last_llm_payload_encoding": "items_v1",
        "last_llm_payload_envelope": ref[3],
        "last_llm_item_scope_id": SCOPE,
        "last_llm_output_item_hashes": [],
        "last_llm_created_at": OLD,
    }
    trace_list.hydrate_trace_content_rows(
        [row], _Items(stored), state=TrajectoryReadState.READY, surface="test"
    )
    assert not set(trace_list.FIRST_LLM_POINTER_COLUMNS) & set(row)
    assert row["first_llm_input"] == text and row["last_llm_output"] == "answer"
    page = {"input": "", "output": ""}
    trace_list.apply_trace_rollup(page, row)
    assert page["input"] == text
    assert page[th.CONTENT_STATE_KEY] == {"input": "hydrated", "output": "inline"}


def test_trace_content_rows_hydrate_split_first_input_and_last_output_spans():
    from tracer.services.clickhouse.v2.query_builders import trace_list

    first_in_text, first_in_cuts = _conversation(
        [{"role": "user", "content": "weather in Tokyo?"}]
    )
    first_out_text, first_out_cuts = _conversation(
        [{"role": "assistant", "content": "tool_call get_weather"}]
    )
    last_in_text, last_in_cuts = _conversation(
        [{"role": "user", "content": "tool_call_response 22C"}]
    )
    last_out_text, last_out_cuts = _conversation(
        [{"role": "assistant", "content": "Tokyo is sunny, 22C."}]
    )
    first_in_env, first_in_hashes, first_in_items = _compact_side(
        first_in_text, first_in_cuts, side="in"
    )
    first_out_env, _unused_first_out_hashes, _unused_first_out_items = _compact_side(
        first_out_text, first_out_cuts, side="out"
    )
    last_in_env, _unused_last_in_hashes, _unused_last_in_items = _compact_side(
        last_in_text, last_in_cuts, side="in"
    )
    last_out_env, last_out_hashes, last_out_items = _compact_side(
        last_out_text, last_out_cuts, side="out"
    )
    # Only the needed sides' items exist in the store; touching either unused
    # side would fail hydration.
    items = _Items({**first_in_items, **last_out_items})
    row = {
        "project_id": PROJECT,
        "trace_id": "t-adk",
        "input": "",
        "output": "",
        "payload_encoding": "inline",
        "trace_rollup_present": 1,
        "first_llm_input": "[in-preview]",
        "last_llm_output": "[out-preview]",
        "first_llm_span_id": "llm-1",
        "first_llm_payload_encoding": "items_v1",
        "first_llm_payload_envelope": json.dumps(
            {"v": 2, **first_in_env, **first_out_env}
        ),
        "first_llm_item_scope_id": SCOPE,
        "first_llm_input_item_hashes": first_in_hashes,
        "first_llm_tool_def_hashes": [],
        "first_llm_created_at": OLD,
        "last_llm_span_id": "llm-2",
        "last_llm_payload_encoding": "items_v1",
        "last_llm_payload_envelope": json.dumps(
            {"v": 2, **last_in_env, **last_out_env}
        ),
        "last_llm_item_scope_id": SCOPE,
        "last_llm_output_item_hashes": last_out_hashes,
        "last_llm_created_at": OLD,
    }
    trace_list.hydrate_trace_content_rows(
        [row], items, state=TrajectoryReadState.READY, surface="test"
    )
    assert items.queries == 1
    assert not set(trace_list.FIRST_LLM_POINTER_COLUMNS) & set(row)
    assert row["first_llm_input"] == first_in_text
    assert row["last_llm_output"] == last_out_text
    page = {"input": "", "output": ""}
    trace_list.apply_trace_rollup(page, row)
    assert page["input"] == first_in_text
    assert page["output"] == last_out_text
    assert page[th.CONTENT_STATE_KEY] == {
        "input": "hydrated",
        "output": "hydrated",
    }


def test_session_detail_rows_hydrate_split_first_and_last_llm_spans():
    from tracer.services.clickhouse.v2.query_builders import session_detail

    first_in_text, first_in_cuts = _conversation(
        [{"role": "user", "content": "weather in Tokyo?"}]
    )
    first_out_text, first_out_cuts = _conversation(
        [{"role": "assistant", "content": "tool_call get_weather"}]
    )
    last_in_text, last_in_cuts = _conversation(
        [{"role": "user", "content": "tool_call_response 22C"}]
    )
    last_out_text, last_out_cuts = _conversation(
        [{"role": "assistant", "content": "Tokyo is sunny, 22C."}]
    )
    first_in_env, first_in_hashes, first_in_items = _compact_side(
        first_in_text, first_in_cuts, side="in"
    )
    first_out_env, _, _ = _compact_side(first_out_text, first_out_cuts, side="out")
    last_in_env, _, _ = _compact_side(last_in_text, last_in_cuts, side="in")
    last_out_env, last_out_hashes, last_out_items = _compact_side(
        last_out_text, last_out_cuts, side="out"
    )

    split_row = {
        "trace_id": "t-adk",
        "id": "llm-1",
        "input": "[in-preview]",
        "output": "[out-preview]",
        "input_item_hashes": first_in_hashes,
        "output_item_hashes": last_out_hashes,
        "tool_def_hashes": [],
        "item_scope_id": SCOPE,
        "payload_encoding": "items_v1",
        "payload_envelope": json.dumps({"v": 2, **first_in_env, **first_out_env}),
        "created_at": OLD,
        "output_span_id": "llm-2",
        "output_item_scope_id": SCOPE,
        "output_payload_encoding": "items_v1",
        "output_payload_envelope": json.dumps({"v": 2, **last_in_env, **last_out_env}),
        "output_created_at": OLD,
    }
    missing_out_row = {
        **split_row,
        "trace_id": "t-missing-out",
        "output_item_hashes": ["deadbeef" * 4],
    }
    items = _Items({**first_in_items, **last_out_items})
    session_detail.hydrate_session_detail_rows(
        [split_row, missing_out_row],
        items,
        project_id_fallback=PROJECT,
        state=TrajectoryReadState.READY,
        surface="session_detail",
    )
    assert items.queries == 1
    for row in (split_row, missing_out_row):
        assert not set(session_detail.SESSION_OUTPUT_POINTER_COLUMNS) & set(row)
    assert split_row["input"] == first_in_text
    assert split_row["output"] == last_out_text
    assert th.content_unavailable_sides(split_row) == []
    assert missing_out_row["input"] == first_in_text
    assert missing_out_row["output"] == "[out-preview]"
    assert th.content_unavailable_sides(missing_out_row) == ["output"]


def test_trace_rollup_without_pointer_state_is_unchanged():
    from tracer.services.clickhouse.v2.query_builders import trace_list

    page = {"input": "", "output": ""}
    trace_list.apply_trace_rollup(
        page,
        {
            "trace_rollup_present": 1,
            "first_llm_input": "in",
            "last_llm_output": "out",
        },
    )
    assert page == {"input": "in", "output": "out"}


# --------------------------------------------------------------------------- #
# Session list: current facts are never read in a compacted scope
# --------------------------------------------------------------------------- #
def _session_builder():
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    builder = SessionListQueryBuilderV2(
        project_id=PROJECT, filters=[], page_number=0, page_size=25
    )
    builder._current_facts = SimpleNamespace(permits=lambda _project: True)
    return builder


@pytest.mark.parametrize(
    ("state", "compacted", "expected"),
    [
        (TrajectoryReadState.NOT_READY, True, True),
        (TrajectoryReadState.READY, False, True),
        (TrajectoryReadState.READY, True, False),
        (TrajectoryReadState.KILLED, True, False),
    ],
)
def test_current_facts_skip_a_compacted_scope(monkeypatch, state, compacted, expected):
    from tracer.services.clickhouse.v2.query_builders import session_list

    # The scope decision as it will run once current facts can serve a page.
    monkeypatch.setattr(session_list, "CURRENT_FACTS_RESOURCE_MARK_SOURCE", True)
    builder = _session_builder()
    with (
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(compacted),
    ):
        assert builder._current_facts_available() is expected
        assert builder._page_message_refs() is (
            state.projects_pointers and not expected
        )
    # Decided once per builder: a later state change does not switch source.
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(not compacted),
    ):
        assert builder._current_facts_available() is expected


@pytest.mark.parametrize("state", list(TrajectoryReadState))
def test_current_facts_stay_off_without_a_resource_mark_source(state):
    """Current facts hold no resource marks: no read state or scope lets
    them serve a page while CURRENT_FACTS_RESOURCE_MARK_SOURCE is False."""
    builder = _session_builder()
    with pinned_read_state(state), trajectory_sql.pinned_compacted_scope(False):
        assert builder._current_facts_available() is False
        assert builder._page_message_refs() is state.projects_pointers


def _session_page_sql(state):
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    with pinned_read_state(state), trajectory_sql.pinned_compacted_scope(True):
        builder = SessionListQueryBuilderV2(
            project_id=PROJECT, filters=[], page_number=0, page_size=25
        )
        return builder.build_page_hydration_query([SCOPE])[0]


def test_session_page_hydration_keeps_the_dev_sql_while_not_ready():
    dev = _session_page_sql(TrajectoryReadState.NOT_READY)
    assert "argMax(tuple(input), _version).1 AS latest_input" in dev
    assert "argMax(tuple(input), _version).1 AS message_input" in dev
    assert "if(root_page.root_first_message != ''" in dev
    assert "if(root_page.root_last_message != ''" in dev
    for name in (*th.TRAJECTORY_SPAN_COLUMNS, "session_attribute_ref_list"):
        assert name not in dev
    ready = _session_page_sql(TrajectoryReadState.READY)
    assert "tupleElement(root_page.root_first_message, 1) != ''" in ready
    assert "session_attribute_ref_list" in ready and "payload_envelope" in ready


def test_session_navigation_keeps_the_dev_sql_while_not_ready():
    from tracer.services.clickhouse.v2.query_builders.session_analytics import (
        SessionAnalyticsQueryBuilderV2,
    )

    def build(state):
        with pinned_read_state(state):
            return SessionAnalyticsQueryBuilderV2(
                project_id=PROJECT, filters=[]
            ).build_session_navigation_query()[0]

    dev = build(TrajectoryReadState.NOT_READY)
    assert "argMax(tuple(input), _version).1 AS latest_input" in dev
    assert "payload_envelope" not in dev
    assert "payload_envelope" in build(TrajectoryReadState.READY)


def test_navigation_hydrates_only_when_a_filter_or_sort_reads_a_message(monkeypatch):
    from tracer.utils import session as session_utils

    calls = []
    monkeypatch.setattr(
        trajectory_refs,
        "hydrate_refs",
        lambda values, **kw: (
            calls.append(values)
            or [trajectory_refs.SideText("full", th.CONTENT_HYDRATED) for _ in values]
        ),
    )
    ref = ("[preview]", PROJECT, "items_v1", "{}", SCOPE, [], [], OLD)
    deadline = SimpleNamespace(remaining_ms=lambda: 1000)
    rows = [{"first_message": ref, "last_message": "plain"}]
    with pinned_read_state(TrajectoryReadState.READY):
        session_utils._hydrate_navigation_messages(
            rows, object(), filters=[], sort_params=[], deadline=deadline
        )
    assert rows == [{"first_message": "[preview]", "last_message": "plain"}]
    assert not calls
    rows = [{"first_message": ref, "last_message": "plain"}]
    with pinned_read_state(TrajectoryReadState.READY):
        session_utils._hydrate_navigation_messages(
            rows,
            object(),
            filters=[],
            sort_params=[{"column_id": "first_message", "direction": "asc"}],
            deadline=deadline,
        )
    assert rows[0]["first_message"] == "full" and len(calls) == 1


def test_navigation_reading_no_message_keeps_the_dev_sql_while_ready():
    """A navigation whose filters and sorts read no message selects no ref:
    nothing reads its messages, so READY emits exactly the dev SQL."""
    from tracer.services.clickhouse.v2.query_builders.session_analytics import (
        SessionAnalyticsQueryBuilderV2,
    )

    def build(state, **kwargs):
        with pinned_read_state(state):
            return SessionAnalyticsQueryBuilderV2(
                project_id=PROJECT, filters=[]
            ).build_session_navigation_query(**kwargs)[0]

    dev = build(TrajectoryReadState.NOT_READY)
    assert build(TrajectoryReadState.READY, message_refs=False) == dev
    assert build(TrajectoryReadState.NOT_READY, message_refs=False) == dev
    assert "payload_envelope" in build(TrajectoryReadState.READY)


def test_navigation_passes_whether_it_reads_a_message_to_the_builder(monkeypatch):
    from tracer.services.clickhouse.v2.query_builders import session_analytics
    from tracer.utils import session as session_utils

    seen = []

    def build(self, *, message_refs=True):
        seen.append(message_refs)
        return "SELECT 1", {}

    monkeypatch.setattr(
        session_analytics.SessionAnalyticsQueryBuilderV2,
        "build_session_navigation_query",
        build,
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: SimpleNamespace(
            execute_ch_query=lambda *a, **k: SimpleNamespace(data=[])
        ),
    )
    for sort_params, expected in (
        ([], False),
        ([{"column_id": "last_message", "direction": "desc"}], True),
    ):
        assert (
            session_utils._try_session_navigation_ch(
                None,
                PROJECT,
                "s1",
                {"filters": [], "sort_params": sort_params},
            )
            is None
        )
        assert seen[-1] is expected


def test_navigation_over_the_item_bound_reads_no_item(monkeypatch):
    """Rebuilding every session's messages above the bound would spend the
    navigation's deadline: it reads no item and reports that it did not."""
    from tracer.utils import session as session_utils

    calls = []
    monkeypatch.setattr(
        trajectory_refs,
        "hydrate_refs",
        lambda values, **kw: (
            calls.append(values)
            or [trajectory_refs.SideText("full", th.CONTENT_HYDRATED) for _ in values]
        ),
    )
    monkeypatch.setattr(session_utils, "NAVIGATION_MAX_ITEMS_QUERIES", 1)
    monkeypatch.setattr(th, "_MAX_PAIRS_PER_QUERY", 3)

    def ref(*hashes, encoding="items_v1"):
        return ("[preview]", PROJECT, encoding, "{}", SCOPE, list(hashes), [], OLD)

    deadline = SimpleNamespace(remaining_ms=lambda: 1000)
    sort = [{"column_id": "first_message", "direction": "asc"}]
    # Shared items count once; inline refs read none.
    rows = [
        {"first_message": ref("a", "b"), "last_message": ref("b", "c")},
        {"first_message": ref("x", "y", "z", encoding="inline"), "last_message": ""},
    ]
    with pinned_read_state(TrajectoryReadState.READY):
        assert session_utils._hydrate_navigation_messages(
            rows, object(), filters=[], sort_params=sort, deadline=deadline
        )
    assert len(calls) == 1 and rows[0]["first_message"] == "full"
    rows = [
        {"first_message": ref("a", "b"), "last_message": ref("c", "d")},
    ]
    with pinned_read_state(TrajectoryReadState.READY):
        assert not session_utils._hydrate_navigation_messages(
            rows, object(), filters=[], sort_params=sort, deadline=deadline
        )
    assert len(calls) == 1


def test_trace_content_replay_keeps_the_dev_sql_while_not_ready():
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        FIRST_LLM_POINTER_COLUMNS,
        TraceListQueryBuilderV2,
    )

    identity = (
        PROJECT,
        "t1",
        "s1",
        1_763_640_000_000_000,
        "llm",
        "svc",
        1_763_640_000_000_000,
        1,
    )

    def build(state):
        with pinned_read_state(state):
            return TraceListQueryBuilderV2(
                project_id=PROJECT, filters=[]
            ).build_content_query(
                ["t1"],
                root_identities=[identity],
                include_trace_rollup=True,
                include_trajectory=True,
            )[0]

    dev = build(TrajectoryReadState.NOT_READY)
    assert "argMax(tuple(input, output), _version) AS latest_content" in dev
    for name in (*th.TRAJECTORY_SPAN_COLUMNS, *FIRST_LLM_POINTER_COLUMNS):
        assert name not in dev
    ready = build(TrajectoryReadState.READY)
    assert all(name in ready for name in FIRST_LLM_POINTER_COLUMNS)


def test_instant_eval_facet_sql_keeps_the_dev_sql_while_not_ready():
    from tracer.services import instant_eval_rows

    for row_type in ("sessions", "traces", "spans"):
        with pinned_read_state(TrajectoryReadState.NOT_READY):
            assert (
                instant_eval_rows._facet_sql(row_type)
                is (instant_eval_rows._FACET_SQL[row_type])
            )
        with pinned_read_state(TrajectoryReadState.READY):
            ready = instant_eval_rows._facet_sql(row_type)
        assert "payload_envelope" in ready
        assert ready.count("substringUTF8(if(attrs_string['input.value'] != ''") == 1


class _CapturingAnalytics:
    def __init__(self):
        self.sql: list[str] = []

    def execute_ch_query(self, sql, params=None, timeout_ms=None, settings=None):
        self.sql.append(sql)
        return SimpleNamespace(data=[], columns=[])


def test_session_message_picker_guards_the_dev_sql_outside_a_compacted_scope():
    from tracer.services.clickhouse.filter_value_reads import (
        read_session_message_filter_values,
    )

    guard = trajectory_sql.inline_scope_guard_text_sql(
        trajectory_sql.INPUT_SIDE, "session_message_rows"
    )
    marker = f"'{trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE}'"
    retry_marker = f"'{trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE}'"
    written = "tupleElement(tupleElement(session_message, 1), 4) AS created_at"
    for state, compacted, shape in (
        (TrajectoryReadState.NOT_READY, True, "dev"),
        (TrajectoryReadState.READY, False, "guarded"),
        (TrajectoryReadState.KILLED, False, "guarded"),
        (TrajectoryReadState.READY, True, "logical"),
    ):
        analytics = _CapturingAnalytics()
        with (
            pinned_read_state(state),
            trajectory_sql.pinned_compacted_scope(compacted),
        ):
            read_session_message_filter_values(
                analytics, project_id=PROJECT, message_position="first"
            )
        (sql,) = analytics.sql
        assert ("payload_envelope" in sql) is (shape != "dev")
        assert ("argMax(tuple(input), _version).1 AS latest_input" in sql) is (
            shape == "dev"
        )
        assert ("trajectory_items" in sql) is (shape == "logical")
        # Outside a compacted scope the stored input is the value, guarded on
        # the chosen message only: a compacted one fails the read.
        assert (f"SELECT {guard} AS val" in sql) is (shape == "guarded")
        assert (marker in sql) is (shape != "dev")
        # The chosen message carries its write time: one written within the
        # fresh window fails with the retryable marker (replica lag).
        assert (written in sql) is (shape != "dev")
        assert (retry_marker in sql) is (shape != "dev")
    analytics = _CapturingAnalytics()
    with (
        pinned_read_state(TrajectoryReadState.KILLED),
        trajectory_sql.pinned_compacted_scope(True),
        pytest.raises(TrajectoryHydrationUnavailable),
    ):
        read_session_message_filter_values(
            analytics, project_id=PROJECT, message_position="first"
        )


def test_rca_search_keeps_the_dev_sql_outside_a_compacted_scope(monkeypatch):
    from tracer.services.clickhouse import cluster_rca_spans

    seen: list[str] = []

    def capture(query, params, **_kwargs):
        seen.append(query)
        return []

    monkeypatch.setattr(cluster_rca_spans, "_execute_read", capture)
    monkeypatch.setattr(cluster_rca_spans, "_execute_read_raising", capture)
    for state, compacted, logical in (
        (TrajectoryReadState.NOT_READY, True, False),
        (TrajectoryReadState.READY, False, False),
        (TrajectoryReadState.READY, True, True),
    ):
        seen.clear()
        with (
            pinned_read_state(state),
            trajectory_sql.pinned_compacted_scope(compacted),
        ):
            cluster_rca_spans.search_spans_in_traces(PROJECT, ["t1"], "needle")
            cluster_rca_spans.search_trace_ids(PROJECT, ["t1"], "needle")
        assert len(seen) == 2
        for sql in seen:
            assert ("rca_traces" in sql) is logical
            # The dev SQL compares the trace key bare: toString() would
            # defeat the primary-key and bloom-index pruning.
            assert ("trace_id IN %(tids)s" in sql) is (not logical)
            assert "toString(trace_id) IN %(tids)s" not in sql
            # The inline-scope guard fails only on a compacted row of the
            # searched project.
            assert ("throwIf(((project_id = %(pid)s) AND NOT " in sql) is (
                state is TrajectoryReadState.READY and not compacted
            )
            # The logical statement filters on the trace scope in PREWHERE.
            prewhere = "PREWHERE project_id = %(pid)s AND trace_id IN ("
            assert (prewhere in sql) is logical
            # Each side's relation is joined once, never repeated as IN sets.
            assert sql.count("LEFT ANY JOIN") == (2 if logical else 0)
            assert "lc_code" not in sql


def test_rca_search_marker_failure_is_a_typed_error_not_no_matches(monkeypatch):
    from tracer.services.clickhouse import cluster_rca_spans

    class _Marker(Exception):
        code = trajectory_sql.THROW_IF_ERROR_CODE

    def fail(query, params, **_kwargs):
        raise _Marker(
            "Code: 395. DB::Exception: "
            f"{trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE}: while executing"
        )

    monkeypatch.setattr(cluster_rca_spans, "_execute_read_raising", fail)
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(True),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        cluster_rca_spans.search_trace_ids(PROJECT, ["t1"], "needle")
    assert caught.value.code == "logical_content_unavailable"


TRACE_SCOPE = trajectory_sql.scope_fragment("trace_id IN %(t)s")


def test_scoped_relation_keeps_the_unscoped_sql_byte_identical():
    side = trajectory_sql.INPUT_SIDE
    base = trajectory_sql.logical_content_relation_sql(
        side, project_sql="project_id = %(p)s"
    )
    scoped = trajectory_sql.logical_content_relation_sql(
        side, project_sql="project_id = %(p)s", span_scope_sql=TRACE_SCOPE
    )
    encoding = f"payload_encoding = '{trajectory_sql.ENCODING_ITEMS_V1}'"
    scope = "\n              AND (trace_id IN %(t)s)"
    # Both span reads test the scope in PREWHERE, before an envelope is read
    # or a hash array is array-joined.
    assert scoped.count(f"PREWHERE (project_id = %(p)s) AND {encoding}{scope}\n") == 2
    # The items read tests the referenced set in PREWHERE too, on the items
    # key as typed, so the primary key selects only the referenced items.
    items = "(project_id, scope_id, toString(item_hash)) IN ("
    items_base = f"PREWHERE project_id = %(p)s\n                WHERE {items}"
    typed = trajectory_sql._TYPED_ITEM_KEYS_OPEN
    items_scoped = f"PREWHERE (project_id = %(p)s)\n                AND {typed}"
    close_base = "\n                )\n                GROUP BY"
    close_scoped = f"\n                {trajectory_sql._TYPED_ITEM_KEYS_CLOSE}\n"
    close_scoped += "                GROUP BY"
    assert typed.startswith("(project_id, scope_id, item_hash) IN (")
    assert base.count(items_base) == 1 and items_scoped not in base
    assert scoped.count(items_scoped) == 1 and items_base not in scoped
    assert scoped.count(close_scoped) == 1 and close_scoped not in base
    restored = scoped.replace(scope, "").replace(items_scoped, items_base)
    assert restored.replace(close_scoped, close_base) == base
    with pytest.raises(ValueError, match="go together"):
        trajectory_sql.logical_text_predicate(
            side,
            lambda e: f"{e} = 'x'",
            project_sql="project_id = %(p)s",
            span_scope_sql=TRACE_SCOPE,
        )


def test_rca_logical_search_failure_is_unavailable_not_no_matches(monkeypatch):
    from tracer.services.clickhouse import cluster_rca_spans

    def fail(query, params, **_kwargs):
        raise RuntimeError("Code: 159. Timeout exceeded")

    monkeypatch.setattr(cluster_rca_spans, "_execute_read_raising", fail)
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(True),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        cluster_rca_spans.search_trace_ids(PROJECT, ["t1"], "needle")
    assert caught.value.code == "rca_logical_search_failed"
    assert caught.value.retryable


@pytest.mark.parametrize("compacted", [True, False])
@pytest.mark.parametrize(
    ("marker", "code"),
    sorted(trajectory_sql.LOGICAL_CONTENT_ERROR_CODES.items()),
)
def test_rca_search_raises_the_query_service_typed_error_unchanged(
    monkeypatch, marker, code, compacted
):
    """Through the real query service a marker failure arrives already typed.

    Both searches raise it with its own code, on the logical path (a
    compacted scope) and on the guarded dev path (a scope the item gate
    found without items), never as "no matches": content that is gone is
    not retryable, content not yet visible is retried after 5 s. The
    failure is reported once, by the query service.
    """
    from clickhouse_driver.errors import ServerException

    from tracer.services.clickhouse import cluster_rca_spans
    from tracer.services.clickhouse.query_service import AnalyticsQueryService

    sent: list[str] = []

    class _Client:
        server_enforced_readonly = False
        server_profile_locked = False

        def execute_read_with_progress(self, query, *_args, **_kwargs):
            sent.append(query)
            # What ClickHouse answers when a throwIf marker fires.
            raise ServerException(f"{marker}: while executing throwIf", code=395)

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(
        th,
        "_report_content_unavailable",
        lambda reason, **kw: reports.append((reason, kw["surface"])),
    )
    monkeypatch.setattr(
        cluster_rca_spans, "_analytics", AnalyticsQueryService(ch_client=_Client())
    )
    retryable = marker == trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE
    for search in (
        cluster_rca_spans.search_spans_in_traces,
        cluster_rca_spans.search_trace_ids,
    ):
        sent.clear()
        reports.clear()
        with (
            pinned_read_state(TrajectoryReadState.READY),
            trajectory_sql.pinned_compacted_scope(compacted),
            pytest.raises(TrajectoryHydrationUnavailable) as caught,
        ):
            search(PROJECT, ["t1"], "needle")
        (sql,) = sent
        assert ("rca_traces" in sql) is compacted
        assert caught.value.code == code
        assert caught.value.retryable is retryable
        assert caught.value.retry_after_s == (5 if retryable else None)
        assert reports == [(code, "analytics_query")]


def test_rebinding_current_facts_rechooses_content_refs():
    from tracer.services.clickhouse.v2.query_builders import session_list

    builder = _session_builder()
    builder._current_facts = None
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        assert builder._page_message_refs() is True
        builder.bind_current_facts(None)
        assert "refs" not in session_list._TRAJECTORY_DECISIONS.get(builder, {})


OTHER_PROJECT = "7d000000-0000-4000-8000-000000000002"
THIRD_PROJECT = "7d000000-0000-4000-8000-000000000003"


def _make_project_ref(project_id: str, text: str) -> tuple[tuple, dict]:
    full, cuts = _conversation([{"role": "user", "content": text}])
    base_ref, base_items = _compact(full, cuts)
    ref = (base_ref[0], project_id, *base_ref[2:])
    items = {(project_id, sc, ih): val for (_pid, sc, ih), val in base_items.items()}
    return ref, items


def test_hydrate_refs_blocks_other_project_and_logs_scope_violation(caplog):
    own_ref, own_items = _make_project_ref(PROJECT, "own-secret")
    other_ref, other_items = _make_project_ref(OTHER_PROJECT, "other-tenant-secret")
    items = _Items({**own_items, **other_items})
    seen_projects: list[str] = []

    def query_fn(sql, params):
        seen_projects.append(params["traj_project_id"])
        return items(sql, params)

    with caplog.at_level("ERROR"):
        out = trajectory_refs.hydrate_refs(
            [own_ref, other_ref],
            column="input",
            query_fn=query_fn,
            state=TrajectoryReadState.READY,
            surface="session_list",
            project_id=PROJECT,
        )

    assert out[0].state == th.CONTENT_HYDRATED
    assert "own-secret" in str(out[0].text)
    assert out[1].state == th.CONTENT_MISSING
    assert out[1].text == "[preview]"
    assert seen_projects == [PROJECT]
    assert any(
        "trajectory_hydration_scope_violation" in rec.message for rec in caplog.records
    )


def test_hydrate_refs_empty_project_scope_fails_closed():
    own_ref, own_items = _make_project_ref(PROJECT, "own-secret")
    items = _Items(own_items)

    out_empty_list = trajectory_refs.hydrate_refs(
        [own_ref],
        column="input",
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="session_list",
        project_ids=[],
    )
    out_empty_str = trajectory_refs.hydrate_refs(
        [own_ref],
        column="input",
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="session_list",
        project_id="",
    )
    assert items.queries == 0
    assert out_empty_list[0].state == th.CONTENT_MISSING
    assert out_empty_str[0].state == th.CONTENT_MISSING


def test_hydrate_ref_prefixes_blocks_other_project_and_logs_scope_violation(caplog):
    own_ref, own_items = _make_project_ref(PROJECT, "own-prefix-text")
    other_ref, other_items = _make_project_ref(OTHER_PROJECT, "other-prefix-secret")
    items = _Items({**own_items, **other_items})
    seen_projects: list[str] = []

    def query_fn(sql, params):
        seen_projects.append(params["traj_project_id"])
        return items(sql, params)

    with caplog.at_level("ERROR"):
        out = trajectory_refs.hydrate_ref_prefixes(
            [own_ref, other_ref],
            column="input",
            limit=64,
            unit=trajectory_refs.UNIT_CHARS,
            query_fn=query_fn,
            state=TrajectoryReadState.READY,
            surface="span_activity",
            project_id=PROJECT,
        )

    assert out[0].state == th.CONTENT_HYDRATED
    assert "own-prefix-text" in str(out[0].text)
    assert out[1].state == th.CONTENT_MISSING
    assert out[1].text == "[preview]"
    assert seen_projects == [PROJECT]
    assert any(
        "trajectory_hydration_scope_violation" in rec.message for rec in caplog.records
    )


def test_hydrate_ref_prefixes_project_ids_intersection_and_empty_scope():
    own_ref, own_items = _make_project_ref(PROJECT, "allowed-text")
    other_ref, other_items = _make_project_ref(OTHER_PROJECT, "blocked-text")
    items = _Items({**own_items, **other_items})

    out_multi = trajectory_refs.hydrate_ref_prefixes(
        [own_ref, other_ref],
        column="input",
        limit=64,
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="span_activity",
        project_ids=[PROJECT, THIRD_PROJECT],
    )
    assert out_multi[0].state == th.CONTENT_HYDRATED
    assert out_multi[1].state == th.CONTENT_MISSING

    # Disjoint intersection between project_id and project_ids fails closed.
    out_disjoint = trajectory_refs.hydrate_ref_prefixes(
        [own_ref],
        column="input",
        limit=64,
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="span_activity",
        project_id=PROJECT,
        project_ids=[THIRD_PROJECT],
    )
    assert out_disjoint[0].state == th.CONTENT_MISSING


def test_hydrate_session_page_rows_enforces_project_scope():
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SESSION_MESSAGES_UNAVAILABLE_KEY,
        hydrate_session_page_rows,
    )

    other_ref, other_items = _make_project_ref(OTHER_PROJECT, "other-session-secret")
    items = _Items(other_items)

    rows = [{"session_id": "s-1", "first_message": other_ref}]
    hydrate_session_page_rows(
        rows,
        items,
        state=TrajectoryReadState.READY,
        surface="session_list",
        project_id=PROJECT,
    )
    assert items.queries == 0
    assert rows[0][SESSION_MESSAGES_UNAVAILABLE_KEY] == ["first_message"]


def test_hydrate_excerpt_sources_enforces_project_scope(monkeypatch):
    from tracer.services import instant_eval_rows

    other_ref, other_items = _make_project_ref(OTHER_PROJECT, "other-eval-secret")
    items = _Items(other_items)

    monkeypatch.setattr(
        trajectory_refs, "analytics_items_query", lambda *_a, **_kw: items
    )
    rows = [{"rid": "r-1", "raw": other_ref}]
    instant_eval_rows._hydrate_excerpt_sources(
        rows, TrajectoryReadState.READY, project_id=PROJECT
    )
    assert items.queries == 0
    assert rows[0]["raw"] == ""
    assert rows[0]["excerpt_unavailable"] is True


def test_hydrate_refs_whitespace_project_ids_fail_closed():
    blank_ref, blank_items = _make_project_ref("   ", "blank-project-secret")
    items = _Items(blank_items)

    out = trajectory_refs.hydrate_refs(
        [blank_ref],
        column="input",
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="session_list",
        project_ids=["   "],
    )
    assert items.queries == 0
    assert out[0].state == th.CONTENT_MISSING


def test_hydrate_ref_prefixes_whitespace_ref_project_id_blocked():
    blank_ref, blank_items = _make_project_ref("   ", "blank-prefix-secret")
    items = _Items(blank_items)

    out = trajectory_refs.hydrate_ref_prefixes(
        [blank_ref],
        column="input",
        limit=64,
        unit=trajectory_refs.UNIT_CHARS,
        query_fn=items,
        state=TrajectoryReadState.READY,
        surface="span_activity",
        project_ids=[PROJECT, "   "],
    )
    assert items.queries == 0
    assert out[0].state == th.CONTENT_MISSING


def test_hydrate_session_page_rows_org_scope_hydrates_authorized_and_blocks_other():
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SESSION_MESSAGES_UNAVAILABLE_KEY,
        hydrate_session_page_rows,
    )

    ref_a, items_a = _make_project_ref(PROJECT, "org-project-a-message")
    ref_b, items_b = _make_project_ref(THIRD_PROJECT, "org-project-b-message")
    ref_other, items_other = _make_project_ref(OTHER_PROJECT, "foreign-org-secret")
    items = _Items({**items_a, **items_b, **items_other})

    rows = [
        {"session_id": "s-a", "first_message": ref_a},
        {"session_id": "s-b", "first_message": ref_b},
        {"session_id": "s-other", "first_message": ref_other},
    ]
    hydrate_session_page_rows(
        rows,
        items,
        state=TrajectoryReadState.READY,
        surface="session_list",
        project_id=None,
        project_ids=[PROJECT, THIRD_PROJECT],
    )
    assert items.queries == 2
    assert "org-project-a-message" in rows[0]["first_message"]
    assert SESSION_MESSAGES_UNAVAILABLE_KEY not in rows[0]
    assert "org-project-b-message" in rows[1]["first_message"]
    assert SESSION_MESSAGES_UNAVAILABLE_KEY not in rows[1]
    assert "foreign-org-secret" not in rows[2]["first_message"]
    assert rows[2][SESSION_MESSAGES_UNAVAILABLE_KEY] == ["first_message"]

    # Empty org project list still fails closed with zero items queries.
    empty_items = _Items(items_a)
    empty_rows = [{"session_id": "s-empty", "first_message": ref_a}]
    hydrate_session_page_rows(
        empty_rows,
        empty_items,
        state=TrajectoryReadState.READY,
        surface="session_list",
        project_id=None,
        project_ids=[],
    )
    assert empty_items.queries == 0
    assert empty_rows[0][SESSION_MESSAGES_UNAVAILABLE_KEY] == ["first_message"]
